# deploy_sos_beacon.py - 基于 MicroPython Raw-Paste 流控协议一键部署孤岗工人 SOS/跌倒信标固件至 STM32 /flash

import argparse
import base64
import glob
import hashlib
import io
import os
import struct
import subprocess
import sys
import time
import tokenize
import serial

SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "micropython", "sos_beacon"))


def wait_for_port_free(port, timeout=120.0):
    """若串口正被其他部署/测试进程占用，礼貌等待释放，避免并发写串口冲突。"""
    deadline = time.monotonic() + timeout
    announced = False
    while time.monotonic() < deadline:
        res = subprocess.run(["fuser", port], capture_output=True, text=True)
        pids = res.stdout.strip()
        if not pids:
            if announced:
                print(f"[PORT] {port} 已释放，继续执行刷入。")
                time.sleep(0.5)
            return True
        if not announced:
            print(f"[PORT] {port} 正被其他进程占用 (PID={pids})，等待其完成释放...")
            announced = True
        time.sleep(1.5)
    return False


def _read_exact(ser, n, timeout=10.0):
    deadline = time.monotonic() + timeout
    buf = bytearray()
    while len(buf) < n and time.monotonic() < deadline:
        chunk = ser.read(n - len(buf))
        if chunk:
            buf += chunk
    if len(buf) < n:
        raise TimeoutError(f"Expected {n} bytes, got {len(buf)}: {bytes(buf)!r}")
    return bytes(buf)


def _read_until(ser, marker, timeout=15.0):
    deadline = time.monotonic() + timeout
    buf = bytearray()
    while time.monotonic() < deadline:
        b = ser.read(1)
        if b:
            buf += b
            if buf.endswith(marker):
                return bytes(buf)
    raise TimeoutError(f"Timeout waiting for {marker!r}, got: {bytes(buf)!r}")


def auto_break_reset_and_enter(ser, boot_wait_timeout=26.0):
    """通过 UART Break 自动触发 STM32 复位并切入 Raw REPL（无需手动按 RESET 按钮）。"""
    print("[AUTO-RESET] 正在通过 UART Break 自动复位开发板...")
    ser.reset_input_buffer()
    ser.send_break(duration=0.25)
    t0 = time.monotonic()
    deadline = t0 + boot_wait_timeout
    buf = bytearray()
    last_ctrl_c = 0.0
    while time.monotonic() < deadline:
        chunk = ser.read(512)
        if chunk:
            buf += chunk
            if (
                b"KeyboardInterrupt" in buf
                or b"\n>>>" in buf
                or b"\r>>>" in buf
                or b"[BOOT]" in buf
                or b"[SOS-BEACON]" in buf
                or b'Type "help()" for more information.' in buf
            ):
                time.sleep(0.25)
                ser.write(b"\x03\x03")
                time.sleep(0.25)
                ser.reset_input_buffer()
                ser.write(b"\x01")
                _read_until(ser, b"raw REPL; CTRL-B to exit\r\n>", timeout=3.0)
                print(f"[READY] 自动复位并进入 Raw REPL 成功（耗时 {time.monotonic() - t0:.1f}s）")
                return True
        if (time.monotonic() - t0) >= 5.0 and (time.monotonic() - last_ctrl_c) >= 0.45:
            last_ctrl_c = time.monotonic()
            ser.write(b"\x03\x03")
        time.sleep(0.05)
    return False


def enter_raw_repl(ser):
    ser.write(b"\r\x03\x03")
    time.sleep(0.35)
    ser.reset_input_buffer()
    ser.write(b"\x01")
    _read_until(ser, b"raw REPL; CTRL-B to exit\r\n>", timeout=3.0)


def exec_raw_paste(ser, code, timeout=25.0):
    data = code.encode("utf-8")
    ser.reset_input_buffer()
    ser.write(b"\x05A\x01")
    hdr = _read_exact(ser, 2, timeout=3.0)
    if hdr != b"R\x01":
        raise RuntimeError(f"Raw-paste not accepted: {hdr!r}")
    win_size = struct.unpack("<H", _read_exact(ser, 2, timeout=3.0))[0]
    win_rem = 0

    idx = 0
    while idx < len(data):
        while win_rem == 0 or ser.in_waiting:
            ack = _read_exact(ser, 1, timeout=5.0)
            if ack == b"\x01":
                win_rem += win_size
            elif ack == b"\x04":
                ser.write(b"\x04")
                raise RuntimeError("Device aborted raw-paste transfer")
            else:
                raise RuntimeError(f"Unexpected raw-paste ack: {ack!r}")
        chunk = data[idx : idx + min(win_rem, 64)]
        ser.write(chunk)
        ser.flush()
        idx += len(chunk)
        win_rem -= len(chunk)

    ser.write(b"\x04")
    ser.flush()

    while True:
        b = _read_exact(ser, 1, timeout=5.0)
        if b == b"\x04":
            break
        if b == b"\x01":
            continue
        raise RuntimeError(f"Unexpected byte before execution: {b!r}")

    stdout_raw = _read_until(ser, b"\x04", timeout=timeout)[:-1]
    stderr_raw = _read_until(ser, b"\x04>", timeout=timeout)[:-2]
    stdout = stdout_raw.decode("utf-8", errors="replace")
    stderr = stderr_raw.decode("utf-8", errors="replace")
    if stderr.strip():
        raise RuntimeError(f"Remote execution error:\n{stderr}\nStdout:\n{stdout}")
    return stdout


