#!/usr/bin/env bash
# 零硬件一键演示：直接拉起应急调度台 + 内置演播导演台，手机/电脑浏览器打开即可全流程验收
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "${SCRIPT_DIR}/sos_oneclick.py" --mode demo "$@"
