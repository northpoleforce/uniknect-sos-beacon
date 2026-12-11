# sos_clock.py - 设备端时钟同步与 UTC/北京时间工具（兼容 STM32 2000 纪元与 CPython 1970 纪元）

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


def ticks_ms():
    if hasattr(time, "ticks_ms"):
        return time.ticks_ms()
    return int(time.monotonic() * 1000)


def ticks_diff(a, b):
    if hasattr(time, "ticks_diff"):
        return time.ticks_diff(a, b)
    return a - b


def unix_now():
    return int(time.time()) + _MP_EPOCH_OFFSET


def is_clock_valid(unix_ts=None):
    ts = unix_now() if unix_ts is None else int(unix_ts)
    return ts >= 1704067200  # >= 2024-01-01


def unix_to_tuple(unix_ts, tz_offset_h=0):
    shifted = int(unix_ts) + int(tz_offset_h * 3600) - _MP_EPOCH_OFFSET
    lt = time.gmtime(shifted)
    return lt[0], lt[1], lt[2], lt[3], lt[4], lt[5]


def tuple_to_unix_utc(dt_tuple):
    y, m, d, hh, mm, ss = dt_tuple[:6]
    yr = y - (1 if m <= 2 else 0)
    era = yr // 400
    yoe = yr - era * 400
    doy = (153 * (m + (9 if m <= 2 else -3)) + 2) // 5 + d - 1
    doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
    days = era * 146097 + doe - 719468
    return days * 86400 + hh * 3600 + mm * 60 + ss


def format_local_iso(unix_ts, tz_offset_h=8):
    y, m, d, hh, mm, ss = unix_to_tuple(unix_ts, tz_offset_h)
    return "%04d-%02d-%02d %02d:%02d:%02d" % (y, m, d, hh, mm, ss)


def parse_http_date(date_val):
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


def set_rtc_tuple(dt_tuple):
    if machine is None:
        return False
    try:
        y, m, d, hh, mm, ss = dt_tuple[:6]
        rtc = machine.RTC()
        rtc.datetime((y, m, d, 0, hh, mm, ss, 0))
        return True
    except Exception:
        return False


def set_rtc_unix(unix_ts):
    return set_rtc_tuple(unix_to_tuple(int(unix_ts), tz_offset_h=0))


def sync_clock_via_http(hosts=("www.baidu.com", "qq.com"), timeout_s=4):
    """通过纯 ASCII HTTP HEAD Date 头校准 STM32 RTC（规避 usocket.recv str 解码二进制 NTP 陷阱）。"""
    for host in hosts:
        s = None
        try:
            addr = socket.getaddrinfo(host, 80)[0][-1]
            s = socket.socket()
            s.settimeout(timeout_s)
            s.connect(addr)
            req = "HEAD / HTTP/1.0\r\nHost: %s\r\nConnection: close\r\n\r\n" % host
            s.send(req.encode("ascii"))
            raw = s.recv(512)
            text = raw.decode("latin-1", "ignore") if isinstance(raw, (bytes, bytearray)) else str(raw)
            for line in text.split("\r\n"):
                if line.lower().startswith("date:"):
                    dt = parse_http_date(line.split(":", 1)[1])
                    if dt is not None:
                        set_rtc_tuple(dt)
                        return True, tuple_to_unix_utc(dt), "http:" + host
        except Exception:
            pass
        finally:
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
    return False, None, None
