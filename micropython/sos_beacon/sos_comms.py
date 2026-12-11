# sos_comms.py - 非阻塞 GNSS/LBS 定位融合 + 蜂窝 MQTT/SMS/Voice 多通道告警与升级调度

import json
import sos_clock
import sos_geo


class LocationTracker:
    """
    遵循 Blues 孤岗信标核心理念的「先缓存后补发」非阻塞双模定位器：
    - 维护最近一次有效位置缓存（持久化至 SD/UFS），随时毫秒级提供带 `location_age_s` 的快照；
    - 告警发生后开启 `followup_timeout_s` 非阻塞 GNSS 搜星追踪窗口，拿到新鲜 GNSS 锁定时立刻回调补发 `beacon_location`；
    - 室内无 GNSS 时自动尝试 EC200U `quectel.LBS` 基站定位兜底，显著缩短室内定位空白；
    - 全自动完成 WGS-84 -> GCJ-02 纠偏并生成高德地图直达链接。
    """

    def __init__(self, storage, enable_gnss=True, enable_lbs=True, gnss_cls=None, lbs_cls=None):
        self.storage = storage
        self.enable_gnss = bool(enable_gnss)
        self.enable_lbs = bool(enable_lbs)
        self._gnss_cls = gnss_cls
        self._lbs_cls = lbs_cls
        self._gnss = None
        self.gnss_started = False

        self.cached = storage.load_last_location() or None
        self.followup_active = False
        self.followup_event_id = None
        self.followup_deadline_ms = 0
        self.followup_sent_gnss = False
        self._last_poll_ms = 0
        self._lbs_tried_for_alert = False

    def start(self):
        if not self.enable_gnss:
            return False
        try:
            if self._gnss_cls is None:
                from quectel import GNSS
                self._gnss_cls = GNSS
            self._gnss = self._gnss_cls()
            self.gnss_started = bool(self._gnss.start())
            return self.gnss_started
        except Exception as e:
            print("[LOC] GNSS start skip:", e)
            self.gnss_started = False
            return False

    def stop(self):
        if self._gnss is not None and self.gnss_started:
            try:
                self._gnss.stop()
            except Exception:
                pass
        self.gnss_started = False

    def update_fix(self, lat, lon, source="gnss", fix_mode="3D", satellites=0, hdop=None, altitude=None, ts=None):
        if lat is None or lon is None:
            return None
        now_ts = sos_clock.unix_now() if ts is None else int(ts)
        gcj_lat, gcj_lon = sos_geo.wgs84_to_gcj02(lat, lon)
        rec = {
            "lat": round(float(lat), 6),
            "lon": round(float(lon), 6),
            "gcj_lat": gcj_lat,
            "gcj_lon": gcj_lon,
            "amap_url": sos_geo.build_amap_url(lat, lon, label="SOS"),
            "source": str(source),
            "fix_mode": str(fix_mode),
            "satellites": int(satellites or 0),
            "hdop": round(float(hdop), 2) if hdop is not None else None,
            "altitude": round(float(altitude), 1) if altitude is not None else None,
            "ts": now_ts,
        }
        self.cached = rec
        self.storage.save_last_location(rec)
        return rec

    def get_snapshot(self, now_ts=None, fallback_lat=None, fallback_lon=None):
        """零阻塞返回当前可用定位快照及 location_age_s（位置年龄，秒）。"""
        ts = sos_clock.unix_now() if now_ts is None else int(now_ts)
        if self.cached and self.cached.get("lat") is not None and self.cached.get("lon") is not None:
            age = max(0, ts - int(self.cached.get("ts", ts)))
            src = self.cached.get("source", "gnss")
            eff_src = src if age <= 15 else (src + "_cached" if not src.endswith("_cached") else src)
            out = dict(self.cached)
            out["location_age_s"] = age
            out["loc_source"] = eff_src
            return out
        if fallback_lat is not None and fallback_lon is not None:
            gcj_lat, gcj_lon = sos_geo.wgs84_to_gcj02(fallback_lat, fallback_lon)
            return {
                "lat": round(float(fallback_lat), 6),
                "lon": round(float(fallback_lon), 6),
                "gcj_lat": gcj_lat,
                "gcj_lon": gcj_lon,
                "amap_url": sos_geo.build_amap_url(fallback_lat, fallback_lon, label="SOS"),
                "source": "site_fallback",
                "loc_source": "site_fallback",
                "fix_mode": "REF",
                "satellites": 0,
                "hdop": None,
                "altitude": None,
                "ts": ts,
                "location_age_s": None,
            }
        return {
            "lat": None,
            "lon": None,
            "gcj_lat": None,
            "gcj_lon": None,
            "amap_url": "",
            "source": "none",
            "loc_source": "locating",
            "fix_mode": "NONE",
            "satellites": 0,
            "hdop": None,
            "altitude": None,
            "ts": None,
            "location_age_s": None,
        }

    def poll_gnss_once(self):
        """单次非阻塞读取 GNSS 定位；成功刷新缓存并返回定位字典，未锁定返回 None。"""
        if not self.enable_gnss or self._gnss is None or not self.gnss_started:
            return None
        try:
            loc = self._gnss.get_location()
        except Exception:
            return None
        if not loc or loc.get("latitude") is None or loc.get("longitude") is None:
            return None
        lat = float(loc["latitude"])
        lon = float(loc["longitude"])
        if abs(lat) < 0.001 and abs(lon) < 0.001:
            return None
        # 若 GNSS 带有效时间且时钟未校时，自动同步 RTC
        dt = sos_geo.parse_gnss_datetime(loc.get("date", ""), loc.get("utc_time", ""))
        if dt is not None and not sos_clock.is_clock_valid():
            sos_clock.set_rtc_tuple(dt)
        return self.update_fix(
            lat=lat,
            lon=lon,
            source="gnss",
            fix_mode=loc.get("fix_mode", "3D"),
            satellites=loc.get("satellites", 0),
            hdop=loc.get("hdop"),
            altitude=loc.get("altitude"),
        )

    def poll_lbs_once(self, timeout_ms=8000):
        """室内无 GNSS 锁定时尝试 EC200U 基站 LBS 辅助定位。"""
        if not self.enable_lbs:
            return None
        lbs = None
        try:
            if self._lbs_cls is None:
                from quectel import LBS
                self._lbs_cls = LBS
            lbs = self._lbs_cls()
            loc = lbs.get_location(int(timeout_ms))
            if loc and loc.get("latitude") is not None and loc.get("longitude") is not None:
                return self.update_fix(
                    lat=float(loc["latitude"]),
                    lon=float(loc["longitude"]),
                    source="lbs",
                    fix_mode="LBS",
                    satellites=0,
                )
        except Exception as e:
            print("[LOC] LBS skip:", e)
        finally:
            if lbs is not None:
                try:
                    lbs.deinit()
                except Exception:
                    pass
        return None

    def begin_followup(self, alert_event_id, timeout_s=90, now_ms=None):
        if now_ms is None:
            now_ms = sos_clock.ticks_ms()
        self.followup_active = True
        self.followup_event_id = alert_event_id
        self.followup_deadline_ms = now_ms + int(timeout_s) * 1000
        self.followup_sent_gnss = False
        self._lbs_tried_for_alert = False
        self._last_poll_ms = 0
        if self.enable_gnss and not self.gnss_started:
            self.start()

    def step_followup(self, now_ms=None, poll_interval_ms=2000, allow_lbs=True):
        """
        在主循环中以非阻塞步进方式追踪告警后的新鲜定位：
        返回 (alert_event_id, loc_snapshot) 表示需要立即补发 beacon_location，否则返回 None。
        """
        if not self.followup_active:
            return None
        if now_ms is None:
            now_ms = sos_clock.ticks_ms()
        if sos_clock.ticks_diff(now_ms, self.followup_deadline_ms) >= 0:
            self.followup_active = False
            return None
        if self._last_poll_ms and sos_clock.ticks_diff(now_ms, self._last_poll_ms) < poll_interval_ms:
            return None
        self._last_poll_ms = now_ms

        gnss_rec = self.poll_gnss_once()
        if gnss_rec is not None:
            self.followup_sent_gnss = True
            self.followup_active = False
            snap = self.get_snapshot()
            return self.followup_event_id, snap

        # 若搜星超过前 6 秒仍无 GNSS 且尚无近期缓存，尝试一次 LBS 基站补位缩短定位空白
        if allow_lbs and self.enable_lbs and not self._lbs_tried_for_alert:
            snap = self.get_snapshot()
            age = snap.get("location_age_s")
            if snap.get("lat") is None or (age is not None and age > 120):
                self._lbs_tried_for_alert = True
                lbs_rec = self.poll_lbs_once(timeout_ms=6000)
                if lbs_rec is not None:
                    return self.followup_event_id, self.get_snapshot()
        return None


