# blackbox_server.py - 断网补传「黑匣子」云端汇聚服务（MQTT + E2E ACK + HTTP API + 交互剧情导演 + Web 看板托管）

import argparse
import json
import math
import os
import random
import shutil
import sys
import tempfile
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from blackbox_engine import BlackboxEngine
from mqtt_lite import MQTTLiteClient

_MP_BB_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "micropython", "blackbox"))
if _MP_BB_DIR not in sys.path:
    sys.path.insert(0, _MP_BB_DIR)

from bb_crypto import CSV_HEADER  # noqa: E402
from blackbox_store import BlackboxStore, LocalFSBackend  # noqa: E402

WEB_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "web"))
DEFAULT_DB = os.path.abspath(os.path.join(os.path.dirname(__file__), "blackbox_data.db"))
MAX_BODY_BYTES = 2 * 1024 * 1024  # 2 MiB 请求体上限，防止公网 OOM


class _PayloadTooLargeError(Exception):
    pass


class _BadContentLengthError(Exception):
    pass


class _BlackboxHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class DemoBlackboxDirector:
    """
    真实使用 BlackboxStore 本地分段 CSV + SHA-256 哈希链的互动演示引擎：
    - 支持一键完整剧本（ONLINE 实时 -> 拔天线 OFFLINE 造空洞 -> 插回天线 DRAIN 限速愈合 -> ONLINE 续跑）；
    - 支持演讲者分步手动控制（启动 / 拔天线 / 插回天线 / 停止 / 重置）；
    - 可直接导出模拟 TF 卡中的原始 CSV，支持篡改检测演示！
    """

    def __init__(self, engine, device_id="bb_demo"):
        self.engine = engine
        self.device_id = device_id
        self._lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread = None
        self._tmp_dir = tempfile.mkdtemp(prefix="uniknect_bb_demo_")
        self._store = self._new_store()
        self.running = False
        self.antenna_connected = True
        self.state = "IDLE"
        self.phase_label = "待命"
        self.step_idx = 0
        self.enable_gnss = True
        self.last_local_csv_note = ""

    def _new_store(self):
        return BlackboxStore(
            backend=LocalFSBackend(self._tmp_dir, simulate_sd=True),
            sd_segment_bytes=16384,
            sd_max_segments=6,
        )

    def reset(self):
        with self._lifecycle_lock:
            self._stop_unlocked()
            with self._lock:
                self._store.reset_all()
                self.engine.clear_all(self.device_id)
                self.antenna_connected = True
                self.state = "IDLE"
                self.phase_label = "已重置"
                self.step_idx = 0

    def _stop_unlocked(self):
        self._stop_event.set()
        t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=3.0)
        self._thread = None
        self.running = False

    def stop(self):
        with self._lifecycle_lock:
            self._stop_unlocked()

    def cleanup(self):
        self.stop()
        shutil.rmtree(self._tmp_dir, ignore_errors=True)

    def _make_sample(self, step_idx, sim_ts, is_offline):
        # 构造冷链箱真实剧情：断网期间（第 9~18 点）故意模拟温度升高（冷链开门/手捂传感器）+ 震动证据
        base_temp = 24.6 + 0.45 * math.sin(step_idx * 0.35)
        if is_offline:
            # 断网空洞期间制造明显可见的温度爬升峰，让补传愈合极具戏剧张力！
            base_temp += 3.8 * math.sin(min(math.pi, max(0.0, (step_idx - 7) / 11.0 * math.pi)))
        temp = round(base_temp + random.uniform(-0.12, 0.12), 2)
        humi = round(56.0 - (temp - 24.5) * 1.4 + random.uniform(-0.4, 0.4), 2)
        lux_v = round(2.45 if is_offline else 0.42 + random.uniform(-0.04, 0.04), 2)
        acc_g = round(9.81 + (0.65 if is_offline and step_idx % 3 == 0 else random.uniform(-0.05, 0.05)), 2)
        g_delta = round(abs(acc_g - 9.81), 2)
        rsrp = None if is_offline else int(-86 - 4 * math.sin(step_idx * 0.4) + random.randint(-2, 2))
        sinr = None if is_offline else round(15.5 + random.uniform(-1.5, 1.5), 1)
        csq = 99 if is_offline else max(0, min(31, int(round((rsrp + 123) / 2.0))))
        lat = round(31.16820 + step_idx * 0.00028, 6) if self.enable_gnss else None
        lon = round(121.39850 + step_idx * 0.00034 + 0.00012 * math.sin(step_idx * 0.3), 6) if self.enable_gnss else None
        return {
            "dev": self.device_id,
            "captured_at": int(sim_ts),
            "captured_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(sim_ts))),
            "clock_synced": True,
            "state": "OFFLINE" if is_offline else self.state,
            "temp": temp,
            "humi": humi,
            "lux_v": lux_v,
            "acc_g": acc_g,
            "g_delta": g_delta,
            "rsrp": rsrp,
            "sinr": sinr,
            "csq": csq,
            "lat": lat,
            "lon": lon,
            "fix": "3D" if self.enable_gnss else "NONE",
        }

    def get_local_tf_csv(self):
        """读取模拟 TF 卡上的全部本地 CSV 分片并合并输出（供「拔卡验真」使用）。"""
        with self._lock:
            paths = self._store.list_segment_paths()
            if not paths:
                return CSV_HEADER + "\n"
            lines = [CSV_HEADER]
            for p in paths:
                real = self._store._b._real(p)
                with open(real, "r", encoding="utf-8") as f:
                    for ln in f:
                        s = ln.strip()
                        if s and not s.startswith("dev,seq,"):
                            lines.append(s)
            return "\n".join(lines) + "\n"

    def status_dict(self):
        with self._lock:
            return {
                "running": self.running,
                "device_id": self.device_id,
                "antenna_connected": self.antenna_connected,
                "state": self.state,
                "phase_label": self.phase_label,
                "local_next_seq": self._store.next_seq - 1,
                "local_acked_seq": self._store.acked_seq,
                "local_unacked": self._store.unacked_count(),
                "local_overrun": self._store.overrun_count,
                "local_bytes": self._store.total_storage_bytes(),
                "media": self._store.media_name,
            }

    def start_scripted_drama(self):
        """一键执行完整 30 秒高戏剧张力黑匣子演示剧本。"""
        with self._lifecycle_lock:
            self._stop_unlocked()
            with self._lock:
                self._store.reset_all()
                self.engine.clear_all(self.device_id)
                self.antenna_connected = True
                self.state = "ONLINE"
                self.phase_label = "准备启动完整剧情..."
                self.step_idx = 0
            self._stop_event.clear()
            self.running = True
            self._thread = threading.Thread(target=self._run_drama_loop, daemon=True)
            self._thread.start()

    def start_manual(self):
        """启动手动演播模式，由演讲者随时点击「拔天线 / 插回天线」。"""
        with self._lifecycle_lock:
            if self.running:
                return
            self._stop_event.clear()
            self.running = True
            with self._lock:
                self.antenna_connected = True
                self.state = "ONLINE"
                self.phase_label = "手动模式：ONLINE 实时上云"
            self._thread = threading.Thread(target=self._run_manual_loop, daemon=True)
            self._thread.start()

    def set_antenna(self, connected):
        with self._lock:
            self.antenna_connected = bool(connected)
            if not connected:
                self.state = "OFFLINE"
                self.phase_label = "手动断网：本地持续写入 TF 卡"
                self.engine.add_event(
                    self.device_id,
                    "DEMO",
                    "OFFLINE",
                    "模拟拔除 LTE 主天线，云端停止更新，设备继续写本地 CSV",
                )
            else:
                if self._store.has_unacked():
                    self.state = "DRAIN"
                    self.phase_label = "手动恢复联网：按序限速补传中"
                else:
                    self.state = "ONLINE"
                    self.phase_label = "手动模式：ONLINE 实时上报"
                self.engine.add_event(
                    self.device_id,
                    "DEMO",
                    self.state,
                    f"模拟插回 LTE 主天线，状态切入 {self.state}（待补传 {self._store.unacked_count()} 条）",
                )

    def _emit_live_or_offline(self, sim_ts, is_offline):
        with self._lock:
            self.step_idx += 1
            sample = self._make_sample(self.step_idx, sim_ts, is_offline)
            rec = self._store.append_sample(sample)
            unacked = self._store.unacked_count()
            overrun = self._store.overrun_count

        if not is_offline:
            payload = dict(rec)
            payload["mode"] = "live"
            payload["media"] = "SD"
            payload["unacked"] = unacked
            payload["overrun"] = overrun
            res = self.engine.ingest_record(payload, received_at=sim_ts + 0.15)
            if res["ok"]:
                with self._lock:
                    self._store.mark_acked(res["ack_seq"])
        else:
            # 注意：断网期间云端收不到任何遥测包！只更新看板侧边提示事件模拟串口观察
            pass

    def _drain_one(self, now_ts):
        with self._lock:
            batch = self._store.read_unacked_batch(limit=1)
            if not batch:
                return False
            rec = batch[0]
            unacked = self._store.unacked_count()
            overrun = self._store.overrun_count
        payload = dict(rec)
        payload["mode"] = "backfill"
        payload["media"] = "SD"
        payload["unacked"] = unacked
        payload["overrun"] = overrun
        res = self.engine.ingest_record(payload, received_at=now_ts)
        if res["ok"]:
            with self._lock:
                self._store.mark_acked(res["ack_seq"])
        return True

    def _run_drama_loop(self):
        # 使用真实连续 5 秒逻辑步进时间轴（播放倍速 ~5x，让 100 秒故事在 ~22 秒内丝滑看完！）
        base_ts = int(time.time()) - 120
        cur_ts = base_ts

        # Phase 1: ONLINE 实时上云 (8 条)
        self.state = "ONLINE"
        self.antenna_connected = True
        self.phase_label = "阶段 1/4：ONLINE 实时上报并同步写盘"
        self.engine.update_status({
            "dev": self.device_id, "state": "ONLINE", "reason": "demo_boot_ntp_synced",
            "media": "SD", "clock_synced": True, "seq": 0, "acked_seq": 0, "unacked": 0, "overrun": 0, "rsrp": -86, "csq": 18,
        })
        for _ in range(8):
            if self._stop_event.is_set():
                return
            self._emit_live_or_offline(cur_ts, is_offline=False)
            cur_ts += 5
            if self._stop_event.wait(0.75):
                return

        # Phase 2: 拔天线 OFFLINE 断网 (10 条，制造醒目空洞与温度异常证据)
        self.state = "OFFLINE"
        self.antenna_connected = False
        self.phase_label = "阶段 2/4：OFFLINE 断网，仅写入本地存储"
        self.engine.add_event(
            self.device_id,
            "DEMO",
            "OFFLINE",
            "模拟拔除 LTE 天线，看板停更拉出空洞，本地继续写 CSV 与 SHA-256 哈希链",
        )
        for _ in range(10):
            if self._stop_event.is_set():
                return
            self._emit_live_or_offline(cur_ts, is_offline=True)
            cur_ts += 5
            if self._stop_event.wait(0.65):
                return

        # Phase 3: 插回天线 DRAIN 限速逐条补传
        self.state = "DRAIN"
        self.antenna_connected = True
        self.phase_label = "阶段 3/4：DRAIN 恢复联网，按序限速补传"
        self.engine.update_status({
            "dev": self.device_id, "state": "DRAIN", "reason": "antenna_restored_draining_10_records",
            "media": "SD", "clock_synced": True, "seq": self._store.next_seq - 1,
            "acked_seq": self._store.acked_seq, "unacked": self._store.unacked_count(),
            "overrun": self._store.overrun_count, "rsrp": -88, "csq": 17,
        })
        drain_recv_ts = cur_ts + 2
        while not self._stop_event.is_set():
            did = self._drain_one(drain_recv_ts)
            drain_recv_ts += 0.45
            if not did:
                break
            if self._stop_event.wait(0.45):
                return

        # Phase 4: 排空回到 ONLINE，再续跑 4 条
        self.state = "ONLINE"
        self.phase_label = "阶段 4/4：补传完成，回到 ONLINE（seq 连续，SHA-256 通过）"
        self.engine.update_status({
            "dev": self.device_id, "state": "ONLINE", "reason": "gap_healed_seq_continuous",
            "media": "SD", "clock_synced": True, "seq": self._store.next_seq - 1,
            "acked_seq": self._store.acked_seq, "unacked": 0,
            "overrun": self._store.overrun_count, "rsrp": -85, "csq": 19,
        })
        for _ in range(4):
            if self._stop_event.is_set():
                return
            self._emit_live_or_offline(cur_ts, is_offline=False)
            cur_ts += 5
            if self._stop_event.wait(0.75):
                return

        self.running = False

    def _run_manual_loop(self):
        while not self._stop_event.is_set():
            now_ts = int(time.time())
            with self._lock:
                ant = self.antenna_connected
                has_backlog = self._store.has_unacked()

            if not ant:
                self._emit_live_or_offline(now_ts, is_offline=True)
                if self._stop_event.wait(2.5):
                    return
            elif has_backlog:
                self.state = "DRAIN"
                self._drain_one(time.time())
                with self._lock:
                    if not self._store.has_unacked():
                        self.state = "ONLINE"
                        self.phase_label = "补传完成：已回到 ONLINE"
                        self.engine.update_status({
                            "dev": self.device_id, "state": "ONLINE", "reason": "manual_drain_complete",
                            "media": "SD", "clock_synced": True, "seq": self._store.next_seq - 1,
                            "acked_seq": self._store.acked_seq, "unacked": 0, "overrun": self._store.overrun_count,
                        })
                if self._stop_event.wait(0.5):
                    return
            else:
                self.state = "ONLINE"
                self._emit_live_or_offline(now_ts, is_offline=False)
                if self._stop_event.wait(3.0):
                    return


