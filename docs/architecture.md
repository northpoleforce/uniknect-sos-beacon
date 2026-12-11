# 系统架构与通信协议

本文档说明设备端固件、蜂窝通信通道、云端调度引擎与 Web 前端之间的模块边界、核心状态机以及 MQTT / HTTP 接口格式。

## 系统总览

系统分为四层：设备端 MicroPython 固件、4G Cat.1 双通道网络、Python 标准库调度后端以及浏览器看板。云端后端同时支持连接本机私有 Mosquitto 与公共 MQTT Broker，设备指向任一 Broker 都能接入同一个调度台。

```mermaid
flowchart TB
    subgraph EDGE["设备端 (STM32 NUCLEO-F413ZH + QADP-EC200U)"]
        direction TB
        IMU["LIS2DH12TR (I2C 0x19)\n100Hz / ±8g 两级跌倒状态机"]
        BTN["双路 SOS 按键\n板载 SW(PC13) + 外接 D2(PF15)"]
        SENS["电源电压 + 环境传感器\nSTM32 VBAT/ADC + AHT20(0x38) + GL5528(PC5)"]
        APP["主控状态机 (sos_beacon_app.py)\n事件ID生成 / 周期签到 / 低电监测 / 远程调参"]
        LOC["双模定位追踪 (LocationTracker)\n先发缓存定位 -> 后台90s非阻塞补发 GNSS\n内置 WGS-84 -> GCJ-02 纠偏"]
        ST["三级持久存储 (SOSStorage)\nSD: 优先 / UFS: 降级 / Flash 兜底"]
        FB["声光反馈 (BeaconFeedback)\nEC200U 原生中文 TTS + 蜂鸣器(D3) + 三色LED"]
        ESC["兜底与升级 (AlertEscalator)\nquectel.SMS 短信 + quectel.Voice 多人轮询外呼"]

        IMU --> APP
        BTN --> APP
        SENS --> APP
        APP --> LOC
        APP <--> ST
        APP --> FB
        APP --> ESC
    end

    subgraph NET["4G Cat.1 蜂窝网络"]
        MQTT["主通道: MQTT 3.1.1 (支持主备双 Broker)\nalert / location / heartbeat / state / cmd"]
        SMSV["兜底与升级: 运营商 SMS + VoLTE 语音\n(需 S501=USIM 可通话手机卡)"]
    end

    subgraph CLOUD["云端调度后端 (Python 标准库 + SQLite)"]
        BRIDGE["双 Broker 双向桥接 (sos_beacon_server.py + mqtt_lite.py)"]
        ENG["调度与去重引擎 (sos_beacon_engine.py)\n(device_id, event_id) 幂等去重 / 定位关联 / 生命周期审计"]
        DEMO["演播导演台 (SOSDemoDirector)\n复用 FallDetector 零硬件演练 7 类场景"]
        BRIDGE <--> ENG
        DEMO <--> ENG
    end

    subgraph VIEW["调度台与手机端"]
        WEB["web/sos_beacon.html\n浅色液态玻璃界面 / 地图跃迁 / 跌倒波形 / 远程调参"]
        PHONE["家人与调度员手机\n接收含高德链接的 SMS 或接听外呼电话"]
    end

    APP <--> MQTT <--> BRIDGE
    ESC --> SMSV --> PHONE
    ENG <--> WEB
```

## 两级跌倒检测状态机

代码位于 `micropython/sos_beacon/sos_fall.py`，STM32 固件与 PC 端离线校准脚本共用同一份实现。算法通过五步过滤工地常见误触发（电钻震动、蹲起、跳下台阶后继续行走、垂直跳下站稳）：

1. **站姿重力基准**：空闲态下持续用低通滤波更新站立重力方向向量，三轴合加速度 $|\vec{a}| = \sqrt{a_x^2 + a_y^2 + a_z^2}$ 位于 `1.0g` 附近。
2. **自由落体窗**：合加速度低于 `freefall_g`（默认 `0.48g`）并持续至少 `freefall_min_ms`（默认 `80ms`）才进入撞击等待态。
3. **撞击减速峰值**：失重结束后的 `impact_window_ms`（默认 `900ms`）内必须出现不小于 `impact_g`（默认 `2.35g`）的峰值。上电初始化通过直接写 `LIS2DH12TR` 寄存器（`0x20=0x57`、`0x23=0xA8`）切到 `100Hz / ±8g`，防止默认 `±2g` 量程把真实撞击峰值削平。
4. **倾角与静止确认**：撞击后留 `250ms` 让余震衰减，随后在 `stillness_ms`（默认 `2200ms`）窗口内统计波动。如果波动超过 `±0.28g` 达到 6 次（落地后继续起身走动），或摔前摔后重力向量夹角小于 `min_tilt_deg`（默认 `35°`，身体仍然直立），状态机直接回到空闲态。
5. **本地 5 秒防误报倒计时**：满足全部物理条件后进入 `PRE_ALERT`，红蓝灯交替快闪并语音播报倒计时。短按 `SW` 或外接 `D2` 按键即取消误报并上报 `fall_cancelled`；倒计时耗尽才正式发出 `fall` 告警并附带加速度波形数组。

