# sos_config.py - 孤岗工人 SOS / 跌倒信标配置中心（无硬编码私密信息，支持远程热更新与持久化）

DEVICE_ID = "sos_beacon_01"

# 工人与班组身份信息（可本地配置或通过云端调度台远程下发修改）
WORKER_ID = "W-2026-001"
WORKER_NAME = "张建国"
TEAM_NAME = "高压外线巡检一班"
SITE_NAME = "城东 110kV 变电施工段"

# 合规声明（Demo/PoC，非认证生命安全设备）
COMPLIANCE_NOTICE = "DEMO/PoC: 非认证生命安全设备，不可替代工地强制签到与PPE制度"

# MQTT 蜂窝上云配置（默认公共演示 Broker，正式环境可替换私有 Broker）
MQTT_BROKER = "broker.emqx.io"
MQTT_PORT = 1883
MQTT_USER = None
MQTT_PASSWORD = None
MQTT_KEEPALIVE = 45
TOPIC_PREFIX = "uniknect/sos_beacon"

# 紧急联系人配置（用于 SMS 短信兜底与可选 Voice 语音轮询升级；默认留空避免误拨）
# 格式示例: [{"name": "值班调度", "phone": "13800138000", "sms": True, "voice": True}]
EMERGENCY_CONTACTS = []

# 多通道告警与升级策略
ENABLE_SMS_FALLBACK = True          # 弱网/MQTT失败时自动走 SMS 短信兜底
SMS_ON_EMERGENCY = False            # True: 每次 panic/fall 均并行发送 SMS；False: 仅 MQTT 失败或升级超时发送
ENABLE_VOICE_ESCALATION = False     # True: 告警未获调度 ACK 超时后自动轮询外呼紧急联系人（需 USIM 语音卡）
VOICE_ESCALATION_DELAY_S = 30       # 告警发出后多少秒未收到云端 ACK 触发语音升级
VOICE_RING_TIMEOUT_S = 25           # 单个联系人振铃无人接听自动轮询下一人的超时

# 两级跌倒检测算法参数（LIS2DH12TR 100Hz ODR, ±8g 满量程）
FALL_ENABLED = True
FALL_SAMPLE_HZ = 100                # 目标采样频率（Hz）
FALL_FREEFALL_G = 0.48              # Stage 1: 自由落体合加速度门限（g）
FALL_FREEFALL_MIN_MS = 80           # Stage 1: 自由落体最短持续时间（ms）
FALL_IMPACT_G = 2.35                # Stage 2: 撞击减速峰值门限（g）
FALL_IMPACT_WINDOW_MS = 900         # Stage 1 -> Stage 2 最大间隔窗（ms）
FALL_STILLNESS_MS = 2200            # Stage 3: 撞击后静止确认时长（ms）
FALL_STILLNESS_TOL_G = 0.28         # Stage 3: 静止窗内允许合加速度偏离 1g 的最大容差（g）
FALL_MIN_TILT_DEG = 35.0            # 撞击前后最小躯干姿态倾角变化（度，0 表示禁用倾角过滤）
FALL_CANCEL_WINDOW_MS = 5000        # 跌倒确认前本地声光倒计时取消窗（ms，短按取消误报；演示可调小或设 0）
FALL_COOLDOWN_MS = 12000            # 两次跌倒告警最小冷却防抖时间（ms）

# 按键交互参数（板载蓝色 SW=PC13 与外接手套友好大按键双路并联）
PANIC_HOLD_MS = 1500                # 长按 >= 1.5s 触发人工 SOS Panic（文档要求 >= 1-2s）
BTN_DEBOUNCE_MS = 60                # 按键消抖时间（ms）
EXT_SOS_PIN = "F15"                 # 可选外接手套大按键引脚（Arduino D2 = PF15，上拉输入，按下接地）
ENABLE_EXT_SOS_BUTTON = True        # True 自动检测 D2 外接按键

