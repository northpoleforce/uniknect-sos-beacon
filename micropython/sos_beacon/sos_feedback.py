# sos_feedback.py - 声光告警反馈引擎（EC200U 原生中文 TTS + 可选蜂鸣器 + 三色 LED + 可选 ST7735 LCD）

import sos_clock

try:
    import machine
except ImportError:
    machine = None


def split_tts_chunks(text, max_chars=36, max_bytes=110):
    """EC200U AT+QTTS 实机安全分句（<=36 字符且 <=110 UTF-8 字节，杜绝 -3 报错）。"""
    if not text:
        return []
    cleaned = str(text).replace("\r", " ").replace("\n", "。").strip()
    if not cleaned:
        return []

    def _fits(s):
        return len(s) <= max_chars and len(s.encode("utf-8")) <= max_bytes

    if _fits(cleaned):
        return [cleaned]

    seps = ("。", "！", "？", "；", "，", "!", "?", ";", ",")
    chunks = []
    buf = ""
    for ch in cleaned:
        cand = buf + ch
        if not _fits(cand) and buf.strip():
            chunks.append(buf.strip())
            buf = ch
        else:
            buf = cand
            if ch in seps and len(buf) >= 10:
                chunks.append(buf.strip())
                buf = ""
    if buf.strip():
        chunks.append(buf.strip())

    merged = []
    for seg in chunks:
        if merged and _fits(merged[-1] + seg):
            merged[-1] = merged[-1] + seg
        else:
            merged.append(seg)
    return merged


