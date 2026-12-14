# test_blackbox_pipeline.py - 断网补传「黑匣子」全链路自动化测试套件

import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import urllib.request

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
MP_BB = os.path.join(ROOT, "micropython", "blackbox")
SRV = os.path.join(ROOT, "server")
for p in (MP_BB, SRV):
    if p not in sys.path:
        sys.path.insert(0, p)

import bb_clock  # noqa: E402
from bb_crypto import (  # noqa: E402
    GENESIS_HASH,
    compute_evidence_hash,
    csv_line_to_record,
    record_to_csv_line,
)
from blackbox_store import BlackboxStore, LocalFSBackend  # noqa: E402
from blackbox_engine import BlackboxEngine  # noqa: E402
from blackbox_server import create_server  # noqa: E402
from mqtt_lite import (  # noqa: E402
    MQTTLiteClient,
    decode_publish_body,
    encode_publish,
)


def _sample(ts, temp=25.5, humi=55.0, state="ONLINE", dev="bb_test"):
    return {
        "dev": dev,
        "captured_at": ts,
        "captured_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
        "clock_synced": True,
        "state": state,
        "temp": temp,
        "humi": humi,
        "lux_v": 1.23,
        "acc_g": 9.81,
        "g_delta": 0.04,
        "rsrp": -88 if state != "OFFLINE" else None,
        "sinr": 14.5 if state != "OFFLINE" else None,
        "csq": 17 if state != "OFFLINE" else 99,
        "lat": 31.168420,
        "lon": 121.399120,
        "fix": "3D",
    }


def test_sha256_evidence_chain_and_csv_roundtrip():
    r1 = dict(_sample(1796460000, temp=24.10), seq=1, prev_hash=GENESIS_HASH)
    r1["hash"] = compute_evidence_hash(r1, GENESIS_HASH)
    assert len(r1["hash"]) == 16

    line = record_to_csv_line(r1)
    parsed = csv_line_to_record(line)
    assert parsed["seq"] == 1
    assert parsed["temp"] == 24.10
    assert parsed["hash"] == r1["hash"]
    assert compute_evidence_hash(parsed, parsed["prev_hash"]) == parsed["hash"]

    # 篡改 0.01°C 即可立即触发哈希失配
    tampered = dict(parsed, temp=24.11)
    assert compute_evidence_hash(tampered, tampered["prev_hash"]) != parsed["hash"]


def test_blackbox_store_ring_overrun_ack_and_powerloss_recovery():
    with tempfile.TemporaryDirectory() as tmp:
        # 故意设很小的分片上限触发多次轮转与未确认覆盖 (overrun)
        store = BlackboxStore(
            backend=LocalFSBackend(tmp, simulate_sd=True),
            sd_segment_bytes=420,
            sd_max_segments=2,
        )
        assert store.media_name == "SD"
        base_ts = 1796460000

        # 写入 12 条，先仅确认前 2 条，触发最旧分片淘汰 -> 应统计精确 overrun_count > 0
        for i in range(12):
            rec = store.append_sample(_sample(base_ts + i * 5, temp=24.0 + i * 0.2, state="OFFLINE"))
            if i < 2:
                store.mark_acked(rec["seq"])

        assert store.active_seg > 2
        assert store.overrun_count > 0
        assert len(store.list_segment_paths()) <= 2

        # 批量读取未确认记录，确认未调用 mark_acked 前不会丢失/推进
        batch1 = store.read_unacked_batch(limit=3)
        assert len(batch1) > 0
        batch1_again = store.read_unacked_batch(limit=3)
        assert [x["seq"] for x in batch1] == [x["seq"] for x in batch1_again]

        # 模拟逐条确认后推进
        for rec in batch1:
            store.mark_acked(rec["seq"])
        batch2 = store.read_unacked_batch(limit=20)
        assert all(x["seq"] > batch1[-1]["seq"] for x in batch2)

        # 模拟突发掉电：直接往活跃分片尾部追加一行 CSV 但不更新 bb_meta.json
        last_seq_before = store.next_seq - 1
        crash_rec = dict(_sample(base_ts + 999, temp=30.0, state="OFFLINE"))
        crash_rec["seq"] = store.next_seq
        crash_rec["prev_hash"] = store.last_hash
        crash_rec["hash"] = compute_evidence_hash(crash_rec, crash_rec["prev_hash"])
        store._b.append_bytes(store.active_segment_path(), (record_to_csv_line(crash_rec) + "\n").encode("utf-8"))

        # 重启恢复：应自动从磁盘修正 next_seq 与 last_hash，绝不重号不断链
        recovered = BlackboxStore(
            backend=LocalFSBackend(tmp, simulate_sd=True),
            sd_segment_bytes=420,
            sd_max_segments=2,
        )
        assert recovered.next_seq == last_seq_before + 2
        assert recovered.last_hash == crash_rec["hash"]


