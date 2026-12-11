# 文档索引

这里的文档按实际使用场景拆分成独立文件，每个文件只覆盖一类问题，方便直接查阅或按需维护。

| 使用场景 | 推荐文档 | 主要内容 |
| :--- | :--- | :--- |
| 组装硬件、刷机并把项目跑起来 | [quickstart.md](quickstart.md) | 物料清单（不含单价）、物理接线图、6 处拨码核对、按键灯态说明、本地演示与真机刷写命令 |
| 理解代码结构与二次开发 | [architecture.md](architecture.md) | 系统方案框图、100Hz 两级跌倒状态机、非阻塞定位补发、软件主循环、MQTT 主题与 HTTP API 定义 |
| 部署到自有云服务器供公网访问 | [cloud-deployment.md](cloud-deployment.md) | Mosquitto 搭建、systemd 守护、Nginx 根路径与子路径 HTTPS 反代、双 Broker 桥接和健康探活 |
| 做系统验收或微调佩戴跌倒阈值 | [acceptance-and-calibration.md](acceptance-and-calibration.md) | L1~L4 分级验收步骤、5 类工地正负动作样本说明、`calibrate_fall.py` 录波与离线回放评估 |
| 排查刷机、传感器、网络或供电报错 | [troubleshooting.md](troubleshooting.md) | 8 个实机工程问题的根因与修复方案（含 FatFs 孤儿簇泄漏与 USB 低电误报）、常见故障速查表 |
| 通读完整项目背景与实测记录 | [project-story.md](project-story.md) | 项目立项背景、硬件与算法权衡、关键代码片段、实机测试数据原文与后续外场改进清单 |

仓库根目录还包含面向协作维护的基础文档：

- [../README.md](../README.md)：仓库总览与 5 分钟快速上手
- [../CONTRIBUTING.md](../CONTRIBUTING.md)：开发环境、零依赖约定、提 PR 前自检与 Issue 反馈模板
- [../CHANGELOG.md](../CHANGELOG.md)：版本变更记录
