# sos_sensors.py - LIS2DH12TR(100Hz/±8g) + 双路 SOS 大按键 + 电池电压 + 环境传感器

import struct
import sos_clock
import sos_geo

try:
    import machine
except ImportError:
    machine = None

try:
    import pyb
except ImportError:
    pyb = None

_LIS2DH12_ADDR = 0x19
_GRAVITY = 9.80665


class DualButtonHandler:
    """
    双路并联按键状态机（支持板载蓝键 SW=PC13 高电平有效 + 外接手套大按键 D2=PF15 低电平有效）：
    - 按住达到 `panic_hold_ms`（默认 1500ms）瞬间立刻触发 `long_press`（无需松手，紧急情况立即可感知）；
    - 短按松手（>= debounce_ms 且 < panic_hold_ms）触发 `short_press`（日常签到 / 跌倒预告警取消误报）。
    """

    def __init__(self, panic_hold_ms=1500, debounce_ms=60):
        self.panic_hold_ms = int(panic_hold_ms)
        self.debounce_ms = int(debounce_ms)
        self._pressed = False
        self._press_start_ms = 0
        self._long_fired = False

    def configure(self, panic_hold_ms):
        self.panic_hold_ms = max(500, int(panic_hold_ms))

    def is_holding(self):
        return self._pressed and not self._long_fired

    def hold_elapsed_ms(self, now_ms):
        if not self._pressed:
            return 0
        return max(0, sos_clock.ticks_diff(now_ms, self._press_start_ms))

    def update(self, raw_active, now_ms):
        """
        输入当前物理按键是否处于按下态（bool）与毫秒时间。
        返回事件字符串: None / "hold_progress" / "long_press" / "short_press"
        """
        active = bool(raw_active)
        if active:
            if not self._pressed:
                self._pressed = True
                self._press_start_ms = now_ms
                self._long_fired = False
                return None
            elapsed = sos_clock.ticks_diff(now_ms, self._press_start_ms)
            if not self._long_fired and elapsed >= self.panic_hold_ms:
                self._long_fired = True
                return "long_press"
            if not self._long_fired and elapsed >= self.debounce_ms:
                return "hold_progress"
            return None
        else:
            if self._pressed:
                elapsed = sos_clock.ticks_diff(now_ms, self._press_start_ms)
                was_long = self._long_fired
                self._pressed = False
                self._long_fired = False
                if not was_long and elapsed >= self.debounce_ms:
                    return "short_press"
            return None


