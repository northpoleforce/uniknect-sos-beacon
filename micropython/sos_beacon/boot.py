# boot.py - STM32 安全模式引导（按住蓝色 SW 键上电/复位可跳过 main.py 直达 REPL 防变砖）

import machine
import pyb

_SAFE_MODE = False
try:
    _sw = machine.Pin("SW", machine.Pin.IN)
    if _sw.value() == 1:
        _SAFE_MODE = True
        print("[BOOT] Safe mode active (SW held): skipping main.py")
except Exception:
    pass

if not _SAFE_MODE:
    pyb.main("main.py")
