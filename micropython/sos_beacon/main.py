# main.py - 孤岗工人 SOS / 跌倒信标上电自启入口（支持 boot.py 安全模式 + 预留 1.5s Ctrl-C 调试窗口）

import time

if globals().get("_SAFE_MODE", False):
    print("[SOS-BEACON] Safe mode enabled, staying in REPL.")
else:
    print("[SOS-BEACON] Booting in 1.5s... (Press Ctrl-C to enter REPL)")
    time.sleep(1.5)

    from sos_beacon_app import SOSBeaconApp

    app = SOSBeaconApp()
    app.run_forever()