```mermaid
stateDiagram-v2
    [*] --> IDLE: "100Hz 连续采样 + 跟踪直立重力基准"
    IDLE --> FREEFALL: "|a| < 0.48g"
    FREEFALL --> IDLE: "失重时间 < 80ms"
    FREEFALL --> IMPACT_WAIT: "失重 >= 80ms"
    IMPACT_WAIT --> IDLE: "900ms 内无有效撞击"
    IMPACT_WAIT --> STILLNESS: "撞击峰值 |a| >= 2.35g"
    STILLNESS --> IDLE: "2.2s 内起身活动 或 躯干倾角变化 < 35°"
    STILLNESS --> PRE_ALERT: "倒伏且静止达标 (启动 5s 语音倒计时)"
    PRE_ALERT --> COOLDOWN: "5s 内短按取消 -> 上报 fall_cancelled"
    PRE_ALERT --> COOLDOWN: "倒计时耗尽 -> 正式发出 fall 告警"
    COOLDOWN --> IDLE: "12s 冷却防抖结束"
```

## 软件主循环调度

为了避免耗时的网络收发和 GNSS 轮询拖慢 100Hz 跌倒采样，`SOSBeaconApp` 把主循环拆成 10ms 高频步进（`step_fast`）和 250ms 低频步进（`step_slow`）：

```mermaid
flowchart TD
    BOOT["上电 / 软复位 -> boot.py 安全模式检查"] --> INIT["SOSBeaconApp.boot()\n初始化 Audio TTS / 4G 注网 / HTTP RTC 校时 / GNSS / MQTT"]
    INIT --> LOOP["进入主循环 (每 10ms 执行一次 step_fast)"]
    LOOP --> BTN["扫描双路按键 SW(PC13) 与 D2(PF15)"]
    BTN -->|"长按 >= 1.5s"| PANIC["触发 panic 告警"]
    BTN -->|"短按"| CHK{"处于跌倒 5s 倒计时?"}
    CHK -->|"是"| CANCEL["取消跌倒误报 -> 上报 fall_cancelled"]
    CHK -->|"否"| CHECKIN["完成安全签到 -> 重置失联倒计时"]
    LOOP --> IMU["100Hz 直读 LIS2DH12TR(±8g) -> FallDetector.update()"]
    IMU -->|"pre_alert"| PRE["红蓝快闪 + 语音播报 5s 取消倒计时"]
    IMU -->|"fall_confirmed"| FALL["触发 fall 告警"]
    LOOP --> SLOW{"距上次低频步进 >= 250ms?"}
    SLOW -->|"否"| LOOP
    SLOW -->|"是"| SL["step_slow(): 检查 MQTT 下行指令(ACK/调参)\n推进非阻塞 GNSS 跟随补发\n推进语音多联系人轮询\n弱网离线队列退避补传\n每 5s 检查电量与签到超时 / 周期上报心跳"]
    SL --> LOOP
```

## 非阻塞定位、弱网落盘与电源监测

- **两阶段定位**：日常后台每 30 秒刷新一次 GNSS 并落盘缓存。告警触发时毫秒级携带缓存坐标和 `location_age_s`（无缓存标 `locating`）立刻发出，同步启动 90 秒非阻塞追踪窗（每 2 秒轮询一次 GNSS）。拿到 3D 定位后往 `.../location` 主题补发关联同一 `alert_event_id` 的消息。
- **坐标系纠偏**：设备端 `sos_geo.py` 与服务端共用 `wgs84_to_gcj02()`，生成的 `https://uri.amap.com/marker?position=<gcj_lon>,<gcj_lat>&name=SOS` 链接已做偏转修正。
- **三级持久化队列**：`sos_storage.py` 优先使用 `SD:` TF 卡，无卡降级到 `UFS:`，若并发 TTS 播报期间 `UFS:` 抛 `[Errno 5] EIO` 自动切换到 STM32 本地 `/flash/`。弱网重传采用 3 秒起、最高 30 秒的指数退避。
- **供电来源区分**：外接锂电池分压（`adc`）和模拟电池测试（`sim`）按 1S LiPo 曲线换算百分比，低电门限走配置项 `low_batt_v`（默认 `3.45V`）；USB 供电下读取的 STM32 内核 3.3V 轨（`stm32_vbat`）按 `2.80V~3.30V` 映射百分比，欠压告警门限收束至 `2.95V`，防止插入 USB 时误报低电。

