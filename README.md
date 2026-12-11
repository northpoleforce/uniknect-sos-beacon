# 工地孤岗 SOS 与跌倒报警信标（UniKnect SOS Beacon）

> **安全风险：**本项目是孤岗求助原型，不能替代现场监护和应急制度。HTTP API 没有内建身份认证，能访问的人可查看和处理告警或下发配置。默认公共 MQTT 使用明文连接，消息可能被读取或伪造。不要在公共 Broker 传输人员身份、位置或联系人信息；部署前须限制访问并配置受保护的消息通道。

一套面向电力外线检修、油气井场巡检、夜间变电站值班和偏远工地作业的 4G 孤岗报警原型。设备直接通过 LTE Cat.1 蜂窝网上报，不依赖 WiFi 或手机蓝牙，长按按键可触发求救，意外摔倒且倒地不动时自动进入 5 秒语音取消倒计时，无人取消则上云告警并持续补发卫星坐标。

硬件基于移远 UniKnect Gen1 Pro 套件（`STM32 NUCLEO-F413ZH` 主控叠插 `QADP-EC200UCNAA-Arduino` 载板），设备端运行 MicroPython 1.27，云端调度后端只用 Python 标准库和内置 SQLite，前端调度台采用浅色低饱和度的液态玻璃风格并同时适配电脑与手机浏览器。

> 本项目为原理验证原型（Demo / PoC），未经过生命安全设备认证，不可替代工地强制人工签到、现场监护和个人防护制度。

## 核心功能

- **人工紧急求救**：长按板载蓝色键 `SW`（或外接手套大按键 `D2`）1.5 秒立刻触发 `panic` 告警，喇叭通过 EC200U 原生中文 TTS 播报求救提示，调度台弹出告警条并显示工号、电池电压、坐标、位置年龄和高德导航链接。
- **100Hz 两级跌倒检测**：直接写寄存器将 `LIS2DH12TR`（I2C `0x19`）配置为 `100Hz / ±8g` 高分辨率模式，按直立重力基准、自由落体（`<0.48g` 且持续 `≥80ms`）、着地撞击（`≥2.35g`）、躯干倾角变化（`≥35°`）加撞击后静止（`2.2s`）四级物理条件过滤日常动作，随后给出 5 秒本地语音倒计时让本人短按取消误报，超时才正式发 `fall` 告警并附带加速度波形。
- **非阻塞定位与后台补发 GNSS**：告警发出时不阻塞等待卫星冷启动，立刻带上本地缓存坐标与 `location_age_s` 上云，同时在后台开启 90 秒非阻塞追踪窗（每 2 秒轮询一次 GNSS）。取得定位后补发关联同一 `alert_event_id` 的位置，地图钉点自动跃迁并更新高德 GCJ-02 链接。
- **弱网落盘与多级升级**：MQTT 失败时告警自动写入本地队列（`SD:` 优先、`UFS:` 降级、`/flash/` 兜底），网络恢复后指数退避重发，云端按 `(device_id, event_id)` 联合主键幂等去重；插上支持短信与通话的实体 USIM 卡后，支持 `quectel.SMS` 短信兜底与超时未 ACK 后的 `quectel.Voice` 多联系人顺序外呼。
- **周期心跳签到与远程热调参**：超时未短按签到触发 `missed_checkin` 告警，电量低于门限触发 `low_battery`；工号、跌倒阈值、取消窗、签到间隔和紧急联系人号码都能在网页修改后走 MQTT 下发到板子并掉电保存。

## 三种运行方式

| 运行方式 | 适用场景 | 前置准备 |
| :--- | :--- | :--- |
| 无硬件演播演示 | 体验调度台界面、跌倒波形、GNSS 跃迁与弱网去重 | 一台装有 Python 和宿主机依赖的电脑 |
| 真机本地联调 | 连接开发板刷入固件、实测传感器、4G/MQTT 和按键跌倒 | UniKnect 套件 + 4G/GNSS 天线 + 8Ω 喇叭 + 5V/2A 独立电源 + Micro-USB 线 |
| 自有 Linux 云主机长期在线 | 手机与多终端通过 HTTPS 随时访问，支持双 Broker 接入 | 自有 Linux 服务器、HTTPS 证书和访问控制 |

