# 更新日志

本文件记录 `uniknect-sos-beacon` 的版本变化。

## v1.1.0 (2026-12-11)

### 安全与部署加固

- `web/sos_beacon.html` 移除动态告警列表中的内联 `onclick`/`onkeydown` 事件拼接，改为 DOM 事件绑定，并对高德地图链接增加 `safeMapUrl`（`http:`/`https:`）协议校验与全字段 HTML 转义；新增 `tests/frontend_xss.js` 回归测试。
- `server/sos_beacon_server.py` 与 `tools/sos_oneclick.py` 默认监听改为 `127.0.0.1`；补齐安全响应头、`OPTIONS` 405、`Content-Type: application/json` 与 64 KiB JSON 请求体上限保护。
- `scripts/deploy_sos_beacon_cloud.sh` 仅允许 `SCHEME=https`，要求显式指定 `extra-broker`（`host:port` 或 `none`），根路径站点同步前预检完整证书对，Nginx 变更失败自动回滚，子路径片段拒绝非 HTTPS 请求。
- 新增 `tests/test_cloud_deploy_safety.py` 与 `tests/test_http_security.py`，并全量接入 `tools/sos_oneclick.py` 与 GitHub Actions CI。

## v1.0.0 (2026-12-11)

整理 SOS 固件、调度台与配套工具。

### 设备端固件 (`micropython/sos_beacon/`)

- 接入板载 `LIS2DH12TR`（I2C 地址 `0x19`），通过寄存器直配 `100Hz ODR / ±8g` 高分辨率模式，实现自由落体、撞击峰值、躯干倾角变化、撞击后静止四级物理判据与 5 秒本地语音取消窗。
- 支持板载蓝色按键 `SW`（`PC13`）与可选外接手套大按键（`D2 / PF15`）双路并联，覆盖长按 1.5 秒紧急求助、短按取消跌倒误报、短按周期签到以及按住上电进入 `boot.py` 安全模式。
- 拆分告警与定位为两阶段非阻塞流程：告警秒级携带本地缓存坐标发出，后台在 90 秒内每 2 秒轮询 GNSS，锁定后自动补发关联同一 `alert_event_id` 的精准位置。
- 内置 WGS-84 转 GCJ-02 坐标纠偏和高德地图链接生成，补齐 HTTP `Date:` 头硬件 RTC 校时、STM32 2000 纪元对齐与蜂窝 `RSRP / SINR` 换算。
- 采用 EC200U 原生中文 TTS 自动分句队列（每段不超过 36 字符且不超过 110 字节）替代震动反馈，支持可选蜂鸣器（`D3 / PE13`）、三色 LED 与 ST7735 屏幕。
- 实现 `SD:` -> `UFS:` -> `/flash/` 三级持久存储降级与弱网指数退避重传队列，支持 `quectel.SMS` 短信兜底及超时未 ACK 后的 `quectel.Voice` 多联系人顺序外呼。
- 按供电来源区分电量估算与欠压阈值：外接 1S 锂电池分压及模拟测试走 `low_batt_v`（默认 `3.45V`），USB 供电下的 `stm32_vbat` 3.3V 内核轨按 `2.80V~3.30V` 映射百分比并将欠压门限收束至 `2.95V`。

### 服务端与调度台 (`server/`、`web/`)

- 基于 Python 标准库与 SQLite 实现零第三方依赖调度后端，支持 `(device_id, event_id)` 联合主键幂等去重、定位跃迁距离计算、ACK 与结案生命周期审计及主备双 MQTT Broker 同步桥接。
- 内置 `SOSDemoDirector` 演播导演台，复用设备端 `FallDetector` 代码提供 7 类无硬件演示场景。
- 前端页面采用明亮浅色、低饱和度的苹果液态玻璃风格，适配桌面和手机屏幕，所有接口按当前页面路径相对解析，根路径 `/` 与反向代理子路径 `/sos/` 均可直接工作。

### 刷机、校准与运维工具 (`tools/`、`scripts/`、`tests/`)

- 提供 `start_sos_all.sh`、`start_sos_demo.sh`、`verify_sos_all.sh` 一键脚本与 `calibrate_fall.py` 100Hz 真实动作录波回放工具。
- `deploy_sos_beacon.py` 支持 Raw-Paste 流控上传、`tokenize` 无损去注释压缩、UART Break 自动复位、刷前静默底层日志、逐文件写后 SHA-256 校验以及 空间检测及在触发条件下自动 `VfsFat.mkfs` 格式化（会清空闪存）。
- 提供 8 项单元测试与真实环回 TCP MQTT 3.1.1 集成测试，并接入 GitHub Actions CI。

验收脚本默认不刷写设备；添加 `--hardware` 才会执行硬件阶段。
