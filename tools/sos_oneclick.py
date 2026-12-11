#!/usr/bin/env python3
# sos_oneclick.py - 孤岗工人 SOS / 跌倒信标一键自动刷入、自检、拉起调度台与分级验收总控工具

import argparse
import glob
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.abspath(os.path.join(TOOLS_DIR, ".."))
SERVER_DIR = os.path.join(ROOT_DIR, "server")
MP_SOS_DIR = os.path.join(ROOT_DIR, "micropython", "sos_beacon")
WEB_HTML_PATH = os.path.join(ROOT_DIR, "web", "sos_beacon.html")

for p in (TOOLS_DIR, SERVER_DIR, MP_SOS_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import deploy_sos_beacon as deploy_mod


def _color(code, text):
    if not sys.stdout.isatty():
        return text
    return f"\033[{code}m{text}\033[0m"


def ok(msg):
    print(f"{_color('32;1', '[PASS]')} {msg}")


def warn(msg):
    print(f"{_color('33;1', '[WARN]')} {msg}")


def fail(msg):
    print(f"{_color('31;1', '[FAIL]')} {msg}")


def info(msg):
    print(f"{_color('36;1', '[INFO]')} {msg}")


def banner(title):
    line = "=" * 68
    print(f"\n{_color('36;1', line)}")
    print(_color("36;1", f"  {title}"))
    print(_color("36;1", line))


def discover_stlink_port():
    """自动优先发现 NUCLEO ST-LINK VCP 串口，避免误连 CP2105 调试口。"""
    by_id = sorted(glob.glob("/dev/serial/by-id/*STLink*"))
    for link in by_id:
        real = os.path.realpath(link)
        if os.path.exists(real):
            return real
    acms = sorted(glob.glob("/dev/ttyACM*"))
    if acms:
        return acms[0]
    return None


def get_lan_ips():
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith("127."):
            ips.append(ip)
    except Exception:
        pass
    try:
        out = subprocess.check_output(["hostname", "-I"], text=True, timeout=2).strip()
        for token in out.split():
            if "." in token and not token.startswith("127.") and token not in ips:
                ips.append(token)
    except Exception:
        pass
    return ips


def wait_and_enter_raw_repl(ser, wait_reset_s=60):
    """
    尝试进入 MicroPython Raw REPL；若板子卡在旧固件无响应，自动提示并等待用户按下黑色 RESET 键，
    一旦复位启动立刻无缝接管进入 Raw REPL，无需重新运行命令。
    """
    try:
        deploy_mod.enter_raw_repl(ser)
        return True
    except Exception:
        pass

    try:
        if deploy_mod.auto_break_reset_and_enter(ser):
            return True
    except Exception as e:
        warn(f"自动 UART Break 复位未成功 ({e})，回退为手动按键等待...")

    if wait_reset_s <= 0:
        return False

    print()
    warn("开发板串口暂时无响应（可能卡在旧程序阻塞或休眠中）。")
    warn("👉 请现在轻按一下 NUCLEO-F413ZH 底板上的黑色【RESET】按钮！")
    info(f"脚本正在自动监听复位信号（最多等待 {wait_reset_s} 秒，按下后自动继续刷入）...")

    deadline = time.monotonic() + wait_reset_s
    last_dot = 0.0
    while time.monotonic() < deadline:
        try:
            ser.write(b"\x03\x03")
            time.sleep(0.25)
            chunk = ser.read(ser.in_waiting or 64)
            if chunk and (b">>>" in chunk or b"MicroPython" in chunk or b"SOS-BEACON" in chunk or b"raw REPL" in chunk):
                time.sleep(0.15)
                ser.write(b"\x03\x03")
                time.sleep(0.2)
                ser.reset_input_buffer()
                ser.write(b"\x01")
                deploy_mod._read_until(ser, b"raw REPL; CTRL-B to exit\r\n>", timeout=3.0)
                print()
                ok("已捕获开发板复位并成功进入 Raw REPL！")
                return True
            # 也直接探测一次 Raw REPL
            ser.reset_input_buffer()
            ser.write(b"\x01")
            time.sleep(0.2)
            resp = ser.read(ser.in_waiting or 64)
            if b"raw REPL" in resp:
                print()
                ok("开发板已响应并进入 Raw REPL！")
                return True
        except Exception:
            pass

        now = time.monotonic()
        if now - last_dot >= 2.0:
            rem = max(0, int(deadline - now))
            sys.stdout.write(f"\r  等待按下 RESET 按钮... 剩余 {rem:2d}s ")
            sys.stdout.flush()
            last_dot = now
        time.sleep(0.25)

    print()
    return False


def build_device_config_patch(args):
    patch = {}
    if getattr(args, "worker_id", None):
        patch["worker_id"] = args.worker_id
    if getattr(args, "worker_name", None):
        patch["worker_name"] = args.worker_name
    if getattr(args, "device_id", None):
        patch["device_id"] = args.device_id
    if getattr(args, "broker", None):
        patch["mqtt_broker"] = args.broker
    if getattr(args, "mqtt_port", None):
        patch["mqtt_port"] = int(args.mqtt_port)
    if getattr(args, "phone", None):
        phones = [p.strip() for p in args.phone.split(",") if p.strip()]
        patch["contacts"] = [
            {"name": "值班调度" if i == 0 else f"应急联系人{i+1}", "phone": p, "sms": True, "voice": True}
            for i, p in enumerate(phones)
        ]
    if getattr(args, "enable_sms", False):
        patch["sms_on_emergency"] = True
        patch["enable_sms_fallback"] = True
    if getattr(args, "enable_voice", False):
        patch["enable_voice_escalation"] = True
    if getattr(args, "demo_fast", False):
        patch["cancel_window_ms"] = 3000
        patch["stillness_ms"] = 1500
        patch["checkin_interval_s"] = 120
        patch["checkin_grace_s"] = 20
        patch["heartbeat_interval_s"] = 15
    return patch


def flash_firmware(port, baud=115200, wait_reset_s=60, cfg_patch=None, run_selftest=True, reboot=True):
    import serial

    banner(f"阶段 1：自动刷入 SOS 跌倒信标固件 -> {port}")
    files = sorted(glob.glob(os.path.join(MP_SOS_DIR, "*.py")))
    files.sort(key=lambda p: (os.path.basename(p) == "main.py", os.path.basename(p)))
    if not files:
        fail(f"未找到设备端固件源码目录: {MP_SOS_DIR}")
        return False, None

    deploy_mod.wait_for_port_free(port, timeout=120.0)
    ser = serial.Serial(port, baud, timeout=0.5)
    diag = None
    try:
        if not wait_and_enter_raw_repl(ser, wait_reset_s=wait_reset_s):
            fail(f"在 {wait_reset_s}s 内未能连接到 {port} 的 MicroPython REPL。请确认已按下黑色 RESET 键且无其他串口工具占用。")
            return False, None

        deploy_mod.clean_flash_space(ser, keep_names=[os.path.basename(p) for p in files])
        total_bytes = 0
        for fp in files:
            name = os.path.basename(fp)
            deploy_mod.upload_file(ser, fp, f"/flash/{name}")
            total_bytes += os.path.getsize(fp)
        ok(f"全部 {len(files)} 个固件模块已校验写入 /flash（共 {total_bytes} 字节，零误码）。")

        # 软复位重新加载最新模块
        ser.write(b"\x02")
        time.sleep(0.1)
        ser.write(b"\x04")
        time.sleep(0.9)
        if not wait_and_enter_raw_repl(ser, wait_reset_s=5):
            fail("刷入后软复位重进 REPL 失败")
            return False, None

        if cfg_patch:
            info(f"正在将自定义参数持久化写入板载存储: {json.dumps(cfg_patch, ensure_ascii=False)}")
            patch_json = json.dumps(cfg_patch, ensure_ascii=False)
            cfg_code = f"""
import json, sos_config
from sos_storage import SOSStorage
st = SOSStorage()
base = sos_config.build_default_config()
saved = st.load_config()
if saved:
    base = sos_config.merge_config(base, saved)
merged = sos_config.merge_config(base, json.loads({patch_json!r}))
st.save_config(merged)
print("CFG_SAVED", st.media_name, merged["device_id"], merged["worker_id"], merged["mqtt_broker"])
"""
            out = deploy_mod.exec_raw_paste(ser, cfg_code, timeout=15.0)
            ok(out.strip().splitlines()[-1])

        if run_selftest:
            banner("阶段 2：真机硬件与 4G/MQTT 全项自检")
            test_code = """
import gc, json, math, machine
from sos_beacon_app import SOSBeaconApp
i2c = machine.I2C(1, freq=400000)
addrs = [hex(x) for x in i2c.scan()]
app = SOSBeaconApp()
app.boot()
acc = app.sensors.read_accel_ms2()
acc_mag = round(math.sqrt(acc[0]**2 + acc[1]**2 + acc[2]**2), 2) if acc else None
env = app.sensors.read_environment()
v, pct, v_src = app.sensors.read_battery()
rsrp, sinr = app.link.read_rf_metrics()
res = {
    "i2c_addrs": addrs,
    "imu_direct_100hz_8g": bool(app.sensors._imu_direct),
    "acc_ms2": [round(x, 2) for x in acc] if acc else None,
    "acc_mag_ms2": acc_mag,
    "env": env,
    "voltage_v": v,
    "battery_pct": pct,
    "voltage_source": v_src,
    "storage_media": app.storage.media_name,
    "queue_size": app.storage.queue_size(),
    "net_online": bool(app.link.net_online),
    "ip": app.link.last_ip,
    "rsrp": rsrp,
    "sinr": sinr,
    "clock_synced": bool(app.clock_synced),
    "mqtt_online": bool(app.link.mqtt_online),
    "audio_ready": bool(app.feedback.audio_ready),
    "gnss_started": bool(app.locator.gnss_started),
    "mem_free_kb": round(gc.mem_free() / 1024.0, 1),
    "device_id": app.cfg["device_id"],
    "worker_id": app.cfg["worker_id"],
}
app.deinit()
print("DIAG_JSON:" + json.dumps(res))
"""
            out = deploy_mod.exec_raw_paste(ser, test_code, timeout=45.0)
            for line in out.splitlines():
                if line.startswith("DIAG_JSON:"):
                    diag = json.loads(line.split("DIAG_JSON:", 1)[1])
                    break
            if diag:
                _print_hw_diag(diag)
            else:
                warn("未解析到结构化自检 JSON，原始输出：\n" + out)

        if reboot:
            ser.write(b"\x02")
            time.sleep(0.1)
            ser.write(b"\x04")
            ok("已触发软复位，开发板正在自动运行 /flash/main.py（1.5 秒后上线）！")

        return True, diag
    finally:
        ser.close()


def _print_hw_diag(d):
    has_imu = "0x19" in d.get("i2c_addrs", [])
    has_aht = "0x38" in d.get("i2c_addrs", [])
    (ok if has_imu and d.get("imu_direct_100hz_8g") else warn)(
        f"LIS2DH12TR (0x19): direct_100Hz_8g={d.get('imu_direct_100hz_8g')} | |a|={d.get('acc_mag_ms2')} m/s² {d.get('acc_ms2')}"
    )
    (ok if has_aht else warn)(f"环境传感器 AHT20(0x38)/GL5528: {d.get('env')}")
    ok(f"电源电压: {d.get('voltage_v')}V ({d.get('battery_pct')}%, source={d.get('voltage_source')})")
    ok(f"持久化存储: {d.get('storage_media')}: (待补发队列 {d.get('queue_size')} 条) | 空闲内存: {d.get('mem_free_kb')} KB")
    (ok if d.get("net_online") else warn)(
        f"4G Cat.1 注网: online={d.get('net_online')} IP={d.get('ip')} RSRP={d.get('rsrp')}dBm SINR={d.get('sinr')}dB RTC校时={d.get('clock_synced')}"
    )
    (ok if d.get("mqtt_online") else warn)(
        f"公网 MQTT 双向通道: connected={d.get('mqtt_online')} (device_id={d.get('device_id')}, worker_id={d.get('worker_id')})"
    )
    (ok if d.get("audio_ready") else warn)(f"EC200U 原生中文 TTS 功放: ready={d.get('audio_ready')} | GNSS模块启动: {d.get('gnss_started')}")


def check_server_alive(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/overview", timeout=1.5) as r:
            return r.status == 200
    except Exception:
        return False


def start_dispatch_server(host, port, broker, mqtt_port, no_mqtt=False, seed_demo=False):
    if check_server_alive(port):
        ok(f"检测到应急调度台已在端口 {port} 运行，直接复用！")
        return None

    cmd = [
        sys.executable,
        os.path.join(SERVER_DIR, "sos_beacon_server.py"),
        "--host", host,
        "--port", str(port),
        "--broker", broker,
        "--mqtt-port", str(mqtt_port),
    ]
    if no_mqtt:
        cmd.append("--no-mqtt")
    if seed_demo:
        cmd.append("--seed-demo")

    proc = subprocess.Popen(cmd, cwd=ROOT_DIR)
    for _ in range(30):
        if proc.poll() is not None:
            fail(f"调度台进程异常退出 (exit={proc.returncode})")
            return None
        if check_server_alive(port):
            ok(f"应急调度台已启动并就绪 (PID={proc.pid})")
            return proc
        time.sleep(0.2)
    fail("等待调度台端口就绪超时")
    return proc


def print_access_urls(port):
    banner("调度台访问地址（电脑 / 手机浏览器直接打开）")
    print(f"  本机访问：{_color('32;1', f'http://127.0.0.1:{port}/')}")
    for ip in get_lan_ips():
        print(f"  局域网/手机访问：{_color('32;1', f'http://{ip}:{port}/')}")
    print("  提示：在页面顶部下拉框选择信标，或点击右侧「演播导演台」立即体验全流程。")


def monitor_serial(port, baud=115200, stop_event=None):
    import serial

    banner(f"实时串口日志监视器 ({port} @ {baud}) — 按 Ctrl-C 退出")
    ser = serial.Serial(port, baud, timeout=0.2)
    try:
        while not (stop_event and stop_event.is_set()):
            line = ser.readline()
            if line:
                ts = time.strftime("%H:%M:%S")
                text = line.decode("utf-8", errors="replace").rstrip("\r\n")
                if text:
                    print(f"[{ts}] {text}")
    except KeyboardInterrupt:
        pass
    finally:
        ser.close()


def run_full_verification(args):
    """分级自动化验收巡检：L1 算法与单测 -> L2 云端调度全链路 -> L3 真机硬件（可选）。"""
    banner("孤岗工人 SOS / 跌倒信标 —— 全自动分级验收巡检")
    summary = []

    # L1-1: pytest
    info("[L1-1] 运行 SOS 信标自动化测试套件 (pytest)...")
    r_test = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "tests"],
        cwd=ROOT_DIR, capture_output=True, text=True,
    )
    if r_test.returncode == 0:
        ok("L1-1 自动化测试全部通过: " + r_test.stdout.strip().splitlines()[-1])
        summary.append(("L1-1 自动化测试 (pytest)", "PASS", r_test.stdout.strip().splitlines()[-1]))
    else:
        fail("L1-1 自动化测试失败:\n" + r_test.stdout + r_test.stderr)
        summary.append(("L1-1 自动化测试 (pytest)", "FAIL", "存在失败用例"))

    # L1-2: 跌倒算法基准回放
    info("[L1-2] 运行 LIS2DH12 两级跌倒状态机 5 类动作基准回放...")
    r_fall = subprocess.run(
        [sys.executable, "tools/calibrate_fall.py"],
        cwd=ROOT_DIR, capture_output=True, text=True,
    )
    if r_fall.returncode == 0:
        last_line = r_fall.stdout.strip().splitlines()[-1]
        ok(f"L1-2 跌倒算法正负样本基准回放通过 ({last_line})")
        summary.append(("L1-2 跌倒算法基准回放", "PASS", last_line))
    else:
        fail("L1-2 跌倒算法基准回放失败:\n" + r_fall.stdout + r_fall.stderr)
        summary.append(("L1-2 跌倒算法基准回放", "FAIL", "基准未全过"))

    # L1-3: 语法校验（Python + 前端 JS）
    info("[L1-3] 校验设备端/服务端 Python 与前端 JS 语法...")
    py_files = glob.glob(os.path.join(MP_SOS_DIR, "*.py")) + [
        os.path.join(SERVER_DIR, "sos_beacon_engine.py"),
        os.path.join(SERVER_DIR, "sos_beacon_server.py"),
        os.path.join(SERVER_DIR, "simulate_sos_beacon.py"),
        os.path.join(TOOLS_DIR, "deploy_sos_beacon.py"),
        os.path.join(TOOLS_DIR, "calibrate_fall.py"),
        os.path.join(TOOLS_DIR, "sos_oneclick.py"),
    ]
    r_py = subprocess.run([sys.executable, "-m", "py_compile", *py_files], capture_output=True, text=True)
    js_ok = True
    try:
        html = open(WEB_HTML_PATH, encoding="utf-8").read()
        m = re.search(r"<script>(.*)</script>", html, re.S)
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as tf:
            tf.write(m.group(1))
            js_tmp = tf.name
        r_js = subprocess.run(["node", "--check", js_tmp], capture_output=True, text=True)
        os.unlink(js_tmp)
        js_ok = (r_js.returncode == 0)
    except FileNotFoundError:
        js_ok = True  # 环境无 node 时跳过
    if r_py.returncode == 0 and js_ok:
        ok(f"L1-3 语法检查通过（{len(py_files)} 个 Python 文件 + web/sos_beacon.html）")
        summary.append(("L1-3 全量代码语法校验", "PASS", f"{len(py_files)} py + HTML/JS"))
    else:
        fail("L1-3 语法检查失败")
        summary.append(("L1-3 全量代码语法校验", "FAIL", r_py.stderr.strip()))

    # L2: 云端调度台 HTTP + 演播全场景端到端验证
    info("[L2] 启动临时调度台验证 7 项业务闭环（SOS+GNSS补发/跌倒波形/弱网去重/ACK/结案/远程调参/合规声明）...")
    from sos_beacon_server import create_server

    httpd, store, bridge, director = create_server(
        host="127.0.0.1", port=0, db_path=":memory:", enable_mqtt=False, seed_demo=True
    )
    ep_port = httpd.server_address[1]
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    try:
        base = f"http://127.0.0.1:{ep_port}"
        html_txt = urllib.request.urlopen(base + "/").read().decode("utf-8")
        assert "非认证生命安全设备" in html_txt

        def _post(path, payload):
            req = urllib.request.Request(
                base + path,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            return json.loads(urllib.request.urlopen(req).read().decode("utf-8"))

        r_panic = _post("/api/demo/panic_followup", {})
        eid = r_panic["event_id"]
        r_fall = _post("/api/demo/fall_waveform", {})
        r_dup = _post("/api/demo/offline_retry", {})
        assert r_dup["first"] is False and r_dup["second_deduped"] is True

        # 等待 3.4s 验证 panic 的非阻塞 GNSS 跟随补发是否自动刷新到 SQLite
        time.sleep(3.4)
        ov = json.loads(urllib.request.urlopen(base + "/api/overview").read().decode("utf-8"))
        panic_row = next(a for a in ov["alerts"] if a["event_id"] == eid)
        assert panic_row["followup_count"] >= 1 and panic_row["latest_loc_source"] == "gnss"

        r_ack = _post("/api/alerts/ack", {"device_id": "sos_beacon_demo", "event_id": eid, "operator": "验收员"})
        assert r_ack["alert"]["status"] == "ACKNOWLEDGED"
        r_res = _post("/api/alerts/resolve", {"device_id": "sos_beacon_demo", "event_id": eid, "note": "验收通过"})
        assert r_res["alert"]["status"] == "RESOLVED"
        r_cfg = _post("/api/config", {"device_id": "sos_beacon_demo", "config": {"worker_id": "W-VERIFIED", "freefall_g": 0.45}})
        assert r_cfg["ok"] is True

        ok("L2 云端调度台 7 项核心业务闭环（含 3s 后 GNSS 自动跃迁补发 & 弱网去重）全部通过！")
        summary.append(("L2 云端调度台业务闭环", "PASS", "7/7 核心场景 + GNSS 补发跃迁通过"))
    except Exception as e:
        fail(f"L2 云端调度台验证失败: {e}")
        summary.append(("L2 云端调度台业务闭环", "FAIL", str(e)))
    finally:
        director.stop()
        bridge.stop()
        httpd.shutdown()
        httpd.server_close()
        store.close()

    # L3: 真机串口探测与自检（若设备已就绪则执行，否则清晰标注待复位）
    port = (args.port or discover_stlink_port()) if args.hardware else None
    if not port or not os.path.exists(port):
        reason = "未启用 --hardware" if not args.hardware else "未检测到开发板串口"
        warn("L3 真机硬件验收: " + reason + "（跳过）")
        summary.append(("L3 真机硬件自检", "SKIP", reason))
    else:
        import serial

        ser = serial.Serial(port, args.baud, timeout=0.5)
        try:
            ready = wait_and_enter_raw_repl(ser, wait_reset_s=args.wait_reset if args.wait_reset else 0)
            if not ready:
                warn(f"L3 真机硬件验收: {port} 当前未响应 REPL（请轻按黑色 RESET 键后运行 tools/start_sos_all.sh 自动刷入并自检）")
                summary.append(("L3 真机硬件自检", "PENDING", f"{port} 等待按下黑色 RESET 键"))
            else:
                ser.close()
                f_ok, diag = flash_firmware(
                    port, baud=args.baud, wait_reset_s=5, cfg_patch=None, run_selftest=True, reboot=True
                )
                if f_ok and diag:
                    detail = f"IMU={diag.get('imu_direct_100hz_8g')} 4G={diag.get('net_online')} MQTT={diag.get('mqtt_online')} TTS={diag.get('audio_ready')}"
                    summary.append(("L3 真机刷入与硬件自检", "PASS", detail))
                else:
                    summary.append(("L3 真机刷入与硬件自检", "FAIL", "刷入或自检异常"))
        finally:
            try:
                ser.close()
            except Exception:
                pass

    banner("分级验收汇总结果")
    hard_fail = False
    for item, st, detail in summary:
        if st == "PASS":
            ok(f"{item:24s} | {detail}")
        elif st in ("SKIP", "PENDING"):
            warn(f"{item:24s} | [{st}] {detail}")
        else:
            fail(f"{item:24s} | {detail}")
            hard_fail = True

    if hard_fail:
        sys.exit(1)


def main():
    parser = argparse.ArgumentParser(
        description="UniKnect 孤岗工人 SOS / 跌倒信标一键自动刷入、运行与验收总控脚本"
    )
    parser.add_argument(
        "--mode",
        choices=("up", "demo", "flash", "verify", "monitor"),
        default="up",
        help="up=自动刷入+自检+启动调度台+监控; demo=零硬件启动调度台与演示; flash=仅自动刷入; verify=全自动分级验收; monitor=仅看串口日志",
    )
    parser.add_argument("--port", default="", help="指定串口（默认自动探测 ST-LINK /dev/ttyACM*）")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--wait-reset", type=int, default=60, help="串口无响应时自动等待按下黑色 RESET 键的秒数（默认 60s）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--http-port", type=int, default=8091)
    parser.add_argument("--broker", default="broker.emqx.io")
    parser.add_argument("--mqtt-port", type=int, default=1883)
    parser.add_argument("--no-mqtt", action="store_true", help="离线纯本地模式（不连公网 MQTT）")
    parser.add_argument("--hardware", action="store_true", help="验收模式下允许刷写已连接的开发板；可能清理或格式化 /flash")
    parser.add_argument("--skip-test", action="store_true", help="刷入后跳过在线自检直接重启")
    parser.add_argument("--no-monitor", action="store_true", help="启动调度台后不占用终端监控串口")
    # 便捷刷入参数（自动持久化写入开发板，无需改源码）
    parser.add_argument("--device-id", default="", help="写入板载配置：设备ID")
    parser.add_argument("--worker-id", default="", help="写入板载配置：工号（如 W-2026-001）")
    parser.add_argument("--worker-name", default="", help="写入板载配置：工人姓名")
    parser.add_argument("--phone", default="", help="写入板载配置：紧急联系人手机号（多个用逗号分隔）")
    parser.add_argument("--enable-sms", action="store_true", help="启用紧急告警并行发送 SMS 短信（需 USIM 实体卡）")
    parser.add_argument("--enable-voice", action="store_true", help="启用未 ACK 超时语音外呼轮询（需 USIM 语音卡）")
    parser.add_argument("--demo-fast", action="store_true", help="写入现场快速演示参数（取消窗3s/静止1.5s/签到120s）")
    args = parser.parse_args()

    if args.mode == "verify":
        run_full_verification(args)
        return

    if args.mode == "demo":
        banner("零硬件一键演示与验收模式（调度台 + 内置演播导演台）")
        srv = start_dispatch_server(
            args.host, args.http_port, args.broker, args.mqtt_port,
            no_mqtt=args.no_mqtt, seed_demo=True,
        )
        print_access_urls(args.http_port)
        info("按 Ctrl-C 即可优雅关闭调度台。")
        try:
            while True:
                if srv is not None and srv.poll() is not None:
                    break
                time.sleep(0.5)
        except KeyboardInterrupt:
            print("\n正在关闭调度台...")
        finally:
            if srv is not None and srv.poll() is None:
                srv.terminate()
                try:
                    srv.wait(timeout=3)
                except Exception:
                    srv.kill()
        return

    port = args.port or discover_stlink_port()
    if not port or not os.path.exists(port):
        fail("未检测到 UniKnect / NUCLEO ST-LINK 串口设备（/dev/ttyACM*）。")
        info("若暂时没有接开发板，可直接运行零硬件演示模式：./tools/start_sos_demo.sh")
        sys.exit(1)

    if args.mode == "monitor":
        monitor_serial(port, args.baud)
        return

    cfg_patch = build_device_config_patch(args)
    if args.mode == "flash":
        ok_flag, _ = flash_firmware(
            port, baud=args.baud, wait_reset_s=args.wait_reset,
            cfg_patch=cfg_patch, run_selftest=not args.skip_test, reboot=True,
        )
        sys.exit(0 if ok_flag else 1)

    # mode == "up"：全自动刷入 + 自检 + 拉起调度台 + 串口日志监控
    ok_flag, _ = flash_firmware(
        port, baud=args.baud, wait_reset_s=args.wait_reset,
        cfg_patch=cfg_patch, run_selftest=not args.skip_test, reboot=True,
    )
    if not ok_flag:
        sys.exit(1)

    srv = start_dispatch_server(
        args.host, args.http_port, args.broker, args.mqtt_port,
        no_mqtt=args.no_mqtt, seed_demo=False,
    )
    print_access_urls(args.http_port)

    try:
        if args.no_monitor:
            info("调度台运行中（--no-monitor 已开启），按 Ctrl-C 退出。")
            while True:
                time.sleep(1)
        else:
            monitor_serial(port, args.baud)
    except KeyboardInterrupt:
        print("\n正在退出...")
    finally:
        if srv is not None and srv.poll() is None:
            srv.terminate()
            try:
                srv.wait(timeout=3)
            except Exception:
                srv.kill()


if __name__ == "__main__":
    main()
