#!/usr/bin/env bash
# 一键全自动分级验收巡检（L1 单测与跌倒算法基准 + L2 云端业务闭环 + L3 真机硬件自检）
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "${SCRIPT_DIR}/sos_oneclick.py" --mode verify --wait-reset 0 "$@"