class BlackboxServerContext:
    def __init__(self, engine, mqtt_client=None, topic_prefix="uniknect/blackbox", public_url=""):
        self.engine = engine
        self.mqtt_client = mqtt_client
        self.mqtt_clients = [mqtt_client] if mqtt_client else []
        self.mqtt_brokers = {}
        self.topic_prefix = topic_prefix
        self.public_url = public_url
        self.mqtt_status = "disabled"
        self.last_mqtt_error = ""
        self.demo = DemoBlackboxDirector(engine)

    def refresh_mqtt_summary(self):
        if not self.mqtt_brokers:
            self.mqtt_status = "disabled"
            return
        statuses = list(self.mqtt_brokers.values())
        if any(s["status"] == "connected" for s in statuses):
            self.mqtt_status = "connected"
            self.last_mqtt_error = ""
        elif any(s["status"] == "connecting" for s in statuses):
            self.mqtt_status = "connecting"
        else:
            self.mqtt_status = "reconnecting"
            errs = [s["error"] for s in statuses if s.get("error")]
            self.last_mqtt_error = "; ".join(errs[:2])


def _normalize_path(path):
    """兼容根路径 / 与反向代理子路径 /blackbox/。"""
    if path == "/blackbox":
        return "/"
    if path.startswith("/blackbox/"):
        return path[len("/blackbox"):]
    return path