class AlertEscalator:
    """
    SMS 短信兜底与 Voice 多联系人轮询外呼升级引擎：
    - 收到紧急告警时按策略发送含高德地图坐标链接的 SMS；
    - 开启语音升级且告警在 `voice_escalation_delay_s` 内未获调度台 ACK，则依次轮询拨打紧急联系人；
    - 一旦收到调度台 ACK 或任一联系人接通（STATE_CONNECT），立即终止后续轮询！
    """

    def __init__(self, sms_cls=None, voice_cls=None):
        self._sms_cls = sms_cls
        self._voice_cls = voice_cls
        self._voice = None
        self._voice_inited = False
        self.active_alert_id = None
        self.pending_contacts = []
        self.current_idx = -1
        self.escalation_start_ms = 0
        self.dial_started_ms = 0
        self.ring_timeout_ms = 25000
        self.escalation_delay_ms = 30000
        self.call_state = "IDLE"
        self.call_connected = False
        self.sms_history = []
        self.voice_history = []

    def format_sms_text(self, alert_payload):
        etype = str(alert_payload.get("type", "panic")).upper()
        worker_id = alert_payload.get("worker_id", "WORKER")
        worker_name = alert_payload.get("worker_name", "")
        volt = alert_payload.get("voltage_v")
        v_str = "%.2fV" % float(volt) if volt is not None else "--V"
        url = alert_payload.get("amap_url") or ""
        if url:
            loc_part = url
        elif alert_payload.get("lat") is not None and alert_payload.get("lon") is not None:
            loc_part = "%.5f,%.5f" % (alert_payload["lat"], alert_payload["lon"])
        else:
            loc_part = "Locating..."
        who = ("%s(%s)" % (worker_name, worker_id)) if worker_name else worker_id
        return "[SOS-%s] %s Batt:%s %s" % (etype, who, v_str, loc_part)

    def send_sms_alerts(self, contacts, alert_payload):
        """向启用 sms 的紧急联系人发送含坐标链接的短信，返回发送结果列表。"""
        targets = [c for c in (contacts or []) if c.get("sms", True) and c.get("phone")]
        if not targets:
            return []
        msg = self.format_sms_text(alert_payload)
        results = []
        sms_obj = None
        try:
            if self._sms_cls is None:
                from quectel import SMS
                self._sms_cls = SMS
            sms_obj = self._sms_cls()
        except Exception as e:
            print("[SMS] init skip:", e)
            sms_obj = None

        for c in targets:
            phone = str(c["phone"]).strip()
            ok = False
            err = None
            if sms_obj is not None:
                try:
                    ok = bool(sms_obj.send(phone, msg))
                except Exception as e:
                    err = str(e)
            else:
                err = "sms_unavailable"
            rec = {
                "event_id": alert_payload.get("event_id"),
                "name": c.get("name", ""),
                "phone": phone,
                "text": msg,
                "ok": ok,
                "err": err,
                "ts": sos_clock.unix_now(),
            }
            self.sms_history.append(rec)
            if len(self.sms_history) > 20:
                self.sms_history.pop(0)
            results.append(rec)

        if sms_obj is not None:
            try:
                sms_obj.deinit()
            except Exception:
                pass
        return results

    def arm_voice_escalation(self, alert_event_id, contacts, delay_s=30, ring_timeout_s=25, now_ms=None):
        if now_ms is None:
            now_ms = sos_clock.ticks_ms()
        voice_targets = [c for c in (contacts or []) if c.get("voice", True) and c.get("phone")]
        if not voice_targets:
            self.cancel_escalation("no_voice_contacts")
            return False
        self.active_alert_id = alert_event_id
        self.pending_contacts = voice_targets
        self.current_idx = -1
        self.escalation_start_ms = now_ms
        self.escalation_delay_ms = max(0, int(delay_s) * 1000)
        self.ring_timeout_ms = max(5000, int(ring_timeout_s) * 1000)
        self.call_state = "ARMED"
        self.call_connected = False
        return True

    def cancel_escalation(self, reason="acked"):
        if self._voice is not None and self.call_state in ("DIALING", "ALERTING", "CONNECT"):
            try:
                self._voice.hangup()
            except Exception:
                pass
        self.active_alert_id = None
        self.pending_contacts = []
        self.current_idx = -1
        self.call_state = "IDLE"
        if reason:
            self.voice_history.append({"action": "cancel", "reason": reason, "ts": sos_clock.unix_now()})
            if len(self.voice_history) > 20:
                self.voice_history.pop(0)

    def _on_voice_cb(self, call_id, direction, state, number):
        st_connect = getattr(self._voice_cls, "STATE_CONNECT", 3)
        st_end = getattr(self._voice_cls, "STATE_END", 6)
        st_alerting = getattr(self._voice_cls, "STATE_ALERTING", 7)
        if state == st_connect:
            self.call_state = "CONNECT"
            self.call_connected = True
            self.voice_history.append({"action": "connected", "phone": number, "ts": sos_clock.unix_now()})
        elif state == st_alerting:
            self.call_state = "ALERTING"
        elif state == st_end:
            self.call_state = "ENDED"

    def _dial_next(self, now_ms):
        self.current_idx += 1
        if self.current_idx >= len(self.pending_contacts):
            self.call_state = "EXHAUSTED"
            self.active_alert_id = None
            return {"action": "exhausted"}
        target = self.pending_contacts[self.current_idx]
        phone = str(target["phone"]).strip()
        ok = False
        err = None
        try:
            if not self._voice_inited:
                if self._voice_cls is None:
                    from quectel import Voice
                    self._voice_cls = Voice
                self._voice = self._voice_cls()
                self._voice.init(self._on_voice_cb)
                self._voice_inited = True
            ok = bool(self._voice.dial(phone))
        except Exception as e:
            err = str(e)
        self.dial_started_ms = now_ms
        self.call_state = "DIALING" if ok else "ENDED"
        rec = {
            "action": "dial",
            "event_id": self.active_alert_id,
            "idx": self.current_idx,
            "name": target.get("name", ""),
            "phone": phone,
            "ok": ok,
            "err": err,
            "ts": sos_clock.unix_now(),
        }
        self.voice_history.append(rec)
        if len(self.voice_history) > 20:
            self.voice_history.pop(0)
        return rec

    def poll(self, now_ms=None):
        """在主循环中推进多联系人语音轮询，返回最新语音事件或 None。"""
        if not self.active_alert_id or not self.pending_contacts:
            return None
        if now_ms is None:
            now_ms = sos_clock.ticks_ms()

        if self.call_state == "ARMED":
            if sos_clock.ticks_diff(now_ms, self.escalation_start_ms) >= self.escalation_delay_ms:
                return self._dial_next(now_ms)
            return None

        if self.call_state == "CONNECT":
            # 已接通，停止继续轮询其他人
            self.active_alert_id = None
            return None

        if self.call_state in ("DIALING", "ALERTING"):
            if sos_clock.ticks_diff(now_ms, self.dial_started_ms) >= self.ring_timeout_ms:
                if self._voice is not None:
                    try:
                        self._voice.hangup()
                    except Exception:
                        pass
                return self._dial_next(now_ms)
            return None

        if self.call_state == "ENDED":
            if self.call_connected:
                self.active_alert_id = None
                return None
            return self._dial_next(now_ms)

        return None

    def deinit(self):
        self.cancel_escalation(reason=None)
        if self._voice is not None and self._voice_inited:
            try:
                self._voice.deinit()
            except Exception:
                pass
        self._voice_inited = False


