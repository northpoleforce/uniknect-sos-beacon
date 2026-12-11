# 验收与跌倒标定

## 软件检查

安装 `requirements.txt` 后执行：

```bash
python3 -m pytest -q tests/test_sos_beacon.py
python3 tools/calibrate_fall.py
./tools/verify_sos_all.sh
```

测试使用模拟传感器及本地 TCP MQTT 服务。回放中的五组动作是代码生成的数据，适合发现回归，不代表真实动作测试。验收脚本的 L2 使用本地服务和模拟告警；L3 默认跳过。未安装 Node 时脚本会跳过 JavaScript 语法检查，CI 会单独检查。

## 硬件验收

备份设备 `/flash` 后，确认串口、供电、天线与 SIM 状态。下面的命令会刷写设备，可能删除文件或格式化 `/flash`：

```bash
./tools/verify_sos_all.sh --hardware --port /dev/ttyACM0
```

记录运行日期、板卡及固件版本、SIM 与运营商、接线、日志和每项结果。分别验证长按 SOS、取消倒计时、调度台 ACK、掉线恢复、GNSS 位置补发、短信和语音外呼。短信和语音需可用的 SIM 与明确同意接收测试的联系人。自动自检通过不等于每项外设都经人工验证。

## 录制和回放

在受控环境、稳固佩戴和保护人员的前提下录制动作；不要为了采样让人员实际受伤。串口录制会进入设备的 raw REPL，影响设备当前运行：

```bash
python3 tools/calibrate_fall.py --record --port /dev/ttyACM0 --seconds 8 --out fall_trace.csv
python3 tools/calibrate_fall.py --replay fall_trace.csv
python3 tools/calibrate_fall.py --replay fall_trace.csv --freefall-g 0.48 --impact-g 2.35
```

CSV 列为 `t_ms,gx,gy,gz`，加速度单位为 g。分别采集不同佩戴方向、日常作业动作和安全模拟跌倒，保存动作标签、重复次数与采样环境。逐条回放并统计误报和漏报；参数调整后用独立样本复核。不要只用内置五条合成样本得出准确率。