class BeaconSensors:
    """统一管理 UniKnect Gen1 Pro 的 LIS2DH12TR(100Hz/±8g)、双路 SOS 按键、电压、AHT20 与 GL5528。"""

    def __init__(
        self,
        panic_hold_ms=1500,
        debounce_ms=60,
        enable_ext_button=True,
        ext_button_pin="F15",
        batt_adc_pin=None,
        batt_divider_ratio=2.0,
    ):
        self.i2c = None
        self.imu = None
        self._imu_direct = False
        self.aht = None
        self.ldr = None
        self.sw = None
        self.ext_btn = None
        self.batt_adc = None
        self.batt_divider_ratio = float(batt_divider_ratio)
        self._adcall = None

        self.btn = DualButtonHandler(panic_hold_ms=panic_hold_ms, debounce_ms=debounce_ms)
        self.last_temp = None
        self.last_humi = None
        self.last_lux_v = None
        self.last_voltage_v = 3.95
        self.voltage_source = "nominal"
        self.sim_voltage_v = None

        if machine is not None:
            self._init_gpio(enable_ext_button, ext_button_pin, batt_adc_pin)
            self._init_i2c()

    def _init_gpio(self, enable_ext_button, ext_button_pin, batt_adc_pin):
        try:
            self.sw = machine.Pin("SW", machine.Pin.IN)
        except Exception as e:
            print("[SENSOR] SW init warn:", e)

        if enable_ext_button and ext_button_pin:
            try:
                self.ext_btn = machine.Pin(ext_button_pin, machine.Pin.IN, machine.Pin.PULL_UP)
            except Exception as e:
                print("[SENSOR] ext SOS btn skip:", e)

        try:
            self.ldr = machine.ADC(machine.Pin("C5"))
        except Exception:
            pass

        if batt_adc_pin:
            try:
                self.batt_adc = machine.ADC(machine.Pin(batt_adc_pin))
            except Exception as e:
                print("[SENSOR] batt ADC warn:", e)

        if pyb is not None and hasattr(pyb, "ADCAll"):
            try:
                self._adcall = pyb.ADCAll(12, 0x70000)
            except Exception:
                self._adcall = None

    def _init_i2c(self):
        try:
            self.i2c = machine.I2C(1, freq=400000)
            addrs = self.i2c.scan()
            if _LIS2DH12_ADDR in addrs:
                # 尝试直接将 LIS2DH12TR 配置为 100Hz ODR + ±8g 高分辨率模式（防跌倒撞击削顶）
                try:
                    who = self.i2c.readfrom_mem(_LIS2DH12_ADDR, 0x0F, 1)[0]
                    if who == 0x33:
                        # CTRL_REG1 (0x20): 0x57 -> ODR=100Hz (0101), LPen=0, Zen=1, Yen=1, Xen=1
                        self.i2c.writeto_mem(_LIS2DH12_ADDR, 0x20, b"\x57")
                        # CTRL_REG4 (0x23): 0xA8 -> BDU=1, BLE=0, FS=10 (±8g), HR=1 (4 mg/LSB @ 12-bit)
                        self.i2c.writeto_mem(_LIS2DH12_ADDR, 0x23, b"\xA8")
                        self._imu_direct = True
                except Exception as e:
                    print("[SENSOR] LIS2DH12 direct cfg warn:", e)

                if not self._imu_direct:
                    try:
                        from lis2dh12 import LIS2DH12
                        self.imu = LIS2DH12(self.i2c)
                    except Exception as e:
                        print("[SENSOR] LIS2DH12 driver warn:", e)

            if 0x38 in addrs:
                try:
                    from ahtx0 import AHT20
                    self.aht = AHT20(self.i2c)
                except Exception as e:
                    print("[SENSOR] AHT20 warn:", e)
        except Exception as e:
            print("[SENSOR] I2C warn:", e)

    def read_accel_ms2(self):
        """
        高速读取 LIS2DH12TR 三轴加速度（单位 m/s²）。
        直接寄存器模式在 ±8g / 100Hz / 12-bit 下每 LSB = 4 mg，无 ±2g 削顶问题。
        """
        if self._imu_direct and self.i2c is not None:
            try:
                raw = self.i2c.readfrom_mem(_LIS2DH12_ADDR, 0x28 | 0x80, 6)
                x_raw, y_raw, z_raw = struct.unpack("<hhh", raw)
                # 12-bit 左对齐，右移 4 位，乘 0.004 g/LSB 再转 m/s²
                scale = 0.004 * _GRAVITY
                return (x_raw >> 4) * scale, (y_raw >> 4) * scale, (z_raw >> 4) * scale
            except Exception:
                return None
        if self.imu is not None:
            try:
                return self.imu.acceleration
            except Exception:
                return None
        return None

    def read_button_raw(self):
        """任一按键按下即返回 True（板载 SW 高有效，外接手套大按键 D2 低有效）。"""
        pressed = False
        if self.sw is not None:
            try:
                if self.sw.value() == 1:
                    pressed = True
            except Exception:
                pass
        if not pressed and self.ext_btn is not None:
            try:
                if self.ext_btn.value() == 0:
                    pressed = True
            except Exception:
                pass
        return pressed

    def poll_button(self, now_ms):
        return self.btn.update(self.read_button_raw(), now_ms)

    def read_battery(self):
        """读取供电/锂电池电压（V）与估算电量百分比。"""
        if self.sim_voltage_v is not None:
            v = round(float(self.sim_voltage_v), 2)
            self.last_voltage_v = v
            self.voltage_source = "simulated"
            return v, sos_geo.lipo_voltage_to_pct(v), self.voltage_source

        if self.batt_adc is not None:
            try:
                val12 = (self.batt_adc.read_u16() >> 4) & 0x0FFF
                v = round(((val12 * 3.3) / 4095.0) * self.batt_divider_ratio, 2)
                self.last_voltage_v = v
                self.voltage_source = "ext_adc"
                return v, sos_geo.lipo_voltage_to_pct(v), self.voltage_source
            except Exception:
                pass

        if self._adcall is not None:
            try:
                vbat = float(self._adcall.read_core_vbat())
                if 2.0 <= vbat <= 4.5:
                    v = round(vbat, 2)
                    self.last_voltage_v = v
                    self.voltage_source = "stm32_vbat"
                    # NUCLEO USB 供电时内核 VBAT 为 3.3V 稳压轨，按 2.8V~3.3V 映射状态百分比
                    pct = max(0, min(100, int(round((v - 2.80) * 200.0))))
                    return v, pct, self.voltage_source
            except Exception:
                pass

        return self.last_voltage_v, sos_geo.lipo_voltage_to_pct(self.last_voltage_v), self.voltage_source

    def read_environment(self):
        """读取板载 AHT20 温湿度与 GL5528 光照电压作为工地环境辅助遥测。"""
        if self.aht is not None:
            try:
                self.last_temp = round(float(self.aht.temperature), 1)
                self.last_humi = round(float(self.aht.relative_humidity), 1)
            except Exception:
                pass
        if self.ldr is not None:
            try:
                val12 = (self.ldr.read_u16() >> 4) & 0x0FFF
                self.last_lux_v = round((val12 * 3.3) / 4095.0, 2)
            except Exception:
                pass
        return {
            "temp_c": self.last_temp,
            "humi_pct": self.last_humi,
            "lux_v": self.last_lux_v,
        }