def test_clock_parsers():
    dt = bb_clock.parse_http_date("Sat, 05 Dec 2026 10:01:40 GMT")
    assert dt == (2026, 12, 5, 10, 1, 40)
    assert bb_clock.parse_http_date("invalid") is None

    gdt = bb_clock.parse_gnss_datetime("051226", "100140.00")
    assert gdt == (2026, 12, 5, 10, 1, 40)


def test_cloud_engine_dedup_out_of_order_gap_healing_and_csv_audit():
    with tempfile.TemporaryDirectory() as tmp:
        store = BlackboxStore(backend=LocalFSBackend(tmp, simulate_sd=True))
        engine = BlackboxEngine(":memory:")
        base_ts = 1796460000

        # 生成 8 条连续证据：1..3 在线，4..6 断网，7..8 恢复前先到（测试乱序补齐）
        recs = []
        for i in range(8):
            st = "OFFLINE" if 3 <= i <= 5 else "ONLINE"
            recs.append(store.append_sample(_sample(base_ts + i * 5, temp=25.0 + i * 0.5, state=st)))

        # 先发 1..3 和 7..8（人为留下 4..6 空洞）
        for idx in (0, 1, 2, 6, 7):
            p = dict(recs[idx], mode="live", media="SD")
            res = engine.ingest_record(p, received_at=recs[idx]["captured_at"] + 0.2)
            assert res["ok"] and not res["dup"] and res["chain_ok"]

        mid_chain = engine.verify_chain("bb_test")
        assert mid_chain["status"] == "GAP"
        assert mid_chain["missing_seqs"] == [4, 5, 6]

        # 重复发送 seq #2 验证严格去重
        dup_res = engine.ingest_record(dict(recs[1], mode="live"), received_at=base_ts + 20)
        assert dup_res["ok"] and dup_res["dup"] is True

        # 补传 4..6（服务器接收时间比采集时间晚 45s）
        for idx in (3, 4, 5):
            p = dict(recs[idx], mode="backfill", media="SD")
            res = engine.ingest_record(p, received_at=recs[idx]["captured_at"] + 45.0)
            assert res["ok"] and not res["dup"] and res["chain_ok"]
            assert res["delay_s"] >= 45.0

        # 空洞完全愈合，按 captured_at 严格有序，链式全绿
        final_chain = engine.verify_chain("bb_test")
        assert final_chain["status"] == "VERIFIED"
        assert final_chain["seq_continuous"] is True
        assert final_chain["checked_count"] == 8

        ordered = engine.get_records("bb_test", order_by="captured_at")
        assert [r["seq"] for r in ordered] == [1, 2, 3, 4, 5, 6, 7, 8]
        assert [r["mode"] for r in ordered] == ["live", "live", "live", "backfill", "backfill", "backfill", "live", "live"]

        # 导出 CSV 校验应为 VERIFIED
        csv_text = engine.export_csv("bb_test")
        audit_ok = engine.audit_csv_text(csv_text, device_id="bb_test")
        assert audit_ok["status"] == "VERIFIED"
        assert audit_ok["cloud_reconcile"]["matched_cloud"] == 8

        # 篡改第 5 条温度后应立刻检出 TAMPERED
        lines = csv_text.splitlines()
        cols = lines[5].split(",")
        cols[6] = "88.88"
        lines[5] = ",".join(cols)
        audit_bad = engine.audit_csv_text("\n".join(lines), device_id="bb_test")
        assert audit_bad["status"] == "TAMPERED"
        assert audit_bad["tampered_rows"][0]["seq"] == 5
        engine.close()


