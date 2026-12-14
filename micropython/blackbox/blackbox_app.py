# blackbox_app.py - 断网补传「黑匣子」三态主控状态机 (ONLINE / OFFLINE / DRAIN)

import binascii
import gc
import json
import sys
import time
from quectel import Network, GNSS, Log
try:
    from umqtt.simple import MQTTClient
except ImportError:
    from umqtt.robust import MQTTClient

import bb_config as cfg
import bb_clock
from blackbox_store import BlackboxStore
from bb_sensors import BlackboxSensors


def _rsrp_to_csq(rsrp):
    if rsrp is None or rsrp < -140 or rsrp > -30:
        return 99
    c = int(round((rsrp + 123.0) / 2.0))
    return 0 if c < 0 else (31 if c > 31 else c)


def _sinr_raw_to_db(sinr_raw):
    if sinr_raw is None or sinr_raw == 255 or sinr_raw < 0 or sinr_raw > 120:
        return None
    return round(sinr_raw / 2.0 - 23.5, 1)


class BlackboxApp:
    """
    核心三态状态机：
    - ONLINE：实时采集 -> 必写 TF/UFS CSV -> MQTT 实时上报 -> 收到 ACK 后标记已传；
    - OFFLINE：断网（拔天线/弱网/模拟飞行模式）-> 持续写本地 CSV + 证据哈希链 + 指数退避尝试复连；
    - DRAIN：网络恢复 -> 按 seq 升序限速批量补传 -> 逐条确认 ACK 后推进游标 -> 排空后回到 ONLINE。
    """

    STATE_ONLINE = "ONLINE"
    STATE_OFFLINE = "OFFLINE"
    STATE_DRAIN = "DRAIN"

    def __init__(self, store=None, sensors=None):
        Log().set_level(Log.NONE)
        self.net = Network()
        self.gnss = GNSS() if cfg.ENABLE_GNSS else None
        self.store = store if store is not None else BlackboxStore(
            sd_segment_bytes=cfg.SD_SEGMENT_BYTES,
            sd_max_segments=cfg.SD_MAX_SEGMENTS,
            ufs_segment_bytes=cfg.UFS_SEGMENT_BYTES,
            ufs_max_segments=cfg.UFS_MAX_SEGMENTS,
        )
        self.sensors = sensors if sensors is not None else BlackboxSensors(enable_lcd=cfg.ENABLE_LCD)

        self.mqtt = None
        self.state = self.STATE_OFFLINE
        self.clock_synced = False
        self.gnss_started = False
        self.sim_offline = False
        self._pending_sim_offline = None
        self._pending_sim_source = ""

        self._ack_received_seq = 0
        self._consecutive_ack_miss = 0
        self._backoff_s = cfg.BACKOFF_BASE_S
        self._next_reconnect_ms = 0
        self._last_sample_ms = 0
        self._last_drain_ms = 0
        self._last_mqtt_activity_ms = 0
        self._last_rsrp = None
        self._empty_drain_reads = 0
        self._client_id = self._make_client_id()

    def _make_client_id(self):
        suffix = ""
        try:
            import machine
            uid = machine.unique_id()
            if uid:
                suffix = "_" + binascii.hexlify(uid).decode("ascii")[-6:]
        except Exception:
            pass
        return cfg.DEVICE_ID + "_bb" + suffix

    def _set_state(self, new_state, reason="", force_publish=False):
        changed = new_state != self.state
        if not changed and not force_publish:
            return
        old = self.state
        self.state = new_state
        self.sensors.indicate_state(new_state)
        print(
            "[STATE] %s -> %s (%s) seq=#%d acked=#%d unacked=%d overrun=%d media=%s"
            % (
                old,
                new_state,
                reason,
                self.store.next_seq - 1,
                self.store.acked_seq,
                self.store.unacked_count(),
                self.store.overrun_count,
                self.store.media_name,
            )
        )
        if new_state in (self.STATE_ONLINE, self.STATE_DRAIN):
            self._publish_status(reason)
        elif new_state == self.STATE_OFFLINE and self.sim_offline and self.mqtt is not None:
            # 软件模拟断网进入瞬间通过控制面回报一次 OFFLINE 跃迁，随后彻底静默数据面
            self._publish_status(reason, force_control=True)
        if getattr(cfg, "ENABLE_SERIAL_JSON", False):
            st_obj = {
                "dev": cfg.DEVICE_ID,
                "state": new_state,
                "reason": reason,
                "media": self.store.media_name,
                "clock_synced": self.clock_synced,
                "seq": self.store.next_seq - 1,
                "acked_seq": self.store.acked_seq,
                "unacked": self.store.unacked_count(),
                "overrun": self.store.overrun_count,
                "rsrp": self._last_rsrp,
                "csq": _rsrp_to_csq(self._last_rsrp),
                "ts": bb_clock.unix_now(),
            }
            print("[BB_STATUS_JSON] " + json.dumps(st_obj))

    def _on_mqtt_msg(self, topic, msg):
        try:
            t = topic.decode("utf-8") if isinstance(topic, (bytes, bytearray)) else str(topic)
            data = json.loads(msg.decode("utf-8") if isinstance(msg, (bytes, bytearray)) else str(msg))
        except Exception:
            return

        if t == cfg.TOPIC_ACK:
            ack_seq = data.get("ack_seq")
            if ack_seq is not None and data.get("ok", True):
                ack_seq = int(ack_seq)
                if ack_seq > self._ack_received_seq:
                    self._ack_received_seq = ack_seq
                self.store.mark_acked(ack_seq)
        elif t == cfg.TOPIC_CMD:
            cmd = data.get("cmd")
            if cmd == "sim_offline":
                enable = bool(data.get("enable", False))
                self._pending_sim_offline = enable
                self._pending_sim_source = "remote"
                print("[CMD] remote sim_offline =", enable)
            elif cmd == "sync_time" and data.get("ts"):
                bb_clock.set_rtc_unix(int(data["ts"]))
                self.clock_synced = True
                print("[RTC] synced from MQTT cmd:", bb_clock.format_iso_utc(bb_clock.unix_now()))

    def _apply_sim_offline(self, enable, source="remote", now_ms=None):
        """
        切换软件模拟断网模式（控制面与数据面分离）：
        - enable=True ：阻断所有遥测数据面与周期上报，切入 OFFLINE 本地写盘，但保留 MQTT 控制面监听 /cmd 与心跳保活；
        - enable=False：解除模拟断网，立刻依据积压量切入 DRAIN 或 ONLINE，秒级恢复并排空补传。
        """
        if now_ms is None:
            now_ms = time.ticks_ms()
        enable = bool(enable)
        self.sim_offline = enable
        if enable:
            self._last_rsrp = None
            self._set_state(self.STATE_OFFLINE, source + "_sim_offline", force_publish=True)
        else:
            self._backoff_s = cfg.BACKOFF_BASE_S
            self._next_reconnect_ms = now_ms
            self._consecutive_ack_miss = 0
            self._read_signal()
            if self.mqtt is not None:
                if self.store.has_unacked():
                    self._last_drain_ms = 0
                    self._set_state(self.STATE_DRAIN, source + "_resume_with_backlog", force_publish=True)
                else:
                    self._set_state(self.STATE_ONLINE, source + "_resume_clean", force_publish=True)
            else:
                if self._try_connect_network_and_mqtt():
                    if self.store.has_unacked():
                        self._last_drain_ms = 0
                        self._set_state(self.STATE_DRAIN, source + "_resume_with_backlog", force_publish=True)
                    else:
                        self._set_state(self.STATE_ONLINE, source + "_resume_clean", force_publish=True)

    def _apply_pending_sim_offline(self, now_ms=None):
        if self._pending_sim_offline is None:
            return
        enable = self._pending_sim_offline
        source = self._pending_sim_source or "remote"
        self._pending_sim_offline = None
        self._pending_sim_source = ""
        self._apply_sim_offline(enable, source=source, now_ms=now_ms)

    def _phy_network_has_ip(self):
        try:
            ip = self.net.get_ip()
            return bool(self.net.is_connected()) and ip not in (None, "", "127.0.0.1", "0.0.0.0")
        except Exception:
            return False

    def _network_has_ip(self):
        if self.sim_offline:
            return False
        return self._phy_network_has_ip()

    def _drop_mqtt(self, reason=""):
        if self.mqtt is not None:
            try:
                self.mqtt.disconnect()
            except Exception:
                pass
            self.mqtt = None
            if reason:
                print("[MQTT] disconnected:", reason)

    def _try_connect_network_and_mqtt(self, allow_sim_offline=False):
        if self.sim_offline and not allow_sim_offline:
            return False
        try:
            if not self._phy_network_has_ip():
                if not self.net.query_usim():
                    return False
                self.net.attach()
                if not self._phy_network_has_ip():
                    return False

            if not self.clock_synced and not self.sim_offline:
                ok, src, iso = bb_clock.sync_clock_via_http(
                    hosts=cfg.TIME_SYNC_HOSTS,
                    timeout_s=cfg.TIME_SYNC_TIMEOUT_S,
                )
                if ok:
                    self.clock_synced = True
                    print("[RTC] synced via %s -> %s" % (src, iso))

            if self.mqtt is None:
                c = MQTTClient(
                    client_id=self._client_id,
                    server=cfg.MQTT_BROKER,
                    port=cfg.MQTT_PORT,
                    user=cfg.MQTT_USER,
                    password=cfg.MQTT_PASSWORD,
                    keepalive=cfg.MQTT_KEEPALIVE,
                )
                c.set_callback(self._on_mqtt_msg)
                c.connect(clean_session=True)
                c.subscribe(cfg.TOPIC_ACK.encode("utf-8"), qos=0)
                c.subscribe(cfg.TOPIC_CMD.encode("utf-8"), qos=0)
                self.mqtt = c
                self._last_mqtt_activity_ms = time.ticks_ms()
                self._backoff_s = cfg.BACKOFF_BASE_S
                self._consecutive_ack_miss = 0
                if self.sim_offline:
                    print("[MQTT] control channel restored (sim_offline active, data plane muted)")
                else:
                    print("[MQTT] connected %s:%d (ip=%s)" % (cfg.MQTT_BROKER, cfg.MQTT_PORT, self.net.get_ip()))
            return True
        except Exception as e:
            print("[NET/MQTT] reconnect failed (next backoff %ds): %s" % (self._backoff_s, e))
            self._drop_mqtt()
            self._next_reconnect_ms = time.ticks_add(time.ticks_ms(), self._backoff_s * 1000)
            self._backoff_s = min(cfg.BACKOFF_MAX_S, self._backoff_s * 2)
            return False

    def _poll_mqtt_and_keepalive(self, now_ms):
        """轮询下行指令/ACK 并定期发送 MQTT PINGREQ，确保模拟断网长时静默期不因 keepalive 超时断链。"""
        if self.mqtt is None:
            return
        try:
            for _ in range(4):
                if self.mqtt is None:
                    return
                self.mqtt.check_msg()
            ping_interval_ms = max(5, int(cfg.MQTT_KEEPALIVE // 2)) * 1000
            if time.ticks_diff(now_ms, self._last_mqtt_activity_ms) >= ping_interval_ms:
                self.mqtt.ping()
                self._last_mqtt_activity_ms = now_ms
        except Exception as e:
            print("[MQTT] poll/ping error:", e)
            self._drop_mqtt("poll_or_ping_error")
            self._next_reconnect_ms = time.ticks_add(now_ms, self._backoff_s * 1000)
            if not self.sim_offline:
                self._set_state(self.STATE_OFFLINE, "link_lost")

    def _publish_status(self, reason="", force_control=False):
        if self.mqtt is None or (self.sim_offline and not force_control):
            return False
        payload = {
            "dev": cfg.DEVICE_ID,
            "state": self.state,
            "reason": reason,
            "media": self.store.media_name,
            "clock_synced": self.clock_synced,
            "seq": self.store.next_seq - 1,
            "acked_seq": self.store.acked_seq,
            "unacked": self.store.unacked_count(),
            "overrun": self.store.overrun_count,
            "rsrp": self._last_rsrp,
            "csq": _rsrp_to_csq(self._last_rsrp),
            "ts": bb_clock.unix_now(),
        }
        try:
            self.mqtt.publish(cfg.TOPIC_STATUS.encode("utf-8"), json.dumps(payload).encode("utf-8"), qos=0)
            self._last_mqtt_activity_ms = time.ticks_ms()
            return True
        except Exception as e:
            print("[MQTT] status publish error:", e)
            self._drop_mqtt("status_publish_error")
            return False

    def _publish_and_wait_ack(self, record, mode):
        """
        发送单条遥测记录（live 或 backfill）。
        - 若 REQUIRE_APP_ACK=True：轮询等待云端回发 ack_seq >= record['seq'] 才返回 True；
        - 若 REQUIRE_APP_ACK=False：Broker 发布成功即视为确认并推进 acked_seq。
        """
        if self.sim_offline or self.mqtt is None:
            return False

        payload = dict(record)
        payload["mode"] = mode
        payload["media"] = self.store.media_name
        payload["unacked"] = self.store.unacked_count()
        payload["overrun"] = self.store.overrun_count

        try:
            body = json.dumps(payload).encode("utf-8")
            self.mqtt.publish(cfg.TOPIC_TELEMETRY.encode("utf-8"), body, qos=0)
            self._last_mqtt_activity_ms = time.ticks_ms()
        except Exception as e:
            print("[MQTT] publish error:", e)
            self._drop_mqtt("publish_error")
            return False

        target_seq = int(record["seq"])
        if not cfg.REQUIRE_APP_ACK:
            self.store.mark_acked(target_seq)
            self._consecutive_ack_miss = 0
            if getattr(cfg, "ENABLE_SERIAL_JSON", False):
                print("[BB_TX_JSON] " + json.dumps(payload))
            return True

        deadline = time.ticks_add(time.ticks_ms(), cfg.APP_ACK_TIMEOUT_MS)
        while time.ticks_diff(deadline, time.ticks_ms()) > 0:
            try:
                for _ in range(3):
                    if self.mqtt is None:
                        return False
                    self.mqtt.check_msg()
                    if self.store.acked_seq >= target_seq or self._pending_sim_offline is True:
                        break
            except Exception as e:
                print("[MQTT] check_msg error:", e)
                self._drop_mqtt("check_msg_error")
                return False
            if self.store.acked_seq >= target_seq:
                self._consecutive_ack_miss = 0
                if getattr(cfg, "ENABLE_SERIAL_JSON", False):
                    print("[BB_TX_JSON] " + json.dumps(payload))
                return True
            if self._pending_sim_offline is True:
                return False
            time.sleep_ms(60)

        self._consecutive_ack_miss += 1
        print("[ACK] timeout waiting seq=#%d (miss=%d)" % (target_seq, self._consecutive_ack_miss))
        if self._consecutive_ack_miss >= cfg.MAX_CONSECUTIVE_ACK_MISS:
            self._drop_mqtt("ack_timeout")
        return False

    def _read_signal(self):
        if self.sim_offline:
            return None, None, 99
        try:
            sig = self.net.get_signal()
            if sig and len(sig) >= 2:
                rsrp, sinr_raw = sig[0], sig[1]
                # 拔掉主天线后部分固件可能返回异常极大/极小值，做合理区间保护
                if rsrp is not None and -140 <= rsrp <= -30:
                    self._last_rsrp = rsrp
                    return rsrp, _sinr_raw_to_db(sinr_raw), _rsrp_to_csq(rsrp)
        except Exception:
            pass
        return None, None, 99

    def _read_gnss(self):
        if not self.gnss_started or self.gnss is None:
            return None, None, "NONE"
        try:
            loc = self.gnss.get_location()
            if loc:
                if not self.clock_synced:
                    dt = bb_clock.parse_gnss_datetime(loc.get("date", ""), loc.get("utc_time", ""))
                    if dt is not None:
                        bb_clock.set_rtc_tuple(dt)
                        self.clock_synced = True
                        print("[RTC] synced from GNSS:", "%04d-%02d-%02dT%02d:%02d:%02dZ" % dt)
                return (
                    round(loc.get("latitude", 0.0), 6),
                    round(loc.get("longitude", 0.0), 6),
                    loc.get("fix_mode", "2D"),
                )
        except Exception:
            pass
        return None, None, "NONE"

    def _sample_and_persist(self):
        """
        采集全部传感器并首先持久化至 TF/UFS 黑匣子 CSV（无论在线与否都写入证据链！）。
        """
        temp, humi, lux_v, acc_g, g_delta = self.sensors.read_all()
        rsrp, sinr_db, csq = self._read_signal()
        lat, lon, fix = self._read_gnss()
        ts = bb_clock.unix_now()
        iso = bb_clock.format_iso_utc(ts)

        sample = {
            "dev": cfg.DEVICE_ID,
            "captured_at": ts,
            "captured_iso": iso,
            "clock_synced": self.clock_synced,
            "state": self.state,
            "temp": temp,
            "humi": humi,
            "lux_v": lux_v,
            "acc_g": acc_g,
            "g_delta": g_delta,
            "rsrp": rsrp,
            "sinr": sinr_db,
            "csq": csq,
            "lat": lat,
            "lon": lon,
            "fix": fix,
        }
        rec = self.store.append_sample(sample)
        self.sensors.pulse_storage_write(double=(self.state == self.STATE_OFFLINE))
        return rec

    def _current_sample_interval_s(self):
        if not cfg.ENABLE_ADAPTIVE_SAMPLING:
            return cfg.INTERVAL_ONLINE_S
        if self.state == self.STATE_OFFLINE:
            return cfg.INTERVAL_WEAK_OR_OFFLINE_S
        if self._last_rsrp is not None and self._last_rsrp < cfg.WEAK_RSRP_DBM:
            return cfg.INTERVAL_WEAK_OR_OFFLINE_S
        return cfg.INTERVAL_ONLINE_S

    def _boot(self):
        print("==================================================")
        print("  UniKnect 断网补传「黑匣子」固件启动 (Blackbox v1.0)")
        print("  Media: %s | NextSeq: #%d | Acked: #%d | Pending: %d" % (
            self.store.media_name,
            self.store.next_seq,
            self.store.acked_seq,
            self.store.unacked_count(),
        ))
        print("==================================================")
        self.sensors.indicate_state(self.STATE_OFFLINE)
        self.net.init()
        if self.gnss is not None:
            self.gnss_started = bool(self.gnss.start())
            print("[GNSS] started:", self.gnss_started)

        # 上电优先联网并同步时钟，再进入正式采样
        for attempt in range(cfg.TIME_SYNC_RETRIES):
            if self._try_connect_network_and_mqtt():
                break
            time.sleep(1)

        if self.mqtt is not None:
            if self.store.has_unacked():
                self._set_state(self.STATE_DRAIN, "boot_pending_records")
            else:
                self._set_state(self.STATE_ONLINE, "boot_ready")
        else:
            self._set_state(self.STATE_OFFLINE, "boot_no_network")

    def step_sample(self):
        """执行一次完整周期采样与状态机路由。"""
        rec = self._sample_and_persist()

        if self.state == self.STATE_ONLINE:
            if self.store.unacked_count() > 1:
                self._set_state(self.STATE_DRAIN, "backlog_detected")
            else:
                ok = self._publish_and_wait_ack(rec, mode="live")
                if ok:
                    print(
                        "[ONLINE] seq=#%d t=%sC h=%s%% rsrp=%s hash=%s -> LIVE ACKED (%s)"
                        % (rec["seq"], rec["temp"], rec["humi"], rec["rsrp"], rec["hash"][:8], self.store.media_name)
                    )
                elif self._pending_sim_offline is True:
                    self._apply_pending_sim_offline()
                elif self.mqtt is None:
                    self._set_state(self.STATE_OFFLINE, "live_publish_or_ack_failed")
                    print(
                        "[OFFLINE] writing seq=#%d t=%sC h=%s%% -> %s (unacked=%d)"
                        % (rec["seq"], rec["temp"], rec["humi"], self.store.active_segment_path(), self.store.unacked_count())
                    )
                else:
                    # 单次公网 ACK 抖动超时但连接仍在，转入 DRAIN 等待补传重试而不误报离线
                    self._last_drain_ms = 0
                    self._set_state(self.STATE_DRAIN, "ack_retry_pending")
        elif self.state == self.STATE_OFFLINE:
            print(
                "[OFFLINE] writing seq=#%d t=%sC h=%s%% hash=%s -> %s (unacked=%d overrun=%d)"
                % (
                    rec["seq"],
                    rec["temp"],
                    rec["humi"],
                    rec["hash"][:8],
                    self.store.active_segment_path(),
                    self.store.unacked_count(),
                    self.store.overrun_count,
                )
            )
        else:  # DRAIN 期间的新采样先落盘，等待按 seq 严格有序排空
            print(
                "[DRAIN] buffered new seq=#%d while draining (unacked=%d)"
                % (rec["seq"], self.store.unacked_count())
            )

        self.sensors.update_lcd(
            state=self.state,
            temp=rec["temp"],
            humi=rec["humi"],
            seq=rec["seq"],
            unacked=self.store.unacked_count(),
            overrun=self.store.overrun_count,
            media=self.store.media_name,
            rsrp=rec["rsrp"],
            clock_synced=self.clock_synced,
        )
        gc.collect()
        if cfg.ENABLE_GC_LOG:
            print("[MEM] free:", gc.mem_free())
        return rec

    def step_drain_one_batch(self):
        """在 DRAIN 状态下按 seq 升序限速补传一批未确认记录。"""
        if self.state != self.STATE_DRAIN or self.sim_offline:
            return 0
        if self.mqtt is None:
            self._set_state(self.STATE_OFFLINE, "drain_no_mqtt")
            return 0

        gc.collect()
        try:
            batch = self.store.read_unacked_batch(limit=cfg.DRAIN_BATCH_SIZE)
        except Exception as e:
            print("[DRAIN] read_unacked_batch error:", e)
            return 0

        if not batch:
            if not self.store.has_unacked():
                self._empty_drain_reads = 0
                self._set_state(self.STATE_ONLINE, "drain_complete")
            else:
                self._empty_drain_reads += 1
                print("[DRAIN] empty batch with unacked=%d (retry=%d)" % (self.store.unacked_count(), self._empty_drain_reads))
                # 若磁盘上对应未确认分片已彻底损坏丢失，连续 3 次全量回退仍读不到有效记录则推进丢弃水位脱困
                if self._empty_drain_reads >= 3:
                    lost = self.store.unacked_count()
                    self.store.overrun_count += lost
                    self.store.dropped_through_seq = self.store.next_seq - 1
                    self.store.acked_seg = self.store.active_seg
                    self.store.acked_offset = self.store._b.file_size(self.store.active_segment_path())
                    self.store._save_meta()
                    self._empty_drain_reads = 0
                    print("[DRAIN] unrecoverable missing records skipped (lost=%d), returning to ONLINE" % lost)
                    self._set_state(self.STATE_ONLINE, "drain_recovered_gap")
            return 0

        self._empty_drain_reads = 0
        print("[DRAIN] draining batch of %d records (total unacked=%d)..." % (len(batch), self.store.unacked_count()))
        drained = 0
        for rec in batch:
            if self._pending_sim_offline is True or self.sim_offline:
                self._apply_pending_sim_offline()
                return drained
            ok = self._publish_and_wait_ack(rec, mode="backfill")
            if not ok:
                if self._pending_sim_offline is True:
                    self._apply_pending_sim_offline()
                elif self.mqtt is None:
                    # 仅在 socket 真正断链或连续超时达阈值后才退回 OFFLINE；单次公网抖动超时留在 DRAIN 下轮重试
                    self._set_state(self.STATE_OFFLINE, "drain_interrupted")
                return drained
            drained += 1
            self.sensors.pulse_drain_tx()
            print(
                "[DRAIN] backfilled seq=#%d captured=%s hash=%s (remaining=%d)"
                % (rec["seq"], rec["captured_iso"], rec["hash"][:8], self.store.unacked_count())
            )
            time.sleep_ms(cfg.DRAIN_PACE_MS)

        if not self.store.has_unacked():
            self._set_state(self.STATE_ONLINE, "gap_healed")
        return drained

    def run(self, max_cycles=0):
        self._boot()
        cycles = 0
        try:
            while True:
                try:
                    now_ms = time.ticks_ms()

                    # 1. 按键交互：短按立即采样，长按切换软件模拟断网（现场备用演示开关）
                    self.sensors.poll_button()
                    btn = self.sensors.consume_button()
                    manual_sample = False
                    if btn == "long":
                        new_sim = not self.sim_offline
                        print("[BUTTON] long press -> sim_offline =", new_sim)
                        self._apply_sim_offline(new_sim, source="button", now_ms=now_ms)
                    elif btn == "short":
                        manual_sample = True

                    # 2. 持续轮询 MQTT 控制面/ACK 并发送心跳保活（含模拟断网期间，确保远程恢复指令秒达）
                    self._poll_mqtt_and_keepalive(now_ms)
                    self._apply_pending_sim_offline(now_ms)

                    # 3. 断网态指数退避自动重连（真断网恢复数据面；模拟断网时仅静默自愈控制面监听）
                    if self.state == self.STATE_OFFLINE:
                        if not self.sim_offline:
                            if time.ticks_diff(now_ms, self._next_reconnect_ms) >= 0:
                                if self._try_connect_network_and_mqtt(allow_sim_offline=False):
                                    if self.store.has_unacked():
                                        self._last_drain_ms = 0
                                        self._set_state(self.STATE_DRAIN, "reconnected_with_backlog")
                                    else:
                                        self._set_state(self.STATE_ONLINE, "reconnected_clean")
                        elif self.mqtt is None and time.ticks_diff(now_ms, self._next_reconnect_ms) >= 0:
                            self._try_connect_network_and_mqtt(allow_sim_offline=True)

                    # 4. 周期采样（任何状态下绝不间断，始终写黑匣子 CSV）
                    interval_s = self._current_sample_interval_s()
                    due = (
                        self._last_sample_ms == 0
                        or time.ticks_diff(now_ms, self._last_sample_ms) >= interval_s * 1000
                    )
                    if manual_sample or due:
                        self._last_sample_ms = now_ms
                        self.step_sample()
                        self._apply_pending_sim_offline(time.ticks_ms())
                        cycles += 1
                        if max_cycles > 0 and cycles >= max_cycles:
                            break

                    # 5. 复连补传（限速分批，避免阻塞采样）
                    if self.state == self.STATE_DRAIN and not self.sim_offline:
                        if self._last_drain_ms == 0 or time.ticks_diff(now_ms, self._last_drain_ms) >= 500:
                            self._last_drain_ms = now_ms
                            self.step_drain_one_batch()

                    time.sleep_ms(100)
                except KeyboardInterrupt:
                    raise
                except Exception as e:
                    print("[LOOP] recovered from unexpected error:", e)
                    if hasattr(sys, "print_exception"):
                        sys.print_exception(e)
                    gc.collect()
                    time.sleep_ms(500)
        except KeyboardInterrupt:
            print("\n[EXIT] KeyboardInterrupt")
        finally:
            self.cleanup()

    def cleanup(self):
        self._drop_mqtt("cleanup")
        try:
            if self.gnss_started and self.gnss is not None:
                self.gnss.stop()
        except Exception:
            pass
        try:
            self.net.deinit()
        except Exception:
            pass
        try:
            self.sensors.deinit()
        except Exception:
            pass
        print("[CLEANUP] blackbox hardware resources released")
