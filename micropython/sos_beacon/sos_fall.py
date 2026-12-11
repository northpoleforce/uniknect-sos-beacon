# sos_fall.py - LIS2DH12TR 两级跌倒检测状态机（自由落体 -> 撞击减速 -> 姿态变化 -> 撞击后静止 -> 取消窗）
# 纯 Python 实现，STM32 MicroPython 与 CPython 单元测试/离线调参工具 100% 同源复用

import math

GRAVITY = 9.80665

# 状态机常量
STATE_IDLE = "IDLE"
STATE_FREEFALL = "FREEFALL"
STATE_IMPACT_WAIT = "IMPACT_WAIT"
STATE_STILLNESS = "STILLNESS"
STATE_PRE_ALERT = "PRE_ALERT"
STATE_COOLDOWN = "COOLDOWN"


def _vec_mag(x, y, z):
    return math.sqrt(x * x + y * y + z * z)


def _angle_deg(v1, v2):
    m1 = _vec_mag(v1[0], v1[1], v1[2])
    m2 = _vec_mag(v2[0], v2[1], v2[2])
    if m1 < 1e-6 or m2 < 1e-6:
        return 0.0
    dot = (v1[0] * v2[0] + v1[1] * v2[1] + v1[2] * v2[2]) / (m1 * m2)
    if dot > 1.0:
        dot = 1.0
    elif dot < -1.0:
        dot = -1.0
    return math.degrees(math.acos(dot))


