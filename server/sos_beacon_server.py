# sos_beacon_server.py - 孤岗工人 SOS / 跌倒信标云端调度台服务器（零第三方依赖 HTTP + MQTT 双向桥接 + 交互演播导演台）

import argparse
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

SERVER_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.abspath(os.path.join(SERVER_DIR, ".."))
MP_SOS_DIR = os.path.join(ROOT_DIR, "micropython", "sos_beacon")
for p in (SERVER_DIR, MP_SOS_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import sos_config
import sos_geo
from mqtt_lite import MQTTLiteClient
from sos_beacon_engine import SOSDispatchStore
from sos_fall import FallDetector

WEB_HTML_PATH = os.path.abspath(os.path.join(ROOT_DIR, "web", "sos_beacon.html"))


class SOSDispatchBridge:
    """将 4G Cat.1 信标 MQTT 上下行主题与 SQLite 调度引擎无缝绑定（支持主备双 Broker 同时接入）。"""

    def __init__(
        self,
        store,
        broker="broker.emqx.io",
        port=1883,
        topic_prefix="uniknect/sos_beacon",
        username=None,
        password=None,
        enable_mqtt=True,
        extra_brokers=None,
    ):
        self.store = store
        self.broker = broker
        self.port = int(port)
        self.topic_prefix = topic_prefix.rstrip("/")
        self.mqtt_status = {"connected": False, "detail": "disabled" if not enable_mqtt else "initializing"}
        self.mqtt = None
        self._clients = []
        self._broker_states = {}

        if enable_mqtt:
            endpoints = [(self.broker, self.port)]
            for spec in (extra_brokers or []):
                spec = str(spec).strip()
                if not spec:
                    continue
                if ":" in spec:
                    h, p = spec.rsplit(":", 1)
                    ep = (h.strip(), int(p))
                else:
                    ep = (spec, 1883)
                if ep not in endpoints:
                    endpoints.append(ep)

            base_cid = f"sos_dispatch_{int(time.time()) % 100000}"
            for idx, (h, p) in enumerate(endpoints):
                label = f"{h}:{p}"
                self._broker_states[label] = {"connected": False, "detail": "initializing"}
                cli = MQTTLiteClient(
                    client_id=base_cid if idx == 0 else f"{base_cid}_{idx}",
                    host=h,
                    port=p,
                    username=username if idx == 0 else None,
                    password=password if idx == 0 else None,
                    keepalive=45,
                )
                cli.on_message = self._on_mqtt_message
                cli.on_status = self._make_status_cb(label)
                self._clients.append((label, cli))
                if idx == 0:
                    self.mqtt = cli

    def _make_status_cb(self, label):
        def _cb(ok, detail):
            self._broker_states[label] = {"connected": bool(ok), "detail": str(detail)}
            any_ok = any(st["connected"] for st in self._broker_states.values())
            connected_labels = [k for k, v in self._broker_states.items() if v["connected"]]
            summary = ", ".join(connected_labels) if connected_labels else str(detail)
            self.mqtt_status = {
                "connected": any_ok,
                "detail": summary,
                "brokers": dict(self._broker_states),
            }
            print(f"[SOS-MQTT][{label}] connected={ok} ({detail})")
        return _cb

    def start(self):
        if self._clients:
            topics = [
                f"{self.topic_prefix}/+/alert",
                f"{self.topic_prefix}/+/location",
                f"{self.topic_prefix}/+/heartbeat",
                f"{self.topic_prefix}/+/state",
            ]
            for _, cli in self._clients:
                cli.start_background(topics)

    def stop(self):
        for _, cli in self._clients:
            cli.stop()

    def _on_mqtt_message(self, topic, payload):
        parts = topic.split("/")
        if len(parts) < 3:
            return
        kind = parts[-1]
        device_id = parts[-2]
        try:
            data = json.loads(payload.decode("utf-8", errors="replace"))
        except Exception as e:
            print(f"[SOS-MQTT] bad json on {topic}: {e}")
            return
        if not isinstance(data, dict):
            return
        if kind == "alert":
            self.store.ingest_alert(device_id, data)
        elif kind == "location":
            self.store.ingest_location(device_id, data)
        elif kind == "heartbeat":
            self.store.ingest_heartbeat(device_id, data)
        elif kind == "state":
            self.store.upsert_state(device_id, data)

    def send_command(self, device_id, cmd_dict):
        delivered = False
        topic = f"{self.topic_prefix}/{device_id}/cmd"
        body = json.dumps(cmd_dict, ensure_ascii=False)
        for _, cli in self._clients:
            if cli.connected:
                if cli.publish(topic, body):
                    delivered = True
        self.store.record_command(device_id, cmd_dict, delivered=delivered)
        return delivered


class SOSDemoDirector:
    """
    面向现场与远程演示的内置导演台：
    - 复用真实 `FallDetector` 两级跌倒状态机生成真实物理加速度波形（自由落体 -> 撞击 -> 静止）；
    - 一键完整演练「先发缓存/基站位置 -> 后台非阻塞补发新鲜 GNSS 精定位钉点跃迁」「弱网断网排队 -> 复网去重补传」「SMS 短信+语音多联系人轮询升级」「孤岗超时未签到」「低电量预警」等全套场景！
    """

    def __init__(self, store, device_id="sos_beacon_demo"):
        self.store = store
        self.device_id = device_id
        self._seq = 100
        self._lock = threading.Lock()
        self._stop_evt = threading.Event()
        self.base_lat = 31.230416
        self.base_lon = 121.473701

    def stop(self):
        self._stop_evt.set()

    def _next_id(self, prefix):
        with self._lock:
            self._seq += 1
            return f"{prefix}_{self.device_id}_{self._seq:05d}_{int(time.time())}", self._seq

    def ensure_demo_beacon(self):
        existing = [b for b in self.store.list_beacons() if b["device_id"] == self.device_id]
        if existing:
            return existing[0]
        cfg = sos_config.build_default_config()
        cfg["device_id"] = self.device_id
        cfg["worker_id"] = "W-2026-007"
        cfg["worker_name"] = "李强"
        cfg["team_name"] = "220kV 野外巡线组"
        cfg["site_name"] = "浦东临港风电检修通道 #4"
        cfg["contacts"] = [
            {"name": "张队长(调度)", "phone": "13800138001", "sms": True, "voice": True},
            {"name": "家属应急", "phone": "13900139002", "sms": True, "voice": True},
        ]
        cfg["sms_on_emergency"] = True
        cfg["enable_voice_escalation"] = True
        self.store.upsert_state(
            self.device_id,
            {
                "worker_id": cfg["worker_id"],
                "worker_name": cfg["worker_name"],
                "team_name": cfg["team_name"],
                "site_name": cfg["site_name"],
                "voltage_v": 3.92,
                "battery_pct": 80,
                "rsrp": -88,
                "sinr": 14.0,
                "lat": self.base_lat,
                "lon": self.base_lon,
                "loc_source": "lbs",
                "fix_mode": "LBS",
                "satellites": 0,
                "location_age_s": 142,
                "storage_media": "SD",
                "queue_size": 0,
                "net_online": True,
                "mqtt_online": True,
                "fall_state": "IDLE",
                "voice_state": "IDLE",
                "checkin_remaining_s": 420,
                "env": {"temp_c": 24.6, "humi_pct": 54.0, "lux_v": 1.42},
                "config": cfg,
            },
        )
        return self.store.list_beacons()[0]

    def _schedule_gnss_followup(self, alert_eid, worker_id, worker_name, delay_s=3.5, dlat=0.00145, dlon=0.00182):
        def _worker():
            if self._stop_evt.wait(delay_s):
                return
            if getattr(self.store, "_closed", False):
                return
            fresh_lat = round(self.base_lat + dlat, 6)
            fresh_lon = round(self.base_lon + dlon, 6)
            loc_eid, seq = self._next_id("loc")
            try:
                self.store.ingest_location(
                    self.device_id,
                    {
                        "kind": "beacon_location",
                        "event_id": loc_eid,
                        "seq": seq,
                        "alert_event_id": alert_eid,
                        "device_id": self.device_id,
                        "worker_id": worker_id,
                        "worker_name": worker_name,
                        "ts": int(time.time()),
                        "lat": fresh_lat,
                        "lon": fresh_lon,
                        "loc_source": "gnss",
                        "fix_mode": "3D",
                        "satellites": 11,
                        "hdop": 0.9,
                        "altitude": 18.4,
                        "location_age_s": 0,
                    },
                )
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def run_scenario(self, name):
        beacon = self.ensure_demo_beacon()
        cfg = beacon["config"]
        wid = cfg["worker_id"]
        wname = cfg["worker_name"]
        now = int(time.time())

        if name == "panic_followup":
            eid, seq = self._next_id("pani")
            coarse_lat, coarse_lon = self.base_lat, self.base_lon
            amap_url = sos_geo.build_amap_url(coarse_lat, coarse_lon, label="SOS")
            sms_sent = [
                {
                    "event_id": eid,
                    "name": c["name"],
                    "phone": c["phone"],
                    "text": f"[SOS-PANIC] {wname}({wid}) Batt:3.91V {amap_url}",
                    "ok": True,
                    "ts": now,
                }
                for c in cfg.get("contacts", [])
                if c.get("sms", True)
            ]
            res = self.store.ingest_alert(
                self.device_id,
                {
                    "kind": "beacon_alert",
                    "event_id": eid,
                    "seq": seq,
                    "type": "panic",
                    "worker_id": wid,
                    "worker_name": wname,
                    "team_name": cfg["team_name"],
                    "site_name": cfg["site_name"],
                    "ts": now,
                    "voltage_v": 3.91,
                    "battery_pct": 79,
                    "rsrp": -91,
                    "sinr": 12.5,
                    "lat": coarse_lat,
                    "lon": coarse_lon,
                    "loc_source": "lbs_cached",
                    "fix_mode": "LBS",
                    "satellites": 0,
                    "location_age_s": 185,
                    "trigger_source": "button_long_press",
                    "sms_sent": sms_sent,
                },
            )
            self._schedule_gnss_followup(eid, wid, wname, delay_s=3.0, dlat=0.0016, dlon=0.0021)
            return {"scenario": name, "event_id": eid, "message": "已秒级发送缓存/LBS告警，3 秒后将自动补发新鲜 GNSS 3D 精定位！", "result": res}

        if name == "fall_waveform":
            # 真实运行 FallDetector 验证两级跌倒算法并提取真实波形
            det = FallDetector(cancel_window_ms=0, stillness_ms=1000)
            t = 0
            # 正常直立站姿 (0, 0, 1g)
            for _ in range(15):
                det.update(0.0, 0.0, 1.0, t, units_ms2=False)
                t += 10
            # Stage 1: 自由落体 (0.22g 持续 180ms)
            for _ in range(18):
                det.update(0.05, 0.08, 0.20, t, units_ms2=False)
                t += 10
            # Stage 2: 撞击减速峰值 (3.9g)
            det.update(1.4, 3.5, 1.0, t, units_ms2=False)
            t += 10
            det.update(0.8, 2.2, 0.6, t, units_ms2=False)
            t += 10
            # Stage 3: 侧卧静止 (0.05, 0.99, 0.12 -> 倾角变化 ~83度)
            metrics = None
            for _ in range(140):
                evt, m = det.update(0.05, 0.99, 0.12, t, units_ms2=False)
                t += 10
                if evt == "fall_confirmed":
                    metrics = m
                    break

            eid, seq = self._next_id("fall")
            coarse_lat, coarse_lon = round(self.base_lat - 0.0008, 6), round(self.base_lon + 0.0006, 6)
            amap_url = sos_geo.build_amap_url(coarse_lat, coarse_lon, label="FALL")
            sms_sent = [
                {
                    "event_id": eid,
                    "name": c["name"],
                    "phone": c["phone"],
                    "text": f"[SOS-FALL] {wname}({wid}) Batt:3.86V {amap_url}",
                    "ok": True,
                    "ts": now,
                }
                for c in cfg.get("contacts", [])
                if c.get("sms", True)
            ]
            res = self.store.ingest_alert(
                self.device_id,
                {
                    "kind": "beacon_alert",
                    "event_id": eid,
                    "seq": seq,
                    "type": "fall",
                    "worker_id": wid,
                    "worker_name": wname,
                    "team_name": cfg["team_name"],
                    "site_name": cfg["site_name"],
                    "ts": now,
                    "voltage_v": 3.86,
                    "battery_pct": 71,
                    "rsrp": -95,
                    "sinr": 9.5,
                    "lat": coarse_lat,
                    "lon": coarse_lon,
                    "loc_source": "gnss_cached",
                    "fix_mode": "CACHE",
                    "satellites": 0,
                    "location_age_s": 96,
                    "trigger_source": "lis2dh12_fall",
                    "fall_metrics": metrics,
                    "sms_sent": sms_sent,
                },
            )
            self._schedule_gnss_followup(eid, wid, wname, delay_s=3.5, dlat=-0.0012, dlon=0.0015)
            return {"scenario": name, "event_id": eid, "message": "已触发真实两级跌倒状态机告警（带波形与倾角），3.5 秒后补发 GNSS 精定位！", "result": res}

        if name == "fall_cancel":
            eid, _ = self._next_id("can")
            self.store.ingest_heartbeat(
                self.device_id,
                {
                    "kind": "beacon_heartbeat",
                    "event_id": eid,
                    "type": "fall_cancelled",
                    "worker_id": wid,
                    "worker_name": wname,
                    "ts": now,
                    "fall_metrics": {"freefall_ms": 110, "impact_peak_g": 2.74, "tilt_deg": 52.0, "cancelled_after_ms": 2150},
                },
            )
            return {"scenario": name, "message": "已演示：工人摔倒进入 5 秒预告警倒计时，2.15 秒内短按取消误报！"}

        if name == "offline_retry":
            # 演示弱网断网排队 -> 恢复后补发同一 event_id 两次，验证云端幂等去重！
            eid, seq = self._next_id("pani")
            payload = {
                "kind": "beacon_alert",
                "event_id": eid,
                "seq": seq,
                "type": "panic",
                "worker_id": wid,
                "worker_name": wname,
                "team_name": cfg["team_name"],
                "site_name": cfg["site_name"],
                "ts": now - 18,
                "voltage_v": 3.82,
                "battery_pct": 63,
                "rsrp": -114,
                "sinr": -2.0,
                "lat": round(self.base_lat + 0.0004, 6),
                "lon": round(self.base_lon - 0.0009, 6),
                "loc_source": "lbs",
                "location_age_s": 45,
                "queued_retry": True,
                "retry_count": 3,
            }
            first = self.store.ingest_alert(self.device_id, payload)
            dup = self.store.ingest_alert(self.device_id, payload)
            return {"scenario": name, "event_id": eid, "first": first["duplicate"], "second_deduped": dup["duplicate"], "message": "已演示地下室弱网重试队列补发 + 相同 event_id 自动幂等去重！"}

        if name == "missed_checkin":
            eid, seq = self._next_id("miss")
            res = self.store.ingest_alert(
                self.device_id,
                {
                    "kind": "beacon_alert",
                    "event_id": eid,
                    "seq": seq,
                    "type": "missed_checkin",
                    "worker_id": wid,
                    "worker_name": wname,
                    "team_name": cfg["team_name"],
                    "site_name": cfg["site_name"],
                    "ts": now,
                    "voltage_v": 3.78,
                    "battery_pct": 56,
                    "rsrp": -98,
                    "sinr": 7.0,
                    "lat": self.base_lat,
                    "lon": self.base_lon,
                    "loc_source": "gnss_cached",
                    "location_age_s": 310,
                    "missed_after_s": cfg.get("checkin_interval_s", 900),
                },
            )
            return {"scenario": name, "event_id": eid, "message": "已触发孤岗工人超时未签到（Missed Check-in）失联告警！", "result": res}

        if name == "low_battery":
            eid, seq = self._next_id("batt")
            res = self.store.ingest_alert(
                self.device_id,
                {
                    "kind": "beacon_alert",
                    "event_id": eid,
                    "seq": seq,
                    "type": "low_battery",
                    "worker_id": wid,
                    "worker_name": wname,
                    "team_name": cfg["team_name"],
                    "site_name": cfg["site_name"],
                    "ts": now,
                    "voltage_v": 3.38,
                    "battery_pct": 6,
                    "rsrp": -89,
                    "sinr": 13.0,
                    "lat": self.base_lat,
                    "lon": self.base_lon,
                    "loc_source": "gnss",
                    "location_age_s": 5,
                    "threshold_v": cfg.get("low_batt_v", 3.45),
                },
            )
            return {"scenario": name, "event_id": eid, "message": "已触发信标低电量预警（3.38V / 6%）！", "result": res}

        if name == "voice_escalation":
            contacts = cfg.get("contacts") or [{"name": "张队长(调度)", "phone": "13800138001"}]
            for idx, c in enumerate(contacts[:2]):
                self.store.ingest_heartbeat(
                    self.device_id,
                    {
                        "kind": "beacon_heartbeat",
                        "type": "voice_escalation",
                        "worker_id": wid,
                        "worker_name": wname,
                        "ts": now + idx,
                        "voice_event": {
                            "action": "dial" if idx == 0 else "connected",
                            "idx": idx,
                            "name": c["name"],
                            "phone": c["phone"],
                            "ok": True,
                            "err": None,
                        },
                    },
                )
            return {"scenario": name, "message": "已演示：告警超时未 ACK，自动按紧急联系人列表轮询发起 VoLTE 语音外呼！"}

        if name == "reset":
            self.store.reset_all()
            self.ensure_demo_beacon()
            return {"scenario": name, "message": "已清空历史记录并初始化示范孤岗信标！"}

        return {"error": f"unknown scenario: {name}"}


def make_handler(store, bridge, director, public_url=""):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_HEAD(self):
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html", "/sos_beacon.html"):
                if not os.path.isfile(WEB_HTML_PATH):
                    self.send_error(404)
                    return
                size = os.path.getsize(WEB_HTML_PATH)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(size))
                self.end_headers()
                return
            self.send_response(200 if parsed.path == "/api/health" else 404)
            self.end_headers()

        def _send_json(self, obj, code=200):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self):
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                self._send_json({"ok": False, "error": "Content-Type must be application/json"}, code=415)
                return None
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
            except ValueError:
                self._send_json({"ok": False, "error": "invalid Content-Length"}, code=400)
                return None
            if length < 0 or length > 65536:
                self._send_json({"ok": False, "error": "request body too large"}, code=413)
                return None
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                val = json.loads(raw.decode("utf-8") or "{}")
            except Exception as e:
                self._send_json({"ok": False, "error": f"invalid json: {e}"}, code=400)
                return None
            if not isinstance(val, dict):
                self._send_json({"ok": False, "error": "JSON object required"}, code=400)
                return None
            return val

        def do_OPTIONS(self):
            self.send_response(405)
            self.send_header("Allow", "GET, HEAD, POST")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path in ("/", "/index.html", "/sos_beacon.html"):
                if not os.path.isfile(WEB_HTML_PATH):
                    self.send_error(404, "web/sos_beacon.html not found")
                    return
                with open(WEB_HTML_PATH, "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/api/health":
                ov = store.get_overview()
                self._send_json({
                    "ok": True,
                    "service": "quectel-sos-beacon",
                    "public_url": public_url or None,
                    "mqtt_connected": bool(bridge.mqtt_status.get("connected")),
                    "mqtt": bridge.mqtt_status,
                    "topic_prefix": bridge.topic_prefix,
                    "stats": ov["stats"],
                    "server_ts": ov["server_ts"],
                })
                return

            if path == "/api/overview":
                ov = store.get_overview()
                ov["mqtt"] = bridge.mqtt_status
                ov["broker"] = f"{bridge.broker}:{bridge.port}"
                ov["topic_prefix"] = bridge.topic_prefix
                ov["public_url"] = public_url or None
                self._send_json(ov)
                return

            if path == "/api/alerts":
                dev = qs.get("device_id", [None])[0]
                status = qs.get("status", [None])[0]
                limit = int(qs.get("limit", [50])[0])
                self._send_json({"alerts": store.list_alerts(device_id=dev, status=status, limit=limit)})
                return

            if path == "/api/timeline":
                dev = qs.get("device_id", [None])[0]
                limit = int(qs.get("limit", [80])[0])
                self._send_json({"timeline": store.list_timeline(device_id=dev, limit=limit)})
                return

            self._send_json({"error": "not found"}, code=404)

        def do_POST(self):
            parsed = urlparse(self.path)
            path = parsed.path
            body = self._read_json()
            if body is None:
                return

            if path == "/api/alerts/ack":
                dev = body.get("device_id")
                eid = body.get("event_id")
                op = body.get("operator", "值班调度员")
                note = body.get("note", "")
                if not dev or not eid:
                    self._send_json({"error": "device_id and event_id required"}, code=400)
                    return
                alert = store.ack_alert(dev, eid, operator=op, note=note)
                if alert is None:
                    self._send_json({"error": "alert not found"}, code=404)
                    return
                delivered = bridge.send_command(dev, {"cmd": "ack_alert", "event_id": eid, "operator": op})
                self._send_json({"ok": True, "mqtt_delivered": delivered, "alert": alert})
                return

            if path == "/api/alerts/resolve":
                dev = body.get("device_id")
                eid = body.get("event_id")
                op = body.get("operator", "值班调度员")
                note = body.get("note", "")
                if not dev or not eid:
                    self._send_json({"error": "device_id and event_id required"}, code=400)
                    return
                alert = store.resolve_alert(dev, eid, operator=op, note=note)
                if alert is None:
                    self._send_json({"error": "alert not found"}, code=404)
                    return
                delivered = bridge.send_command(dev, {"cmd": "resolve_alert", "event_id": eid, "operator": op})
                self._send_json({"ok": True, "mqtt_delivered": delivered, "alert": alert})
                return

            if path == "/api/config":
                dev = body.get("device_id")
                cfg_patch = body.get("config")
                if not dev or not isinstance(cfg_patch, dict):
                    self._send_json({"error": "device_id and config dict required"}, code=400)
                    return
                delivered = bridge.send_command(dev, {"cmd": "update_config", "config": cfg_patch})
                self._send_json({"ok": True, "mqtt_delivered": delivered})
                return

            if path == "/api/command":
                dev = body.get("device_id")
                cmd = body.get("command")
                if not dev or not isinstance(cmd, dict):
                    self._send_json({"error": "device_id and command dict required"}, code=400)
                    return
                delivered = bridge.send_command(dev, cmd)
                self._send_json({"ok": True, "mqtt_delivered": delivered})
                return

            if path == "/api/ingest/alert":
                dev = body.get("device_id") or sos_config.DEVICE_ID
                res = store.ingest_alert(dev, body)
                self._send_json({"ok": True, **res})
                return

            if path == "/api/ingest/location":
                dev = body.get("device_id") or sos_config.DEVICE_ID
                res = store.ingest_location(dev, body)
                self._send_json({"ok": True, **res})
                return

            if path.startswith("/api/demo/"):
                scenario = path.split("/api/demo/", 1)[1].strip("/")
                res = director.run_scenario(scenario)
                self._send_json({"ok": "error" not in res, **res}, code=400 if "error" in res else 200)
                return

            self._send_json({"error": "not found"}, code=404)

    return Handler


def create_server(
    host="127.0.0.1",
    port=8091,
    db_path=None,
    broker="broker.emqx.io",
    mqtt_port=1883,
    topic_prefix="uniknect/sos_beacon",
    enable_mqtt=True,
    seed_demo=False,
    extra_brokers=None,
    public_url="",
):
    if db_path is None:
        db_path = os.path.join(SERVER_DIR, "sos_beacon.db")
    store = SOSDispatchStore(db_path=db_path)
    bridge = SOSDispatchBridge(
        store=store,
        broker=broker,
        port=mqtt_port,
        topic_prefix=topic_prefix,
        enable_mqtt=enable_mqtt,
        extra_brokers=extra_brokers,
    )
    director = SOSDemoDirector(store=store)
    if seed_demo and not store.list_beacons():
        director.ensure_demo_beacon()
    bridge.start()
    httpd = ThreadingHTTPServer((host, int(port)), make_handler(store, bridge, director, public_url=public_url))
    return httpd, store, bridge, director


def main():
    parser = argparse.ArgumentParser(description="UniKnect Lone Worker SOS / Fall Detection Dispatch Server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8091)
    parser.add_argument("--db", default=os.path.join(SERVER_DIR, "sos_beacon.db"))
    parser.add_argument("--broker", default="broker.emqx.io")
    parser.add_argument("--mqtt-port", type=int, default=1883)
    parser.add_argument("--extra-broker", action="append", default=[], help="Additional MQTT broker host:port to bridge simultaneously")
    parser.add_argument("--topic-prefix", default="uniknect/sos_beacon")
    parser.add_argument("--public-url", default="", help="Public HTTPS URL exposed via reverse proxy")
    parser.add_argument("--no-mqtt", action="store_true", help="Disable outbound MQTT connection (HTTP + Demo only)")
    parser.add_argument("--seed-demo", action="store_true", help="Seed a demo beacon on empty DB")
    args = parser.parse_args()

    httpd, store, bridge, director = create_server(
        host=args.host,
        port=args.port,
        db_path=args.db,
        broker=args.broker,
        mqtt_port=args.mqtt_port,
        topic_prefix=args.topic_prefix,
        enable_mqtt=not args.no_mqtt,
        seed_demo=args.seed_demo,
        extra_brokers=args.extra_broker,
        public_url=args.public_url,
    )
    print(f"[SOS-SERVER] Dashboard listening on http://{args.host}:{args.port}/")
    if args.public_url:
        print(f"[SOS-SERVER] Public URL: {args.public_url}")
    print(f"[SOS-SERVER] MQTT={args.broker}:{args.mqtt_port} extra={args.extra_broker} prefix={args.topic_prefix} enabled={not args.no_mqtt}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[SOS-SERVER] Shutting down...")
    finally:
        director.stop()
        bridge.stop()
        httpd.server_close()
        store.close()


if __name__ == "__main__":
    main()
