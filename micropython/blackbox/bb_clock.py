# bb_clock.py - 设备端时钟同步与时间戳工具（HTTP Date / GNSS / MQTT 三级校时）

import time

try:
    import usocket as socket
except ImportError:
    import socket

try:
    import machine
except ImportError:
    machine = None

_MONTHS = {
    "Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
    "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12,
}

_MP_EPOCH_OFFSET = 946684800 if time.gmtime(0)[0] == 2000 else 0


def unix_now():
    """返回标准 Unix UTC 秒级时间戳（自动兼容 STM32 MicroPython 2000 纪元）。"""
    return int(time.time()) + _MP_EPOCH_OFFSET


def unix_to_tuple(unix_ts):
    """将标准 Unix UTC 秒数转为 (year, month, day, hour, minute, second)。"""
    lt = time.gmtime(int(unix_ts) - _MP_EPOCH_OFFSET)
    return lt[0], lt[1], lt[2], lt[3], lt[4], lt[5]


def format_iso_utc(unix_ts):
    y, m, d, hh, mm, ss = unix_to_tuple(unix_ts)
    return "%04d-%02d-%02dT%02d:%02d:%02dZ" % (y, m, d, hh, mm, ss)


def parse_http_date(date_val):
    """
    解析 RFC 7231 HTTP Date 头，例如: 'Sat, 05 Dec 2026 10:01:40 GMT'
    返回 (year, month, day, hour, minute, second) 或 None。
    """
    if not date_val:
        return None
    try:
        s = date_val.strip()
        if "," in s:
            s = s.split(",", 1)[1].strip()
        parts = s.split()
        if len(parts) < 4:
            return None
        day = int(parts[0])
        month = _MONTHS.get(parts[1])
        year = int(parts[2])
        hms = parts[3].split(":")
        hour, minute, second = int(hms[0]), int(hms[1]), int(hms[2])
        if month is None:
            return None
        if not (2024 <= year <= 2099 and 1 <= day <= 31 and 0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
            return None
        return (year, month, day, hour, minute, second)
    except Exception:
        return None


def parse_gnss_datetime(date_str, utc_str):
    """解析 quectel.GNSS 返回的 date ('ddmmyy') 与 utc_time ('hhmmss.ss')。"""
    if not date_str or not utc_str or len(date_str) < 6 or len(utc_str) < 6:
        return None
    try:
        day = int(date_str[0:2])
        month = int(date_str[2:4])
        year = 2000 + int(date_str[4:6])
        hour = int(utc_str[0:2])
        minute = int(utc_str[2:4])
        second = int(float(utc_str[4:]))
        if not (2024 <= year <= 2099 and 1 <= month <= 12 and 1 <= day <= 31):
            return None
        return (year, month, day, hour, minute, second)
    except Exception:
        return None


def set_rtc_tuple(dt_tuple):
    """将 (year, month, day, hour, minute, second) 写入 STM32 硬件 RTC。"""
    if machine is None:
        return True
    y, m, d, hh, mm, ss = dt_tuple[:6]
    machine.RTC().datetime((y, m, d, 0, hh, mm, ss, 0))
    return True


def set_rtc_unix(unix_ts):
    dt = unix_to_tuple(unix_ts)
    return set_rtc_tuple(dt)


def sync_clock_via_http(hosts=("www.baidu.com", "www.aliyun.com", "example.com"), timeout_s=5):
    """
    通过纯 ASCII HTTP HEAD 响应 Date 头校准设备 RTC。
    实机验证：UniKnect 定制固件 usocket.recv() 会执行 UTF-8 解码，
    因此纯 ASCII 的 HTTP HEAD 较二进制 UDP NTP 在本板上更稳定且无需额外依赖。
    返回 (ok: bool, source_or_err: str, iso_time: str)
    """
    last_err = "no hosts"
    for host in hosts:
        sock = None
        try:
            addr = socket.getaddrinfo(host, 80)[0][-1]
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(timeout_s)
            sock.connect(addr)
            req = "HEAD / HTTP/1.0\r\nHost: %s\r\nConnection: close\r\n\r\n" % host
            sock.send(req.encode("ascii"))
            raw = sock.recv(512)
            txt = raw.decode("utf-8", "ignore") if isinstance(raw, (bytes, bytearray)) else str(raw)
            for line in txt.split("\r\n"):
                if line.lower().startswith("date:"):
                    dt = parse_http_date(line.split(":", 1)[1])
                    if dt is not None:
                        set_rtc_tuple(dt)
                        return True, "http:" + host, "%04d-%02d-%02dT%02d:%02d:%02dZ" % dt
            last_err = "no Date header from " + host
        except Exception as e:
            last_err = "%s:%s" % (host, e)
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
    return False, last_err, ""