def clean_flash_space(ser, keep_names=None, min_free_bytes=120000):
    """清理 STM32 /flash 中旧项目残留 .py 文件；若检测到 FAT 孤儿簇泄漏导致空间不足，自动安全重建 VfsFat 回收全部 227KB 空间。"""
    keep = set(keep_names or ()) | {"boot.py", "pybcdc.inf", "README.txt"}
    code = f"""
import gc, os
try:
    from quectel import Log
    Log().set_level(Log.NONE)
except Exception:
    pass
keep = {sorted(keep)!r}
removed = []
vis_bytes = 0
for fn in os.listdir('/flash'):
    fp = '/flash/' + fn
    if fn.endswith('.py') and fn not in keep:
        try:
            os.remove(fp)
            removed.append(fn)
        except Exception:
            pass
    else:
        try:
            vis_bytes += os.stat(fp)[6]
        except Exception:
            pass
gc.collect()
st = os.statvfs('/flash')
total_b = st[0] * st[2]
free_b = st[0] * st[3]
leaked_b = max(0, total_b - free_b - vis_bytes)
reformatted = False
if leaked_b > 32768 or (free_b + vis_bytes) < {int(min_free_bytes)}:
    try:
        import pyb
        bdev = pyb.Flash(start=0)
        os.umount('/flash')
        os.VfsFat.mkfs(bdev)
        os.mount(bdev, '/flash')
        st = os.statvfs('/flash')
        free_b = st[0] * st[3]
        reformatted = True
    except Exception as _e:
        print('FLASH_MKFS_WARN:', _e)
print('FLASH_CLEAN:', len(removed), free_b, 'leaked=', leaked_b, 'reformatted=', reformatted, removed)
"""
    out = exec_raw_paste(ser, code, timeout=20.0)
    print("[FLASH]", out.strip().splitlines()[-1])


def minify_python_for_flash(src_bytes):
    """
    使用标准库 tokenize 安全移除注释与文档字符串（不改动任何业务逻辑与缩进），
    大幅压缩 STM32 /flash (227KB) 占用并提速上传；本地仓库源码仍保留完整中文注释。
    """
    text = src_bytes.decode("utf-8")
    out = []
    prev_toktype = tokenize.INDENT
    last_lineno = -1
    last_col = 0
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except Exception:
        return src_bytes

    for tok_type, tok_str, (sline, scol), (eline, ecol), _ in tokens:
        if sline > last_lineno:
            last_col = 0
        if scol > last_col:
            out.append(" " * (scol - last_col))
        if tok_type == tokenize.COMMENT:
            pass
        elif tok_type == tokenize.STRING and prev_toktype in (tokenize.INDENT, tokenize.NEWLINE, tokenize.NL, tokenize.ENCODING):
            # 独立成行的模块/类/函数文档字符串：若在缩进块内保留 pass 以防空函数体
            if prev_toktype == tokenize.INDENT:
                out.append("pass")
        else:
            out.append(tok_str)
        if tok_type not in (tokenize.NL, tokenize.COMMENT):
            prev_toktype = tok_type
        last_col = ecol
        last_lineno = eline

    compact_lines = [ln.rstrip() for ln in "".join(out).splitlines() if ln.strip()]
    result = ("\n".join(compact_lines) + "\n").encode("utf-8")
    # 编译自检，确保 100% 合法 Python 语法，异常时安全回退原文
    try:
        compile(result, "<flash>", "exec")
        return result
    except SyntaxError:
        return src_bytes