class BeaconFeedback:
    """
    弥补本板无触觉马达的多模态本地反馈引擎：
    - EC200U 板载功放原生中文 TTS（非阻塞队列，带安全分句与打断）；
    - 可选外接有源蜂鸣器（GPIO 脉冲节拍）；
    - 板载三色 LED（绿=正常在线、蓝=定位/搜星、红=告警/离线）；
    - 可选 1.8" ST7735 LCD 状态屏。
    """

    def __init__(
        self,
        enable_tts=True,
        speaker_vol=5,
        tts_vol=90,
        tts_speed=55,
        enable_buzzer=True,
        buzzer_pin="E13",
        enable_lcd=False,
        audio_cls=None,
    ):
        self.enable_tts = bool(enable_tts)
        self.speaker_vol = max(0, min(5, int(speaker_vol)))
        self.tts_vol = max(0, min(100, int(tts_vol)))
        self.tts_speed = max(0, min(100, int(tts_speed)))

        self._audio_cls = audio_cls
        self._audio = None
        self.audio_ready = False
        self._tts_queue = []
        self._speaking = False
        self._pending_next = False
        self._last_end_ms = 0
        self._chunk_start_ms = 0
        self.last_speech = ""
        self.speech_log = []

        self.led_green = None
        self.led_blue = None
        self.led_red = None
        self.buzzer = None
        self.lcd = None
        self._buzzer_until_ms = 0
        self._led_mode = "BOOT"
        self._last_led_ms = 0
        self._blink_phase = False

        if machine is not None:
            self._init_leds_and_buzzer(enable_buzzer, buzzer_pin)
            if enable_lcd:
                self._init_lcd()

    def _init_leds_and_buzzer(self, enable_buzzer, buzzer_pin):
        try:
            self.led_green = machine.Pin("LED_GREEN", machine.Pin.OUT, value=0)
            self.led_blue = machine.Pin("LED_BLUE", machine.Pin.OUT, value=0)
            self.led_red = machine.Pin("LED_RED", machine.Pin.OUT, value=0)
        except Exception as e:
            print("[FB] LED warn:", e)
        if enable_buzzer and buzzer_pin:
            try:
                self.buzzer = machine.Pin(buzzer_pin, machine.Pin.OUT, value=0)
            except Exception:
                self.buzzer = None

    def _init_lcd(self):
        try:
            from st7735 import LCD
            spi = machine.SPI(1, baudrate=10000000, polarity=0, phase=0)
            lcd = LCD(spi, dc_pin="F12", cs_pin="D14")
            lcd.set_rotation(3)
            lcd.fill_screen(lcd.BLACK)
            lcd.show_string(0, 2, "SOS Beacon v1.0", lcd.RED, lcd.BLACK, 16)
            lcd.flush()
            self.lcd = lcd
        except Exception as e:
            print("[FB] LCD skip:", e)

    def init_audio(self):
        if not self.enable_tts:
            return False
        try:
            if self._audio_cls is None:
                from quectel import Audio
                self._audio_cls = Audio
            self._audio = self._audio_cls()
            self.audio_ready = bool(self._audio.init(self._on_audio_evt))
            if self.audio_ready:
                self.set_audio_params(self.speaker_vol, self.tts_vol, self.tts_speed)
            return self.audio_ready
        except Exception as e:
            print("[FB] Audio init skip:", e)
            self.audio_ready = False
            return False

    def set_audio_params(self, speaker_vol=None, tts_vol=None, tts_speed=None):
        if speaker_vol is not None:
            self.speaker_vol = max(0, min(5, int(speaker_vol)))
            if self.audio_ready:
                try:
                    self._audio.set_speaker_volume(self.speaker_vol)
                except Exception:
                    pass
        if tts_vol is not None:
            self.tts_vol = max(0, min(100, int(tts_vol)))
            if self.audio_ready:
                try:
                    self._audio.tts_set_volume(self.tts_vol)
                except Exception:
                    pass
        if tts_speed is not None:
            self.tts_speed = max(0, min(100, int(tts_speed)))
            if self.audio_ready:
                try:
                    self._audio.tts_set_speed(self.tts_speed)
                except Exception:
                    pass

    def _on_audio_evt(self, evt):
        end_evt = getattr(self._audio_cls, "TTS_END", 2)
        stop_evt = getattr(self._audio_cls, "TTS_STOP", 3)
        if evt in (end_evt, stop_evt):
            self._speaking = False
            self._last_end_ms = sos_clock.ticks_ms()
            if evt == end_evt and self._tts_queue:
                self._pending_next = True

    def stop_speech(self):
        self._tts_queue = []
        self._pending_next = False
        if self._speaking and self.audio_ready:
            try:
                self._audio.tts_stop()
            except Exception:
                pass
        self._speaking = False

    def speak(self, text, interrupt=True):
        if not text:
            return False
        self.last_speech = str(text)
        self.speech_log.append(self.last_speech)
        if len(self.speech_log) > 20:
            self.speech_log.pop(0)
        if not self.enable_tts:
            return False
        chunks = split_tts_chunks(self.last_speech)
        if not chunks:
            return False
        if interrupt:
            self.stop_speech()
        self._tts_queue.extend(chunks)
        if not self._speaking:
            self._start_next_chunk()
        return True

    def _start_next_chunk(self):
        if not self._tts_queue:
            self._speaking = False
            return
        seg = self._tts_queue.pop(0)
        if not self.audio_ready:
            self._speaking = False
            return
        try:
            self._audio.tts_play(seg)
            self._speaking = True
            self._chunk_start_ms = sos_clock.ticks_ms()
        except Exception as e:
            print("[FB] tts_play err:", e)
            self._speaking = False
            self._tts_queue = []

    def beep(self, duration_ms=150, now_ms=None):
        if self.buzzer is None:
            return
        if now_ms is None:
            now_ms = sos_clock.ticks_ms()
        try:
            self.buzzer.value(1)
            self._buzzer_until_ms = now_ms + int(duration_ms)
        except Exception:
            pass

    def set_mode(self, mode):
        self._led_mode = mode

    def _set_rgb(self, g, b, r):
        if self.led_green is not None:
            self.led_green.value(1 if g else 0)
        if self.led_blue is not None:
            self.led_blue.value(1 if b else 0)
        if self.led_red is not None:
            self.led_red.value(1 if r else 0)

    def poll(self, now_ms=None, net_online=True, gnss_fixed=False):
        if now_ms is None:
            now_ms = sos_clock.ticks_ms()

        # 蜂鸣器定时关闭
        if self.buzzer is not None and self._buzzer_until_ms > 0:
            if sos_clock.ticks_diff(now_ms, self._buzzer_until_ms) >= 0:
                try:
                    self.buzzer.value(0)
                except Exception:
                    pass
                self._buzzer_until_ms = 0

        # TTS 队列非阻塞续播（180ms 句间间隔）
        if self._pending_next and not self._speaking:
            if sos_clock.ticks_diff(now_ms, self._last_end_ms) >= 180:
                self._pending_next = False
                self._start_next_chunk()
        elif self._speaking:
            if sos_clock.ticks_diff(now_ms, self._chunk_start_ms) >= 22000:
                self._speaking = False
                self._pending_next = bool(self._tts_queue)

        # 三色 LED 状态指示
        interval = 200 if self._led_mode in ("PRE_ALERT", "ALERT_ACTIVE") else 800
        if sos_clock.ticks_diff(now_ms, self._last_led_ms) >= interval:
            self._last_led_ms = now_ms
            self._blink_phase = not self._blink_phase
            if self._led_mode == "ALERT_ACTIVE":
                self._set_rgb(0, 0, 1 if self._blink_phase else 0)
                if self._blink_phase and self.buzzer is not None and self._buzzer_until_ms == 0:
                    self.beep(80, now_ms)
            elif self._led_mode == "PRE_ALERT":
                self._set_rgb(0, 1 if self._blink_phase else 0, 1 if self._blink_phase else 0)
                if self._blink_phase and self.buzzer is not None and self._buzzer_until_ms == 0:
                    self.beep(60, now_ms)
            elif self._led_mode == "ALERT_ACKED":
                self._set_rgb(1 if self._blink_phase else 0, 1, 0)
            elif self._led_mode == "OFFLINE":
                self._set_rgb(0, 0, 1)
            else:
                self._set_rgb(1 if net_online else 0, 1 if gnss_fixed else 0, 0 if net_online else 1)

    def update_lcd(self, worker_id, status_txt, loc_txt, batt_txt, net_txt):
        if self.lcd is None:
            return
        try:
            lcd = self.lcd
            lcd.fill_rectangle(0, 22, 160, 106, lcd.BLACK)
            is_alarm = status_txt in ("PANIC!", "FALL!", "PRE-ALERT")
            st_col = lcd.RED if is_alarm else (lcd.GREEN if status_txt == "OK" else lcd.YELLOW)
            lcd.show_string(0, 24, "ID:%s" % worker_id[:12], lcd.WHITE, lcd.BLACK, 12)
            lcd.show_string(0, 42, "ST:%s" % status_txt[:12], st_col, lcd.BLACK, 16)
            lcd.show_string(0, 64, loc_txt[:20], lcd.CYAN, lcd.BLACK, 12)
            lcd.show_string(0, 82, batt_txt[:20], lcd.YELLOW, lcd.BLACK, 12)
            lcd.show_string(0, 100, net_txt[:20], lcd.GREEN, lcd.BLACK, 12)
            lcd.flush()
        except Exception:
            pass

    def deinit(self):
        self.stop_speech()
        self._set_rgb(0, 0, 0)
        if self.buzzer is not None:
            try:
                self.buzzer.value(0)
            except Exception:
                pass
        if self._audio is not None and self.audio_ready:
            try:
                self._audio.deinit()
            except Exception:
                pass