# 声光与可选蜂鸣器/LCD 反馈（替代本板缺失的触觉马达）
ENABLE_TTS_FEEDBACK = True          # 使用 EC200U 原生中文 TTS 语音播报告警与状态提示
TTS_SPEAKER_VOL = 5                 # 告警播报功放音量 0..5（应急场景默认最大清晰音量）
TTS_VOL = 90                        # TTS 合成音量 0..100
TTS_SPEED = 55                      # TTS 语速 0..100
ENABLE_BUZZER = True                # 可选外接有源/无源蜂鸣器引脚（无硬件接驳时安全空转）
BUZZER_PIN = "E13"                  # 可选蜂鸣器引脚（Arduino D3 = PE13）
ENABLE_LCD = False                  # 可选 1.8" ST7735 LCD 状态屏（接屏幕时改 True）

# 定位策略（先发缓存/基站定位，后台非阻塞补发新鲜 GNSS 精定位）
ENABLE_GNSS = True                  # 启用 EC200U GNSS 模块
ENABLE_LBS_FALLBACK = True          # 室内无 GNSS 时自动尝试 EC200U 基站 LBS 辅助定位
GNSS_FOLLOWUP_TIMEOUT_S = 90        # 告警后非阻塞搜星最长持续时间（秒）
GNSS_FOLLOWUP_POLL_MS = 2000        # 搜星轮询间隔（ms）
GNSS_BG_POLL_S = 30                 # 日常低频刷新缓存定位周期（秒）
GNSS_FRESH_MAX_AGE_S = 15           # 位置年龄 <= 15s 视为新鲜定位
DEFAULT_FALLBACK_LAT = None         # 可选固定工地参考坐标（无 GNSS/LBS 时为 None）
DEFAULT_FALLBACK_LON = None

# 周期心跳签到（Missed Check-in）与低电量监测
HEARTBEAT_INTERVAL_S = 30           # 云端心跳/状态遥测上报周期（秒）
CHECKIN_ENABLED = True              # 是否开启孤岗周期签到监测
CHECKIN_INTERVAL_S = 900            # 周期签到间隔（秒，默认 15 分钟；现场演示可远程下发改为 60s）
CHECKIN_GRACE_S = 30                # 超时前本地声光提醒宽限期（秒）
LOW_BATT_V = 3.45                   # 低电量告警阈值（伏特，适用于 1S LiPo）
BATT_ADC_PIN = None                 # 可选外部电池分压 ADC 引脚（如 "A3" / "C0"）；None 使用内核 VREF/VBAT 读数
BATT_DIVIDER_RATIO = 2.0            # 外部电阻分压比（如 100K+100K 为 2.0）
TZ_OFFSET_H = 8                     # 默认北京时间 UTC+8

# 弱网重试与离线队列
OFFLINE_QUEUE_MAX_ITEMS = 64        # SD/UFS 持久化离线告警最大条数
RETRY_BASE_MS = 3000                # 弱网重连初始退避（ms）
RETRY_MAX_MS = 30000                # 弱网重连最大退避（ms）