class _MiniLoopbackBroker:
    """仅用于本地自动化测试的极简 MQTT 3.1.1 环回 Broker（支持多客户端发布/订阅转发）。"""

    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.sock.listen(8)
        self._stop = threading.Event()
        self._clients = []
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def _recv_exact(self, conn, n):
        buf = bytearray()
        while len(buf) < n:
            ch = conn.recv(n - len(buf))
            if not ch:
                raise EOFError
            buf += ch
        return bytes(buf)

    def _read_pkt(self, conn):
        hdr = self._recv_exact(conn, 1)[0]
        mult, val = 1, 0
        while True:
            b = self._recv_exact(conn, 1)[0]
            val += (b & 0x7F) * mult
            if not (b & 0x80):
                break
            mult *= 128
        body = self._recv_exact(conn, val) if val else b""
        return hdr, body

    def _accept_loop(self):
        self.sock.settimeout(0.3)
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()

    def _handle_client(self, conn):
        with self._lock:
            self._clients.append(conn)
        try:
            while not self._stop.is_set():
                hdr, body = self._read_pkt(conn)
                ptype = hdr >> 4
                if ptype == 1:  # CONNECT
                    conn.sendall(b"\x20\x02\x00\x00")
                elif ptype == 8:  # SUBSCRIBE
                    pid = body[:2]
                    conn.sendall(b"\x90\x03" + pid + b"\x00")
                elif ptype == 3:  # PUBLISH -> broadcast to all other clients
                    topic, payload, _, _ = decode_publish_body(hdr, body)
                    fwd = encode_publish(topic, payload, qos=0)
                    with self._lock:
                        peers = list(self._clients)
                    for peer in peers:
                        if peer is not conn:
                            try:
                                peer.sendall(fwd)
                            except Exception:
                                pass
                elif ptype == 12:  # PINGREQ
                    conn.sendall(b"\xd0\x00")
                elif ptype == 14:  # DISCONNECT
                    break
        except Exception:
            pass
        finally:
            with self._lock:
                if conn in self._clients:
                    self._clients.remove(conn)
            try:
                conn.close()
            except Exception:
                pass

    def stop(self):
        self._stop.set()
        try:
            self.sock.close()
        except Exception:
            pass