## 快速开始

### 1. 无硬件直接体验调度台

服务端仅使用 Python 标准库。一键脚本还需要串口工具依赖：

```bash
git clone https://github.com/northpoleforce/uniknect-sos-beacon.git
cd uniknect-sos-beacon
python3 -m pip install -r requirements.txt
./tools/start_sos_demo.sh --host 127.0.0.1 --no-mqtt
```

启动后浏览器打开终端打印的地址（默认 `http://127.0.0.1:8091/`）。点击右侧演播面板里的按钮，即可验证 SOS 3 秒补发 GNSS 跃迁、真实 `FallDetector` 两级跌倒波形、误报短按取消、弱网重复告警去重、多联系人语音轮询和远程下发参数。

### 2. 接入开发板一键刷机与联调

刷机脚本会删除设备 `/flash` 中不属于本项目的 Python 文件；满足脚本中的空间判断条件时还会格式化 `/flash`，清除其中所有数据。请先备份并确认设备。

先安装宿主机串口刷机与测试依赖：

```bash
pip install -r requirements.txt
```

核对硬件拨码（`S201=DC/USB`、`S501=ESIM` 或 `USIM`、`S502=MCU/ARDU`、`J308` 短接 `1-3` 与 `2-4`、`J202` 短接自动开机、`JP3` 保持 `3-4`），接好 `J101` 4G 天线、`J102` 无源 GNSS 天线、`J402` 喇叭与 5V/2A 独立电源，再用 Micro-USB 线连接 NUCLEO 顶部的 `CN1` 口：

```bash
# 一键清理旧代码、压缩并 SHA-256 校验刷入全部 11 个模块、跑实机自检并启动本地调度台
./tools/start_sos_all.sh --demo-fast

# 若已切换 S501=USIM 并插入可通话发短信的普通手机卡，刷机时可直接写入工号与紧急联系人
./tools/start_sos_all.sh --worker-id W-2026-008 --worker-name 李明 --phone 13800138000 --enable-sms --enable-voice --demo-fast
```

### 3. 运行自动化验收

默认运行本机测试和演示接口检查，不操作硬件：

```bash
./tools/verify_sos_all.sh
```

如需执行会刷写设备的 L3 硬件验收，备份设备数据后运行 `./tools/verify_sos_all.sh --hardware`。

调度台没有内置用户认证；默认公共 MQTT Broker 也不适合传输人员身份和位置。公网部署前请配置访问控制与受保护的消息通道，详见 [云端部署](docs/cloud-deployment.md)。

## 目录结构

