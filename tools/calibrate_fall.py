# calibrate_fall.py - 真实动作三轴数据录制与离线跌倒阈值回放调参评估工具

import argparse
import csv
import math
import os
import sys
import time

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
MP_SOS_DIR = os.path.join(ROOT_DIR, "micropython", "sos_beacon")
if MP_SOS_DIR not in sys.path:
    sys.path.insert(0, MP_SOS_DIR)

from sos_fall import FallDetector


def generate_benchmark_traces():
    """内置 5 类典型工地动作三轴基准样本（正样本 2 类 + 负样本 3 类），用于验证抗误报/防漏报能力。"""
    traces = []

    # 1. 正样本：站立 -> 失重滑倒 (180ms) -> 撞击地面 (3.9g) -> 侧卧静止 (3s, 倾角 ~83°)
    s = []
    t = 0
    for _ in range(30):
        s.append((t, 0.0, 0.0, 1.0)); t += 10
    for _ in range(18):
        s.append((t, 0.06, 0.09, 0.22)); t += 10
    s.append((t, 1.4, 3.6, 0.9)); t += 10
    s.append((t, 0.7, 2.0, 0.4)); t += 10
    for _ in range(320):
        s.append((t, 0.05, 0.99, 0.12)); t += 10
    traces.append(("真实跌倒_侧卧失能", True, s))

    # 2. 正样本：脚手架滑落 (150ms 自由落体) -> 重击 (4.6g) -> 仰卧静止 (倾角 ~78°)
    s = []
    t = 0
    for _ in range(25):
        s.append((t, 0.02, -0.02, 1.0)); t += 10
    for _ in range(15):
        s.append((t, 0.04, 0.05, 0.18)); t += 10
    s.append((t, -4.3, 1.2, 1.1)); t += 10
    s.append((t, -1.8, 0.5, 0.5)); t += 10
    for _ in range(320):
        s.append((t, -0.97, 0.08, 0.20)); t += 10
    traces.append(("真实跌倒_高处滑落仰卧", True, s))

    # 3. 负样本（干扰）：从台阶跳下（短失重+撞击 3.2g），但落地保持直立且继续行走
    s = []
    t = 0
    for _ in range(25):
        s.append((t, 0.0, 0.0, 1.0)); t += 10
    for _ in range(14):
        s.append((t, 0.02, 0.02, 0.30)); t += 10
    s.append((t, 0.2, 0.3, 3.2)); t += 10
    for i in range(300):
        # 落地后直立迈步行走（周期性上下加速波动）
        s.append((t, 0.15 * math.sin(i * 0.3), 0.1, 1.0 + 0.45 * math.sin(i * 0.35))); t += 10
    traces.append(("工地干扰_跳下平台后继续行走", False, s))

    # 4. 负样本（干扰）：垂直跳下站定不动（无躯干倒伏倾角变化）
    s = []
    t = 0
    for _ in range(25):
        s.append((t, 0.0, 0.0, 1.0)); t += 10
    for _ in range(14):
        s.append((t, 0.0, 0.0, 0.28)); t += 10
    s.append((t, 0.1, 0.1, 3.0)); t += 10
    for _ in range(300):
        s.append((t, 0.05, -0.04, 0.99)); t += 10
    traces.append(("工地干扰_垂直跳下站稳(无倒伏)", False, s))

    # 5. 负样本（干扰）：电钻/冲击锤高频振动 + 蹲起作业（无持续自由落体）
    s = []
    t = 0
    for i in range(400):
        gz = 1.0 + 0.65 * math.sin(i * 0.9)
        gx = 0.45 * math.cos(i * 1.1)
        gy = 0.35 * math.sin(i * 0.7)
        s.append((t, gx, gy, gz)); t += 10
    traces.append(("工地干扰_电钻高频振动与蹲起", False, s))

    return traces


def replay_trace(samples, detector):
    detector.reset_to_idle()
    triggered = False
    metrics = None
    for t_ms, gx, gy, gz in samples:
        evt, m = detector.update(gx, gy, gz, t_ms, units_ms2=False)
        if evt in ("pre_alert", "fall_confirmed"):
            triggered = True
            metrics = m
            break
    return triggered, metrics