def test_e2e_mqtt_ack_and_http_api():
    broker = _MiniLoopbackBroker()
    httpd = create_server(
        host="127.0.0.1",
        port=0,
        db_path=":memory:",
        broker="127.0.0.1",
        mqtt_port=broker.port,
        enable_mqtt=True,
    )
    http_port = httpd.server_address[1]
    srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    srv_thread.start()

    acked_seqs = []
    dev_client = MQTTLiteClient("dev_e2e", "127.0.0.1", port=broker.port)
    dev_client.on_message = lambda t, m: acked_seqs.append(json.loads(m.decode())["ack_seq"]) if t.endswith("/ack") else None
    dev_client.start_background(["uniknect/blackbox/bb_e2e/ack"])

    try:
        # 等待双向 MQTT 连上环回 Broker
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not (httpd.ctx.mqtt_status == "connected" and dev_client.connected):
            time.sleep(0.05)
        assert httpd.ctx.mqtt_status == "connected"

        with tempfile.TemporaryDirectory() as tmp:
            store = BlackboxStore(backend=LocalFSBackend(tmp, simulate_sd=True))
            rec = store.append_sample(_sample(int(time.time()), temp=26.75, dev="bb_e2e"))
            payload = dict(rec, mode="live", media="SD", unacked=1, overrun=0)
            dev_client.publish("uniknect/blackbox/bb_e2e/telemetry", json.dumps(payload), qos=0)

            # 验证服务端落库后自动回发 E2E ACK 给设备
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and not acked_seqs:
                time.sleep(0.05)
            assert acked_seqs == [1]

        # 验证 HTTP API: /api/state, /api/export.csv, /api/verify_csv
        with urllib.request.urlopen(f"http://127.0.0.1:{http_port}/api/state?dev=bb_e2e", timeout=5) as r:
            st = json.loads(r.read().decode("utf-8"))
        assert st["stats"]["total"] == 1
        assert st["chain"]["status"] == "VERIFIED"

        with urllib.request.urlopen(f"http://127.0.0.1:{http_port}/api/export.csv?dev=bb_e2e", timeout=5) as r:
            exported = r.read().decode("utf-8")
        assert "bb_e2e,1," in exported

        req = urllib.request.Request(
            f"http://127.0.0.1:{http_port}/api/verify_csv",
            data=json.dumps({"csv": exported, "dev": "bb_e2e"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            rep = json.loads(r.read().decode("utf-8"))
        assert rep["status"] == "VERIFIED"
        assert rep["cloud_reconcile"]["matched_cloud"] == 1
    finally:
        dev_client.stop()
        httpd.shutdown()
        httpd.ctx.demo.cleanup()
        if httpd.ctx.mqtt_client:
            httpd.ctx.mqtt_client.stop()
        httpd.ctx.engine.close()
        httpd.server_close()
        broker.stop()


def test_subpath_hardening_and_input_validation():
    import urllib.error

    httpd = create_server(host="127.0.0.1", port=0, db_path=":memory:", enable_mqtt=False)
    http_port = httpd.server_address[1]
    srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    srv_thread.start()
    base = f"http://127.0.0.1:{http_port}"

    try:
        # 1. 子路径 /blackbox/ 与 /blackbox/api/health 均正常响应
        with urllib.request.urlopen(f"{base}/blackbox/", timeout=5) as r:
            html = r.read().decode("utf-8")
            assert r.status == 200
            assert "apiUrl(" in html
            assert 'fetch("/api/' not in html

        with urllib.request.urlopen(f"{base}/blackbox/api/health", timeout=5) as r:
            health = json.loads(r.read().decode("utf-8"))
            assert health["ok"] is True
            assert health["service"] == "quectel-blackbox"

        # 2. 非法 limit 参数返回 400（不 500）
        try:
            urllib.request.urlopen(f"{base}/api/records?limit=abc", timeout=5)
            assert False, "expected HTTP 400"
        except urllib.error.HTTPError as e:
            assert e.code == 400

        # 3. 缺少必填字段返回 400
        req_bad = urllib.request.Request(
            f"{base}/api/ingest",
            data=json.dumps({"dev": "bb_bad"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(req_bad, timeout=5)
            assert False, "expected HTTP 400"
        except urllib.error.HTTPError as e:
            assert e.code == 400

        # 4. NaN / 越界浮点被清洗而不是破坏 JSON 响应
        req_nan = urllib.request.Request(
            f"{base}/api/ingest",
            data=b'{"dev":"bb_clean","seq":1,"captured_at":1796460000,"temp":"NaN","humi":55.0}',
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_nan, timeout=5) as r:
            res = json.loads(r.read().decode("utf-8"))
            assert res["ok"] is True

        with urllib.request.urlopen(f"{base}/api/state?dev=bb_clean", timeout=5) as r:
            st = json.loads(r.read().decode("utf-8"))
            assert st["records"][0]["temp"] is None
            assert st["records"][0]["humi"] == 55.0
    finally:
        httpd.shutdown()
        httpd.ctx.demo.cleanup()
        httpd.ctx.engine.close()
        httpd.server_close()


def test_blackbox_app_remote_sim_offline_and_resume_keepalive():
    """回归测试：网页看板下发远程断网 -> 离线写盘 + 心跳保活 + 控制面自愈 -> 远程恢复联网 -> 补传排空全绿。"""
    import importlib
    import types

    broker = _MiniLoopbackBroker()
    httpd = create_server(
        host="127.0.0.1",
        port=0,
        db_path=":memory:",
        broker="127.0.0.1",
        mqtt_port=broker.port,
        enable_mqtt=True,
    )
    http_port = httpd.server_address[1]
    srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    srv_thread.start()

    # 为 CPython 注入 MicroPython 兼容层（time.ticks_* / quectel / umqtt.simple / bb_sensors）
    orig_ticks_ms = getattr(time, "ticks_ms", None)
    orig_ticks_add = getattr(time, "ticks_add", None)
    orig_ticks_diff = getattr(time, "ticks_diff", None)
    orig_sleep_ms = getattr(time, "sleep_ms", None)
    saved_modules = {k: sys.modules.get(k) for k in ("quectel", "umqtt", "umqtt.simple", "umqtt.robust", "bb_sensors", "blackbox_app", "bb_config")}

    ping_counter = {"count": 0}
    connected_clients = []

    class _FakeUmqttSimpleClient:
        """直连 _MiniLoopbackBroker 的非阻塞 umqtt.simple 仿真客户端，严格模拟 check_msg() 与 ping()。"""

        def __init__(self, client_id, server, port=1883, user=None, password=None, keepalive=30):
            self.client_id = client_id
            self.server = server
            self.port = port
            self.keepalive = keepalive
            self._cb = None
            self.sock = None

        def set_callback(self, cb):
            self._cb = cb

        def connect(self, clean_session=True):
            from mqtt_lite import encode_connect
            s = socket.create_connection((self.server, self.port), timeout=5.0)
            s.settimeout(5.0)
            s.sendall(encode_connect(self.client_id, keepalive=self.keepalive, clean_session=clean_session))
            hdr = s.recv(4)
            assert len(hdr) == 4 and hdr[0] == 0x20 and hdr[3] == 0x00
            self.sock = s
            connected_clients.append(self)

        def subscribe(self, topic, qos=0):
            from mqtt_lite import encode_subscribe
            t = topic.decode("utf-8") if isinstance(topic, (bytes, bytearray)) else str(topic)
            self.sock.settimeout(5.0)
            self.sock.sendall(encode_subscribe(1, [(t, qos)]))
            resp = self.sock.recv(5)
            assert len(resp) >= 4 and (resp[0] >> 4) == 9

        def publish(self, topic, msg, retain=False, qos=0):
            t = topic.decode("utf-8") if isinstance(topic, (bytes, bytearray)) else str(topic)
            self.sock.sendall(encode_publish(t, msg, qos=qos, retain=retain))

        def ping(self):
            self.sock.sendall(b"\xc0\x00")
            ping_counter["count"] += 1

        def check_msg(self):
            self.sock.setblocking(False)
            try:
                first = self.sock.recv(1)
            except BlockingIOError:
                return None
            finally:
                self.sock.setblocking(True)
            if not first:
                raise OSError("socket closed")
            hdr = first[0]
            mult, val = 1, 0
            while True:
                b = self.sock.recv(1)
                if not b:
                    raise OSError("socket closed")
                val += (b[0] & 0x7F) * mult
                if not (b[0] & 0x80):
                    break
                mult *= 128
            body = bytearray()
            while len(body) < val:
                ch = self.sock.recv(val - len(body))
                if not ch:
                    raise OSError("socket closed")
                body += ch
            if (hdr >> 4) == 13:  # PINGRESP
                return None
            if (hdr >> 4) == 3 and self._cb is not None:
                topic, payload, _, _ = decode_publish_body(hdr, bytes(body))
                self._cb(topic.encode("utf-8"), payload)
            return None

        def disconnect(self):
            if self.sock is not None:
                try:
                    self.sock.sendall(b"\xe0\x00")
                except Exception:
                    pass
                try:
                    self.sock.close()
                except Exception:
                    pass
                self.sock = None

    class _FakeNetwork:
        def init(self):
            return True

        def is_connected(self):
            return True

        def get_ip(self):
            return "10.0.0.88"

        def query_usim(self):
            return True

        def attach(self):
            return True

        def get_signal(self):
            return (-86, 75)

        def deinit(self):
            pass

    class _FakeLog:
        NONE = 0

        def set_level(self, lvl):
            pass

    class _FakeSensors:
        def __init__(self, enable_lcd=False):
            self.states = []
            self.temp = 25.0

        def indicate_state(self, st):
            self.states.append(st)

        def read_all(self):
            self.temp = round(self.temp + 0.3, 2)
            return (self.temp, 52.0, 1.15, 9.81, 0.02)

        def pulse_storage_write(self, double=False):
            pass

        def pulse_drain_tx(self):
            pass

        def update_lcd(self, **kwargs):
            pass

        def poll_button(self):
            pass

        def consume_button(self):
            return None

        def deinit(self):
            pass

    try:
        time.ticks_ms = lambda: int(time.monotonic() * 1000)
        time.ticks_add = lambda a, b: a + b
        time.ticks_diff = lambda a, b: a - b
        time.sleep_ms = lambda ms: time.sleep(ms / 1000.0)

        q_mod = types.ModuleType("quectel")
        q_mod.Network = _FakeNetwork
        q_mod.GNSS = lambda: None
        q_mod.Log = _FakeLog
        sys.modules["quectel"] = q_mod

        umqtt_pkg = types.ModuleType("umqtt")
        umqtt_simple = types.ModuleType("umqtt.simple")
        umqtt_simple.MQTTClient = _FakeUmqttSimpleClient
        sys.modules["umqtt"] = umqtt_pkg
        sys.modules["umqtt.simple"] = umqtt_simple

        sens_mod = types.ModuleType("bb_sensors")
        sens_mod.BlackboxSensors = _FakeSensors
        sys.modules["bb_sensors"] = sens_mod

        import bb_config as cfg
        orig_cfg = {
            "DEVICE_ID": cfg.DEVICE_ID,
            "MQTT_BROKER": cfg.MQTT_BROKER,
            "MQTT_PORT": cfg.MQTT_PORT,
            "MQTT_KEEPALIVE": cfg.MQTT_KEEPALIVE,
            "TOPIC_TELEMETRY": cfg.TOPIC_TELEMETRY,
            "TOPIC_STATUS": cfg.TOPIC_STATUS,
            "TOPIC_ACK": cfg.TOPIC_ACK,
            "TOPIC_CMD": cfg.TOPIC_CMD,
            "REQUIRE_APP_ACK": cfg.REQUIRE_APP_ACK,
            "DRAIN_PACE_MS": cfg.DRAIN_PACE_MS,
            "ENABLE_SERIAL_JSON": cfg.ENABLE_SERIAL_JSON,
        }
        cfg.DEVICE_ID = "bb_remote_test"
        cfg.MQTT_BROKER = "127.0.0.1"
        cfg.MQTT_PORT = broker.port
        cfg.MQTT_KEEPALIVE = 10
        cfg.TOPIC_TELEMETRY = "uniknect/blackbox/bb_remote_test/telemetry"
        cfg.TOPIC_STATUS = "uniknect/blackbox/bb_remote_test/status"
        cfg.TOPIC_ACK = "uniknect/blackbox/bb_remote_test/ack"
        cfg.TOPIC_CMD = "uniknect/blackbox/bb_remote_test/cmd"
        cfg.REQUIRE_APP_ACK = True
        cfg.DRAIN_PACE_MS = 20
        cfg.ENABLE_SERIAL_JSON = False

        if "blackbox_app" in sys.modules:
            del sys.modules["blackbox_app"]
        blackbox_app = importlib.import_module("blackbox_app")

        # 等待云端 MQTT 连上环回 Broker
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and httpd.ctx.mqtt_status != "connected":
            time.sleep(0.05)
        assert httpd.ctx.mqtt_status == "connected"

        with tempfile.TemporaryDirectory() as tmp:
            store = BlackboxStore(backend=LocalFSBackend(tmp, simulate_sd=True))
            app = blackbox_app.BlackboxApp(store=store, sensors=_FakeSensors())
            app.clock_synced = True
            assert app._try_connect_network_and_mqtt() is True
            app._set_state(app.STATE_ONLINE, "test_boot")

            # 1. 在线实时上报 2 条并获云端 E2E ACK
            app.step_sample()
            app.step_sample()
            assert store.acked_seq == 2
            assert store.unacked_count() == 0

            def _post_remote(enable):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{http_port}/api/demo/action",
                    data=json.dumps({
                        "action": "remote_cmd",
                        "dev": "bb_remote_test",
                        "payload": {"cmd": "sim_offline", "enable": enable},
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as r:
                    return json.loads(r.read().decode("utf-8"))

            # 2. 通过网页同款 HTTP API 下发「模拟断网」
            assert _post_remote(True)["ok"] is True
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not app.sim_offline:
                app._poll_mqtt_and_keepalive(time.ticks_ms())
                app._apply_pending_sim_offline(time.ticks_ms())
                time.sleep(0.05)
            assert app.sim_offline is True
            assert app.state == app.STATE_OFFLINE
            assert app.mqtt is not None  # 控制面必须保持在线！

            # 确认云端立刻收到 OFFLINE 状态跃迁
            deadline = time.monotonic() + 3.0
            st = None
            while time.monotonic() < deadline:
                with urllib.request.urlopen(f"http://127.0.0.1:{http_port}/api/state?dev=bb_remote_test", timeout=5) as r:
                    st = json.loads(r.read().decode("utf-8"))
                if st["meta"]["last_state"] == "OFFLINE":
                    break
                time.sleep(0.05)
            assert st["meta"]["last_state"] == "OFFLINE"
            assert st["meta"]["last_reason"] == "remote_sim_offline"

            # 3. 模拟断网期间持续写本地 3 条，且绝不向云端发送遥测
            app.step_sample()
            app.step_sample()
            app.step_sample()
            assert store.next_seq - 1 == 5
            assert store.unacked_count() == 3
            time.sleep(0.2)
            with urllib.request.urlopen(f"http://127.0.0.1:{http_port}/api/state?dev=bb_remote_test", timeout=5) as r:
                st_mid = json.loads(r.read().decode("utf-8"))
            assert st_mid["stats"]["total"] == 2  # 云端仍只有前 2 条！

            # 4. 模拟长时静默触发 MQTT PINGREQ 心跳保活
            app._last_mqtt_activity_ms = time.ticks_ms() - 20000
            app._poll_mqtt_and_keepalive(time.ticks_ms())
            assert ping_counter["count"] >= 1
            assert app.mqtt is not None

            # 5. 模拟断网期间控制面 socket 意外掉线 -> 静默重建控制面但仍保持 OFFLINE 且不发遥测
            app._drop_mqtt("simulated_nat_drop")
            assert app.mqtt is None
            assert app._try_connect_network_and_mqtt(allow_sim_offline=True) is True
            assert app.mqtt is not None
            assert app.sim_offline is True
            assert app.state == app.STATE_OFFLINE

            # 6. 通过网页同款 HTTP API 下发「恢复联网」
            assert _post_remote(False)["ok"] is True
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and app.sim_offline:
                app._poll_mqtt_and_keepalive(time.ticks_ms())
                app._apply_pending_sim_offline(time.ticks_ms())
                time.sleep(0.05)
            assert app.sim_offline is False
            assert app.state == app.STATE_DRAIN

            # 7. 执行补传排空并验证全部 5 条入库、序列连续、SHA-256 哈希链全绿
            drained = app.step_drain_one_batch()
            assert drained == 3
            assert app.state == app.STATE_ONLINE
            assert store.unacked_count() == 0

            deadline = time.monotonic() + 3.0
            st_final = None
            while time.monotonic() < deadline:
                with urllib.request.urlopen(f"http://127.0.0.1:{http_port}/api/state?dev=bb_remote_test", timeout=5) as r:
                    st_final = json.loads(r.read().decode("utf-8"))
                if st_final["stats"]["total"] == 5 and st_final["meta"]["last_state"] == "ONLINE":
                    break
                time.sleep(0.05)

            assert st_final["meta"]["last_state"] == "ONLINE"
            assert st_final["stats"]["total"] == 5
            assert st_final["stats"]["live"] == 2
            assert st_final["stats"]["backfill"] == 3
            assert st_final["chain"]["status"] == "VERIFIED"
            assert st_final["chain"]["seq_continuous"] is True

            app._drop_mqtt("test_done")
    finally:
        for c in connected_clients:
            c.disconnect()
        if orig_ticks_ms is None:
            delattr(time, "ticks_ms")
        else:
            time.ticks_ms = orig_ticks_ms
        if orig_ticks_add is None:
            delattr(time, "ticks_add")
        else:
            time.ticks_add = orig_ticks_add
        if orig_ticks_diff is None:
            delattr(time, "ticks_diff")
        else:
            time.ticks_diff = orig_ticks_diff
        if orig_sleep_ms is None:
            delattr(time, "sleep_ms")
        else:
            time.sleep_ms = orig_sleep_ms
        if "bb_config" in sys.modules and "orig_cfg" in locals():
            for k, v in orig_cfg.items():
                setattr(sys.modules["bb_config"], k, v)
        for k, v in saved_modules.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
        httpd.shutdown()
        httpd.ctx.demo.cleanup()
        if httpd.ctx.mqtt_client:
            httpd.ctx.mqtt_client.stop()
        httpd.ctx.engine.close()
        httpd.server_close()
        broker.stop()


def test_store_o1_cursor_multi_segment_and_corrupt_line_resilience():
    """
    回归测试（复现 seq=#168..#191 跨分片 DRAIN 停滞故障）：
    1. 在线确认 180 条后跨分片离线写入 25 条，验证 read_unacked_batch O(1) 字节游标直接跳到 #181，不重扫旧分片头部；
    2. 故意往分片注入掉电损坏/粘连行，验证 csv_line_to_record 与 read_unacked_batch 安全跳过坏行绝不崩溃；
    3. 模拟缺失旧元数据 acked_seg/acked_offset（旧版升级场景），验证自动回退全量扫描并自修复游标。
    """
    class _CountingFSBackend(LocalFSBackend):
        def __init__(self, root_dir):
            super().__init__(root_dir, simulate_sd=False)
            self.chunk_reads = 0
            self.file_opens = 0
            self.active_handles = 0

        def open_read(self, path, start_offset=0):
            raw_f = super().open_read(path, start_offset=start_offset)
            if raw_f is None:
                return None
            self.file_opens += 1
            self.active_handles += 1
            outer = self

            class _TrackedFile:
                def read(self, n):
                    outer.chunk_reads += 1
                    return raw_f.read(n)

                def close(self):
                    outer.active_handles -= 1
                    return raw_f.close()

            return _TrackedFile()

    with tempfile.TemporaryDirectory() as tmp:
        backend = _CountingFSBackend(tmp)
        store = BlackboxStore(
            backend=backend,
            ufs_segment_bytes=4096,
            ufs_max_segments=8,
        )
        base_ts = 1797250000

        # 1. 在线写入并逐条确认前 60 条（跨越多个 4KB 分片）
        for i in range(60):
            rec = store.append_sample(_sample(base_ts + i * 5, temp=25.0 + (i % 5) * 0.1, state="ONLINE"))
            store.mark_acked(rec["seq"])
        assert store.active_seg >= 2
        assert store.acked_seg == store.active_seg
        assert store.acked_offset > 0
        assert store.unacked_count() == 0

        # 2. 模拟断网期间继续写入 25 条（再次跨分片）
        for i in range(60, 85):
            store.append_sample(_sample(base_ts + i * 5, temp=27.5, state="OFFLINE"))
        assert store.unacked_count() == 25

        # 3. 故意往活跃分片写入两条异常行：
        #    (a) 掉电粘连损坏行（必须安全跳过绝不崩溃）
        #    (b) EC200U 真实实机捕获的 AT 回显粘连行（剥离 \r 前缀后仍可完整恢复且 SHA-256 通过！）
        corrupt_line = b"bb_test,CORRUPT_SEQ,not_ts,bad,1,OFFLINE,nanx,50,1,9.8,0,0,0,0,,,NONE,0000,1111\n"
        backend.append_bytes(store.active_segment_path(), corrupt_line)
        at_glued = "AT+QFCLOSE=1027\rAT+QISEND=0,2\rbb_01,125,1797256162,2026-12-14T13:49:22Z,1,ONLINE,23.95,52.20,1.91,9.35,0.46,-91,10.0,16,,,NONE,8fcf47e9e56ce105,d29d8cd2cbbfb341"
        parsed_at = csv_line_to_record(at_glued)
        assert parsed_at is not None and parsed_at["dev"] == "bb_01" and parsed_at["seq"] == 125
        assert compute_evidence_hash(parsed_at, parsed_at["prev_hash"]) == parsed_at["hash"]
        # 再正常写入 2 条，确保坏行后面的正常记录依旧能补传
        for i in range(85, 87):
            store.append_sample(_sample(base_ts + i * 5, temp=28.0, state="OFFLINE"))
        assert store.unacked_count() == 27

        # 4. 统计 O(1) 游标读取前 5 条未确认记录的 I/O 次数（不应重扫最旧分片，且句柄必须同步归零！）
        backend.file_opens = 0
        backend.chunk_reads = 0
        b1 = store.read_unacked_batch(limit=5)
        assert [r["seq"] for r in b1] == [61, 62, 63, 64, 65]
        assert backend.file_opens <= 2
        assert backend.chunk_reads <= 6
        assert backend.active_handles == 0

        # 5. 逐批确认排空全部 27 条（中间遇到损坏行必须安全跳过不崩溃）
        drained_seqs = []
        while store.has_unacked():
            batch = store.read_unacked_batch(limit=5)
            assert batch, "should never stall with valid unacked records remaining"
            for r in batch:
                drained_seqs.append(r["seq"])
                store.mark_acked(r["seq"])
        assert drained_seqs == list(range(61, 88))
        assert store.unacked_count() == 0

        # 6. 模拟旧版 bb_meta.json（不含 acked_seg / acked_offset）重启加载仍能正确补传
        rec88 = store.append_sample(_sample(base_ts + 900, temp=26.1, state="OFFLINE"))
        rec89 = store.append_sample(_sample(base_ts + 905, temp=26.2, state="OFFLINE"))
        meta_file = backend._real(store.meta_path)
        meta = json.loads(open(meta_file, encoding="utf-8").read())
        meta.pop("acked_seg", None)
        meta.pop("acked_offset", None)
        open(meta_file, "w", encoding="utf-8").write(json.dumps(meta))

        reloaded = BlackboxStore(
            backend=LocalFSBackend(tmp, simulate_sd=False),
            ufs_segment_bytes=4096,
            ufs_max_segments=8,
        )
        tail = reloaded.read_unacked_batch(limit=5)
        assert [r["seq"] for r in tail] == [rec88["seq"], rec89["seq"]]
        assert reloaded.acked_seg >= 1 and reloaded.acked_offset > 0
