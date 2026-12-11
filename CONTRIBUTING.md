# 参与贡献与维护说明

欢迎提 Issue 反馈硬件兼容差异、补充不同载板版本的实测表现，或者提交 PR 改进固件算法与调度台功能。

## 开发环境准备

云端调度后端（`server/`）和跌倒回放脚本（`tools/calibrate_fall.py`）只依赖 Python 3.8 及以上版本的标准库。刷写开发板或运行单元测试前，安装宿主机工具依赖即可：

```bash
pip install -r requirements.txt
```

前端内联 JavaScript 语法检查用到 Node.js（`node --check`），建议安装 Node 18 或更高版本。

## 代码维护约定

### 保持服务端零第三方依赖

`server/` 下的模块只使用 Python 标准库和内置 `sqlite3`。在树莓派、旧笔记本或新装好的云主机上拉下来就能直接运行，省去维护虚拟环境和依赖冲突的成本。

### 保持跌倒算法双端同源

`micropython/sos_beacon/sos_fall.py` 同时运行在 STM32 MicroPython 和 PC 端的 `tools/calibrate_fall.py`、`server/sos_beacon_server.py` 里。修改这个文件时，不要引入 CPython 独有的标准库或类型语法，避免在板子上 `ImportError` 或 `SyntaxError`。

### 改动前端保持相对路径请求

`web/sos_beacon.html` 需要同时兼容本地根路径（`http://127.0.0.1:8091/`）和反向代理子路径（例如 `https://example.com/sos/`）。新增接口调用请统一走 `apiUrl("api/...")`，不要写死以 `/` 开头的绝对路径。

### 不提交运行产物和敏感信息

以下内容已被 `.gitignore` 忽略，提交前仍建议跑一遍 `git status` 核对：

- `*.db`、`*.db-wal`、`*.db-shm`、`*.csv`、`*.jsonl` 等本地运行数据与录波文件
- 私人云服务器 IP、私有域名、SSH 主机别名、MQTT 账号密码
- 真实手机号码和包含个人隐私位置的精确 GPS 坐标（测试和示例请使用公开地标与占位号码）

### 提交前运行完整自检

提交代码或发起 PR 前，先确保以下检查全部通过：

```bash
python3 tools/calibrate_fall.py
python3 -m pytest -v tests/test_sos_beacon.py
./tools/verify_sos_all.sh
```

验收脚本默认跳过硬件。只有显式传入 `--hardware` 才会尝试刷写；刷写可能删除或格式化设备 `/flash`，操作前请备份。L2 使用本地内存数据库与模拟事件，不代表云服务或实机测试通过。

## 分支与提交习惯

- 开发新特性或修复问题建议从 `main` 切出短分支，例如 `fix/stm32-vbat-threshold` 或 `feat/export-audit-csv`。
- 提交信息直接写明改了什么以及原因，中文或英文均可。

## 提交硬件相关 Issue 时建议附带的信息

1. 载板丝印版本（例如 `QADP-EC200UCNAA-Arduino` V1.0 或 V1.1）与 MicroPython 固件版本。
2. `S201`、`S501`、`S502`、`J308`、`J202` 五处拨码与跳线的当前位置。
3. 完整的串口启动日志或 `./tools/verify_sos_all.sh` 输出原文。