```text
uniknect-sos-beacon/
├── micropython/sos_beacon/         # 设备端 MicroPython 固件（刷入 STM32 /flash）
│   ├── boot.py                     # 安全模式引导（按住 SW 上电直达 REPL）
│   ├── main.py                     # 上电自启入口（预留 1.5s 调试窗口）
│   ├── sos_config.py               # 默认配置、跌倒阈值、联系人与参数范围校验
│   ├── sos_clock.py                # STM32 2000 纪元对齐与 HTTP Date 头 RTC 校时
│   ├── sos_geo.py                  # WGS-84 转 GCJ-02 纠偏、高德链接、SINR/电量换算
│   ├── sos_storage.py              # SD / UFS / Flash 三级持久存储与离线重试队列
│   ├── sos_fall.py                 # 100Hz 两级跌倒状态机（MCU 与 PC 校准同源）
│   ├── sos_sensors.py              # LIS2DH12TR(100Hz/±8g) 直读、双路按键与电压/环境
│   ├── sos_feedback.py             # EC200U 原生中文 TTS 安全分句、蜂鸣器与 LED/LCD
│   ├── sos_comms.py                # 非阻塞 GNSS 追踪、MQTT 通信与 SMS/Voice 升级
│   └── sos_beacon_app.py           # 主控状态机（10ms 高频采样 + 250ms 低频调度）
├── server/                         # 云端调度后端与虚拟信标（零第三方依赖）
│   ├── mqtt_lite.py                # 标准库 MQTT 3.1.1 客户端
│   ├── sos_beacon_engine.py        # SQLite 幂等去重、定位关联与生命周期审计引擎
│   ├── sos_beacon_server.py        # HTTP REST API、双 Broker 桥接与演播导演台
│   └── simulate_sos_beacon.py      # 命令行虚拟信标（复用设备端主控代码）
├── web/
│   └── sos_beacon.html             # 浅色低饱和度液态玻璃风格应急调度台前端
├── tools/                          # 一键刷机、演示、验收与 100Hz 录波调参工具
│   ├── sos_oneclick.py             # 总控脚本（自动清空间、刷机、自检与启看板）
│   ├── start_sos_all.sh            # 真机一键刷入、自检并启动调度台
│   ├── start_sos_demo.sh           # 无硬件一键启动调度台与演播导演台
│   ├── verify_sos_all.sh           # L1~L3 分级自动化验收脚本
│   ├── deploy_sos_beacon.py        # Raw-Paste 压缩上传、SHA-256 校验与 闪存清理
│   └── calibrate_fall.py           # 100Hz 动作录制与离线阈值回放评估工具
├── scripts/
│   └── deploy_sos_beacon_cloud.sh  # 自有 Linux VPS 一键部署脚本（支持根路径与子路径）
├── tests/
│   └── test_sos_beacon.py          # 8 项单元测试与本地环回 TCP MQTT 集成测试
├── docs/                           # 分主题维护文档
├── .github/workflows/ci.yml        # GitHub Actions 持续集成校验
├── CHANGELOG.md                    # 版本更新记录
├── CONTRIBUTING.md                 # 参与贡献与代码维护约定
├── LICENSE                         # MIT 开源许可
└── requirements.txt                # 宿主机刷机与测试依赖
```

## 验证范围

本仓库的自动化测试覆盖跌倒状态机、告警处理、位置补发和本地 MQTT 环回。内置的五组回放数据由程序生成，用来检查特定输入下的行为，不能据此推断真实场景的误报率或漏报率。

历史调试记录提到过真机传感器和网络测试，但本仓库没有完整原始日志与测试条件，暂不将其列为可复核的验收结果。真实 GNSS、短信、语音、断网恢复和现场跌倒表现需要按 [验收与标定](docs/acceptance-and-calibration.md) 单独记录。

## 文档导航

| 文档 | 内容 |
| :--- | :--- |
| [docs/README.md](docs/README.md) | 按使用场景整理的文档索引 |
| [docs/quickstart.md](docs/quickstart.md) | 物料清单、接线图、6 处拨码核对、引脚灯态与动手复现步骤 |
| [docs/architecture.md](docs/architecture.md) | 系统框图、跌倒状态机、非阻塞定位、MQTT 主题与 HTTP REST API 协议 |
| [docs/cloud-deployment.md](docs/cloud-deployment.md) | 自有 Linux VPS 部署 systemd、Nginx HTTPS、子路径挂载与双 Broker 接入 |
| [docs/acceptance-and-calibration.md](docs/acceptance-and-calibration.md) | L1~L4 分级验收清单与 `calibrate_fall.py` 100Hz 实机录波调参指南 |
| [docs/troubleshooting.md](docs/troubleshooting.md) | 实机开发遇到的 8 个工程问题、对应解法与故障速查表 |
| [docs/project-story.md](docs/project-story.md) | 完整项目复盘、关键代码说明与串口实测原始记录 |