class CellularMQTTLink:
    """封装 EC200U Network + umqtt.robust，支持主题分路、下行命令订阅与强健 IP 校验。"""

    def __init__(self, device_id, broker, port=1883, topic_prefix="uniknect/sos_beacon", user=None, password=None, keepalive=45, net_cls=None, mqtt_cls=None):
        self.device_id = device_id
        self.broker = broker
        self.port = int(port)
        self.topic_prefix = topic_prefix.rstrip("/")
        self.user = user
        self.password = password
        self.keepalive = int(keepalive)
        self._net_cls = net_cls
        self._mqtt_cls = mqtt_cls

        self.net = None
        self.mqtt = None
        self.net_online = False
        self.mqtt_online = False
        self.sim_offline = False
        self.on_command = None
        self.last_rsrp = None
        self.last_sinr = None
        self.last_ip = None

    def topic(self, kind):
        return "%s/%s/%s" % (self.topic_prefix, self.device_id, kind)

    def init_network(self):
        try:
            if self._net_cls is None:
                from quectel import Network
                self._net_cls = Network
            self.net = self._net_cls()
            self.net.init()
            if self.net.query_usim():
                self.net.attach()
        except Exception as e:
            print("[NET] init warn:", e)
        return self.check_net_ip()

    def check_net_ip(self):
        if self.sim_offline:
            self.net_online = False
            return False
        if self.net is None:
            self.net_online = False
            return False
        try:
            if not self.net.is_connected():
                self.net_online = False
                return False
            ip = self.net.get_ip()
            self.last_ip = ip
            self.net_online = bool(ip and ip not in ("127.0.0.1", "0.0.0.0"))
            return self.net_online
        except Exception:
            self.net_online = False
            return False

    def read_rf_metrics(self):
        if self.net is None or self.sim_offline:
            return self.last_rsrp, self.last_sinr
        try:
            if hasattr(self.net, "get_signal"):
                sig = self.net.get_signal()
                if sig and len(sig) >= 2:
                    rsrp, sinr_raw = sig[0], sig[1]
                    if rsrp is not None:
                        self.last_rsrp = rsrp
                    if sinr_raw is not None:
                        self.last_sinr = sos_geo.sinr_raw_to_db(sinr_raw)
            elif hasattr(self.net, "get_signal_strength"):
                sig = self.net.get_signal_strength()
                if isinstance(sig, dict):
                    self.last_rsrp = sig.get("rsrp", self.last_rsrp)
                    sinr_raw = sig.get("sinr")
                    if sinr_raw is not None:
                        self.last_sinr = sos_geo.sinr_raw_to_db(sinr_raw) if sinr_raw > 30 else sinr_raw
        except Exception:
            pass
        return self.last_rsrp, self.last_sinr

    def _on_mqtt_cb(self, topic, msg):
        if self.on_command is None:
            return
        try:
            raw = msg.decode("utf-8") if isinstance(msg, (bytes, bytearray)) else str(msg)
            cmd = json.loads(raw)
            if isinstance(cmd, dict):
                self.on_command(cmd)
        except Exception as e:
            print("[MQTT] bad cmd:", e)

    def ensure_mqtt(self):
        if self.sim_offline:
            self.mqtt_online = False
            return False
        if not self.check_net_ip():
            if self.net is not None:
                try:
                    if self.net.query_usim():
                        self.net.attach()
                except Exception:
                    pass
            if not self.check_net_ip():
                self.mqtt_online = False
                return False

        if self.mqtt is not None and self.mqtt_online:
            return True

        try:
            if self._mqtt_cls is None:
                from umqtt.robust import MQTTClient
                self._mqtt_cls = MQTTClient
            c = self._mqtt_cls(
                client_id=self.device_id + "_sos",
                server=self.broker,
                port=self.port,
                user=self.user,
                password=self.password,
                keepalive=self.keepalive,
            )
            c.set_callback(self._on_mqtt_cb)
            c.connect()
            c.subscribe(self.topic("cmd").encode("utf-8"))
            self.mqtt = c
            self.mqtt_online = True
            return True
        except Exception as e:
            print("[MQTT] connect fail:", e)
            self.mqtt = None
            self.mqtt_online = False
            return False

    def publish_json(self, kind, payload_dict):
        if self.sim_offline or not self.ensure_mqtt():
            return False
        try:
            body = json.dumps(payload_dict).encode("utf-8")
            self.mqtt.publish(self.topic(kind).encode("utf-8"), body, qos=0)
            return True
        except Exception as e:
            print("[MQTT] pub fail:", kind, e)
            self.disconnect_mqtt()
            return False

    def check_messages(self):
        if self.sim_offline or self.mqtt is None or not self.mqtt_online:
            return
        try:
            self.mqtt.check_msg()
        except Exception:
            self.disconnect_mqtt()

    def disconnect_mqtt(self):
        if self.mqtt is not None:
            try:
                self.mqtt.disconnect()
            except Exception:
                pass
        self.mqtt = None
        self.mqtt_online = False

    def deinit(self):
        self.disconnect_mqtt()
        if self.net is not None:
            try:
                self.net.deinit()
            except Exception:
                pass
