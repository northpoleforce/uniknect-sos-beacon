# sos_beacon_app.py - 孤岗工人 SOS / 跌倒信标主控状态机（STM32 + EC200U / CPython 同源可测）

import gc
import time

import sos_clock
import sos_config
import sos_geo
from sos_comms import AlertEscalator, CellularMQTTLink, LocationTracker
from sos_fall import FallDetector, STATE_PRE_ALERT
from sos_feedback import BeaconFeedback
from sos_sensors import BeaconSensors
from sos_storage import SOSStorage


def _sleep_ms(ms):
    if hasattr(time, "sleep_ms"):
        time.sleep_ms(int(ms))
    else:
        time.sleep(float(ms) / 1000.0)


class SOSBeaconApp:
    """
    孤岗工人 SOS / 跌倒信标核心引擎：
    1) 100Hz 高速采样 LIS2DH12TR 执行两级跌倒判定（自由落体 -> 撞击峰值 -> 姿态变化 -> 静止窗 -> 取消窗）；
    2) 双路 SOS 按键长按 >= 1.5s 触发人工 panic；短按日常签到或在跌倒倒计时期间取消误报；
    3) 告警确认后毫秒级发送 `beacon_alert`（带缓存/基站定位、location_age_s、worker_id、voltage_v、event_id），绝不阻塞等 GNSS；
    4) 同步开启非阻塞 GNSS/LBS 追踪窗口，锁定新鲜坐标后立刻补发 `beacon_location` 跟随事件；
    5) 弱网/断网时将告警持久化至 SD/UFS 队列并指数退避重试，同时触发 SMS 短信兜底与可选多联系人语音外呼升级；
    6) 支持周期心跳签到（missed_checkin）、低电量上报（low_battery）以及云端 MQTT 远程调参/ACK 确认。
    """

    def __init__(
        self,
        cfg=None,
        storage=None,
        sensors=None,
        feedback=None,
        link=None,
        locator=None,
        escalator=None,
    ):
        self.storage = storage if storage is not None else SOSStorage(max_queue_items=sos_config.OFFLINE_QUEUE_MAX_ITEMS)
        base_cfg = sos_config.build_default_config()
        saved_cfg = self.storage.load_config()
        if saved_cfg:
            base_cfg = sos_config.merge_config(base_cfg, saved_cfg)
        if cfg:
            base_cfg = sos_config.merge_config(base_cfg, cfg)
        self.cfg = base_cfg

        self.seq = self.storage.load_seq()
        self.sensors = sensors if sensors is not None else BeaconSensors(
            panic_hold_ms=self.cfg["panic_hold_ms"],
            debounce_ms=sos_config.BTN_DEBOUNCE_MS,
            enable_ext_button=sos_config.ENABLE_EXT_SOS_BUTTON,
            ext_button_pin=sos_config.EXT_SOS_PIN,
            batt_adc_pin=sos_config.BATT_ADC_PIN,
            batt_divider_ratio=sos_config.BATT_DIVIDER_RATIO,
        )
        self.feedback = feedback if feedback is not None else BeaconFeedback(
            enable_tts=self.cfg["enable_tts_feedback"],
            speaker_vol=self.cfg["tts_speaker_vol"],
            tts_vol=self.cfg["tts_vol"],
            tts_speed=self.cfg["tts_speed"],
            enable_buzzer=sos_config.ENABLE_BUZZER,
            buzzer_pin=sos_config.BUZZER_PIN,
            enable_lcd=sos_config.ENABLE_LCD,
        )
        self.link = link if link is not None else CellularMQTTLink(
            device_id=self.cfg["device_id"],
            broker=self.cfg["mqtt_broker"],
            port=self.cfg["mqtt_port"],
            topic_prefix=self.cfg["topic_prefix"],
            user=sos_config.MQTT_USER,
            password=sos_config.MQTT_PASSWORD,
            keepalive=sos_config.MQTT_KEEPALIVE,
        )
        self.link.on_command = self.handle_command

        self.locator = locator if locator is not None else LocationTracker(
            storage=self.storage,
            enable_gnss=self.cfg["enable_gnss"],
            enable_lbs=self.cfg["enable_lbs_fallback"],
        )
        self.escalator = escalator if escalator is not None else AlertEscalator()
        self.fall = FallDetector(
            freefall_g=self.cfg["freefall_g"],
            freefall_min_ms=self.cfg["freefall_min_ms"],
            impact_g=self.cfg["impact_g"],
            impact_window_ms=self.cfg["impact_window_ms"],
            stillness_ms=self.cfg["stillness_ms"],
            stillness_tol_g=self.cfg["stillness_tol_g"],
            min_tilt_deg=self.cfg["min_tilt_deg"],
            cancel_window_ms=self.cfg["cancel_window_ms"],
            cooldown_ms=self.cfg["fall_cooldown_ms"],
        )

        self.boot_ts = sos_clock.unix_now()
        self.clock_synced = sos_clock.is_clock_valid()
        self.active_alert = None
        self.active_alert_acked = False
        self.last_checkin_ts = self.boot_ts
        self._checkin_reminded = False
        self._checkin_alerted = False
        self._low_batt_alerted = False

        self._last_hb_ms = 0
        self._last_env_ms = 0
        self._last_bg_gnss_ms = 0
        self._last_retry_ms = 0
        self._retry_backoff_ms = sos_config.RETRY_BASE_MS
        self._last_pre_beep_ms = 0
        self._running = False

    def _next_event_id(self, prefix="evt"):
        self.seq += 1
        self.storage.save_seq(self.seq)
        return "%s_%s_%05d_%d" % (prefix, self.cfg["device_id"], self.seq, sos_clock.unix_now())

    def boot(self):
        try:
            from quectel import Log
            Log().set_level(Log.NONE)
        except Exception:
            pass

        self.feedback.init_audio()
        net_ok = self.link.init_network()
        if net_ok and not self.clock_synced:
            ok, _, src = sos_clock.sync_clock_via_http()
            if ok:
                self.clock_synced = True
                print("[SOS] RTC synced via", src)

        self.locator.start()
        self.link.ensure_mqtt()
        self.last_checkin_ts = sos_clock.unix_now()
        self.feedback.set_mode("STANDBY" if self.link.net_online else "OFFLINE")
        self.feedback.speak("孤岗安全信标已启动，当前工号%s。" % self.cfg["worker_id"], interrupt=True)
        self.publish_state(reason="boot")
        self.flush_offline_queue()
        return True

    def _build_base_telemetry(self):
        v, pct, v_src = self.sensors.read_battery()
        rsrp, sinr = self.link.read_rf_metrics()
        snap = self.locator.get_snapshot(
            fallback_lat=sos_config.DEFAULT_FALLBACK_LAT,
            fallback_lon=sos_config.DEFAULT_FALLBACK_LON,
        )
        now_ts = sos_clock.unix_now()
        return {
            "device_id": self.cfg["device_id"],
            "worker_id": self.cfg["worker_id"],
            "worker_name": self.cfg["worker_name"],
            "team_name": self.cfg["team_name"],
            "site_name": self.cfg["site_name"],
            "ts": now_ts,
            "local_time": sos_clock.format_local_iso(now_ts, self.cfg["tz_offset_h"]),
            "voltage_v": v,
            "battery_pct": pct,
            "voltage_source": v_src,
            "rsrp": rsrp,
            "sinr": sinr,
            "lat": snap.get("lat"),
            "lon": snap.get("lon"),
            "gcj_lat": snap.get("gcj_lat"),
            "gcj_lon": snap.get("gcj_lon"),
            "amap_url": snap.get("amap_url", ""),
            "loc_source": snap.get("loc_source", "locating"),
            "fix_mode": snap.get("fix_mode", "NONE"),
            "satellites": snap.get("satellites", 0),
            "location_age_s": snap.get("location_age_s"),
            "env": {
                "temp_c": self.sensors.last_temp,
                "humi_pct": self.sensors.last_humi,
                "lux_v": self.sensors.last_lux_v,
            },
            "compliance_notice": sos_config.COMPLIANCE_NOTICE,
        }

    def trigger_alert(self, alert_type, extra=None, now_ms=None):
        """
        核心告警触发器（panic / fall / missed_checkin / low_battery）：
        1) 立刻打包缓存/基站位置为 beacon_alert 上云（不阻塞等 GNSS）；
        2) 若 MQTT 失败则落盘持久化队列并自动触发 SMS 短信兜底；
        3) 同步开启非阻塞 GNSS/LBS 追踪，拿到新鲜定位后自动补发 beacon_location；
        4) 对紧急告警（panic / fall / missed_checkin）激活可选多联系人语音外呼升级。
        """
        if now_ms is None:
            now_ms = sos_clock.ticks_ms()
        event_id = self._next_event_id(prefix=alert_type[:4])
        payload = self._build_base_telemetry()
        payload.update({
            "kind": "beacon_alert",
            "event_id": event_id,
            "seq": self.seq,
            "type": alert_type,
            "status": "ACTIVE",
            "queued_retry": False,
        })
        if isinstance(extra, dict):
            payload.update(extra)

        is_emergency = alert_type in ("panic", "fall", "missed_checkin")
        if is_emergency:
            self.active_alert = payload
            self.active_alert_acked = False
            self.feedback.set_mode("ALERT_ACTIVE")
            self.feedback.beep(350, now_ms)
            if alert_type == "panic":
                self.feedback.speak("紧急求救已发出，正在上报坐标，请保持冷静等待救援。", interrupt=True)
            elif alert_type == "fall":
                self.feedback.speak("检测到人员跌倒，紧急告警已发出，正在定位。", interrupt=True)
            elif alert_type == "missed_checkin":
                self.feedback.speak("安全签到已超时，已自动向调度中心发出失联告警。", interrupt=True)
        elif alert_type == "low_battery":
            self.feedback.speak("警告，信标电量过低，请及时充电。", interrupt=False)

        # 通道 1：立刻 MQTT 上云；弱网失败自动落盘队列等待重试
        sent_mqtt = self.link.publish_json("alert", payload)
        if not sent_mqtt:
            queued_payload = dict(payload)
            queued_payload["queued_retry"] = True
            self.storage.enqueue_event("alert", queued_payload)
            print("[SOS] MQTT failed, persisted alert to queue:", event_id)
        else:
            print("[SOS] ALERT sent via MQTT:", alert_type, event_id)

        # 通道 2：SMS 短信兜底（MQTT 失败时兜底，或配置为紧急必发 SMS 时并行发送）
        sms_results = []
        need_sms = (
            (not sent_mqtt and self.cfg.get("enable_sms_fallback", True))
            or (is_emergency and self.cfg.get("sms_on_emergency", False))
        )
        if need_sms and self.cfg.get("contacts"):
            sms_results = self.escalator.send_sms_alerts(self.cfg["contacts"], payload)
            payload["sms_sent"] = sms_results

        # 通道 3：可选语音外呼升级（等待调度 ACK 超时后轮询拨打紧急联系人）
        if is_emergency and self.cfg.get("enable_voice_escalation", False) and self.cfg.get("contacts"):
            self.escalator.arm_voice_escalation(
                alert_event_id=event_id,
                contacts=self.cfg["contacts"],
                delay_s=self.cfg.get("voice_escalation_delay_s", 30),
                ring_timeout_s=self.cfg.get("voice_ring_timeout_s", 25),
                now_ms=now_ms,
            )

        # 非阻塞开启告警后 GNSS/LBS 跟随追踪，若位置较旧或未锁定则后续补发 beacon_location
        if is_emergency:
            age = payload.get("location_age_s")
            src = payload.get("loc_source", "")
            need_followup = (
                payload.get("lat") is None
                or age is None
                or age > sos_config.GNSS_FRESH_MAX_AGE_S
                or src != "gnss"
            )
            if need_followup:
                self.locator.begin_followup(
                    alert_event_id=event_id,
                    timeout_s=self.cfg.get("gnss_followup_timeout_s", 90),
                    now_ms=now_ms,
                )

        self._refresh_lcd()
        return payload

    def publish_location_followup(self, alert_event_id, loc_snap):
        """补发 beacon_location 跟随事件（将新鲜 GNSS/LBS 精定位绑定到原告警 ID）。"""
        now_ts = sos_clock.unix_now()
        event_id = self._next_event_id(prefix="loc")
        payload = {
            "kind": "beacon_location",
            "event_id": event_id,
            "seq": self.seq,
            "alert_event_id": alert_event_id,
            "device_id": self.cfg["device_id"],
            "worker_id": self.cfg["worker_id"],
            "worker_name": self.cfg["worker_name"],
            "ts": now_ts,
            "local_time": sos_clock.format_local_iso(now_ts, self.cfg["tz_offset_h"]),
            "lat": loc_snap.get("lat"),
            "lon": loc_snap.get("lon"),
            "gcj_lat": loc_snap.get("gcj_lat"),
            "gcj_lon": loc_snap.get("gcj_lon"),
            "amap_url": loc_snap.get("amap_url", ""),
            "loc_source": loc_snap.get("loc_source", "gnss"),
            "fix_mode": loc_snap.get("fix_mode", "3D"),
            "satellites": loc_snap.get("satellites", 0),
            "hdop": loc_snap.get("hdop"),
            "altitude": loc_snap.get("altitude"),
            "location_age_s": loc_snap.get("location_age_s", 0),
        }
        if not self.link.publish_json("location", payload):
            self.storage.enqueue_event("location", payload)
            print("[SOS] queued beacon_location:", event_id)
        else:
            print("[SOS] beacon_location followup sent:", alert_event_id, loc_snap.get("lat"), loc_snap.get("lon"))
        return payload

    def perform_checkin(self, source="button"):
        """孤岗工人主动签到：重置失联倒计时，解除 missed_checkin 状态。"""
        now_ts = sos_clock.unix_now()
        self.last_checkin_ts = now_ts
        self._checkin_reminded = False
        self._checkin_alerted = False
        event_id = self._next_event_id(prefix="chk")
        payload = self._build_base_telemetry()
        payload.update({
            "kind": "beacon_heartbeat",
            "event_id": event_id,
            "seq": self.seq,
            "type": "checkin",
            "source": source,
            "checkin_interval_s": self.cfg["checkin_interval_s"],
            "next_checkin_due_ts": now_ts + int(self.cfg["checkin_interval_s"]),
        })
        self.feedback.beep(100)
        self.feedback.speak("安全签到成功。", interrupt=True)
        if not self.link.publish_json("heartbeat", payload):
            self.storage.enqueue_event("heartbeat", payload)
        return payload

    def publish_state(self, reason="periodic"):
        payload = self._build_base_telemetry()
        now_ts = payload["ts"]
        checkin_rem = max(0, (self.last_checkin_ts + int(self.cfg["checkin_interval_s"])) - now_ts)
        payload.update({
            "kind": "beacon_state",
            "reason": reason,
            "storage_media": self.storage.media_name,
            "queue_size": self.storage.queue_size(),
            "net_online": self.link.net_online,
            "mqtt_online": self.link.mqtt_online,
            "sim_offline": self.link.sim_offline,
            "fall_state": self.fall.state,
            "active_alert_id": self.active_alert.get("event_id") if self.active_alert else None,
            "active_alert_acked": self.active_alert_acked,
            "gnss_followup_active": self.locator.followup_active,
            "voice_state": self.escalator.call_state,
            "checkin_remaining_s": checkin_rem,
            "config": dict(self.cfg),
        })
        self.link.publish_json("state", payload)
        return payload

    def flush_offline_queue(self):
        """弱网恢复后按序补发 SD/UFS 持久化队列中的告警与定位记录。"""
        q = self.storage.load_queue()
        if not q:
            return 0
        if not self.link.ensure_mqtt():
            return 0
        sent = 0
        remaining = []
        for idx, item in enumerate(q):
            payload = dict(item.get("payload", {}))
            payload["queued_retry"] = True
            payload["retry_count"] = int(item.get("attempts", 0)) + 1
            ok = self.link.publish_json(item.get("topic_kind", "alert"), payload)
            if ok:
                sent += 1
            else:
                item["attempts"] = payload["retry_count"]
                remaining.extend(q[idx:])
                break
        self.storage.save_queue(remaining)
        if sent > 0:
            print("[SOS] flushed offline queue:", sent, "remaining:", len(remaining))
            self._retry_backoff_ms = sos_config.RETRY_BASE_MS
        return sent

    def handle_command(self, cmd):
        """处理云端调度台经 MQTT 下行的远程指令（调参、ACK 确认救援、结案、测试、模拟断网/低电）。"""
        action = str(cmd.get("cmd", "")).strip()
        if not action:
            return None

        if action == "update_config":
            patch = cmd.get("config") if isinstance(cmd.get("config"), dict) else cmd
            self.cfg = sos_config.merge_config(self.cfg, patch)
            self.storage.save_config(self.cfg)
            self.fall.configure(self.cfg)
            self.sensors.btn.configure(self.cfg["panic_hold_ms"])
            self.feedback.set_audio_params(
                self.cfg["tts_speaker_vol"],
                self.cfg["tts_vol"],
                self.cfg["tts_speed"],
            )
            self.feedback.enable_tts = bool(self.cfg["enable_tts_feedback"])
            self.feedback.speak("调度中心已更新信标参数。", interrupt=False)
            return self.publish_state(reason="config_updated")

        if action == "ack_alert":
            target_id = cmd.get("event_id")
            operator = str(cmd.get("operator", "调度中心"))
            if self.active_alert and (not target_id or target_id == self.active_alert.get("event_id")):
                self.active_alert_acked = True
                self.escalator.cancel_escalation(reason="dispatch_acked")
                self.feedback.set_mode("ALERT_ACKED")
                self.feedback.beep(120)
                self.feedback.speak("%s已确认收到求救信号，救援人员正在赶来，请保持原地等待。" % operator, interrupt=True)
            return self.publish_state(reason="alert_acked")

        if action == "resolve_alert":
            self.active_alert = None
            self.active_alert_acked = False
            self.escalator.cancel_escalation(reason="resolved")
            self.locator.followup_active = False
            self.feedback.set_mode("STANDBY")
            self.feedback.speak("本次告警已解除，信标恢复值守。", interrupt=True)
            return self.publish_state(reason="alert_resolved")

        if action == "remote_checkin":
            return self.perform_checkin(source="remote_cmd")

        if action == "test_panic":
            return self.trigger_alert("panic", extra={"trigger_source": "remote_test"})

        if action == "test_fall":
            return self.trigger_alert("fall", extra={
                "trigger_source": "remote_test",
                "fall_metrics": {
                    "freefall_ms": 180,
                    "min_g": 0.24,
                    "impact_peak_g": 3.85,
                    "stillness_ms": 2300,
                    "tilt_deg": 74.2,
                    "waveform_g": [1.0, 0.98, 0.42, 0.26, 0.24, 0.35, 3.85, 2.1, 1.15, 0.99, 1.01, 1.0, 0.98, 1.01],
                },
            })

        if action == "simulate_offline":
            self.link.sim_offline = bool(cmd.get("enabled", True))
            if self.link.sim_offline:
                self.link.disconnect_mqtt()
                self.feedback.set_mode("OFFLINE")
            else:
                self.link.ensure_mqtt()
                self.flush_offline_queue()
                self.feedback.set_mode("STANDBY")
                self.publish_state(reason="sim_online")
            return {"sim_offline": self.link.sim_offline}

        if action == "simulate_battery":
            val = cmd.get("voltage_v")
            self.sensors.sim_voltage_v = float(val) if val is not None else None
            self._low_batt_alerted = False
            self._check_battery(sos_clock.ticks_ms())
            return self.publish_state(reason="sim_battery")

        if action == "sync_time":
            ts = cmd.get("ts")
            if ts is not None:
                sos_clock.set_rtc_unix(int(ts))
                self.clock_synced = True
            return self.publish_state(reason="time_synced")

        if action == "speak":
            txt = str(cmd.get("text", "")).strip()
            if txt:
                self.feedback.speak(txt, interrupt=True)
            return {"spoken": txt}

        if action == "status":
            return self.publish_state(reason="status_req")

        return None

    def _check_checkin(self, now_ms):
        if not self.cfg.get("checkin_enabled", True):
            return
        now_ts = sos_clock.unix_now()
        interval = int(self.cfg.get("checkin_interval_s", 900))
        grace = int(self.cfg.get("checkin_grace_s", 30))
        elapsed = now_ts - self.last_checkin_ts
        if not self._checkin_reminded and elapsed >= max(10, interval - grace):
            self._checkin_reminded = True
            self.feedback.beep(200, now_ms)
            self.feedback.speak("请短按安全按键完成工地周期签到。", interrupt=False)
        if not self._checkin_alerted and elapsed >= interval:
            self._checkin_alerted = True
            self.trigger_alert("missed_checkin", extra={"missed_after_s": elapsed}, now_ms=now_ms)

    def _check_battery(self, now_ms):
        v, pct, src = self.sensors.read_battery()
        thresh = float(self.cfg.get("low_batt_v", 3.45))
        if src == "stm32_vbat":
            # NUCLEO 未接外置锂电池分压时读的是 3.3V 内核轨（正常约 3.25~3.30V），
            # 改用 2.95V 欠压阈值避免 USB 供电触发 1S LiPo 低电误报。
            thresh = min(thresh, 2.95)
        if v is not None and v <= thresh:
            if not self._low_batt_alerted:
                self._low_batt_alerted = True
                self.trigger_alert("low_battery", extra={"threshold_v": thresh, "voltage_source": src}, now_ms=now_ms)
        elif v is not None and v >= thresh + 0.15:
            self._low_batt_alerted = False

    def _refresh_lcd(self):
        if self.feedback.lcd is None:
            return
        if self.fall.state == STATE_PRE_ALERT:
            st = "PRE-ALERT"
        elif self.active_alert:
            st = "ACKED" if self.active_alert_acked else (self.active_alert.get("type", "SOS").upper() + "!")
        else:
            st = "OK"
        snap = self.locator.get_snapshot()
        loc_txt = ("%.4f,%.4f" % (snap["lat"], snap["lon"])) if snap.get("lat") is not None else "LOC:SEARCHING"
        v, pct, _ = self.sensors.read_battery()
        batt_txt = "BAT:%.2fV %s%%" % (v or 0.0, pct if pct is not None else "--")
        net_txt = "4G:%s Q:%d" % ("ON" if self.link.mqtt_online else "OFF", self.storage.queue_size())
        self.feedback.update_lcd(self.cfg["worker_id"], st, loc_txt, batt_txt, net_txt)

    def step_fast(self, now_ms=None):
        """
        高频步进（推荐每 10ms = 100Hz 调用）：
        处理三轴跌倒检测、双路按键长/短按、声光反馈。
        """
        if now_ms is None:
            now_ms = sos_clock.ticks_ms()

        # 1. 按键检测（长按 SOS / 短按取消误报或签到）
        btn_evt = self.sensors.poll_button(now_ms)
        if btn_evt == "long_press":
            self.fall.reset_to_idle()
            self.trigger_alert("panic", extra={"trigger_source": "button_long_press"}, now_ms=now_ms)
        elif btn_evt == "short_press":
            if self.fall.state == STATE_PRE_ALERT:
                cancelled = self.fall.cancel_pre_alert(now_ms)
                self.feedback.set_mode("STANDBY")
                self.feedback.beep(100, now_ms)
                self.feedback.speak("已取消跌倒误报。", interrupt=True)
                self.link.publish_json("heartbeat", {
                    "kind": "beacon_heartbeat",
                    "event_id": self._next_event_id(prefix="can"),
                    "type": "fall_cancelled",
                    "device_id": self.cfg["device_id"],
                    "worker_id": self.cfg["worker_id"],
                    "ts": sos_clock.unix_now(),
                    "fall_metrics": cancelled,
                })
            else:
                self.perform_checkin(source="button_short_press")

        # 2. LIS2DH12TR 100Hz 两级跌倒算法
        if self.cfg.get("fall_enabled", True):
            acc = self.sensors.read_accel_ms2()
            if acc is not None:
                evt, metrics = self.fall.update(acc[0], acc[1], acc[2], now_ms, units_ms2=True)
                if evt == "pre_alert":
                    self.feedback.set_mode("PRE_ALERT")
                    sec = max(1, int(round(self.cfg.get("cancel_window_ms", 5000) / 1000.0)))
                    self.feedback.beep(200, now_ms)
                    self.feedback.speak("检测到疑似跌倒，%d秒内短按按键可取消，否则自动呼救。" % sec, interrupt=True)
                    self._refresh_lcd()
                elif evt == "fall_confirmed":
                    self.trigger_alert("fall", extra={"trigger_source": "lis2dh12_fall", "fall_metrics": metrics}, now_ms=now_ms)

        # 3. 声光反馈步进
        snap = self.locator.get_snapshot()
        gnss_fixed = snap.get("loc_source") == "gnss"
        self.feedback.poll(now_ms=now_ms, net_online=self.link.net_online, gnss_fixed=gnss_fixed)

    def step_slow(self, now_ms=None):
        """
        低频协同步进（推荐每 200ms~500ms 调用）：
        处理 MQTT 下行命令、告警后非阻塞 GNSS 跟随补发、弱网队列重试、语音轮询升级、心跳与签到检查。
        """
        if now_ms is None:
            now_ms = sos_clock.ticks_ms()

        # 下行 MQTT 命令检查
        self.link.check_messages()

        # 告警后非阻塞 GNSS/LBS 跟随定位补发
        followup = self.locator.step_followup(
            now_ms=now_ms,
            poll_interval_ms=sos_config.GNSS_FOLLOWUP_POLL_MS,
            allow_lbs=self.cfg.get("enable_lbs_fallback", True),
        )
        if followup is not None:
            alert_eid, loc_snap = followup
            self.publish_location_followup(alert_eid, loc_snap)
            self._refresh_lcd()

        # 语音外呼多联系人轮询推进
        voice_evt = self.escalator.poll(now_ms=now_ms)
        if voice_evt is not None:
            self.link.publish_json("heartbeat", {
                "kind": "beacon_heartbeat",
                "event_id": self._next_event_id(prefix="vox"),
                "type": "voice_escalation",
                "device_id": self.cfg["device_id"],
                "worker_id": self.cfg["worker_id"],
                "ts": sos_clock.unix_now(),
                "voice_event": voice_evt,
            })

        # 弱网离线队列指数退避重试
        if self.storage.queue_size() > 0:
            if sos_clock.ticks_diff(now_ms, self._last_retry_ms) >= self._retry_backoff_ms:
                self._last_retry_ms = now_ms
                flushed = self.flush_offline_queue()
                if flushed == 0:
                    self._retry_backoff_ms = min(sos_config.RETRY_MAX_MS, self._retry_backoff_ms * 2)

        # 环境传感器与电量监测（每 5 秒）
        if sos_clock.ticks_diff(now_ms, self._last_env_ms) >= 5000:
            self._last_env_ms = now_ms
            self.sensors.read_environment()
            self._check_battery(now_ms)
            self._check_checkin(now_ms)

        # 日常低频刷新缓存 GNSS 坐标（保证告警瞬间手里永远有温热坐标）
        if not self.locator.followup_active and self.cfg.get("enable_gnss", True):
            if sos_clock.ticks_diff(now_ms, self._last_bg_gnss_ms) >= sos_config.GNSS_BG_POLL_S * 1000:
                self._last_bg_gnss_ms = now_ms
                self.locator.poll_gnss_once()

        # 定期心跳上报
        hb_ms = int(self.cfg.get("heartbeat_interval_s", 30)) * 1000
        if sos_clock.ticks_diff(now_ms, self._last_hb_ms) >= hb_ms:
            self._last_hb_ms = now_ms
            self.publish_state(reason="heartbeat")
            self._refresh_lcd()
            gc.collect()

    def run_forever(self):
        self._running = True
        self.boot()
        last_slow_ms = sos_clock.ticks_ms()
        sample_period_ms = max(5, int(1000 // sos_config.FALL_SAMPLE_HZ))
        try:
            while self._running:
                t0 = sos_clock.ticks_ms()
                self.step_fast(t0)
                if sos_clock.ticks_diff(t0, last_slow_ms) >= 250:
                    last_slow_ms = t0
                    self.step_slow(t0)
                dt = sos_clock.ticks_diff(sos_clock.ticks_ms(), t0)
                if dt < sample_period_ms:
                    _sleep_ms(sample_period_ms - dt)
        except KeyboardInterrupt:
            print("[SOS] Stopped by KeyboardInterrupt")
        finally:
            self.deinit()

    def deinit(self):
        self._running = False
        self.locator.stop()
        self.escalator.deinit()
        self.feedback.deinit()
        self.link.deinit()
