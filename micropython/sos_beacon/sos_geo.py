# sos_geo.py - WGS-84 -> GCJ-02 坐标纠偏、高德直达链接、射频与电量换算（MCU/CPython 通用）

import math

_PI = 3.1415926535897932384626
_A = 6378245.0
_EE = 0.00669342162296594323


def _out_of_china(lat, lon):
    return not (72.004 <= lon <= 137.8347 and 0.8293 <= lat <= 55.8271)


def _transform_lat(x, y):
    ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * _PI) + 20.0 * math.sin(2.0 * x * _PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * _PI) + 40.0 * math.sin(y / 3.0 * _PI)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * _PI) + 320.0 * math.sin(y * _PI / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lon(x, y):
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * _PI) + 20.0 * math.sin(2.0 * x * _PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * _PI) + 40.0 * math.sin(x / 3.0 * _PI)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * _PI) + 300.0 * math.sin(x / 30.0 * _PI)) * 2.0 / 3.0
    return ret


def wgs84_to_gcj02(lat, lon):
    """将 GNSS/LBS WGS-84 坐标转换为高德/腾讯 GCJ-02 坐标，返回 (gcj_lat, gcj_lon)。"""
    if lat is None or lon is None:
        return None, None
    lat = float(lat)
    lon = float(lon)
    if _out_of_china(lat, lon):
        return round(lat, 6), round(lon, 6)
    dlat = _transform_lat(lon - 105.0, lat - 35.0)
    dlon = _transform_lon(lon - 105.0, lat - 35.0)
    radlat = lat / 180.0 * _PI
    magic = math.sin(radlat)
    magic = 1.0 - _EE * magic * magic
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_A * (1.0 - _EE)) / (magic * sqrtmagic) * _PI)
    dlon = (dlon * 180.0) / (_A / sqrtmagic * math.cos(radlat) * _PI)
    return round(lat + dlat, 6), round(lon + dlon, 6)


def build_amap_url(lat, lon, label="SOS"):
    """构造高德地图一键定位直达链接（自动完成 WGS-84 -> GCJ-02 纠偏）。"""
    if lat is None or lon is None:
        return ""
    gcj_lat, gcj_lon = wgs84_to_gcj02(lat, lon)
    return "https://uri.amap.com/marker?position=%.6f,%.6f&name=%s" % (gcj_lon, gcj_lat, label)


def haversine_m(lat1, lon1, lat2, lon2):
    if None in (lat1, lon1, lat2, lon2):
        return 0.0
    r = 6371000.0
    p1 = math.radians(float(lat1))
    p2 = math.radians(float(lat2))
    dp = math.radians(float(lat2) - float(lat1))
    dl = math.radians(float(lon2) - float(lon1))
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def sinr_raw_to_db(sinr_raw):
    if sinr_raw is None or sinr_raw == 255 or sinr_raw < 0 or sinr_raw > 120:
        return None
    return round(sinr_raw / 2.0 - 23.5, 1)


def parse_gnss_datetime(date_str, utc_str):
    if not date_str or not utc_str or len(date_str) < 6 or len(utc_str) < 6:
        return None
    try:
        day = int(date_str[0:2])
        month = int(date_str[2:4])
        year = 2000 + int(date_str[4:6])
        hour = int(utc_str[0:2])
        minute = int(utc_str[2:4])
        second = int(float(utc_str[4:]))
        if not (1 <= month <= 12 and 1 <= day <= 31 and 0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
            return None
        return (year, month, day, hour, minute, second)
    except Exception:
        return None


def lipo_voltage_to_pct(voltage_v):
    """估算单节 1S LiPo 锂电池电压（3.30V~4.20V）对应的百分比电量。"""
    if voltage_v is None:
        return None
    v = float(voltage_v)
    if v >= 4.20:
        return 100
    if v <= 3.30:
        return 0
    # 分段线性近似 LiPo 放电平台
    pts = (
        (3.30, 0),
        (3.50, 10),
        (3.65, 25),
        (3.75, 50),
        (3.88, 75),
        (4.05, 90),
        (4.20, 100),
    )
    for i in range(len(pts) - 1):
        v0, p0 = pts[i]
        v1, p1 = pts[i + 1]
        if v0 <= v <= v1:
            return int(round(p0 + (v - v0) * (p1 - p0) / (v1 - v0)))
    return 50