def make_handler(ctx):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _safe_write(self, data):
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def _send_json(self, obj, status=HTTPStatus.OK):
            body = json.dumps(obj, ensure_ascii=False, allow_nan=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self._safe_write(body)

        def _send_bytes(self, data, content_type, status=HTTPStatus.OK, filename=None, cache_control="no-cache"):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            if cache_control:
                self.send_header("Cache-Control", cache_control)
            if filename:
                safe_name = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in str(filename))
                self.send_header("Content-Disposition", f'attachment; filename="{safe_name}"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self._safe_write(data)

        def _read_body_str(self):
            raw_len = self.headers.get("Content-Length", "0") or "0"
            try:
                length = int(raw_len)
            except ValueError:
                raise _BadContentLengthError("Invalid Content-Length header")
            if length < 0:
                raise _BadContentLengthError("Negative Content-Length header")
            if length > MAX_BODY_BYTES:
                raise _PayloadTooLargeError(f"Request body exceeds {MAX_BODY_BYTES} bytes")
            if length == 0:
                return ""
            return self.rfile.read(length).decode("utf-8", errors="replace")

        def do_OPTIONS(self):
            self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
            self.send_header("Allow", "GET, POST")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            parsed = urlparse(self.path)
            path = _normalize_path(parsed.path)
            qs = parse_qs(parsed.query)
            dev = qs.get("dev", [None])[0] or None

            if path in ("/", "/blackbox.html", "/index.html"):
                page = os.path.join(WEB_DIR, "blackbox.html")
                if not os.path.isfile(page):
                    self._send_json({"error": "blackbox.html not found"}, HTTPStatus.NOT_FOUND)
                    return
                with open(page, "rb") as f:
                    self._send_bytes(f.read(), "text/html; charset=utf-8")
                return

            if path == "/api/health":
                self._send_json({
                    "ok": True,
                    "service": "quectel-blackbox",
                    "mqtt": ctx.mqtt_status,
                    "brokers": ctx.mqtt_brokers,
                    "devices": len(ctx.engine.list_devices()),
                    "public_url": ctx.public_url,
                    "ts": int(time.time()),
                })
                return

            if path == "/api/time":
                now = int(time.time())
                self._send_json({
                    "unix": now,
                    "iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                })
                return

            if path == "/api/state":
                order_by = qs.get("axis", ["captured_at"])[0]
                if order_by not in ("captured_at", "received_at"):
                    order_by = "captured_at"
                data = ctx.engine.get_dashboard_state(device_id=dev, order_by=order_by)
                data["mqtt"] = {
                    "status": ctx.mqtt_status,
                    "error": ctx.last_mqtt_error,
                    "topic_prefix": ctx.topic_prefix,
                    "brokers": ctx.mqtt_brokers,
                }
                data["demo"] = ctx.demo.status_dict()
                data["public_url"] = ctx.public_url
                self._send_json(data)
                return

            if path == "/api/records":
                order_by = qs.get("axis", ["captured_at"])[0]
                if order_by not in ("captured_at", "received_at"):
                    order_by = "captured_at"
                try:
                    limit = max(1, min(5000, int(qs.get("limit", ["2000"])[0])))
                except ValueError:
                    self._send_json({"error": "Invalid limit parameter"}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json({"records": ctx.engine.get_records(device_id=dev, order_by=order_by, limit=limit)})
                return

            if path == "/api/export.csv":
                csv_text = ctx.engine.export_csv(device_id=dev)
                self._send_bytes(
                    csv_text.encode("utf-8"),
                    "text/csv; charset=utf-8",
                    filename=f"blackbox_{dev or 'all'}.csv",
                    cache_control="no-store",
                )
                return

            if path == "/api/demo/tf_csv":
                csv_text = ctx.demo.get_local_tf_csv()
                self._send_json({"csv": csv_text, "demo": ctx.demo.status_dict()})
                return

            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

        def do_POST(self):
            parsed = urlparse(self.path)
            path = _normalize_path(parsed.path)

            content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                self._send_json({"error": "Content-Type must be application/json"}, HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
                return

            try:
                raw = self._read_body_str()
                body = json.loads(raw) if raw.strip() else {}
            except _PayloadTooLargeError as e:
                self._send_json({"error": str(e)}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                return
            except _BadContentLengthError as e:
                self._send_json({"error": str(e)}, HTTPStatus.BAD_REQUEST)
                return
            except Exception as e:
                self._send_json({"error": f"Invalid JSON: {e}"}, HTTPStatus.BAD_REQUEST)
                return

            if not isinstance(body, dict):
                self._send_json({"error": "JSON body must be an object"}, HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/ingest":
                items = body.get("records") if "records" in body else [body]
                if not isinstance(items, list):
                    self._send_json({"error": "records must be a list"}, HTTPStatus.BAD_REQUEST)
                    return
                if len(items) > 1000:
                    self._send_json({"error": "too many records in one batch (max 1000)"}, HTTPStatus.BAD_REQUEST)
                    return
                results = []
                try:
                    for item in items:
                        results.append(ctx.engine.ingest_record(item))
                except (ValueError, KeyError, TypeError) as e:
                    self._send_json({"error": f"Invalid record payload: {e}"}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json({"ok": True, "results": results})
                return

            if path == "/api/status":
                try:
                    ctx.engine.update_status(body)
                except (ValueError, TypeError) as e:
                    self._send_json({"error": f"Invalid status payload: {e}"}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json({"ok": True})
                return

            if path == "/api/verify_csv":
                csv_text = body.get("csv", "")
                if not isinstance(csv_text, str):
                    self._send_json({"error": "csv must be a string"}, HTTPStatus.BAD_REQUEST)
                    return
                dev = body.get("dev") or None
                report = ctx.engine.audit_csv_text(csv_text, device_id=dev)
                self._send_json(report)
                return

            if path == "/api/clear":
                dev = body.get("dev") or None
                if dev is None or dev == ctx.demo.device_id:
                    ctx.demo.reset()
                ctx.engine.clear_all(device_id=dev)
                self._send_json({"ok": True})
                return

            if path == "/api/demo/action":
                action = body.get("action", "")
                if action == "play_drama":
                    ctx.demo.start_scripted_drama()
                elif action == "start_manual":
                    ctx.demo.start_manual()
                elif action == "unplug_antenna":
                    ctx.demo.set_antenna(False)
                elif action == "plug_antenna":
                    ctx.demo.set_antenna(True)
                elif action == "stop":
                    ctx.demo.stop()
                elif action == "reset":
                    ctx.demo.reset()
                elif action == "remote_cmd":
                    dev_id = str(body.get("dev") or "bb_01")[:64]
                    cmd_payload = body.get("payload", {})
                    if not isinstance(cmd_payload, dict):
                        self._send_json({"ok": False, "error": "payload must be an object"}, HTTPStatus.BAD_REQUEST)
                        return
                    sent_brokers = []
                    topic = f"{ctx.topic_prefix}/{dev_id}/cmd"
                    for c in ctx.mqtt_clients:
                        if c and c.connected:
                            try:
                                c.publish(topic, json.dumps(cmd_payload), qos=0)
                                sent_brokers.append(f"{c.host}:{c.port}")
                            except Exception:
                                pass
                    if sent_brokers:
                        ctx.engine.add_event(
                            dev_id,
                            "CMD",
                            "CMD",
                            f"已下发远程指令至 {topic} ({', '.join(sent_brokers)}): {cmd_payload}",
                        )
                        self._send_json({"ok": True, "sent": True, "brokers": sent_brokers})
                        return
                    self._send_json({"ok": False, "error": "MQTT 未连接"}, HTTPStatus.SERVICE_UNAVAILABLE)
                    return
                else:
                    self._send_json({"error": f"Unknown action: {action}"}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json({"ok": True, "demo": ctx.demo.status_dict()})
                return

            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

    return Handler


def start_mqtt_bridge(ctx, broker, port, username=None, password=None, label=None):
    broker_key = label or f"{broker}:{port}"
    suffix = abs(hash(broker_key)) % 1000
    client_id = f"uniknect_bb_srv_{int(time.time()) % 100000}_{suffix}"
    client = MQTTLiteClient(
        client_id=client_id,
        host=broker,
        port=port,
        username=username,
        password=password,
        keepalive=45,
    )
    if ctx.mqtt_client is None:
        ctx.mqtt_client = client
    ctx.mqtt_clients.append(client)
    ctx.mqtt_brokers[broker_key] = {"status": "connecting", "error": ""}
    ctx.refresh_mqtt_summary()

    def on_status(connected, msg):
        ctx.mqtt_brokers[broker_key] = {
            "status": "connected" if connected else "reconnecting",
            "error": "" if connected else str(msg),
        }
        ctx.refresh_mqtt_summary()
        print(f"[MQTT:{broker_key}] {'CONNECTED' if connected else 'DISCONNECTED'}: {msg}")

    def on_message(topic, payload_bytes):
        try:
            data = json.loads(payload_bytes.decode("utf-8"))
        except Exception as e:
            print(f"[MQTT:{broker_key}] bad JSON on {topic}: {e}")
            return

        if topic.endswith("/telemetry"):
            try:
                res = ctx.engine.ingest_record(data)
            except Exception as e:
                print(f"[MQTT:{broker_key}] invalid telemetry on {topic}: {e}")
                return
            dev = str(data.get("dev") or "bb_01")[:64]
            ack_topic = f"{ctx.topic_prefix}/{dev}/ack"
            ack_body = json.dumps({
                "dev": dev,
                "ack_seq": res["ack_seq"],
                "ok": res["ok"],
                "dup": res["dup"],
                "chain_ok": res["chain_ok"],
                "server_ts": int(time.time()),
            })
            try:
                client.publish(ack_topic, ack_body, qos=0)
            except Exception as e:
                print(f"[MQTT:{broker_key}] failed sending ACK to {ack_topic}: {e}")
        elif topic.endswith("/status"):
            try:
                ctx.engine.update_status(data)
            except Exception as e:
                print(f"[MQTT:{broker_key}] invalid status on {topic}: {e}")

    client.on_status = on_status
    client.on_message = on_message
    client.start_background([
        f"{ctx.topic_prefix}/+/telemetry",
        f"{ctx.topic_prefix}/+/status",
    ])
    return client


def _parse_broker_spec(spec, default_port=1883):
    s = spec.strip()
    if ":" in s:
        host, port_s = s.rsplit(":", 1)
        return host.strip(), int(port_s)
    return s, default_port


def create_server(
    host="127.0.0.1",
    port=8090,
    db_path=DEFAULT_DB,
    broker="broker.emqx.io",
    mqtt_port=1883,
    enable_mqtt=True,
    extra_brokers=None,
    public_url="",
):
    engine = BlackboxEngine(db_path=db_path)
    ctx = BlackboxServerContext(engine=engine, public_url=public_url)
    if enable_mqtt and broker:
        start_mqtt_bridge(ctx, broker=broker, port=mqtt_port)
    if enable_mqtt and extra_brokers:
        seen = {(broker, mqtt_port)} if broker else set()
        for spec in extra_brokers:
            if not spec or not spec.strip():
                continue
            ehost, eport = _parse_broker_spec(spec, default_port=1883)
            if (ehost, eport) not in seen:
                seen.add((ehost, eport))
                start_mqtt_bridge(ctx, broker=ehost, port=eport)
    httpd = _BlackboxHTTPServer((host, port), make_handler(ctx))
    httpd.ctx = ctx
    return httpd


def main():
    parser = argparse.ArgumentParser(description="UniKnect 断网补传「黑匣子」云端汇聚与演示看板服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--broker", default="broker.emqx.io")
    parser.add_argument("--mqtt-port", type=int, default=1883)
    parser.add_argument(
        "--extra-broker",
        action="append",
        default=[],
        help="额外同时监听的 MQTT Broker（格式 host 或 host:port，可多次指定）",
    )
    parser.add_argument("--public-url", default="", help="公网 HTTPS 访问地址（用于状态展示）")
    parser.add_argument("--no-mqtt", action="store_true")
    args = parser.parse_args()

    httpd = create_server(
        host=args.host,
        port=args.port,
        db_path=args.db,
        broker=args.broker,
        mqtt_port=args.mqtt_port,
        enable_mqtt=not args.no_mqtt,
        extra_brokers=args.extra_broker,
        public_url=args.public_url,
    )
    print(f"[BLACKBOX SERVER] Web Dashboard: http://{args.host}:{args.port}/")
    if args.public_url:
        print(f"[BLACKBOX SERVER] Public HTTPS:  {args.public_url}")
    print(f"[BLACKBOX SERVER] SQLite DB: {args.db}")
    if not args.no_mqtt:
        print(f"[BLACKBOX SERVER] MQTT Brokers: {', '.join(httpd.ctx.mqtt_brokers.keys())} ({httpd.ctx.topic_prefix}/+/telemetry)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[BLACKBOX SERVER] Shutting down...")
    finally:
        httpd.ctx.demo.cleanup()
        for c in httpd.ctx.mqtt_clients:
            if c:
                c.stop()
        httpd.ctx.engine.close()
        httpd.server_close()


if __name__ == "__main__":
    main()
