#!/usr/bin/env bash
# 一键全自动：检测串口(自动等按RESET复位) -> 刷入最新固件 -> 硬件与4G/MQTT自检 -> 启动调度台 -> 实时串口监视
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "${SCRIPT_DIR}/sos_oneclick.py" --mode up "$@"