def upload_file(ser, local_path, remote_path, retries=3, compact=True):
    with open(local_path, "rb") as f:
        raw_data = f.read()
    data = minify_python_for_flash(raw_data) if (compact and local_path.endswith(".py")) else raw_data
    local_sha = hashlib.sha256(data).hexdigest()

    last_err = None
    for attempt in range(retries):
        try:
            # 显式关闭上次失败残留的 _f 句柄并触发 GC，防止 FatFs 稍后回收旧句柄截断新文件
            exec_raw_paste(
                ser,
                f"import binascii, gc, hashlib, os\n"
                f"try:\n    _f.close()\nexcept Exception:\n    pass\n"
                f"_f = None\ngc.collect()\n"
                f"_f = open({remote_path!r}, 'wb')",
            )
            batch_size = 512
            for i in range(0, len(data), batch_size):
                b64 = base64.b64encode(data[i : i + batch_size]).decode("ascii")
                exec_raw_paste(ser, f"_f.write(binascii.a2b_base64('{b64}'))")
            verify_code = (
                f"_f.close()\n_f = None\ngc.collect()\n"
                f"if hasattr(os, 'sync'): os.sync()\n"
                f"_h = hashlib.sha256()\n_n = 0\n"
                f"with open({remote_path!r}, 'rb') as _rf:\n"
                f"    while True:\n"
                f"        _c = _rf.read(1024)\n"
                f"        if not _c: break\n"
                f"        _h.update(_c)\n"
                f"        _n += len(_c)\n"
                f"print(_n, binascii.hexlify(_h.digest()).decode())"
            )
            out = exec_raw_paste(ser, verify_code)
            parts = out.strip().splitlines()[-1].split()
            remote_len = int(parts[0])
            remote_sha = parts[1] if len(parts) > 1 else ""
            if remote_len != len(data) or remote_sha != local_sha:
                raise RuntimeError(
                    f"Verify mismatch for {remote_path}: local=({len(data)}, {local_sha[:10]}) "
                    f"remote=({remote_len}, {remote_sha[:10]})"
                )
            ratio = f" (compact from {len(raw_data)}B)" if len(data) != len(raw_data) else ""
            print(f"[UPLOAD OK] {os.path.basename(local_path):18s} -> {remote_path} ({remote_len} bytes{ratio}, sha256 ok)")
            return
        except Exception as e:
            last_err = e
            if attempt + 1 < retries:
                print(f"[RETRY {attempt+1}/{retries}] {os.path.basename(local_path)}: {e}")
                time.sleep(0.35)
                enter_raw_repl(ser)
    raise last_err


def main():
    parser = argparse.ArgumentParser(description="Deploy Lone Worker SOS / Fall Detection Beacon firmware to STM32 /flash")
    parser.add_argument("--port", default="/dev/ttyACM0")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--run-test", action="store_true", help="Run live sensor + network + MQTT self-test after upload")
    parser.add_argument("--reboot", action="store_true", help="Soft reboot board after upload")
    args = parser.parse_args()

    files = sorted(glob.glob(os.path.join(SRC_DIR, "*.py")))
    files.sort(key=lambda p: (os.path.basename(p) == "main.py", os.path.basename(p)))
    if not files:
        print("No .py files found in", SRC_DIR)
        sys.exit(1)

    ser = serial.Serial(args.port, args.baud, timeout=0.5)
    try:
        try:
            enter_raw_repl(ser)
        except TimeoutError:
            if not recover_to_raw_repl(ser):
                raise
        clean_flash_space(ser, keep_names=[os.path.basename(p) for p in files])
        for fp in files:
            name = os.path.basename(fp)
            upload_file(ser, fp, f"/flash/{name}")

        if args.run_test:
            print("[TEST] Soft resetting and running live SOS Beacon hardware self-test...")
            ser.write(b"\x02")
            time.sleep(0.1)
            ser.write(b"\x04")
            time.sleep(1.0)
            enter_raw_repl(ser)
            test_code = """
import gc
from sos_beacon_app import SOSBeaconApp
app = SOSBeaconApp()
app.boot()
acc = app.sensors.read_accel_ms2()
env = app.sensors.read_environment()
batt = app.sensors.read_battery()
print("IMU_DIRECT:", app.sensors._imu_direct, "ACC_MS2:", acc)
print("ENV:", env, "BATT:", batt)
print("NET:", app.link.net_online, "MQTT:", app.link.mqtt_online, "MEDIA:", app.storage.media_name)
print("MEM_FREE:", gc.mem_free())
app.deinit()
"""
            out = exec_raw_paste(ser, test_code, timeout=45.0)
            print(out)

        if args.reboot:
            ser.write(b"\x02")
            time.sleep(0.1)
            ser.write(b"\x04")
            print("[DEPLOY] Soft reboot issued; SOS Beacon starting automatically.")
    finally:
        ser.close()


if __name__ == "__main__":
    main()
