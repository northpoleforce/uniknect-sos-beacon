# simulate_sos_beacon.py - 命令行虚拟 SOS 跌倒信标（直接复用设备端 SOSBeaconApp + FallDetector 经真实 MQTT 联调）

import argparse
import json
import os
import sys
import threading
import time

SERVER_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.abspath(os.path.join(SERVER_DIR, ".."))
MP_SOS_DIR = os.path.join(ROOT_DIR, "micropython", "sos_beacon")
for p in (SERVER_DIR, MP_SOS_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from mqtt_lite import MQTTLiteClient
from sos_beacon_app import SOSBeaconApp
from sos_comms import AlertEscalator, LocationTracker
from sos_feedback import BeaconFeedback
from sos_sensors import BeaconSensors
from sos_storage import MemoryFileBackend, SOSStorage


class _SimMQTTLink:
    def __init__(self, device_id, broker, port, topic_prefix):
        self.device_id = device_id
        self.topic_prefix = topic_prefix.rstrip("/")
        self.net_online = True
        self.mqtt_online = False
        self.sim_offline = False
        self.on_command = None
        self.last_rsrp = -87
        self.last_sinr = 13.5
        self.client = MQTTLiteClient(f"{device_id}_sim_{int(time.time())%10000}", broker, port)
        self.client.on_message = self._on_msg
        self.client.on_status = self._on_status

    def _on_status(self, ok, detail):
        self.mqtt_online = bool(ok) and not self.sim_offline
        print(f"[SIM-MQTT] connected={ok} ({detail})")

    def _on_msg(self, topic, payload):
        if self.sim_offline or self.on_command is None:
            return
        try:
            cmd = json.loads(payload.decode("utf-8", errors="replace"))
            if isinstance(cmd, dict):
                print(f"[SIM-CMD] recv: {cmd}")
                self.on_command(cmd)
        except Exception as e:
            print("[SIM-CMD] err:", e)

    def init_network(self):
        self.client.start_background([f"{self.topic_prefix}/{self.device_id}/cmd"])
        time.sleep(0.5)
        return True

    def ensure_mqtt(self):
        if self.sim_offline:
            self.mqtt_online = False
            return False
        self.mqtt_online = bool(self.client.connected)
        return self.mqtt_online

    def read_rf_metrics(self):
        return self.last_rsrp, self.last_sinr

    def publish_json(self, kind, payload_dict):
        if self.sim_offline or not self.client.connected:
            return False
        topic = f"{self.topic_prefix}/{self.device_id}/{kind}"
        return bool(self.client.publish(topic, json.dumps(payload_dict, ensure_ascii=False)))

    def check_messages(self):
        pass

    def disconnect_mqtt(self):
        self.mqtt_online = False

    def deinit(self):
        self.client.stop()


class _FakeGNSS:
    def __init__(self):
        self.ready_after = None
        self.lat = 31.23195
        self.lon = 121.47582

    def start(self):
        return True

    def stop(self):
        pass

    def arm_fix(self, delay_s=3.0):
        self.ready_after = time.monotonic() + delay_s

    def get_location(self):
        if self.ready_after is not None and time.monotonic() >= self.ready_after:
            self.ready_after = None
            return {
                "latitude": self.lat,
                "longitude": self.lon,
                "altitude": 15.2,
                "hdop": 0.9,
                "fix_mode": "3D",
                "satellites": 10,
                "date": "061226",
                "utc_time": "083000.00",
            }
        return None


def main():
    parser = argparse.ArgumentParser(description="Simulated Lone Worker SOS Beacon over real MQTT")
    parser.add_argument("--device-id", default="sos_beacon_sim")
    parser.add_argument("--worker-id", default="W-SIM-001")
    parser.add_argument("--worker-name", default="模拟巡检员")
    parser.add_argument("--broker", default="broker.emqx.io")
    parser.add_argument("--port", type=int, default=1883)
    parser.add_argument("--topic-prefix", default="uniknect/sos_beacon")
    args = parser.parse_args()

    storage = SOSStorage(backend=MemoryFileBackend(has_sd=True))
    # 预置一个 2 分钟前的缓存位置，模拟工地室内/冷启动前状态
    storage.save_last_location({
        "lat": 31.2304,
        "lon": 121.4737,
        "gcj_lat": 31.2285,
        "gcj_lon": 121.4782,
        "amap_url": "https://uri.amap.com/marker?position=121.478200,31.228500&name=SOS",
        "source": "lbs",
        "fix_mode": "LBS",
        "satellites": 0,
        "ts": int(time.time()) - 120,
    })

    fake_gnss = _FakeGNSS()
    link = _SimMQTTLink(args.device_id, args.broker, args.port, args.topic_prefix)
    locator = LocationTracker(storage=storage, enable_gnss=True, enable_lbs=False, gnss_cls=lambda: fake_gnss)
    sensors = BeaconSensors(enable_ext_button=False)
    feedback = BeaconFeedback(enable_tts=False, enable_buzzer=False, enable_lcd=False)
    app = SOSBeaconApp(
        cfg={
            "device_id": args.device_id,
            "worker_id": args.worker_id,
            "worker_name": args.worker_name,
            "cancel_window_ms": 0,
        },
        storage=storage,
        sensors=sensors,
        feedback=feedback,
        link=link,
        locator=locator,
        escalator=AlertEscalator(),
    )
    app.boot()

    stop_evt = threading.Event()

    def _bg_loop():
        while not stop_evt.is_set():
            app.step_slow()
            time.sleep(0.3)

    t = threading.Thread(target=_bg_loop, daemon=True)
    t.start()

    print("\n=== 虚拟孤岗工人 SOS 信标已上线 ===")
    print("命令: panic | fall | checkin | offline | online | lowbatt | state | quit")
    try:
        while True:
            cmd = input("sim> ").strip().lower()
            if cmd in ("quit", "exit", "q"):
                break
            elif cmd == "panic":
                fake_gnss.arm_fix(3.0)
                app.trigger_alert("panic", extra={"trigger_source": "sim_button"})
                print("-> 已发送 panic 告警，3 秒后补发 GNSS 精定位")
            elif cmd == "fall":
                fake_gnss.arm_fix(3.5)
                app.handle_command({"cmd": "test_fall"})
                print("-> 已发送 fall 跌倒告警，3.5 秒后补发 GNSS 精定位")
            elif cmd == "checkin":
                app.perform_checkin(source="sim_button")
                print("-> 已完成安全签到")
            elif cmd == "offline":
                app.handle_command({"cmd": "simulate_offline", "enabled": True})
                print("-> 已切换弱网离线态（告警将落盘队列）")
            elif cmd == "online":
                app.handle_command({"cmd": "simulate_offline", "enabled": False})
                print("-> 已恢复在线并补发离线队列")
            elif cmd == "lowbatt":
                app.handle_command({"cmd": "simulate_battery", "voltage_v": 3.35})
                print("-> 已模拟低电量 3.35V")
            elif cmd == "state":
                app.publish_state(reason="manual")
                print("-> 已上报设备状态")
    except (KeyboardInterrupt, EOFError):
        pass
    finally:
        stop_evt.set()
        app.deinit()


if __name__ == "__main__":
    main()
