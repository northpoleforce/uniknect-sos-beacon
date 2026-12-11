# sos_beacon_engine.py - 孤岗工人 SOS / 跌倒信标云端核心引擎（SQLite 幂等去重、定位跟随关联、告警升级审计）

import json
import os
import sqlite3
import sys
import threading
import time

SERVER_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.abspath(os.path.join(SERVER_DIR, ".."))
MP_SOS_DIR = os.path.join(ROOT_DIR, "micropython", "sos_beacon")
if MP_SOS_DIR not in sys.path:
    sys.path.insert(0, MP_SOS_DIR)

import sos_config
import sos_geo


def _now():
    return int(time.time())


def _safe_json(val, default):
    if not val:
        return default
    try:
        return json.loads(val)
    except Exception:
        return default


class SOSDispatchStore:
    """
    零第三方依赖 SQLite 调度台存储引擎：
    - 严格按 `(device_id, event_id)` 联合主键去重（防弱网重试重复弹窗）；
    - 自动将 `beacon_location` 跟随事件关联到原 `alert_event_id`，更新告警最新坐标并保留跃迁历史；
    - 完整记录 `worker_id`、`voltage_v`、`location_age_s`、`fall_metrics`、SMS/Voice 通知与调度 ACK/结案生命周期。
    """

    def __init__(self, db_path=":memory:"):
        self.db_path = db_path
        self._lock = threading.RLock()
        if db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(db_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._closed = False
        self._init_schema()

    def _init_schema(self):
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS beacons (
                    device_id TEXT PRIMARY KEY,
                    worker_id TEXT,
                    worker_name TEXT,
                    team_name TEXT,
                    site_name TEXT,
                    voltage_v REAL,
                    battery_pct INTEGER,
                    rsrp INTEGER,
                    sinr REAL,
                    lat REAL,
                    lon REAL,
                    gcj_lat REAL,
                    gcj_lon REAL,
                    amap_url TEXT,
                    loc_source TEXT,
                    fix_mode TEXT,
                    satellites INTEGER,
                    location_age_s INTEGER,
                    storage_media TEXT,
                    queue_size INTEGER DEFAULT 0,
                    net_online INTEGER DEFAULT 1,
                    mqtt_online INTEGER DEFAULT 1,
                    fall_state TEXT DEFAULT 'IDLE',
                    voice_state TEXT DEFAULT 'IDLE',
                    checkin_remaining_s INTEGER,
                    active_alert_id TEXT,
                    active_alert_acked INTEGER DEFAULT 0,
                    env_json TEXT,
                    config_json TEXT,
                    last_seen_ts INTEGER
                );

                CREATE TABLE IF NOT EXISTS alerts (
                    device_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    seq INTEGER,
                    type TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'ACTIVE',
                    worker_id TEXT,
                    worker_name TEXT,
                    team_name TEXT,
                    site_name TEXT,
                    ts INTEGER,
                    received_ts INTEGER,
                    voltage_v REAL,
                    battery_pct INTEGER,
                    rsrp INTEGER,
                    sinr REAL,
                    initial_lat REAL,
                    initial_lon REAL,
                    initial_gcj_lat REAL,
                    initial_gcj_lon REAL,
                    initial_loc_source TEXT,
                    initial_location_age_s INTEGER,
                    initial_amap_url TEXT,
                    latest_lat REAL,
                    latest_lon REAL,
                    latest_gcj_lat REAL,
                    latest_gcj_lon REAL,
                    latest_loc_source TEXT,
                    latest_location_age_s INTEGER,
                    latest_amap_url TEXT,
                    followup_count INTEGER DEFAULT 0,
                    fall_metrics_json TEXT,
                    sms_sent_json TEXT,
                    queued_retry INTEGER DEFAULT 0,
                    retry_count INTEGER DEFAULT 0,
                    dup_count INTEGER DEFAULT 0,
                    ack_operator TEXT,
                    ack_ts INTEGER,
                    resolved_ts INTEGER,
                    note TEXT,
                    raw_json TEXT,
                    PRIMARY KEY (device_id, event_id)
                );

                CREATE TABLE IF NOT EXISTS locations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    alert_event_id TEXT,
                    ts INTEGER,
                    received_ts INTEGER,
                    lat REAL,
                    lon REAL,
                    gcj_lat REAL,
                    gcj_lon REAL,
                    amap_url TEXT,
                    loc_source TEXT,
                    fix_mode TEXT,
                    satellites INTEGER,
                    hdop REAL,
                    altitude REAL,
                    location_age_s INTEGER,
                    UNIQUE (device_id, event_id)
                );

                CREATE TABLE IF NOT EXISTS timeline (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device_id TEXT NOT NULL,
                    worker_id TEXT,
                    category TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    title TEXT NOT NULL,
                    detail TEXT,
                    event_id TEXT,
                    ts INTEGER NOT NULL,
                    payload_json TEXT
                );
                """
            )
            self._conn.commit()

    def close(self):
        with self._lock:
            self._closed = True
            self._conn.close()

    def reset_all(self):
        with self._lock:
            self._conn.executescript(
                """
                DELETE FROM beacons;
                DELETE FROM alerts;
                DELETE FROM locations;
                DELETE FROM timeline;
                """
            )
            self._conn.commit()

    def _enrich_geo(self, data):
        lat = data.get("lat")
        lon = data.get("lon")
        gcj_lat = data.get("gcj_lat")
        gcj_lon = data.get("gcj_lon")
        amap_url = data.get("amap_url") or ""
        if lat is not None and lon is not None:
            lat = round(float(lat), 6)
            lon = round(float(lon), 6)
            if gcj_lat is None or gcj_lon is None:
                gcj_lat, gcj_lon = sos_geo.wgs84_to_gcj02(lat, lon)
            if not amap_url:
                amap_url = sos_geo.build_amap_url(lat, lon, label="SOS")
        return lat, lon, gcj_lat, gcj_lon, amap_url

    def _add_timeline(self, device_id, worker_id, category, severity, title, detail="", event_id=None, ts=None, payload=None):
        self._conn.execute(
            """
            INSERT INTO timeline (device_id, worker_id, category, severity, title, detail, event_id, ts, payload_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                device_id,
                worker_id or "",
                category,
                severity,
                title,
                detail,
                event_id,
                int(ts if ts is not None else _now()),
                json.dumps(payload or {}, ensure_ascii=False),
            ),
        )

    def upsert_state(self, device_id, data):
        now = _now()
        lat, lon, gcj_lat, gcj_lon, amap_url = self._enrich_geo(data)
        with self._lock:
            prev = self._conn.execute("SELECT * FROM beacons WHERE device_id = ?", (device_id,)).fetchone()
            prev_cfg = _safe_json(prev["config_json"], sos_config.build_default_config()) if prev else sos_config.build_default_config()
            cfg = data.get("config") if isinstance(data.get("config"), dict) else prev_cfg
            self._conn.execute(
                """
                INSERT INTO beacons (
                    device_id, worker_id, worker_name, team_name, site_name,
                    voltage_v, battery_pct, rsrp, sinr,
                    lat, lon, gcj_lat, gcj_lon, amap_url, loc_source, fix_mode, satellites, location_age_s,
                    storage_media, queue_size, net_online, mqtt_online,
                    fall_state, voice_state, checkin_remaining_s,
                    active_alert_id, active_alert_acked, env_json, config_json, last_seen_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(device_id) DO UPDATE SET
                    worker_id=COALESCE(excluded.worker_id, beacons.worker_id),
                    worker_name=COALESCE(excluded.worker_name, beacons.worker_name),
                    team_name=COALESCE(excluded.team_name, beacons.team_name),
                    site_name=COALESCE(excluded.site_name, beacons.site_name),
                    voltage_v=COALESCE(excluded.voltage_v, beacons.voltage_v),
                    battery_pct=COALESCE(excluded.battery_pct, beacons.battery_pct),
                    rsrp=COALESCE(excluded.rsrp, beacons.rsrp),
                    sinr=COALESCE(excluded.sinr, beacons.sinr),
                    lat=COALESCE(excluded.lat, beacons.lat),
                    lon=COALESCE(excluded.lon, beacons.lon),
                    gcj_lat=COALESCE(excluded.gcj_lat, beacons.gcj_lat),
                    gcj_lon=COALESCE(excluded.gcj_lon, beacons.gcj_lon),
                    amap_url=CASE WHEN excluded.amap_url != '' THEN excluded.amap_url ELSE beacons.amap_url END,
                    loc_source=COALESCE(excluded.loc_source, beacons.loc_source),
                    fix_mode=COALESCE(excluded.fix_mode, beacons.fix_mode),
                    satellites=COALESCE(excluded.satellites, beacons.satellites),
                    location_age_s=COALESCE(excluded.location_age_s, beacons.location_age_s),
                    storage_media=COALESCE(excluded.storage_media, beacons.storage_media),
                    queue_size=COALESCE(excluded.queue_size, beacons.queue_size),
                    net_online=COALESCE(excluded.net_online, beacons.net_online),
                    mqtt_online=COALESCE(excluded.mqtt_online, beacons.mqtt_online),
                    fall_state=COALESCE(excluded.fall_state, beacons.fall_state),
                    voice_state=COALESCE(excluded.voice_state, beacons.voice_state),
                    checkin_remaining_s=COALESCE(excluded.checkin_remaining_s, beacons.checkin_remaining_s),
                    active_alert_id=excluded.active_alert_id,
                    active_alert_acked=excluded.active_alert_acked,
                    env_json=COALESCE(excluded.env_json, beacons.env_json),
                    config_json=excluded.config_json,
                    last_seen_ts=excluded.last_seen_ts
                """,
                (
                    device_id,
                    data.get("worker_id") or (prev["worker_id"] if prev else sos_config.WORKER_ID),
                    data.get("worker_name") or (prev["worker_name"] if prev else sos_config.WORKER_NAME),
                    data.get("team_name") or (prev["team_name"] if prev else sos_config.TEAM_NAME),
                    data.get("site_name") or (prev["site_name"] if prev else sos_config.SITE_NAME),
                    data.get("voltage_v"),
                    data.get("battery_pct"),
                    data.get("rsrp"),
                    data.get("sinr"),
                    lat,
                    lon,
                    gcj_lat,
                    gcj_lon,
                    amap_url,
                    data.get("loc_source"),
                    data.get("fix_mode"),
                    data.get("satellites"),
                    data.get("location_age_s"),
                    data.get("storage_media", prev["storage_media"] if prev else "UFS"),
                    int(data.get("queue_size", 0)),
                    1 if data.get("net_online", True) else 0,
                    1 if data.get("mqtt_online", True) else 0,
                    data.get("fall_state", "IDLE"),
                    data.get("voice_state", "IDLE"),
                    data.get("checkin_remaining_s"),
                    data.get("active_alert_id"),
                    1 if data.get("active_alert_acked", False) else 0,
                    json.dumps(data.get("env", {}), ensure_ascii=False),
                    json.dumps(cfg, ensure_ascii=False),
                    now,
                ),
            )
            self._conn.commit()

    def ingest_alert(self, device_id, data):
        """
        接收 beacon_alert 并按 `(device_id, event_id)` 幂等去重。
        返回 {"duplicate": bool, "alert": dict}
        """
        now = _now()
        event_id = str(data.get("event_id") or f"evt_{device_id}_{now}")
        etype = str(data.get("type") or "panic")
        worker_id = str(data.get("worker_id") or sos_config.WORKER_ID)
        worker_name = str(data.get("worker_name") or sos_config.WORKER_NAME)
        lat, lon, gcj_lat, gcj_lon, amap_url = self._enrich_geo(data)

        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM alerts WHERE device_id = ? AND event_id = ?",
                (device_id, event_id),
            ).fetchone()
            if existing is not None:
                self._conn.execute(
                    "UPDATE alerts SET dup_count = dup_count + 1 WHERE device_id = ? AND event_id = ?",
                    (device_id, event_id),
                )
                self._add_timeline(
                    device_id,
                    worker_id,
                    "dup_dropped",
                    "info",
                    f"重复告警已幂等去重 ({event_id})",
                    f"来自弱网重传，已合并保留原告警记录（累计重复 {existing['dup_count'] + 1} 次）",
                    event_id=event_id,
                    ts=now,
                )
                self._conn.commit()
                return {"duplicate": True, "alert": self._row_to_alert(self._conn.execute(
                    "SELECT * FROM alerts WHERE device_id = ? AND event_id = ?", (device_id, event_id)
                ).fetchone())}

            self._conn.execute(
                """
                INSERT INTO alerts (
                    device_id, event_id, seq, type, status,
                    worker_id, worker_name, team_name, site_name,
                    ts, received_ts, voltage_v, battery_pct, rsrp, sinr,
                    initial_lat, initial_lon, initial_gcj_lat, initial_gcj_lon,
                    initial_loc_source, initial_location_age_s, initial_amap_url,
                    latest_lat, latest_lon, latest_gcj_lat, latest_gcj_lon,
                    latest_loc_source, latest_location_age_s, latest_amap_url,
                    followup_count, fall_metrics_json, sms_sent_json,
                    queued_retry, retry_count, dup_count, raw_json
                ) VALUES (?, ?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, 0, ?)
                """,
                (
                    device_id,
                    event_id,
                    data.get("seq"),
                    etype,
                    worker_id,
                    worker_name,
                    data.get("team_name", sos_config.TEAM_NAME),
                    data.get("site_name", sos_config.SITE_NAME),
                    int(data.get("ts") or now),
                    now,
                    data.get("voltage_v"),
                    data.get("battery_pct"),
                    data.get("rsrp"),
                    data.get("sinr"),
                    lat,
                    lon,
                    gcj_lat,
                    gcj_lon,
                    data.get("loc_source", "locating"),
                    data.get("location_age_s"),
                    amap_url,
                    lat,
                    lon,
                    gcj_lat,
                    gcj_lon,
                    data.get("loc_source", "locating"),
                    data.get("location_age_s"),
                    amap_url,
                    json.dumps(data.get("fall_metrics"), ensure_ascii=False) if data.get("fall_metrics") else None,
                    json.dumps(data.get("sms_sent"), ensure_ascii=False) if data.get("sms_sent") else None,
                    1 if data.get("queued_retry") else 0,
                    int(data.get("retry_count") or 0),
                    json.dumps(data, ensure_ascii=False),
                ),
            )

            # 记录初始位置轨迹点（若有效）
            if lat is not None and lon is not None:
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO locations (
                        device_id, event_id, alert_event_id, ts, received_ts,
                        lat, lon, gcj_lat, gcj_lon, amap_url, loc_source, fix_mode, satellites, location_age_s
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        device_id,
                        event_id + "_init",
                        event_id,
                        int(data.get("ts") or now),
                        now,
                        lat,
                        lon,
                        gcj_lat,
                        gcj_lon,
                        amap_url,
                        data.get("loc_source", "cached"),
                        data.get("fix_mode", "CACHE"),
                        data.get("satellites", 0),
                        data.get("location_age_s"),
                    ),
                )

            label_map = {
                "panic": "🚨 人工 SOS 紧急求救",
                "fall": "⚠️ 检测到工人跌倒",
                "missed_checkin": "⏰ 孤岗签到超时失联",
                "low_battery": "🔋 信标低电量预警",
            }
            sev = "critical" if etype in ("panic", "fall", "missed_checkin") else "warning"
            loc_desc = (
                f"坐标 {lat:.5f},{lon:.5f}（来源:{data.get('loc_source','--')}，年龄:{data.get('location_age_s','--')}s）"
                if lat is not None
                else "当前定位中（等待后台 GNSS/LBS 补发）"
            )
            retry_tag = " [弱网队列补发]" if data.get("queued_retry") else ""
            self._add_timeline(
                device_id,
                worker_id,
                "alert",
                sev,
                f"{label_map.get(etype, etype)} · {worker_name}({worker_id}){retry_tag}",
                f"电压 {data.get('voltage_v', '--')}V · {loc_desc}",
                event_id=event_id,
                ts=now,
                payload=data,
            )

            # 若携带 SMS 短信兜底记录，同步记入时间线供调度员核对
            for sms_item in (data.get("sms_sent") or []):
                self._add_timeline(
                    device_id,
                    worker_id,
                    "sms_sent",
                    "info",
                    f"📱 已发送紧急短信 -> {sms_item.get('name','')}({sms_item.get('phone','')})",
                    sms_item.get("text", ""),
                    event_id=event_id,
                    ts=now,
                    payload=sms_item,
                )

            self._conn.commit()
            # 同步更新信标最新状态
            st_patch = dict(data)
            if etype in ("panic", "fall", "missed_checkin"):
                st_patch["active_alert_id"] = event_id
                st_patch["active_alert_acked"] = False
            self.upsert_state(device_id, st_patch)

            row = self._conn.execute(
                "SELECT * FROM alerts WHERE device_id = ? AND event_id = ?",
                (device_id, event_id),
            ).fetchone()
            return {"duplicate": False, "alert": self._row_to_alert(row)}

    def ingest_location(self, device_id, data):
        """
        接收 beacon_location 跟随定位事件，自动关联并刷新原告警地图钉点。
        """
        now = _now()
        event_id = str(data.get("event_id") or f"loc_{device_id}_{now}")
        alert_eid = data.get("alert_event_id")
        worker_id = str(data.get("worker_id") or "")
        lat, lon, gcj_lat, gcj_lon, amap_url = self._enrich_geo(data)

        with self._lock:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO locations (
                    device_id, event_id, alert_event_id, ts, received_ts,
                    lat, lon, gcj_lat, gcj_lon, amap_url,
                    loc_source, fix_mode, satellites, hdop, altitude, location_age_s
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    device_id,
                    event_id,
                    alert_eid,
                    int(data.get("ts") or now),
                    now,
                    lat,
                    lon,
                    gcj_lat,
                    gcj_lon,
                    amap_url,
                    data.get("loc_source", "gnss"),
                    data.get("fix_mode", "3D"),
                    data.get("satellites", 0),
                    data.get("hdop"),
                    data.get("altitude"),
                    int(data.get("location_age_s") or 0),
                ),
            )
            inserted = cur.rowcount > 0

            jump_m = None
            if inserted and alert_eid and lat is not None and lon is not None:
                arow = self._conn.execute(
                    "SELECT * FROM alerts WHERE device_id = ? AND event_id = ?",
                    (device_id, alert_eid),
                ).fetchone()
                if arow is not None:
                    if arow["latest_lat"] is not None and arow["latest_lon"] is not None:
                        jump_m = round(sos_geo.haversine_m(arow["latest_lat"], arow["latest_lon"], lat, lon), 1)
                    self._conn.execute(
                        """
                        UPDATE alerts SET
                            latest_lat = ?, latest_lon = ?, latest_gcj_lat = ?, latest_gcj_lon = ?,
                            latest_loc_source = ?, latest_location_age_s = ?, latest_amap_url = ?,
                            followup_count = followup_count + 1
                        WHERE device_id = ? AND event_id = ?
                        """,
                        (
                            lat,
                            lon,
                            gcj_lat,
                            gcj_lon,
                            data.get("loc_source", "gnss"),
                            int(data.get("location_age_s") or 0),
                            amap_url,
                            device_id,
                            alert_eid,
                        ),
                    )
                    worker_id = worker_id or arow["worker_id"]

            if inserted and lat is not None:
                jump_txt = f"，较初始位置纠偏 {jump_m}m" if jump_m is not None else ""
                self._add_timeline(
                    device_id,
                    worker_id,
                    "location_followup",
                    "success",
                    f"🛰️ 补发精定位成功 ({data.get('loc_source','gnss').upper()} / {data.get('fix_mode','3D')})",
                    f"关联告警 {alert_eid or '--'} · {lat:.6f}, {lon:.6f}（卫星:{data.get('satellites',0)}，年龄:{data.get('location_age_s',0)}s{jump_txt}）",
                    event_id=event_id,
                    ts=now,
                    payload=data,
                )

            self._conn.commit()
            if lat is not None:
                self.upsert_state(device_id, data)
            return {"inserted": inserted, "alert_event_id": alert_eid, "jump_m": jump_m}

    def ingest_heartbeat(self, device_id, data):
        now = _now()
        htype = str(data.get("type") or "heartbeat")
        worker_id = str(data.get("worker_id") or "")
        event_id = data.get("event_id")
        with self._lock:
            if htype == "checkin":
                self._add_timeline(
                    device_id,
                    worker_id,
                    "checkin",
                    "success",
                    f"✅ 工人安全签到 · {data.get('worker_name', worker_id)}",
                    f"来源: {data.get('source', 'button')} · 电压 {data.get('voltage_v', '--')}V",
                    event_id=event_id,
                    ts=now,
                    payload=data,
                )
            elif htype == "fall_cancelled":
                fm = data.get("fall_metrics") or {}
                self._add_timeline(
                    device_id,
                    worker_id,
                    "fall_cancelled",
                    "info",
                    f"🛡️ 跌倒预告警已由工人短按取消（防误报生效）",
                    f"冲击峰值 {fm.get('impact_peak_g','--')}g · 倒计时 {fm.get('cancelled_after_ms','--')}ms 内人工取消",
                    event_id=event_id,
                    ts=now,
                    payload=data,
                )
            elif htype == "voice_escalation":
                ve = data.get("voice_event") or {}
                self._add_timeline(
                    device_id,
                    worker_id,
                    "voice_escalation",
                    "warning",
                    f"📞 语音外呼升级: {ve.get('action','dial')} -> {ve.get('name','')}({ve.get('phone','')})",
                    f"结果 ok={ve.get('ok')} err={ve.get('err')}",
                    event_id=event_id,
                    ts=now,
                    payload=data,
                )
            self._conn.commit()
        if data.get("voltage_v") is not None or data.get("lat") is not None:
            self.upsert_state(device_id, data)

    def ack_alert(self, device_id, event_id, operator="值班调度员", note=""):
        now = _now()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM alerts WHERE device_id = ? AND event_id = ?",
                (device_id, event_id),
            ).fetchone()
            if row is None:
                return None
            self._conn.execute(
                """
                UPDATE alerts SET status = 'ACKNOWLEDGED', ack_operator = ?, ack_ts = ?, note = ?
                WHERE device_id = ? AND event_id = ?
                """,
                (operator, now, note or row["note"], device_id, event_id),
            )
            self._conn.execute(
                "UPDATE beacons SET active_alert_acked = 1 WHERE device_id = ? AND active_alert_id = ?",
                (device_id, event_id),
            )
            self._add_timeline(
                device_id,
                row["worker_id"],
                "ack",
                "success",
                f"🧑‍🚒 调度员已确认告警 ({operator})",
                f"告警 {event_id} 已受理，已向信标下发 ACK 停止语音升级并语音通知工人",
                event_id=event_id,
                ts=now,
            )
            self._conn.commit()
            updated = self._conn.execute(
                "SELECT * FROM alerts WHERE device_id = ? AND event_id = ?",
                (device_id, event_id),
            ).fetchone()
            return self._row_to_alert(updated)

    def resolve_alert(self, device_id, event_id, operator="值班调度员", note=""):
        now = _now()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM alerts WHERE device_id = ? AND event_id = ?",
                (device_id, event_id),
            ).fetchone()
            if row is None:
                return None
            self._conn.execute(
                """
                UPDATE alerts SET status = 'RESOLVED', resolved_ts = ?, note = COALESCE(?, note)
                WHERE device_id = ? AND event_id = ?
                """,
                (now, note if note else None, device_id, event_id),
            )
            self._conn.execute(
                "UPDATE beacons SET active_alert_id = NULL, active_alert_acked = 0 WHERE device_id = ? AND active_alert_id = ?",
                (device_id, event_id),
            )
            self._add_timeline(
                device_id,
                row["worker_id"],
                "resolve",
                "info",
                f"✔️ 告警已结案解除 ({operator})",
                f"告警 {event_id} 处置完成{('：' + note) if note else ''}",
                event_id=event_id,
                ts=now,
            )
            self._conn.commit()
            updated = self._conn.execute(
                "SELECT * FROM alerts WHERE device_id = ? AND event_id = ?",
                (device_id, event_id),
            ).fetchone()
            return self._row_to_alert(updated)

    def record_command(self, device_id, cmd_dict, delivered=True):
        now = _now()
        with self._lock:
            b = self._conn.execute("SELECT worker_id, config_json FROM beacons WHERE device_id = ?", (device_id,)).fetchone()
            wid = b["worker_id"] if b else ""
            if cmd_dict.get("cmd") == "update_config" and b is not None:
                cfg = _safe_json(b["config_json"], sos_config.build_default_config())
                patch = cmd_dict.get("config") if isinstance(cmd_dict.get("config"), dict) else cmd_dict
                merged = sos_config.merge_config(cfg, patch)
                self._conn.execute(
                    "UPDATE beacons SET config_json = ?, worker_id = ?, worker_name = ? WHERE device_id = ?",
                    (json.dumps(merged, ensure_ascii=False), merged["worker_id"], merged["worker_name"], device_id),
                )
            self._add_timeline(
                device_id,
                wid,
                "cmd_sent",
                "info",
                f"📡 下发远程指令: {cmd_dict.get('cmd', '--')}",
                f"MQTT={'已发送' if delivered else '离线暂未投递'} · {json.dumps(cmd_dict, ensure_ascii=False)[:180]}",
                ts=now,
                payload=cmd_dict,
            )
            self._conn.commit()

    def _row_to_alert(self, row):
        if row is None:
            return None
        d = dict(row)
        d["fall_metrics"] = _safe_json(d.pop("fall_metrics_json", None), None)
        d["sms_sent"] = _safe_json(d.pop("sms_sent_json", None), [])
        d["raw"] = _safe_json(d.pop("raw_json", None), {})
        d["queued_retry"] = bool(d.get("queued_retry"))
        locs = self._conn.execute(
            "SELECT * FROM locations WHERE device_id = ? AND alert_event_id = ? ORDER BY id ASC",
            (d["device_id"], d["event_id"]),
        ).fetchall()
        d["locations"] = [dict(x) for x in locs]
        return d

    def list_beacons(self):
        with self._lock:
            rows = self._conn.execute("SELECT * FROM beacons ORDER BY last_seen_ts DESC").fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["env"] = _safe_json(d.pop("env_json", None), {})
                d["config"] = _safe_json(d.pop("config_json", None), sos_config.build_default_config())
                d["net_online"] = bool(d.get("net_online"))
                d["mqtt_online"] = bool(d.get("mqtt_online"))
                d["active_alert_acked"] = bool(d.get("active_alert_acked"))
                out.append(d)
            return out

    def list_alerts(self, device_id=None, status=None, limit=50):
        with self._lock:
            clauses = []
            params = []
            if device_id:
                clauses.append("device_id = ?")
                params.append(device_id)
            if status:
                clauses.append("status = ?")
                params.append(status)
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            params.append(int(limit))
            rows = self._conn.execute(
                f"SELECT * FROM alerts {where} ORDER BY received_ts DESC LIMIT ?",
                params,
            ).fetchall()
            return [self._row_to_alert(r) for r in rows]

    def list_timeline(self, device_id=None, limit=80):
        with self._lock:
            if device_id:
                rows = self._conn.execute(
                    "SELECT * FROM timeline WHERE device_id = ? ORDER BY id DESC LIMIT ?",
                    (device_id, int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM timeline ORDER BY id DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["payload"] = _safe_json(d.pop("payload_json", None), {})
                out.append(d)
            return out

    def get_overview(self):
        with self._lock:
            beacons = self.list_beacons()
            alerts = self.list_alerts(limit=40)
            timeline = self.list_timeline(limit=60)
            active_count = sum(1 for a in alerts if a["status"] == "ACTIVE")
            acked_count = sum(1 for a in alerts if a["status"] == "ACKNOWLEDGED")
            followup_total = sum(int(a.get("followup_count") or 0) for a in alerts)
            dup_total = sum(int(a.get("dup_count") or 0) for a in alerts)
            return {
                "server_ts": _now(),
                "compliance_notice": sos_config.COMPLIANCE_NOTICE,
                "stats": {
                    "beacons_total": len(beacons),
                    "alerts_total": len(alerts),
                    "alerts_active": active_count,
                    "alerts_acked": acked_count,
                    "gnss_followups": followup_total,
                    "dups_deduped": dup_total,
                },
                "beacons": beacons,
                "alerts": alerts,
                "timeline": timeline,
            }
