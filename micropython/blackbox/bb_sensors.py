# bb_sensors.py - 黑匣子传感器采集、三态 LED 指示、按键模拟断网与可选 ST7735 LCD

import math
import time
import machine


class BlackboxSensors:
    """
    统一管理 UniKnect Gen1 Pro 板载硬件：
    - AHT20-F (0x38)：温湿度（主传感）
    - LIS2DH12 (0x19)：三轴加速度与震动幅度（冷链防摔/震动证据）
    - GL5528 (PC5)：光照电压（箱盖异常开启证据）
    - LED_GREEN / LED_BLUE / LED_RED：ONLINE / OFFLINE / DRAIN 三态 + TF 写入闪烁指示
    - SW (PC13)：短按立即采样；长按 (>=1.5s) 切换软件模拟断网（与拔 SMA 天线互补）
    - 可选 1.8" ST7735 LCD：现场直观显示三态与未确认积压条数
    """

    def __init__(self, enable_lcd=False):
        self.led_green = machine.Pin("LED_GREEN", machine.Pin.OUT, value=0)
        self.led_blue = machine.Pin("LED_BLUE", machine.Pin.OUT, value=0)
        self.led_red = machine.Pin("LED_RED", machine.Pin.OUT, value=0)
        self.sw = machine.Pin("SW", machine.Pin.IN)

        self.aht = None
        self.imu = None
        self.ldr = None
        self.lcd = None
        self._last_acc_mag = None

        self._sw_down_ms = None
        self._short_press = False
        self._long_press = False

        self._init_i2c_adc()
        if enable_lcd:
            self._init_lcd()

    def _init_i2c_adc(self):
        try:
            i2c = machine.I2C(1, freq=400000)
            addrs = i2c.scan()
            if 0x38 in addrs:
                from ahtx0 import AHT20
                self.aht = AHT20(i2c)
            if 0x19 in addrs:
                from lis2dh12 import LIS2DH12
                self.imu = LIS2DH12(i2c)
        except Exception as e:
            print("[SENSOR] I2C warn:", e)
        try:
            self.ldr = machine.ADC(machine.Pin("C5"))
        except Exception as e:
            print("[SENSOR] ADC warn:", e)

    def _init_lcd(self):
        try:
            from st7735 import LCD
            spi = machine.SPI(1, baudrate=10000000, polarity=0, phase=0)
            lcd = LCD(spi, dc_pin="F12", cs_pin="D14")
            lcd.set_rotation(3)
            lcd.fill_screen(lcd.BLACK)
            lcd.show_string(0, 2, "Blackbox v1.0", lcd.CYAN, lcd.BLACK, 16)
            lcd.flush()
            self.lcd = lcd
        except Exception as e:
            print("[LCD] skip:", e)
            self.lcd = None

    def poll_button(self):
        """在主循环周期轮询 SW 按键，支持短按 (<1.5s) 与长按 (>=1.5s)。"""
        pressed = self.sw.value() == 1
        now = time.ticks_ms()
        if pressed and self._sw_down_ms is None:
            self._sw_down_ms = now
        elif not pressed and self._sw_down_ms is not None:
            dur = time.ticks_diff(now, self._sw_down_ms)
            self._sw_down_ms = None
            if dur >= 1500:
                self._long_press = True
            elif dur >= 60:
                self._short_press = True

    def consume_button(self):
        """返回 ('long' | 'short' | None)。"""
        if self._long_press:
            self._long_press = False
            return "long"
        if self._short_press:
            self._short_press = False
            return "short"
        return None

    def read_all(self):
        """读取温湿度、光照电压、加速度模长与震动增量。"""
        temp = None
        humi = None
        lux_v = None
        acc_g = None
        g_delta = None

        if self.aht is not None:
            try:
                temp = round(self.aht.temperature, 2)
                humi = round(self.aht.relative_humidity, 2)
            except Exception:
                pass

        if self.ldr is not None:
            try:
                val12 = (self.ldr.read_u16() >> 4) & 0x0FFF
                lux_v = round((val12 * 3.3) / 4095.0, 2)
            except Exception:
                pass

        if self.imu is not None:
            try:
                ax, ay, az = self.imu.acceleration
                mag = math.sqrt(ax * ax + ay * ay + az * az)
                acc_g = round(mag, 2)
                if self._last_acc_mag is None:
                    delta = abs(mag - 9.81)
                else:
                    delta = max(abs(mag - 9.81), abs(mag - self._last_acc_mag))
                self._last_acc_mag = mag
                g_delta = round(delta, 2)
            except Exception:
                pass

        return temp, humi, lux_v, acc_g, g_delta

    def indicate_state(self, state):
        """
        三态 LED 指示灯：
        - ONLINE：绿灯常亮，红灯灭
        - OFFLINE：红灯常亮，绿灯灭
        - DRAIN：绿灯+红灯同亮，配合蓝灯补传脉冲
        """
        if state == "ONLINE":
            self.led_green.value(1)
            self.led_red.value(0)
        elif state == "OFFLINE":
            self.led_green.value(0)
            self.led_red.value(1)
        else:  # DRAIN
            self.led_green.value(1)
            self.led_red.value(1)

    def pulse_storage_write(self, double=False):
        """TF/UFS 写入成功时的蓝灯脉冲（OFFLINE 下双闪，方便现场指给观众看）。"""
        count = 2 if double else 1
        for _ in range(count):
            self.led_blue.value(1)
            time.sleep_ms(55)
            self.led_blue.value(0)
            if double:
                time.sleep_ms(55)

    def pulse_drain_tx(self):
        """补传单条记录时的蓝灯短闪。"""
        self.led_blue.value(1)
        time.sleep_ms(35)
        self.led_blue.value(0)

    def update_lcd(self, state, temp, humi, seq, unacked, overrun, media, rsrp, clock_synced):
        if self.lcd is None:
            return
        try:
            lcd = self.lcd
            lcd.fill_rectangle(0, 22, 160, 106, lcd.BLACK)
            st_col = lcd.GREEN if state == "ONLINE" else (lcd.RED if state == "OFFLINE" else lcd.YELLOW)
            lcd.show_string(0, 24, "STATE: %-7s" % state, st_col, lcd.BLACK, 16)
            t_s = "%.1fC" % temp if temp is not None else "--.-C"
            h_s = "%.1f%%" % humi if humi is not None else "--.-%"
            lcd.show_string(0, 46, "T:%s H:%s" % (t_s, h_s), lcd.WHITE, lcd.BLACK, 12)
            lcd.show_string(0, 64, "SEQ:#%d PEND:%d" % (seq, unacked), lcd.CYAN, lcd.BLACK, 12)
            lcd.show_string(0, 82, "MED:%s OVR:%d" % (media, overrun), lcd.WHITE, lcd.BLACK, 12)
            clk = "RTC:OK" if clock_synced else "RTC:--"
            sig = "%sdBm" % rsrp if rsrp is not None else "--"
            lcd.show_string(0, 100, "%s %s" % (clk, sig), lcd.GREEN if clock_synced else lcd.YELLOW, lcd.BLACK, 12)
            lcd.flush()
        except Exception:
            pass

    def deinit(self):
        self.led_green.value(0)
        self.led_blue.value(0)
        self.led_red.value(0)