class FallDetector:
    """
    面向工地孤岗作业者的抗误报两级跌倒状态机（参考 Blues Lone Worker Beacon 原理并增强工地抗干扰）：
    1) IDLE -> FREEFALL:
       合加速度 mag_g < freefall_g，持续累计时间 >= freefall_min_ms 进入 IMPACT_WAIT；
       期间保留坠落前的平滑重力参考向量 pre_gravity（用于后续躯干姿态倾角变化校验）。
    2) IMPACT_WAIT -> STILLNESS:
       在自由落体结束后的 impact_window_ms 窗口内，捕获撞击峰值 mag_g >= impact_g。
       （未在窗口内捕获有效撞击，或超过窗口超时，自动退回 IDLE，过滤轻抛/失重抖动）。
    3) STILLNESS -> PRE_ALERT / CONFIRMED:
       撞击后短暂停顿（250ms 让余震衰减），进入 stillness_ms 静止观测窗：
       - 若工人在静止窗内重新起身大幅活动（超过 stillness_tol_g 持续多次），判定为「跳下平台/蹲起/非失能动作」，自动复位 IDLE！
       - 若全程基本静止且姿态倾角变化 >= min_tilt_deg（当 min_tilt_deg > 0 时），进入 PRE_ALERT：
         * 若 cancel_window_ms > 0：返回 ("pre_alert", metrics)，开启本地声光倒计时，允许工人短按取消误报；
         * 倒计时耗尽（或 cancel_window_ms == 0）：返回 ("fall_confirmed", metrics) 并进入 COOLDOWN 防抖！
    """

    def __init__(
        self,
        freefall_g=0.48,
        freefall_min_ms=80,
        impact_g=2.35,
        impact_window_ms=900,
        stillness_ms=2200,
        stillness_tol_g=0.28,
        min_tilt_deg=35.0,
        cancel_window_ms=5000,
        cooldown_ms=12000,
        wave_len=48,
    ):
        self.freefall_g = float(freefall_g)
        self.freefall_min_ms = int(freefall_min_ms)
        self.impact_g = float(impact_g)
        self.impact_window_ms = int(impact_window_ms)
        self.stillness_ms = int(stillness_ms)
        self.stillness_tol_g = float(stillness_tol_g)
        self.min_tilt_deg = float(min_tilt_deg)
        self.cancel_window_ms = int(cancel_window_ms)
        self.cooldown_ms = int(cooldown_ms)
        self._wave_len = int(wave_len)

        self.state = STATE_IDLE
        self.last_g = 1.0
        self.last_xyz_g = (0.0, 0.0, 1.0)
        self._gravity_ref = [0.0, 0.0, 1.0]
        self._pre_fall_gravity = (0.0, 0.0, 1.0)

        self._ff_start_ms = 0
        self._ff_end_ms = 0
        self._ff_dur_ms = 0
        self._min_g = 1.0

        self._impact_ms = 0
        self._impact_peak_g = 0.0

        self._still_start_ms = 0
        self._still_sum_vec = [0.0, 0.0, 0.0]
        self._still_samples = 0
        self._still_violations = 0
        self._still_max_dev = 0.0

        self._pre_alert_start_ms = 0
        self._cooldown_until_ms = 0
        self._pending_metrics = None

        # 环形保存最近加速度波形（便于上报调度台可视化展示跌倒曲线）
        self._wave = []
        self._wave_decim = 0

    def configure(self, cfg):
        if "freefall_g" in cfg:
            self.freefall_g = float(cfg["freefall_g"])
        if "freefall_min_ms" in cfg:
            self.freefall_min_ms = int(cfg["freefall_min_ms"])
        if "impact_g" in cfg:
            self.impact_g = float(cfg["impact_g"])
        if "impact_window_ms" in cfg:
            self.impact_window_ms = int(cfg["impact_window_ms"])
        if "stillness_ms" in cfg:
            self.stillness_ms = int(cfg["stillness_ms"])
        if "stillness_tol_g" in cfg:
            self.stillness_tol_g = float(cfg["stillness_tol_g"])
        if "min_tilt_deg" in cfg:
            self.min_tilt_deg = float(cfg["min_tilt_deg"])
        if "cancel_window_ms" in cfg:
            self.cancel_window_ms = int(cfg["cancel_window_ms"])
        if "fall_cooldown_ms" in cfg:
            self.cooldown_ms = int(cfg["fall_cooldown_ms"])

    def reset_to_idle(self):
        self.state = STATE_IDLE
        self._ff_dur_ms = 0
        self._min_g = 1.0
        self._impact_peak_g = 0.0
        self._still_samples = 0
        self._still_violations = 0
        self._still_max_dev = 0.0
        self._pending_metrics = None

    def cancel_pre_alert(self, now_ms):
        """工人在预告警倒计时期间短按按键取消误报。返回取消事件详情或 None。"""
        if self.state != STATE_PRE_ALERT:
            return None
        metrics = dict(self._pending_metrics or {})
        metrics["cancelled_after_ms"] = max(0, int(now_ms) - self._pre_alert_start_ms)
        self.reset_to_idle()
        self.state = STATE_COOLDOWN
        self._cooldown_until_ms = int(now_ms) + min(self.cooldown_ms, 5000)
        return metrics

    def pre_alert_remaining_ms(self, now_ms):
        if self.state != STATE_PRE_ALERT:
            return 0
        rem = self.cancel_window_ms - (int(now_ms) - self._pre_alert_start_ms)
        return rem if rem > 0 else 0

    def _record_wave(self, g_val, force=False):
        self._wave_decim += 1
        if force or (self._wave_decim % 2 == 0):
            self._wave.append(round(g_val, 2))
            if len(self._wave) > self._wave_len:
                self._wave.pop(0)

    def _build_metrics(self, now_ms, tilt_deg):
        return {
            "freefall_ms": int(self._ff_dur_ms),
            "min_g": round(self._min_g, 3),
            "impact_peak_g": round(self._impact_peak_g, 3),
            "stillness_ms": int(max(0, int(now_ms) - self._still_start_ms)),
            "stillness_max_dev_g": round(self._still_max_dev, 3),
            "tilt_deg": round(tilt_deg, 1),
            "waveform_g": list(self._wave[-36:]),
        }

    def update(self, ax, ay, az, now_ms, units_ms2=True):
        """
        输入单帧三轴加速度与毫秒时间戳 now_ms。
        units_ms2=True 表示输入单位为 m/s²（与 lis2dh12.acceleration 一致）；False 表示直接为 g。
        返回 (event_name, metrics_dict) 或 (None, None)：
          - ("pre_alert", metrics)      : 已通过自由落体+撞击+静止判定，进入本地取消倒计时
          - ("fall_confirmed", metrics) : 倒计时结束（或取消窗为 0），正式确认跌倒需立刻告警
          - (None, None)                : 无终态事件
        """
        now_ms = int(now_ms)
        if units_ms2:
            gx = float(ax) / GRAVITY
            gy = float(ay) / GRAVITY
            gz = float(az) / GRAVITY
        else:
            gx, gy, gz = float(ax), float(ay), float(az)

        mag = _vec_mag(gx, gy, gz)
        self.last_g = mag
        self.last_xyz_g = (gx, gy, gz)
        self._record_wave(mag, force=(mag < self.freefall_g or mag >= self.impact_g))

        # 冷却防抖期
        if self.state == STATE_COOLDOWN:
            if now_ms >= self._cooldown_until_ms:
                self.state = STATE_IDLE
            return None, None

        # 预告警取消倒计时状态
        if self.state == STATE_PRE_ALERT:
            if (now_ms - self._pre_alert_start_ms) >= self.cancel_window_ms:
                metrics = dict(self._pending_metrics or {})
                metrics["waveform_g"] = list(self._wave[-36:])
                self.reset_to_idle()
                self.state = STATE_COOLDOWN
                self._cooldown_until_ms = now_ms + self.cooldown_ms
                return "fall_confirmed", metrics
            return None, None

        # 空闲态：低通跟踪日常重力向量，同时监听自由落体
        if self.state == STATE_IDLE:
            if 0.80 <= mag <= 1.25:
                alpha = 0.08
                self._gravity_ref[0] = (1.0 - alpha) * self._gravity_ref[0] + alpha * gx
                self._gravity_ref[1] = (1.0 - alpha) * self._gravity_ref[1] + alpha * gy
                self._gravity_ref[2] = (1.0 - alpha) * self._gravity_ref[2] + alpha * gz

            if mag < self.freefall_g:
                self.state = STATE_FREEFALL
                self._ff_start_ms = now_ms
                self._ff_end_ms = now_ms
                self._ff_dur_ms = 0
                self._min_g = mag
                self._pre_fall_gravity = (
                    self._gravity_ref[0],
                    self._gravity_ref[1],
                    self._gravity_ref[2],
                )
            return None, None

        # 自由落体持续期
        if self.state == STATE_FREEFALL:
            if mag < self.freefall_g:
                if mag < self._min_g:
                    self._min_g = mag
                self._ff_end_ms = now_ms
                self._ff_dur_ms = now_ms - self._ff_start_ms
                # 自由落体期间已达到最小时长且持续失重，保持累计；防止异常卡死 > 2.5s
                if self._ff_dur_ms > 2500:
                    self.reset_to_idle()
                return None, None

            # 结束失重状态：核对失重时长是否满足 Stage 1
            self._ff_dur_ms = max(self._ff_dur_ms, now_ms - self._ff_start_ms)
            self._ff_end_ms = now_ms
            if self._ff_dur_ms >= self.freefall_min_ms:
                self.state = STATE_IMPACT_WAIT
                self._impact_peak_g = 0.0
                # 如果当前帧本身就已经是撞击峰值，立刻衔接处理
                if mag >= self.impact_g:
                    self._impact_peak_g = mag
                    self._impact_ms = now_ms
                    self._enter_stillness(now_ms)
            else:
                self.reset_to_idle()
            return None, None

        # Stage 2：等待撞击峰值
        if self.state == STATE_IMPACT_WAIT:
            if mag >= self.impact_g:
                self._impact_peak_g = mag
                self._impact_ms = now_ms
                self._enter_stillness(now_ms)
                return None, None
            if (now_ms - self._ff_end_ms) > self.impact_window_ms:
                self.reset_to_idle()
            return None, None

        # Stage 3：撞击后静止确认 + 姿态变化校验
        if self.state == STATE_STILLNESS:
            # 撞击后 250ms 视为余震缓冲窗，仅刷新更高撞击峰值，不计入静止违规
            settle_ms = 250
            elapsed_since_impact = now_ms - self._impact_ms
            if elapsed_since_impact < settle_ms:
                if mag > self._impact_peak_g:
                    self._impact_peak_g = mag
                self._still_start_ms = now_ms
                return None, None

            dev = abs(mag - 1.0)
            if dev > self._still_max_dev:
                self._still_max_dev = dev
            self._still_sum_vec[0] += gx
            self._still_sum_vec[1] += gy
            self._still_sum_vec[2] += gz
            self._still_samples += 1

            if dev > self.stillness_tol_g:
                self._still_violations += 1
                # 若持续剧烈活动（例如跳下平台后立即行走/蹲起恢复），判定为非失能误报并放弃
                if self._still_violations >= 6:
                    self.reset_to_idle()
                    return None, None
            else:
                # 轻微衰减偶发单帧抖动计数
                if self._still_violations > 0:
                    self._still_violations -= 1

            if (now_ms - self._still_start_ms) >= self.stillness_ms:
                post_vec = (
                    self._still_sum_vec[0] / max(1, self._still_samples),
                    self._still_sum_vec[1] / max(1, self._still_samples),
                    self._still_sum_vec[2] / max(1, self._still_samples),
                )
                tilt_deg = _angle_deg(self._pre_fall_gravity, post_vec)
                if self.min_tilt_deg > 0.0 and tilt_deg < self.min_tilt_deg:
                    # 躯干姿态几乎未倒伏（如垂直跳下台阶站立不动），拒绝误报
                    self.reset_to_idle()
                    return None, None

                metrics = self._build_metrics(now_ms, tilt_deg)
                if self.cancel_window_ms <= 0:
                    self.reset_to_idle()
                    self.state = STATE_COOLDOWN
                    self._cooldown_until_ms = now_ms + self.cooldown_ms
                    return "fall_confirmed", metrics

                self.state = STATE_PRE_ALERT
                self._pre_alert_start_ms = now_ms
                self._pending_metrics = metrics
                return "pre_alert", dict(metrics)

        return None, None

    def _enter_stillness(self, now_ms):
        self.state = STATE_STILLNESS
        self._still_start_ms = now_ms
        self._still_sum_vec = [0.0, 0.0, 0.0]
        self._still_samples = 0
        self._still_violations = 0
        self._still_max_dev = 0.0
