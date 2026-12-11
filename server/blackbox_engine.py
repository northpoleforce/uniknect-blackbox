# blackbox_engine.py - 黑匣子云端时序存储、按 seq 去重、证据哈希链核验与 CSV 对账引擎

import json
import math
import os
import sqlite3
import sys
import threading
import time

# 直接复用设备端 bb_crypto，确保 MCU 与云端哈希规范化 100% 同源无漂移
_MP_BB_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "micropython", "blackbox"))
if _MP_BB_DIR not in sys.path:
    sys.path.insert(0, _MP_BB_DIR)

from bb_crypto import (  # noqa: E402
    CSV_HEADER,
    GENESIS_HASH,
    compute_evidence_hash,
    csv_line_to_record,
    record_to_csv_line,
)


class BlackboxEngine:
    """
    SQLite 驱动的黑匣子核心引擎：
    - 以 (device_id, seq) 为复合主键实现严格幂等去重；
    - 保留原始采集时间 captured_at 与服务器到达时间 received_at，支持乱序补传与双时间轴对比；
    - 实时重算并审计 SHA-256 证据哈希链；
    - 支持本地 TF 卡导出 CSV 一键核验与防篡改对账。
    """

    def __init__(self, db_path=":memory:"):
        self.db_path = db_path
        self._lock = threading.RLock()
        if db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(db_path))
            if parent and not os.path.isdir(parent):
                os.makedirs(parent, exist_ok=True)
        self._conn = sqlite3.connect(db_path, timeout=10.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        if db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=10000;")
        self._init_schema()

    @staticmethod
    def _clean_float(val, lo=None, hi=None):
        if val is None or val == "":
            return None
        try:
            f = float(val)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(f):
            return None
        if lo is not None and f < lo:
            return None
        if hi is not None and f > hi:
            return None
        return f

    @staticmethod
    def _clean_int(val, default=None, lo=None, hi=None):
        if val is None or val == "":
            return default
        try:
            f = float(val)
            if not math.isfinite(f):
                return default
            iv = int(round(f))
        except (TypeError, ValueError):
            return default
        if lo is not None and iv < lo:
            return lo
        if hi is not None and iv > hi:
            return hi
        return iv

    @staticmethod
    def _clean_str(val, default="", max_len=128):
        if val is None:
            return default
        s = str(val).strip()
        if not s:
            return default
        return s[:max_len]

    def _init_schema(self):
        with self._lock:
            cur = self._conn.cursor()
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS records (
                    device_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    captured_at INTEGER NOT NULL,
                    captured_iso TEXT NOT NULL,
                    received_at REAL NOT NULL,
                    ingest_delay_s REAL NOT NULL,
                    clock_synced INTEGER NOT NULL,
                    state TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    temp REAL,
                    humi REAL,
                    lux_v REAL,
                    acc_g REAL,
                    g_delta REAL,
                    rsrp INTEGER,
                    sinr REAL,
                    csq INTEGER,
                    lat REAL,
                    lon REAL,
                    fix TEXT,
                    media TEXT,
                    unacked INTEGER DEFAULT 0,
                    overrun INTEGER DEFAULT 0,
                    prev_hash TEXT,
                    hash TEXT,
                    hash_valid INTEGER DEFAULT 1,
                    PRIMARY KEY (device_id, seq)
                );

                CREATE INDEX IF NOT EXISTS idx_records_dev_cap
                    ON records (device_id, captured_at);

                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device_id TEXT NOT NULL,
                    ts REAL NOT NULL,
                    kind TEXT NOT NULL,
                    state TEXT NOT NULL,
                    message TEXT NOT NULL,
                    detail_json TEXT
                );

                CREATE TABLE IF NOT EXISTS device_meta (
                    device_id TEXT PRIMARY KEY,
                    last_state TEXT NOT NULL DEFAULT 'OFFLINE',
                    last_reason TEXT NOT NULL DEFAULT '',
                    media TEXT NOT NULL DEFAULT 'UNKNOWN',
                    clock_synced INTEGER NOT NULL DEFAULT 0,
                    last_seen_ts REAL NOT NULL DEFAULT 0,
                    last_seq INTEGER NOT NULL DEFAULT 0,
                    acked_seq INTEGER NOT NULL DEFAULT 0,
                    unacked INTEGER NOT NULL DEFAULT 0,
                    overrun INTEGER NOT NULL DEFAULT 0,
                    duplicate_count INTEGER NOT NULL DEFAULT 0,
                    last_rsrp INTEGER,
                    last_csq INTEGER
                );
                """
            )
            self._conn.commit()

    def close(self):
        with self._lock:
            self._conn.close()

    def clear_all(self, device_id=None):
        with self._lock:
            cur = self._conn.cursor()
            if device_id:
                cur.execute("DELETE FROM records WHERE device_id = ?", (device_id,))
                cur.execute("DELETE FROM events WHERE device_id = ?", (device_id,))
                cur.execute("DELETE FROM device_meta WHERE device_id = ?", (device_id,))
            else:
                cur.execute("DELETE FROM records")
                cur.execute("DELETE FROM events")
                cur.execute("DELETE FROM device_meta")
            self._conn.commit()

    def add_event(self, device_id, kind, state, message, detail=None, ts=None):
        now = float(ts) if ts is not None else time.time()
        with self._lock:
            self._conn.execute(
                "INSERT INTO events (device_id, ts, kind, state, message, detail_json) VALUES (?, ?, ?, ?, ?, ?)",
                (device_id, now, kind, state, message, json.dumps(detail or {}, ensure_ascii=False)),
            )
            self._conn.commit()

    def _ensure_device_meta(self, cur, device_id):
        cur.execute("SELECT 1 FROM device_meta WHERE device_id = ?", (device_id,))
        if cur.fetchone() is None:
            cur.execute("INSERT INTO device_meta (device_id) VALUES (?)", (device_id,))

    def update_status(self, payload, ts=None):
        """处理设备上报的 ONLINE / OFFLINE / DRAIN 状态跃迁消息。"""
        if not isinstance(payload, dict):
            raise ValueError("status payload must be a JSON object")
        dev = self._clean_str(payload.get("dev"), "bb_01", 64)
        state = self._clean_str(payload.get("state"), "ONLINE", 24).upper()
        reason = self._clean_str(payload.get("reason"), "", 160)
        media = self._clean_str(payload.get("media"), "UNKNOWN", 24)
        clock_synced = 1 if payload.get("clock_synced") else 0
        seq = self._clean_int(payload.get("seq"), 0, 0, 10**9)
        acked_seq = self._clean_int(payload.get("acked_seq"), 0, 0, 10**9)
        unacked = self._clean_int(payload.get("unacked"), 0, 0, 10**9)
        overrun = self._clean_int(payload.get("overrun"), 0, 0, 10**9)
        rsrp = self._clean_int(payload.get("rsrp"), None, -160, 0)
        csq = self._clean_int(payload.get("csq"), None, 0, 99)
        now = float(ts) if ts is not None else time.time()

        with self._lock:
            cur = self._conn.cursor()
            self._ensure_device_meta(cur, dev)
            cur.execute("SELECT last_state FROM device_meta WHERE device_id = ?", (dev,))
            prev_state = cur.fetchone()["last_state"]
            cur.execute(
                """
                UPDATE device_meta
                SET last_state=?, last_reason=?, media=?, clock_synced=?,
                    last_seen_ts=?, last_seq=MAX(last_seq, ?), acked_seq=MAX(acked_seq, ?),
                    unacked=?, overrun=?, last_rsrp=?, last_csq=?
                WHERE device_id=?
                """,
                (state, reason, media, clock_synced, now, seq, acked_seq, unacked, overrun, rsrp, csq, dev),
            )
            if state != prev_state or reason:
                msg = f"{prev_state} → {state}" + (f" ({reason})" if reason else "")
                cur.execute(
                    "INSERT INTO events (device_id, ts, kind, state, message, detail_json) VALUES (?, ?, ?, ?, ?, ?)",
                    (dev, now, "STATE", state, msg, json.dumps({"unacked": unacked, "overrun": overrun, "media": media})),
                )
            self._conn.commit()

    def ingest_record(self, payload, received_at=None):
        """
        入库单条遥测/补传记录：
        - 按 (dev, seq) 去重；
        - 校验单条 SHA-256 证据哈希；
        - 计算 ingest_delay_s = received_at - captured_at；
        - 返回 ACK 所需的全部确认信息。
        """
        if not isinstance(payload, dict):
            raise ValueError("record payload must be a JSON object")
        dev = self._clean_str(payload.get("dev"), "bb_01", 64)
        if "seq" not in payload or "captured_at" not in payload:
            raise ValueError("missing required fields: seq and captured_at")
        seq = self._clean_int(payload.get("seq"), None, 0, 10**9)
        captured_at = self._clean_int(payload.get("captured_at"), None, 0, 4102444800)
        if seq is None or captured_at is None:
            raise ValueError("invalid seq or captured_at")
        captured_iso = self._clean_str(
            payload.get("captured_iso"),
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(captured_at)),
            40,
        )
        recv_ts = float(received_at) if received_at is not None else time.time()
        delay_s = round(max(0.0, recv_ts - captured_at), 2)
        clock_synced = 1 if payload.get("clock_synced", True) else 0
        state = self._clean_str(payload.get("state"), "ONLINE", 24).upper()
        mode = self._clean_str(payload.get("mode"), "live", 24).lower()
        if mode not in ("live", "backfill"):
            mode = "backfill" if delay_s >= 8.0 else "live"

        temp = self._clean_float(payload.get("temp"), -100.0, 200.0)
        humi = self._clean_float(payload.get("humi"), 0.0, 100.0)
        lux_v = self._clean_float(payload.get("lux_v"), 0.0, 20.0)
        acc_g = self._clean_float(payload.get("acc_g"), -200.0, 200.0)
        g_delta = self._clean_float(payload.get("g_delta"), 0.0, 200.0)
        rsrp = self._clean_int(payload.get("rsrp"), None, -160, 0)
        sinr = self._clean_float(payload.get("sinr"), -40.0, 60.0)
        csq = self._clean_int(payload.get("csq"), None, 0, 99)
        lat = self._clean_float(payload.get("lat"), -90.0, 90.0)
        lon = self._clean_float(payload.get("lon"), -180.0, 180.0)
        fix = self._clean_str(payload.get("fix"), "NONE", 16)

        prev_hash = self._clean_str(payload.get("prev_hash"), GENESIS_HASH, 64)
        given_hash = self._clean_str(payload.get("hash"), "", 64)
        hash_rec = {
            "dev": dev,
            "seq": seq,
            "captured_at": captured_at,
            "temp": temp,
            "humi": humi,
            "lux_v": lux_v,
            "acc_g": acc_g,
            "g_delta": g_delta,
            "rsrp": rsrp,
            "lat": lat,
            "lon": lon,
        }
        expected_hash = compute_evidence_hash(hash_rec, prev_hash)
        hash_valid = 1 if (given_hash and given_hash == expected_hash) else 0

        media = self._clean_str(payload.get("media"), "SD", 24)
        unacked = self._clean_int(payload.get("unacked"), 0, 0, 10**9)
        overrun = self._clean_int(payload.get("overrun"), 0, 0, 10**9)

        with self._lock:
            cur = self._conn.cursor()
            self._ensure_device_meta(cur, dev)
            cur.execute("SELECT seq FROM records WHERE device_id = ? AND seq = ?", (dev, seq))
            existing = cur.fetchone()
            if existing is not None:
                cur.execute(
                    "UPDATE device_meta SET duplicate_count = duplicate_count + 1, last_seen_ts = ? WHERE device_id = ?",
                    (recv_ts, dev),
                )
                cur.execute(
                    "INSERT INTO events (device_id, ts, kind, state, message, detail_json) VALUES (?, ?, ?, ?, ?, ?)",
                    (dev, recv_ts, "DUPLICATE", state, f"忽略重复到达 seq=#{seq}（已幂等去重）", json.dumps({"seq": seq})),
                )
                self._conn.commit()
                return {"ok": True, "dup": True, "ack_seq": seq, "chain_ok": bool(hash_valid), "delay_s": delay_s}

            cur.execute(
                """
                INSERT INTO records (
                    device_id, seq, captured_at, captured_iso, received_at, ingest_delay_s,
                    clock_synced, state, mode, temp, humi, lux_v, acc_g, g_delta,
                    rsrp, sinr, csq, lat, lon, fix, media, unacked, overrun,
                    prev_hash, hash, hash_valid
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    dev,
                    seq,
                    captured_at,
                    captured_iso,
                    recv_ts,
                    delay_s,
                    clock_synced,
                    state,
                    mode,
                    temp,
                    humi,
                    lux_v,
                    acc_g,
                    g_delta,
                    rsrp,
                    sinr,
                    csq,
                    lat,
                    lon,
                    fix,
                    media,
                    unacked,
                    overrun,
                    prev_hash,
                    given_hash,
                    hash_valid,
                ),
            )

            eff_state = "DRAIN" if (mode == "backfill" and unacked > 1) else "ONLINE"
            cur.execute(
                """
                UPDATE device_meta
                SET last_state=?, media=?, clock_synced=?, last_seen_ts=?,
                    last_seq=MAX(last_seq, ?), acked_seq=MAX(acked_seq, ?),
                    unacked=?, overrun=MAX(overrun, ?),
                    last_rsrp=COALESCE(?, last_rsrp), last_csq=COALESCE(?, last_csq)
                WHERE device_id=?
                """,
                (
                    eff_state,
                    media,
                    clock_synced,
                    recv_ts,
                    seq,
                    seq,
                    max(0, unacked - 1) if mode == "backfill" else 0,
                    overrun,
                    rsrp,
                    csq,
                    dev,
                ),
            )

            if not hash_valid:
                cur.execute(
                    "INSERT INTO events (device_id, ts, kind, state, message, detail_json) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        dev,
                        recv_ts,
                        "TAMPER",
                        eff_state,
                        f"证据哈希校验异常 seq=#{seq}（期望 {expected_hash}，收到 {given_hash}）",
                        json.dumps({"seq": seq, "expected": expected_hash, "actual": given_hash}),
                    ),
                )
            elif mode == "backfill":
                cur.execute(
                    "INSERT INTO events (device_id, ts, kind, state, message, detail_json) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        dev,
                        recv_ts,
                        "BACKFILL",
                        eff_state,
                        f"补传入库 seq=#{seq}（采集于 {captured_iso}，延迟 {delay_s:.1f}s）",
                        json.dumps({"seq": seq, "delay_s": delay_s}),
                    ),
                )
            self._conn.commit()
            return {"ok": True, "dup": False, "ack_seq": seq, "chain_ok": bool(hash_valid), "delay_s": delay_s}

    def list_devices(self):
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("SELECT * FROM device_meta ORDER BY last_seen_ts DESC")
            return [dict(r) for r in cur.fetchall()]

    def get_records(self, device_id=None, order_by="captured_at", limit=2000):
        col = "received_at" if order_by == "received_at" else "captured_at"
        lim = self._clean_int(limit, 2000, 1, 100000)
        with self._lock:
            cur = self._conn.cursor()
            if device_id:
                cur.execute(
                    f"SELECT * FROM records WHERE device_id = ? ORDER BY {col} ASC, seq ASC LIMIT ?",
                    (device_id, lim),
                )
            else:
                cur.execute(
                    f"SELECT * FROM records ORDER BY {col} ASC, seq ASC LIMIT ?",
                    (lim,),
                )
            rows = [dict(r) for r in cur.fetchall()]
            for r in rows:
                r["clock_synced"] = bool(r["clock_synced"])
                r["hash_valid"] = bool(r["hash_valid"])
            return rows

    def get_events(self, device_id=None, limit=80):
        lim = self._clean_int(limit, 80, 1, 500)
        with self._lock:
            cur = self._conn.cursor()
            if device_id:
                cur.execute(
                    "SELECT * FROM events WHERE device_id = ? ORDER BY id DESC LIMIT ?",
                    (device_id, lim),
                )
            else:
                cur.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (lim,))
            out = []
            for r in cur.fetchall():
                d = dict(r)
                try:
                    d["detail"] = json.loads(d.pop("detail_json") or "{}")
                except Exception:
                    d["detail"] = {}
                out.append(d)
            return out

    def verify_chain(self, device_id):
        """按 seq 升序全量核验证据哈希链连续性与完整性。"""
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("SELECT * FROM records WHERE device_id = ? ORDER BY seq ASC", (device_id,))
            rows = [dict(r) for r in cur.fetchall()]

        if not rows:
            return {
                "status": "EMPTY",
                "checked_count": 0,
                "valid_count": 0,
                "first_seq": None,
                "last_seq": None,
                "missing_seqs": [],
                "tampered_seqs": [],
                "broken_links": [],
                "head_hash": GENESIS_HASH,
                "seq_continuous": True,
            }

        missing_seqs = []
        tampered_seqs = []
        broken_links = []
        valid_count = 0
        prev_rec = None

        for r in rows:
            rec_obj = {
                "dev": r["device_id"],
                "seq": r["seq"],
                "captured_at": r["captured_at"],
                "temp": r["temp"],
                "humi": r["humi"],
                "lux_v": r["lux_v"],
                "acc_g": r["acc_g"],
                "g_delta": r["g_delta"],
                "rsrp": r["rsrp"],
                "lat": r["lat"],
                "lon": r["lon"],
            }
            expected = compute_evidence_hash(rec_obj, r["prev_hash"])
            ok_self = bool(r["hash"]) and (r["hash"] == expected)
            ok_link = True

            if prev_rec is None:
                if r["seq"] == 1 and r["prev_hash"] != GENESIS_HASH:
                    ok_link = False
                    broken_links.append({"seq": r["seq"], "reason": "genesis_prev_hash_mismatch"})
            else:
                gap = r["seq"] - prev_rec["seq"]
                if gap > 1:
                    missing_seqs.extend(range(prev_rec["seq"] + 1, r["seq"]))
                elif gap == 1 and r["prev_hash"] != prev_rec["hash"]:
                    ok_link = False
                    broken_links.append({
                        "seq": r["seq"],
                        "expected_prev": prev_rec["hash"],
                        "actual_prev": r["prev_hash"],
                    })

            if not ok_self:
                tampered_seqs.append(r["seq"])
            if ok_self and ok_link:
                valid_count += 1
            prev_rec = r

        if tampered_seqs or broken_links:
            status = "TAMPERED"
        elif missing_seqs:
            status = "GAP"
        else:
            status = "VERIFIED"

        return {
            "status": status,
            "checked_count": len(rows),
            "valid_count": valid_count,
            "first_seq": rows[0]["seq"],
            "last_seq": rows[-1]["seq"],
            "missing_seqs": missing_seqs,
            "tampered_seqs": tampered_seqs,
            "broken_links": broken_links,
            "head_hash": rows[-1]["hash"],
            "seq_continuous": len(missing_seqs) == 0,
        }

    def export_csv(self, device_id=None):
        """导出与 TF 卡黑匣子完全同格式的标准 19 列 CSV。"""
        rows = self.get_records(device_id=device_id, order_by="captured_at", limit=100000)
        lines = [CSV_HEADER]
        for r in rows:
            rec = dict(r)
            rec["dev"] = r["device_id"]
            lines.append(record_to_csv_line(rec))
        return "\n".join(lines) + "\n"

    def audit_csv_text(self, csv_text, device_id=None):
        """
        校验从 TF 卡（或一键导出工具）读取的本地黑匣子 CSV：
        1. 逐行重算 SHA-256 链式哈希，立即揪出任意温度/湿度/时间字段的篡改行；
        2. 与云端 SQLite 记录逐条对账，报告云端已同步、本地待补传、字段不一致情况。
        """
        parsed = []
        parse_errors = []
        for idx, line in enumerate(csv_text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped or stripped.startswith("dev,seq,"):
                continue
            try:
                rec = csv_line_to_record(stripped)
                if rec is None:
                    parse_errors.append({"line": idx, "reason": "malformed_columns"})
                else:
                    rec["_line"] = idx
                    parsed.append(rec)
            except Exception as e:
                parse_errors.append({"line": idx, "reason": str(e)})

        if not parsed:
            return {
                "status": "EMPTY",
                "total_rows": 0,
                "valid_rows": 0,
                "tampered_rows": [],
                "broken_links": [],
                "parse_errors": parse_errors,
                "cloud_reconcile": None,
            }

        target_dev = device_id or parsed[0]["dev"]
        parsed.sort(key=lambda x: x["seq"])

        tampered_rows = []
        broken_links = []
        valid_rows = 0
        prev = None

        for rec in parsed:
            expected = compute_evidence_hash(rec, rec["prev_hash"])
            ok_self = rec["hash"] == expected
            ok_link = True
            if prev is None:
                if rec["seq"] == 1 and rec["prev_hash"] != GENESIS_HASH:
                    ok_link = False
                    broken_links.append({"line": rec["_line"], "seq": rec["seq"], "reason": "genesis_mismatch"})
            elif rec["seq"] == prev["seq"] + 1 and rec["prev_hash"] != prev["hash"]:
                ok_link = False
                broken_links.append({
                    "line": rec["_line"],
                    "seq": rec["seq"],
                    "expected_prev": prev["hash"],
                    "actual_prev": rec["prev_hash"],
                })
            if not ok_self:
                tampered_rows.append({
                    "line": rec["_line"],
                    "seq": rec["seq"],
                    "expected_hash": expected,
                    "actual_hash": rec["hash"],
                    "temp": rec["temp"],
                    "captured_iso": rec["captured_iso"],
                })
            if ok_self and ok_link:
                valid_rows += 1
            prev = rec

        # 与云端对账
        cloud_rows = self.get_records(device_id=target_dev, order_by="captured_at", limit=100000)
        cloud_by_seq = {r["seq"]: r for r in cloud_rows}
        csv_by_seq = {r["seq"]: r for r in parsed}

        matched_cloud = 0
        only_in_local = []
        only_in_cloud = []
        hash_mismatches = []

        for seq, crec in sorted(csv_by_seq.items()):
            cl = cloud_by_seq.get(seq)
            if cl is None:
                only_in_local.append(seq)
            elif cl["hash"] != crec["hash"]:
                hash_mismatches.append({"seq": seq, "local_hash": crec["hash"], "cloud_hash": cl["hash"]})
            else:
                matched_cloud += 1
        for seq in sorted(cloud_by_seq.keys()):
            if seq not in csv_by_seq:
                only_in_cloud.append(seq)

        if tampered_rows or broken_links or hash_mismatches:
            status = "TAMPERED"
        elif parse_errors:
            status = "WARN"
        else:
            status = "VERIFIED"

        return {
            "status": status,
            "device_id": target_dev,
            "total_rows": len(parsed),
            "valid_rows": valid_rows,
            "tampered_rows": tampered_rows,
            "broken_links": broken_links,
            "parse_errors": parse_errors,
            "cloud_reconcile": {
                "matched_cloud": matched_cloud,
                "only_in_local_csv": only_in_local,
                "only_in_cloud": only_in_cloud,
                "hash_mismatches": hash_mismatches,
            },
        }

    def get_dashboard_state(self, device_id=None, order_by="captured_at"):
        devices = self.list_devices()
        active_dev = device_id
        if not active_dev and devices:
            active_dev = devices[0]["device_id"]
        if not active_dev:
            active_dev = "bb_01"

        records = self.get_records(device_id=active_dev, order_by=order_by, limit=2000)
        events = self.get_events(device_id=active_dev, limit=60)
        chain = self.verify_chain(active_dev)

        meta = next((d for d in devices if d["device_id"] == active_dev), None)
        if meta is None:
            meta = {
                "device_id": active_dev,
                "last_state": "IDLE",
                "last_reason": "waiting_for_data",
                "media": "SD/UFS",
                "clock_synced": 0,
                "last_seen_ts": 0,
                "last_seq": 0,
                "acked_seq": 0,
                "unacked": 0,
                "overrun": 0,
                "duplicate_count": 0,
                "last_rsrp": None,
                "last_csq": None,
            }
        else:
            meta = dict(meta)

        live_count = sum(1 for r in records if r["mode"] == "live")
        backfill_count = sum(1 for r in records if r["mode"] == "backfill")
        backfill_delays = [r["ingest_delay_s"] for r in records if r["mode"] == "backfill"]
        avg_backfill_delay = round(sum(backfill_delays) / len(backfill_delays), 2) if backfill_delays else 0.0
        has_gnss = any(r["lat"] is not None and r["lon"] is not None for r in records)

        # 检测实时数据流中的静默断网空洞（如果上次数据已超过 12s 未更新且处于 ONLINE）
        silence_s = round(time.time() - meta["last_seen_ts"], 1) if meta["last_seen_ts"] else 0.0

        return {
            "server_ts": int(time.time()),
            "active_device": active_dev,
            "devices": devices,
            "meta": meta,
            "silence_s": silence_s,
            "stats": {
                "total": len(records),
                "live": live_count,
                "backfill": backfill_count,
                "duplicates": meta.get("duplicate_count", 0),
                "overrun": meta.get("overrun", 0),
                "avg_backfill_delay_s": avg_backfill_delay,
                "has_gnss": has_gnss,
            },
            "chain": chain,
            "records": records,
            "events": events,
        }
