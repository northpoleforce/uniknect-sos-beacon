# test_sos_beacon.py - 孤岗工人 SOS / 跌倒信标全链路自动化测试（含真实 TCP MQTT 3.1.1 环回端到端联调）

import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request

import pytest

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SERVER_DIR = os.path.join(ROOT_DIR, "server")
MP_SOS_DIR = os.path.join(ROOT_DIR, "micropython", "sos_beacon")
TOOLS_DIR = os.path.join(ROOT_DIR, "tools")
for p in (SERVER_DIR, MP_SOS_DIR, TOOLS_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import calibrate_fall
import sos_clock
import sos_config
import sos_geo
from mqtt_lite import MQTTLiteClient, decode_publish_body, encode_publish
from sos_beacon_app import SOSBeaconApp
from sos_beacon_engine import SOSDispatchStore
from sos_beacon_server import create_server
from sos_comms import AlertEscalator, LocationTracker
from sos_fall import FallDetector, STATE_COOLDOWN, STATE_IDLE, STATE_PRE_ALERT
from sos_feedback import BeaconFeedback, split_tts_chunks
from sos_sensors import BeaconSensors, DualButtonHandler
from sos_storage import MemoryFileBackend, SOSStorage


def test_frontend_xss_regressions():
    subprocess.run(["node", os.path.join(ROOT_DIR, "tests", "frontend_xss.js")], check=True)


class _MockAudio:
    TTS_END = 2
    TTS_STOP = 3

    def __init__(self):
        self.cb = None
        self.played = []
        self.spk_vol = 4
        self.tts_vol = 80
        self.tts_speed = 50

    def init(self, cb):
        self.cb = cb
        return True

    def set_speaker_volume(self, v):
        self.spk_vol = v

    def tts_set_volume(self, v):
        self.tts_vol = v

    def tts_set_speed(self, v):
        self.tts_speed = v

    def tts_play(self, text):
        self.played.append(text)
        if self.cb:
            self.cb(self.TTS_END)

    def tts_stop(self):
        if self.cb:
            self.cb(self.TTS_STOP)

    def deinit(self):
        pass


class _MockSMS:
    sent = []

    def send(self, phone, text):
        _MockSMS.sent.append((phone, text))
        return True

    def deinit(self):
        pass


class _MockVoice:
    STATE_IDLE = 0
    STATE_CONNECT = 3
    STATE_END = 6
    STATE_ALERTING = 7
    DIR_MO = 0

    def __init__(self):
        self.cb = None
        self.dialed = []
        self.hung_up = 0

    def init(self, cb):
        self.cb = cb

    def dial(self, phone):
        self.dialed.append(phone)
        return True

    def hangup(self):
        self.hung_up += 1

    def deinit(self):
        pass


class _MockLink:
    def __init__(self, device_id="sos_test_01"):
        self.device_id = device_id
        self.net_online = True
        self.mqtt_online = True
        self.sim_offline = False
        self.on_command = None
        self.published = []

    def init_network(self):
        return not self.sim_offline

    def ensure_mqtt(self):
        self.mqtt_online = not self.sim_offline
        return self.mqtt_online

    def read_rf_metrics(self):
        return -89, 13.0

    def publish_json(self, kind, payload_dict):
        if self.sim_offline:
            return False
        self.published.append((kind, dict(payload_dict)))
        return True

    def check_messages(self):
        pass

    def disconnect_mqtt(self):
        self.mqtt_online = False

    def deinit(self):
        pass


class _MockGNSS:
    def __init__(self):
        self.fix = None
        self.started = False

    def start(self):
        self.started = True
        return True

    def stop(self):
        self.started = False

    def get_location(self):
        return self.fix


# ---------- 1. 跌倒算法正负样本与误报取消 ----------
def test_fall_detector_positive_and_negative_scenarios():
    # 先跑全量基准回放（2 正样本 + 3 工地干扰负样本）
    det = FallDetector(cancel_window_ms=0)
    for name, expected, samples in calibrate_fall.generate_benchmark_traces():
        trig, metrics = calibrate_fall.replay_trace(samples, det)
        assert trig is expected, f"Benchmark failed for {name}: expected={expected}, got={trig}"
        if expected:
            assert metrics["freefall_ms"] >= 80
            assert metrics["impact_peak_g"] >= 2.35
            assert metrics["tilt_deg"] >= 35.0
            assert len(metrics["waveform_g"]) >= 6

    # 测试预告警取消窗：先触发 pre_alert，倒计时内取消成功；第二次倒计时耗尽触发 fall_confirmed
    det2 = FallDetector(cancel_window_ms=5000, stillness_ms=1000, cooldown_ms=3000)
    t = 0
    for _ in range(15):
        det2.update(0.0, 0.0, 1.0, t, units_ms2=False); t += 10
    for _ in range(16):
        det2.update(0.05, 0.05, 0.20, t, units_ms2=False); t += 10
    det2.update(0.5, 3.4, 0.6, t, units_ms2=False); t += 10
    got_pre = None
    for _ in range(140):
        evt, m = det2.update(0.05, 0.99, 0.1, t, units_ms2=False); t += 10
        if evt == "pre_alert":
            got_pre = m
            break
    assert got_pre is not None
    assert det2.state == STATE_PRE_ALERT
    cancelled = det2.cancel_pre_alert(t + 1200)
    assert cancelled is not None and cancelled["cancelled_after_ms"] >= 1000
    assert det2.state == STATE_COOLDOWN

    # 过冷却期后再次跌倒且不取消 -> 倒计时耗尽确认跌倒
    t += 6000
    det2.update(0.0, 0.0, 1.0, t, units_ms2=False); t += 10
    assert det2.state == STATE_IDLE
    for _ in range(25):
        det2.update(0.0, 0.0, 1.0, t, units_ms2=False); t += 10
    for _ in range(16):
        det2.update(0.05, 0.05, 0.22, t, units_ms2=False); t += 10
    det2.update(0.6, 3.6, 0.5, t, units_ms2=False); t += 10
    got_pre2 = False
    got_confirm = None
    for _ in range(700):
        evt, m = det2.update(0.04, 0.99, 0.08, t, units_ms2=False); t += 10
        if evt == "pre_alert":
            got_pre2 = True
        elif evt == "fall_confirmed":
            got_confirm = m
            break
    assert got_pre2 and got_confirm is not None
    assert got_confirm["impact_peak_g"] >= 3.5


# ---------- 2. 双路按键长按 SOS 与短按签到 ----------
def test_dual_button_long_press_and_short_press():
    btn = DualButtonHandler(panic_hold_ms=1500, debounce_ms=60)
    # 抖动 < 60ms 忽略
    assert btn.update(True, 100) is None
    assert btn.update(False, 130) is None
    # 短按 200ms -> short_press
    assert btn.update(True, 200) is None
    assert btn.update(True, 300) == "hold_progress"
    assert btn.update(False, 400) == "short_press"
    # 长按 >= 1500ms -> 达到时长瞬间即触发 long_press，松手不再误发 short_press
    assert btn.update(True, 1000) is None
    assert btn.update(True, 2400) == "hold_progress"
    assert btn.update(True, 2500) == "long_press"
    assert btn.update(True, 2800) is None
    assert btn.update(False, 3000) is None


# ---------- 3. WGS-84 -> GCJ-02 纠偏、高德链接、LiPo 电量与 TTS 安全分句 ----------
def test_geo_battery_and_tts_chunking():
    glat, glon = sos_geo.wgs84_to_gcj02(31.2304, 121.4737)
    assert abs(glat - 31.2304) < 0.01 and abs(glon - 121.4737) < 0.01
    assert (glat, glon) != (31.2304, 121.4737)
    url = sos_geo.build_amap_url(31.2304, 121.4737, label="SOS")
    assert url.startswith("https://uri.amap.com/marker?position=") and "&name=SOS" in url
    assert sos_geo.lipo_voltage_to_pct(4.20) == 100
    assert sos_geo.lipo_voltage_to_pct(3.30) == 0
    assert 40 <= sos_geo.lipo_voltage_to_pct(3.75) <= 60

    chunks = split_tts_chunks("紧急求救已发出，当前位置正在高精度搜星，调度中心已收到坐标，救援人员正在赶来，请保持原地等待并注意周围环境安全。")
    assert len(chunks) >= 2
    for c in chunks:
        assert len(c) <= 36 and len(c.encode("utf-8")) <= 110


# ---------- 4. 非阻塞先发缓存告警 + 后台补发 GNSS + 弱网重试队列 ----------
def test_non_blocking_alert_gnss_followup_and_offline_queue():
    storage = SOSStorage(backend=MemoryFileBackend(has_sd=True))
    # 写入一条 200 秒前的缓存定位
    storage.save_last_location({
        "lat": 31.2300, "lon": 121.4730,
        "gcj_lat": 31.2281, "gcj_lon": 121.4775,
        "amap_url": sos_geo.build_amap_url(31.2300, 121.4730),
        "source": "lbs", "fix_mode": "LBS", "satellites": 0,
        "ts": sos_clock.unix_now() - 200,
    })
    gnss = _MockGNSS()
    link = _MockLink()
    fb = BeaconFeedback(enable_tts=True, enable_buzzer=False, enable_lcd=False, audio_cls=_MockAudio)
    locator = LocationTracker(storage=storage, enable_gnss=True, enable_lbs=False, gnss_cls=lambda: gnss)
    app = SOSBeaconApp(
        cfg={"device_id": "sos_t1", "worker_id": "W-101", "cancel_window_ms": 0},
        storage=storage, sensors=BeaconSensors(enable_ext_button=False),
        feedback=fb, link=link, locator=locator, escalator=AlertEscalator(),
    )
    app.boot()

    # 触发 panic：此刻 GNSS 尚无锁定，但告警必须毫秒级发出且携带缓存坐标与 location_age_s >= 190
    alert = app.trigger_alert("panic", now_ms=1000)
    assert alert["worker_id"] == "W-101"
    assert alert["lat"] == 31.2300
    assert alert["location_age_s"] >= 190
    assert app.locator.followup_active is True
    assert any(k == "alert" and p["event_id"] == alert["event_id"] for k, p in link.published)

    # 随后模拟 GNSS 3D 锁定，step_slow 应自动补发关联该 alert_event_id 的 beacon_location
    gnss.fix = {"latitude": 31.2318, "longitude": 121.4755, "fix_mode": "3D", "satellites": 12, "hdop": 0.8, "altitude": 14.0}
    app.step_slow(now_ms=4000)
    locs = [p for k, p in link.published if k == "location"]
    assert len(locs) == 1
    assert locs[0]["alert_event_id"] == alert["event_id"]
    assert locs[0]["lat"] == 31.2318 and locs[0]["loc_source"] == "gnss"
    assert app.locator.followup_active is False

    # 测试弱网离线队列持久化 + 复网补发
    link.sim_offline = True
    off_alert = app.trigger_alert("fall", now_ms=8000)
    assert storage.queue_size() == 1
    link.sim_offline = False
    flushed = app.flush_offline_queue()
    assert flushed == 1
    assert storage.queue_size() == 0
    retried = [p for k, p in link.published if k == "alert" and p["event_id"] == off_alert["event_id"]]
    assert len(retried) == 1 and retried[0]["queued_retry"] is True and retried[0]["retry_count"] == 1


# ---------- 5. SMS 短信兜底与 Voice 多联系人轮询升级 + 调度 ACK 中止 ----------
def test_sms_fallback_and_voice_escalation_with_ack():
    _MockSMS.sent.clear()
    mock_voice = _MockVoice()
    storage = SOSStorage(backend=MemoryFileBackend())
    link = _MockLink()
    link.sim_offline = True  # 模拟 MQTT 弱网不通，触发 SMS 兜底！
    fb = BeaconFeedback(enable_tts=True, enable_buzzer=False, enable_lcd=False, audio_cls=_MockAudio)
    esc = AlertEscalator(sms_cls=_MockSMS, voice_cls=lambda: mock_voice)
    contacts = [
        {"name": "调度A", "phone": "13800001111", "sms": True, "voice": True},
        {"name": "家属B", "phone": "13900002222", "sms": True, "voice": True},
    ]
    app = SOSBeaconApp(
        cfg={
            "device_id": "sos_v1",
            "worker_id": "W-202",
            "contacts": contacts,
            "enable_sms_fallback": True,
            "enable_voice_escalation": True,
            "voice_escalation_delay_s": 10,
            "voice_ring_timeout_s": 15,
        },
        storage=storage, sensors=BeaconSensors(enable_ext_button=False),
        feedback=fb, link=link, locator=LocationTracker(storage=storage, enable_gnss=False, enable_lbs=False),
        escalator=esc,
    )
    app.boot()
    alert = app.trigger_alert("panic", now_ms=1000)
    # MQTT 失败自动发两条 SMS 给两位联系人
    assert len(_MockSMS.sent) == 2
    assert _MockSMS.sent[0][0] == "13800001111"
    assert "[SOS-PANIC]" in _MockSMS.sent[0][1]

    # 10 秒未收到 ACK -> 自动拨打第 1 位联系人
    esc.poll(now_ms=11500)
    assert mock_voice.dialed == ["13800001111"]
    # 模拟无人接听挂断 -> 自动轮询第 2 位联系人
    mock_voice.cb(1, _MockVoice.DIR_MO, _MockVoice.STATE_END, "13800001111")
    esc.poll(now_ms=13000)
    assert mock_voice.dialed == ["13800001111", "13900002222"]

    # 此时收到调度中心 ACK -> 立即挂断/中止升级并语音播报安抚
    app.handle_command({"cmd": "ack_alert", "event_id": alert["event_id"], "operator": "李调度"})
    assert app.active_alert_acked is True
    assert esc.call_state == "IDLE"
    assert mock_voice.hung_up >= 1
    assert any("李调度" in s for s in fb.speech_log)


# ---------- 6. 周期心跳未签到、低电量与远程调参 ----------
def test_missed_checkin_low_battery_and_remote_config():
    storage = SOSStorage(backend=MemoryFileBackend())
    link = _MockLink()
    sensors = BeaconSensors(enable_ext_button=False)
    fb = BeaconFeedback(enable_tts=True, enable_buzzer=False, enable_lcd=False, audio_cls=_MockAudio)
    app = SOSBeaconApp(
        cfg={"device_id": "sos_c1", "checkin_interval_s": 60, "checkin_grace_s": 10, "low_batt_v": 3.45},
        storage=storage, sensors=sensors, feedback=fb, link=link,
        locator=LocationTracker(storage=storage, enable_gnss=False, enable_lbs=False),
        escalator=AlertEscalator(),
    )
    app.boot()

    # 模拟超过 60s 未签到
    app.last_checkin_ts = sos_clock.unix_now() - 65
    app._check_checkin(now_ms=2000)
    assert any(k == "alert" and p["type"] == "missed_checkin" for k, p in link.published)

    # USB 供电时 stm32_vbat 内核 3.3V 轨读数 3.28V 不应误触发 1S LiPo 低电告警；跌到 2.90V 才触发
    sensors.read_battery = lambda: (3.28, 96, "stm32_vbat")
    app._check_battery(now_ms=2500)
    assert not any(k == "alert" and p["type"] == "low_battery" for k, p in link.published)
    sensors.read_battery = BeaconSensors.read_battery.__get__(sensors, BeaconSensors)

    # 模拟低电量 3.35V (sim 模式按 low_batt_v=3.45V 触发)
    app.handle_command({"cmd": "simulate_battery", "voltage_v": 3.35})
    assert any(k == "alert" and p["type"] == "low_battery" for k, p in link.published)

    # 远程下发调参（修改 worker_id 与自由落体门限）
    app.handle_command({"cmd": "update_config", "config": {"worker_id": "W-999", "freefall_g": 0.42, "impact_g": 2.8}})
    assert app.cfg["worker_id"] == "W-999"
    assert app.fall.freefall_g == 0.42 and app.fall.impact_g == 2.8
    assert storage.load_config()["worker_id"] == "W-999"


# ---------- 7. SQLite 调度引擎去重、定位跟随与 HTTP REST API ----------
def test_dispatch_store_dedup_followup_and_http_api():
    httpd, store, bridge, director = create_server(host="127.0.0.1", port=0, db_path=":memory:", enable_mqtt=False, seed_demo=True)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{port}"
        # 首页 HTML 正常返回且含合规声明与 /api/health 探活
        html = urllib.request.urlopen(base + "/").read().decode("utf-8")
        assert "非认证生命安全设备" in html
        assert "function apiUrl(" in html
        health = json.loads(urllib.request.urlopen(base + "/api/health").read().decode("utf-8"))
        assert health["ok"] is True and health["service"] == "quectel-sos-beacon"

        # 重复提交相同 event_id 的告警 -> 第二次必须幂等去重
        alert_body = {
            "device_id": "dev_http_1", "event_id": "evt_dup_001", "type": "panic",
            "worker_id": "W-555", "worker_name": "王五", "voltage_v": 3.88, "battery_pct": 75,
            "lat": 31.2301, "lon": 121.4731, "loc_source": "lbs_cached", "location_age_s": 120,
        }
        req1 = urllib.request.Request(base + "/api/ingest/alert", data=json.dumps(alert_body).encode(), headers={"Content-Type": "application/json"}, method="POST")
        r1 = json.loads(urllib.request.urlopen(req1).read().decode())
        req2 = urllib.request.Request(base + "/api/ingest/alert", data=json.dumps(alert_body).encode(), headers={"Content-Type": "application/json"}, method="POST")
        r2 = json.loads(urllib.request.urlopen(req2).read().decode())
        assert r1["duplicate"] is False
        assert r2["duplicate"] is True
        assert r2["alert"]["dup_count"] == 1

        # 补发关联的 beacon_location 精定位 -> 刷新 latest 坐标并计算跃迁距离
        loc_body = {
            "device_id": "dev_http_1", "event_id": "loc_001", "alert_event_id": "evt_dup_001",
            "lat": 31.2315, "lon": 121.4748, "loc_source": "gnss", "fix_mode": "3D", "satellites": 11, "location_age_s": 0,
        }
        req3 = urllib.request.Request(base + "/api/ingest/location", data=json.dumps(loc_body).encode(), headers={"Content-Type": "application/json"}, method="POST")
        r3 = json.loads(urllib.request.urlopen(req3).read().decode())
        assert r3["inserted"] is True and r3["jump_m"] > 100.0

        # ACK -> RESOLVE 生命周期
        req_ack = urllib.request.Request(
            base + "/api/alerts/ack",
            data=json.dumps({"device_id": "dev_http_1", "event_id": "evt_dup_001", "operator": "陈值班"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        rack = json.loads(urllib.request.urlopen(req_ack).read().decode())
        assert rack["alert"]["status"] == "ACKNOWLEDGED"

        req_res = urllib.request.Request(
            base + "/api/alerts/resolve",
            data=json.dumps({"device_id": "dev_http_1", "event_id": "evt_dup_001", "note": "已安全撤离"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        rres = json.loads(urllib.request.urlopen(req_res).read().decode())
        assert rres["alert"]["status"] == "RESOLVED"

        # 验证演播台 fall_waveform 与 offline_retry 场景
        req_d = urllib.request.Request(base + "/api/demo/fall_waveform", data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
        rd = json.loads(urllib.request.urlopen(req_d).read().decode())
        assert rd["ok"] is True and rd["result"]["alert"]["fall_metrics"]["impact_peak_g"] >= 3.0
    finally:
        director.stop()
        httpd.shutdown()
        httpd.server_close()
        store.close()


# ---------- 8. 真实环回 TCP MQTT 3.1.1 Broker 端到端全闭环测试 ----------
class _TinyLoopbackMQTTBroker:
    """纯标准库最小 MQTT 3.1.1 环回 Broker（支持 CONNECT / SUBSCRIBE / PUBLISH / PINGREQ）。"""

    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.sock.listen(8)
        self.stop_evt = threading.Event()
        self.clients = []
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    @staticmethod
    def _match(sub, topic):
        sp = sub.split("/")
        tp = topic.split("/")
        if len(sp) != len(tp):
            return False
        return all(s == "+" or s == t for s, t in zip(sp, tp))

    def _accept_loop(self):
        self.sock.settimeout(0.2)
        while not self.stop_evt.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            entry = {"conn": conn, "subs": []}
            with self._lock:
                self.clients.append(entry)
            threading.Thread(target=self._handle_client, args=(entry,), daemon=True).start()

    def _read_exact(self, conn, n):
        buf = bytearray()
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                return None
            buf += chunk
        return bytes(buf)

    def _handle_client(self, entry):
        conn = entry["conn"]
        try:
            while not self.stop_evt.is_set():
                hdr = self._read_exact(conn, 1)
                if not hdr:
                    break
                ptype = hdr[0] >> 4
                mult, rem = 1, 0
                while True:
                    b = self._read_exact(conn, 1)
                    if not b:
                        return
                    rem += (b[0] & 0x7F) * mult
                    if (b[0] & 0x80) == 0:
                        break
                    mult *= 128
                body = self._read_exact(conn, rem) if rem else b""
                if body is None:
                    break
                if ptype == 1:  # CONNECT
                    conn.sendall(b"\x20\x02\x00\x00")
                elif ptype == 8:  # SUBSCRIBE
                    pid = struct.unpack("!H", body[:2])[0]
                    idx = 2
                    grants = bytearray()
                    while idx < len(body):
                        tlen = struct.unpack("!H", body[idx:idx + 2])[0]
                        tstr = body[idx + 2:idx + 2 + tlen].decode("utf-8")
                        entry["subs"].append(tstr)
                        idx += 2 + tlen + 1
                        grants.append(0)
                    conn.sendall(b"\x90" + bytes([2 + len(grants)]) + struct.pack("!H", pid) + bytes(grants))
                elif ptype == 3:  # PUBLISH
                    topic, payload, _, _ = decode_publish_body(hdr[0], body)
                    pkt = encode_publish(topic, payload, qos=0)
                    with self._lock:
                        targets = list(self.clients)
                    for c in targets:
                        if any(self._match(s, topic) for s in c["subs"]):
                            try:
                                c["conn"].sendall(pkt)
                            except Exception:
                                pass
                elif ptype == 12:  # PINGREQ
                    conn.sendall(b"\xd0\x00")
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def stop(self):
        self.stop_evt.set()
        try:
            self.sock.close()
        except Exception:
            pass


def test_end_to_end_real_loopback_mqtt_broker():
    broker = _TinyLoopbackMQTTBroker()
    httpd, store, bridge, _ = create_server(
        host="127.0.0.1", port=0, db_path=":memory:",
        broker="127.0.0.1", mqtt_port=broker.port, enable_mqtt=True,
    )
    http_port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()

    # 用真实 MQTTLiteClient 包装设备端链路
    dev_id = "sos_e2e_01"
    dev_mqtt = MQTTLiteClient("dev_e2e_cli", "127.0.0.1", broker.port)

    class _RealTCPLink:
        def __init__(self):
            self.net_online = True
            self.mqtt_online = False
            self.sim_offline = False
            self.on_command = None

        def init_network(self):
            dev_mqtt.on_message = lambda topic, payload: self.on_command(json.loads(payload.decode())) if self.on_command else None
            dev_mqtt.start_background([f"uniknect/sos_beacon/{dev_id}/cmd"])
            for _ in range(30):
                if dev_mqtt.connected and bridge.mqtt.connected:
                    break
                time.sleep(0.05)
            self.mqtt_online = dev_mqtt.connected
            return True

        def ensure_mqtt(self):
            self.mqtt_online = dev_mqtt.connected
            return self.mqtt_online

        def read_rf_metrics(self):
            return -86, 15.0

        def publish_json(self, kind, payload):
            return dev_mqtt.publish(f"uniknect/sos_beacon/{dev_id}/{kind}", json.dumps(payload))

        def check_messages(self):
            pass

        def disconnect_mqtt(self):
            pass

        def deinit(self):
            dev_mqtt.stop()

    storage = SOSStorage(backend=MemoryFileBackend(has_sd=True))
    gnss = _MockGNSS()
    fb = BeaconFeedback(enable_tts=True, enable_buzzer=False, enable_lcd=False, audio_cls=_MockAudio)
    app = SOSBeaconApp(
        cfg={"device_id": dev_id, "worker_id": "W-E2E-1", "worker_name": "赵工"},
        storage=storage, sensors=BeaconSensors(enable_ext_button=False),
        feedback=fb, link=_RealTCPLink(),
        locator=LocationTracker(storage=storage, enable_gnss=True, enable_lbs=False, gnss_cls=lambda: gnss),
        escalator=AlertEscalator(),
    )

    try:
        app.boot()
        assert bridge.mqtt.connected and dev_mqtt.connected

        # 1. 信标触发 SOS -> 云端 SQLite 经真实 MQTT 收到告警
        alert = app.trigger_alert("panic", now_ms=1000)
        for _ in range(40):
            if store.list_alerts(device_id=dev_id):
                break
            time.sleep(0.05)
        alerts = store.list_alerts(device_id=dev_id)
        assert len(alerts) == 1 and alerts[0]["event_id"] == alert["event_id"]

        # 2. 信标拿到新鲜 GNSS 3D 定位 -> 经真实 MQTT 补发 beacon_location -> 云端刷新坐标
        gnss.fix = {"latitude": 31.2355, "longitude": 121.4811, "fix_mode": "3D", "satellites": 13, "hdop": 0.7, "altitude": 22.0}
        app.step_slow(now_ms=4000)
        for _ in range(40):
            al = store.list_alerts(device_id=dev_id)[0]
            if al["followup_count"] >= 1:
                break
            time.sleep(0.05)
        al = store.list_alerts(device_id=dev_id)[0]
        assert al["followup_count"] == 1 and al["latest_lat"] == 31.2355

        # 3. 调度台经 HTTP POST /api/alerts/ack -> MQTT -> 信标置位 active_alert_acked 并语音播报
        base = f"http://127.0.0.1:{http_port}"
        req = urllib.request.Request(
            base + "/api/alerts/ack",
            data=json.dumps({"device_id": dev_id, "event_id": alert["event_id"], "operator": "总控中心"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(req).read()
        for _ in range(40):
            if app.active_alert_acked:
                break
            time.sleep(0.05)
        assert app.active_alert_acked is True
        assert any("总控中心" in s for s in fb.speech_log)

        # 4. 调度台经 HTTP POST /api/config -> MQTT -> 信标热更新跌倒阈值与工号
        req_cfg = urllib.request.Request(
            base + "/api/config",
            data=json.dumps({"device_id": dev_id, "config": {"worker_id": "W-E2E-888", "freefall_g": 0.40}}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(req_cfg).read()
        for _ in range(40):
            if app.cfg["worker_id"] == "W-E2E-888":
                break
            time.sleep(0.05)
        assert app.cfg["worker_id"] == "W-E2E-888" and app.fall.freefall_g == 0.40
    finally:
        app.deinit()
        bridge.stop()
        httpd.shutdown()
        httpd.server_close()
        store.close()
        broker.stop()