def load_csv_trace(csv_path):
    samples = []
    with open(csv_path, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            samples.append((
                int(float(row["t_ms"])),
                float(row["gx"]),
                float(row["gy"]),
                float(row["gz"]),
            ))
    return samples


def record_from_board(port, baud, seconds, out_csv):
    import serial
    from deploy_sos_beacon import enter_raw_repl, exec_raw_paste

    ser = serial.Serial(port, baud, timeout=0.5)
    try:
        enter_raw_repl(ser)
        n_samples = int(seconds * 100)
        code = f"""
import time, struct, machine
i2c = machine.I2C(1, freq=400000)
i2c.writeto_mem(0x19, 0x20, b'\\x57')
i2c.writeto_mem(0x19, 0x23, b'\\xA8')
t0 = time.ticks_ms()
print("t_ms,gx,gy,gz")
for _ in range({n_samples}):
    raw = i2c.readfrom_mem(0x19, 0xA8, 6)
    x, y, z = struct.unpack("<hhh", raw)
    t = time.ticks_diff(time.ticks_ms(), t0)
    print("%d,%.4f,%.4f,%.4f" % (t, (x>>4)*0.004, (y>>4)*0.004, (z>>4)*0.004))
    time.sleep_ms(10)
"""
        out = exec_raw_paste(ser, code, timeout=seconds + 15.0)
        with open(out_csv, "w", encoding="utf-8") as f:
            f.write(out.strip() + "\n")
        print(f"[RECORD OK] Saved {out_csv}")
    finally:
        ser.close()


def main():
    parser = argparse.ArgumentParser(description="LIS2DH12 Fall Detection Calibration & Replay Evaluator")
    parser.add_argument("--record", action="store_true", help="Record 100Hz CSV trace from UniKnect board")
    parser.add_argument("--port", default="/dev/ttyACM0")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--seconds", type=float, default=8.0)
    parser.add_argument("--out", default="fall_trace.csv")
    parser.add_argument("--replay", default="", help="Replay a recorded CSV trace instead of built-in benchmark")
    parser.add_argument("--freefall-g", type=float, default=0.48)
    parser.add_argument("--freefall-ms", type=int, default=80)
    parser.add_argument("--impact-g", type=float, default=2.35)
    parser.add_argument("--stillness-ms", type=int, default=2200)
    parser.add_argument("--min-tilt-deg", type=float, default=35.0)
    args = parser.parse_args()

    if args.record:
        record_from_board(args.port, args.baud, args.seconds, args.out)
        return

    det = FallDetector(
        freefall_g=args.freefall_g,
        freefall_min_ms=args.freefall_ms,
        impact_g=args.impact_g,
        stillness_ms=args.stillness_ms,
        min_tilt_deg=args.min_tilt_deg,
        cancel_window_ms=0,
    )

    if args.replay:
        samples = load_csv_trace(args.replay)
        trig, metrics = replay_trace(samples, det)
        print(f"Replay {args.replay} ({len(samples)} frames): TRIGGERED={trig}")
        if metrics:
            print("  metrics:", metrics)
        return

    print("=== LIS2DH12 两级跌倒状态机基准回放评估 ===")
    passed = 0
    traces = generate_benchmark_traces()
    for name, expected, samples in traces:
        trig, metrics = replay_trace(samples, det)
        ok = (trig == expected)
        if ok:
            passed += 1
        status = "PASS" if ok else "FAIL"
        extra = f" peak={metrics['impact_peak_g']}g tilt={metrics['tilt_deg']}° ff={metrics['freefall_ms']}ms" if metrics else ""
        print(f"[{status}] {name:24s} expected={str(expected):5s} got={str(trig):5s}{extra}")
    print(f"汇总: {passed}/{len(traces)} 通过")
    if passed != len(traces):
        sys.exit(1)


if __name__ == "__main__":
    main()
