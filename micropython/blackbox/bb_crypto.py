# bb_crypto.py - SHA-256 证据链签名与规范化工具（MicroPython 与 CPython 完全一致）

import binascii
import hashlib

GENESIS_HASH = "0000000000000000"

CSV_HEADER = (
    "dev,seq,captured_at,captured_iso,clock_synced,state,"
    "temp,humi,lux_v,acc_g,g_delta,rsrp,sinr,csq,lat,lon,fix,prev_hash,hash"
)

CSV_FIELDS = CSV_HEADER.split(",")


def fmt_float(val, digits=2):
    if val is None or val == "":
        return ""
    fmt = "%%.%df" % digits
    return fmt % float(val)


def fmt_int(val):
    if val is None or val == "":
        return ""
    return str(int(val))


def canonical_evidence_string(record, prev_hash):
    """
    构造不可变采集证据规范串（不含传输态字段 mode/unacked/overrun），
    保证离线写入 TF 卡时计算的哈希与云端补传后重算的哈希逐字节一致。
    """
    parts = (
        str(prev_hash or GENESIS_HASH),
        str(record.get("dev", "")),
        fmt_int(record.get("seq")),
        fmt_int(record.get("captured_at")),
        fmt_float(record.get("temp"), 2),
        fmt_float(record.get("humi"), 2),
        fmt_float(record.get("lux_v"), 2),
        fmt_float(record.get("acc_g"), 2),
        fmt_float(record.get("g_delta"), 2),
        fmt_int(record.get("rsrp")),
        fmt_float(record.get("lat"), 6),
        fmt_float(record.get("lon"), 6),
    )
    return "|".join(parts)


def compute_evidence_hash(record, prev_hash=GENESIS_HASH):
    """计算 16 位十六进制（64-bit）SHA-256 链式证据哈希。"""
    raw = canonical_evidence_string(record, prev_hash).encode("utf-8")
    digest = hashlib.sha256(raw).digest()
    return binascii.hexlify(digest).decode("ascii")[:16]


def record_to_csv_line(record):
    """将记录字典序列化为标准 CSV 单行（不含换行符）。"""
    cols = (
        str(record.get("dev", "")),
        fmt_int(record.get("seq")),
        fmt_int(record.get("captured_at")),
        str(record.get("captured_iso", "")),
        "1" if record.get("clock_synced") else "0",
        str(record.get("state", "")),
        fmt_float(record.get("temp"), 2),
        fmt_float(record.get("humi"), 2),
        fmt_float(record.get("lux_v"), 2),
        fmt_float(record.get("acc_g"), 2),
        fmt_float(record.get("g_delta"), 2),
        fmt_int(record.get("rsrp")),
        fmt_float(record.get("sinr"), 1),
        fmt_int(record.get("csq")),
        fmt_float(record.get("lat"), 6),
        fmt_float(record.get("lon"), 6),
        str(record.get("fix", "NONE") or "NONE"),
        str(record.get("prev_hash", GENESIS_HASH)),
        str(record.get("hash", "")),
    )
    return ",".join(cols)


def _to_float_or_none(s):
    if s is None or s == "":
        return None
    return float(s)


def _to_int_or_none(s):
    if s is None or s == "":
        return None
    return int(s)


def csv_line_to_record(line):
    """将单行 CSV 解析回标准记录字典；兼容剥离 EC200U 偶发混入的 AT 回显前缀，损坏行返回 None 不抛异常。"""
    text = line.strip()
    if "\r" in text:
        # 实机避坑：EC200U 共享 AT 通道偶发将 AT+QFCLOSE/AT+QISEND 回显粘在行首，取最后一个 \r 后的纯净数据段
        text = text.rsplit("\r", 1)[-1].strip()
    if not text or text.startswith("dev,seq,"):
        return None
    parts = text.split(",")
    if len(parts) < 19:
        return None
    try:
        return {
            "dev": parts[0],
            "seq": int(parts[1]),
            "captured_at": int(parts[2]),
            "captured_iso": parts[3],
            "clock_synced": parts[4] in ("1", "true", "True"),
            "state": parts[5],
            "temp": _to_float_or_none(parts[6]),
            "humi": _to_float_or_none(parts[7]),
            "lux_v": _to_float_or_none(parts[8]),
            "acc_g": _to_float_or_none(parts[9]),
            "g_delta": _to_float_or_none(parts[10]),
            "rsrp": _to_int_or_none(parts[11]),
            "sinr": _to_float_or_none(parts[12]),
            "csq": _to_int_or_none(parts[13]),
            "lat": _to_float_or_none(parts[14]),
            "lon": _to_float_or_none(parts[15]),
            "fix": parts[16] or "NONE",
            "prev_hash": parts[17],
            "hash": parts[18],
        }
    except Exception:
        return None