## MQTT 通信协议

默认主题前缀为 `uniknect/sos_beacon`，设备 ID 默认为 `sos_beacon_01`：

| 方向 | 主题 | 用途 | 核心字段 |
| :--- | :--- | :--- | :--- |
| 设备 -> 云端 | `uniknect/sos_beacon/<device_id>/alert` | 紧急告警与低电预警 | `event_id`, `seq`, `type` (`panic` / `fall` / `missed_checkin` / `low_battery`), `worker_id`, `worker_name`, `voltage_v`, `battery_pct`, `lat`, `lon`, `loc_source`, `location_age_s`, `amap_url`, `fall_metrics`, `sms_sent`, `queued_retry` |
| 设备 -> 云端 | `uniknect/sos_beacon/<device_id>/location` | 告警后非阻塞补发的 GNSS 定位 | `event_id`, `alert_event_id`, `lat`, `lon`, `loc_source`, `fix_mode`, `satellites`, `hdop`, `altitude`, `location_age_s`, `amap_url` |
| 设备 -> 云端 | `uniknect/sos_beacon/<device_id>/heartbeat` | 周期心跳、取消误报、签到与语音外呼进度 | `type` (`heartbeat` / `checkin` / `fall_cancelled` / `voice_escalation`), `worker_id`, `voltage_v`, `rsrp`, `sinr`, `fall_metrics`, `voice_event` |
| 设备 -> 云端 | `uniknect/sos_beacon/<device_id>/state` | 启动状态、配置快照与环境遥测 | `worker_id`, `worker_name`, `team_name`, `site_name`, `voltage_v`, `battery_pct`, `storage_media`, `queue_size`, `checkin_remaining_s`, `env`, `config` |
| 云端 -> 设备 | `uniknect/sos_beacon/<device_id>/cmd` | 调度台下行控制与远程热调参 | `cmd`: `ack_alert` / `resolve_alert` / `update_config` / `checkin` / `speak` / `trigger_panic` / `trigger_fall` / `simulate_offline` / `simulate_battery` / `sync_time` / `status` |

## 云端 HTTP REST API

调度服务由 `server/sos_beacon_server.py` 托管（默认端口 `8091`），前端页面通过 `apiUrl()` 计算相对路径调用以下接口：

| 方法 | 路径 | 说明 |
| :--- | :--- | :--- |
| `GET` / `HEAD` | `/` | 返回前端页面 `web/sos_beacon.html` |
| `GET` / `HEAD` | `/api/health` | 服务健康检查，返回 `ok`、双 Broker 连接状态与统计计数 |
| `GET` | `/api/overview` | 看板聚合数据（在线信标、告警列表、统计摘要、审计时间线、Broker 状态） |
| `GET` | `/api/alerts` | 按 `device_id`、`status`、`limit` 查询告警列表 |
| `GET` | `/api/timeline` | 按 `device_id`、`limit` 查询全链路审计时间线 |
| `POST` | `/api/alerts/ack` | 受理告警并经 MQTT 向设备下发 `ack_alert`（触发设备中文安抚播报并中止语音外呼） |
| `POST` | `/api/alerts/resolve` | 结案解除告警并通知设备恢复待机 |
| `POST` | `/api/config` | 向指定设备下发 `update_config` 远程修改工号、跌倒阈值、联系人等参数 |
| `POST` | `/api/command` | 向指定设备透传任意下行指令（如 `speak`、`checkin`、`simulate_offline`） |
| `POST` | `/api/ingest/alert` | HTTP 直推告警入口（便于无 MQTT 环境集成测试，同样走 `(device_id, event_id)` 幂等去重） |
| `POST` | `/api/ingest/location` | HTTP 直推跟随定位入口，自动关联 `alert_event_id` 并计算跃迁距离 |
| `POST` | `/api/demo/<scenario>` | 触发演播导演台场景：`panic_followup`、`fall_waveform`、`fall_cancelled`、`offline_retry`、`missed_checkin`、`low_battery`、`voice_escalation`、`reset` |