def build_default_config():
    """返回可序列化与远程热更新的完整默认配置字典。"""
    return {
        "device_id": DEVICE_ID,
        "worker_id": WORKER_ID,
        "worker_name": WORKER_NAME,
        "team_name": TEAM_NAME,
        "site_name": SITE_NAME,
        "mqtt_broker": MQTT_BROKER,
        "mqtt_port": MQTT_PORT,
        "topic_prefix": TOPIC_PREFIX,
        "contacts": list(EMERGENCY_CONTACTS),
        "enable_sms_fallback": ENABLE_SMS_FALLBACK,
        "sms_on_emergency": SMS_ON_EMERGENCY,
        "enable_voice_escalation": ENABLE_VOICE_ESCALATION,
        "voice_escalation_delay_s": VOICE_ESCALATION_DELAY_S,
        "voice_ring_timeout_s": VOICE_RING_TIMEOUT_S,
        "fall_enabled": FALL_ENABLED,
        "freefall_g": FALL_FREEFALL_G,
        "freefall_min_ms": FALL_FREEFALL_MIN_MS,
        "impact_g": FALL_IMPACT_G,
        "impact_window_ms": FALL_IMPACT_WINDOW_MS,
        "stillness_ms": FALL_STILLNESS_MS,
        "stillness_tol_g": FALL_STILLNESS_TOL_G,
        "min_tilt_deg": FALL_MIN_TILT_DEG,
        "cancel_window_ms": FALL_CANCEL_WINDOW_MS,
        "fall_cooldown_ms": FALL_COOLDOWN_MS,
        "panic_hold_ms": PANIC_HOLD_MS,
        "enable_tts_feedback": ENABLE_TTS_FEEDBACK,
        "tts_speaker_vol": TTS_SPEAKER_VOL,
        "tts_vol": TTS_VOL,
        "tts_speed": TTS_SPEED,
        "enable_gnss": ENABLE_GNSS,
        "enable_lbs_fallback": ENABLE_LBS_FALLBACK,
        "gnss_followup_timeout_s": GNSS_FOLLOWUP_TIMEOUT_S,
        "heartbeat_interval_s": HEARTBEAT_INTERVAL_S,
        "checkin_enabled": CHECKIN_ENABLED,
        "checkin_interval_s": CHECKIN_INTERVAL_S,
        "checkin_grace_s": CHECKIN_GRACE_S,
        "low_batt_v": LOW_BATT_V,
        "tz_offset_h": TZ_OFFSET_H,
    }


def merge_config(base_cfg, patch):
    """安全合并配置更新，并做数值范围护栏校验。"""
    out = dict(base_cfg)
    if not isinstance(patch, dict):
        return out

    str_keys = ("worker_id", "worker_name", "team_name", "site_name", "mqtt_broker", "topic_prefix")
    for k in str_keys:
        if k in patch and patch[k] is not None:
            s = str(patch[k]).strip()
            if s:
                out[k] = s

    bool_keys = (
        "enable_sms_fallback",
        "sms_on_emergency",
        "enable_voice_escalation",
        "fall_enabled",
        "enable_tts_feedback",
        "enable_gnss",
        "enable_lbs_fallback",
        "checkin_enabled",
    )
    for k in bool_keys:
        if k in patch:
            out[k] = bool(patch[k])

    float_bounds = {
        "freefall_g": (0.15, 0.85),
        "impact_g": (1.5, 7.5),
        "stillness_tol_g": (0.08, 0.8),
        "min_tilt_deg": (0.0, 85.0),
        "low_batt_v": (2.8, 4.3),
    }
    for k, (lo, hi) in float_bounds.items():
        if k in patch and patch[k] is not None:
            try:
                v = float(patch[k])
                out[k] = round(max(lo, min(hi, v)), 3)
            except Exception:
                pass

    int_bounds = {
        "freefall_min_ms": (20, 600),
        "impact_window_ms": (200, 3000),
        "stillness_ms": (300, 15000),
        "cancel_window_ms": (0, 30000),
        "fall_cooldown_ms": (1000, 60000),
        "panic_hold_ms": (500, 5000),
        "tts_speaker_vol": (0, 5),
        "tts_vol": (0, 100),
        "tts_speed": (0, 100),
        "gnss_followup_timeout_s": (10, 300),
        "heartbeat_interval_s": (5, 600),
        "checkin_interval_s": (30, 86400),
        "checkin_grace_s": (5, 300),
        "voice_escalation_delay_s": (5, 300),
        "voice_ring_timeout_s": (10, 60),
        "tz_offset_h": (-12, 14),
    }
    for k, (lo, hi) in int_bounds.items():
        if k in patch and patch[k] is not None:
            try:
                v = int(patch[k])
                out[k] = max(lo, min(hi, v))
            except Exception:
                pass

    if "contacts" in patch and isinstance(patch["contacts"], list):
        cleaned = []
        for item in patch["contacts"][:5]:
            if isinstance(item, dict):
                phone = str(item.get("phone", "")).strip()
                if phone:
                    cleaned.append({
                        "name": str(item.get("name", "紧急联系人")).strip() or "紧急联系人",
                        "phone": phone,
                        "sms": bool(item.get("sms", True)),
                        "voice": bool(item.get("voice", True)),
                    })
        out["contacts"] = cleaned

    return out
