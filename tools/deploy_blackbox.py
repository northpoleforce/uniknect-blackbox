# deploy_blackbox.py - 一键高速刷入断网补传「黑匣子」固件至 STM32 /flash（支持 Raw-Paste 流控、等待 RESET、自测与实时监控）

import argparse
import base64
import glob
import os
import shutil
import struct
import subprocess
import sys
import time
import serial

SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "micropython", "blackbox"))


def _read_exact(ser, n, timeout=6.0):
    deadline = time.monotonic() + timeout
    buf = bytearray()
    while len(buf) < n and time.monotonic() < deadline:
        chunk = ser.read(n - len(buf))
        if chunk:
            buf += chunk
    if len(buf) < n:
        raise TimeoutError(f"Expected {n} bytes, got {len(buf)}: {bytes(buf)!r}")
    return bytes(buf)


def _read_until(ser, marker, timeout=12.0):
    deadline = time.monotonic() + timeout
    buf = bytearray()
    while time.monotonic() < deadline:
        b = ser.read(1)
        if b:
            buf += b
            if buf.endswith(marker):
                return bytes(buf)
    raise TimeoutError(f"Timeout waiting for {marker!r}, got: {bytes(buf)!r}")


def _try_enter_raw_repl(ser, timeout=1.8):
    ser.write(b"\r\x03\x03")
    time.sleep(0.25)
    ser.reset_input_buffer()
    ser.write(b"\x01")
    _read_until(ser, b"raw REPL; CTRL-B to exit\r\n>", timeout=timeout)


def _try_hardware_stlink_reset():
    st_info = shutil.which("st-info")
    if not st_info:
        return False
    try:
        res = subprocess.run([st_info, "--reset"], capture_output=True, text=True, timeout=6.0)
        if res.returncode == 0:
            print("[AUTO-RESET] 已通过 ST-LINK SWD (st-info --reset) 触发硬件复位")
            return True
    except Exception:
        pass
    return False


def _auto_break_reset_and_enter(ser, boot_wait_timeout=26.0):
    used_stlink = _try_hardware_stlink_reset()
    if not used_stlink:
        print("[AUTO-RESET] 串口当前被占用/阻塞，正在通过 UART Break 自动复位开发板（无需手动按 RESET）...")
        ser.reset_input_buffer()
        ser.send_break(duration=0.25)

    t0 = time.monotonic()
    deadline = t0 + boot_wait_timeout
    buf = bytearray()
    saw_c_init = False
    last_ctrl_c = 0.0

    while time.monotonic() < deadline:
        chunk = ser.read(512)
        if chunk:
            buf += chunk
            if not saw_c_init and (b"ql_module_hardware_init" in buf or b"Restart module done" in buf):
                saw_c_init = True
                print("[AUTO-RESET] 已检测到 STM32 重启，等待 EC200U 初始化完毕（约 10~12s）...")
            if (
                b"KeyboardInterrupt" in buf
                or b"\n>>>" in buf
                or b"\r>>>" in buf
                or b"[BOOT]" in buf
                or b"[SAFEBOOT]" in buf
                or b'Type "help()" for more information.' in buf
            ):
                time.sleep(0.25)
                ser.write(b"\x03\x03")
                time.sleep(0.25)
                ser.reset_input_buffer()
                ser.write(b"\x01")
                _read_until(ser, b"raw REPL; CTRL-B to exit\r\n>", timeout=3.0)
                print(f"[READY] 自动复位并进入 Raw REPL 成功（耗时 {time.monotonic() - t0:.1f}s）")
                return

        elapsed = time.monotonic() - t0
        if elapsed >= 5.0 and (time.monotonic() - last_ctrl_c) >= 0.45:
            last_ctrl_c = time.monotonic()
            ser.write(b"\x03\x03")
        time.sleep(0.05)

    raise TimeoutError("自动 UART Break 复位接管超时")


def enter_raw_repl(ser, auto_reset=True, wait_reset=True, wait_timeout=45.0):
    try:
        _try_enter_raw_repl(ser, timeout=1.8)
        return
    except Exception:
        pass

    if auto_reset:
        try:
            _auto_break_reset_and_enter(ser)
            return
        except Exception as e:
            print(f"[WARN] 自动复位未能进入 REPL: {e}")

    if not wait_reset:
        raise TimeoutError("无法进入 MicroPython Raw REPL")

    print("[WAIT] 请轻按一下 NUCLEO 底板黑色 RESET 键（等待自动连接）...")
    deadline = time.monotonic() + wait_timeout
    while time.monotonic() < deadline:
        try:
            _try_enter_raw_repl(ser, timeout=2.5)
            print("[READY] 已检测到开发板复位响应，开始自动操作...")
            return
        except Exception:
            time.sleep(0.4)
    raise TimeoutError("等待开发板复位超时，请检查 CN1 USB 连接与黑色 RESET 按钮后重试")


def exec_raw(ser, code, timeout=15.0):
    """优先使用 MicroPython Raw-Paste 流控协议（高速不丢字节），不支持时回退普通分片 Raw REPL。"""
    data = code.encode("utf-8")
    ser.reset_input_buffer()
    ser.write(b"\x05A\x01")
    try:
        hdr = _read_exact(ser, 2, timeout=1.5)
    except TimeoutError:
        hdr = b""

    if hdr == b"R\x01":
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
        stdout = _read_until(ser, b"\x04", timeout=timeout)[:-1].decode("utf-8", errors="replace")
        stderr = _read_until(ser, b"\x04>", timeout=timeout)[:-2].decode("utf-8", errors="replace")
        if stderr.strip():
            raise RuntimeError(f"Remote error:\n{stderr}\nStdout:\n{stdout}")
        return stdout

    # Fallback: 普通 Raw REPL 分片写入
    ser.write(b"\x03\x03")
    time.sleep(0.25)
    ser.reset_input_buffer()
    ser.write(b"\x01")
    _read_until(ser, b"raw REPL; CTRL-B to exit\r\n>", timeout=2.5)
    payload = data + b"\x04"
    for i in range(0, len(payload), 48):
        ser.write(payload[i : i + 48])
        ser.flush()
        time.sleep(0.02)
    body = _read_until(ser, b"\x04>", timeout=timeout)[:-2]
    if body.startswith(b"OK"):
        body = body[2:]
    parts = body.split(b"\x04", 1)
    stdout = parts[0].decode("utf-8", errors="replace")
    stderr = parts[1].decode("utf-8", errors="replace") if len(parts) > 1 else ""
    if stderr.strip():
        raise RuntimeError(f"Remote error:\n{stderr}\nStdout:\n{stdout}")
    return stdout


def upload_bytes(ser, data, remote_path, label=""):
    exec_raw(ser, f"import binascii\nf = open({remote_path!r}, 'wb')")
    chunk_size = 512
    for i in range(0, len(data), chunk_size):
        b64 = base64.b64encode(data[i : i + chunk_size]).decode("ascii")
        exec_raw(ser, f"f.write(binascii.a2b_base64('{b64}'))")
    out = exec_raw(ser, f"f.close()\nimport os\ntry:\n os.sync()\nexcept Exception:\n pass\nprint(os.stat({remote_path!r})[6])")
    remote_len = int(out.strip().splitlines()[-1])
    if remote_len != len(data):
        raise RuntimeError(f"Size mismatch for {remote_path}: local={len(data)} remote={remote_len}")
    show = label or os.path.basename(remote_path)
    print(f"[UPLOAD OK] {show:20s} -> {remote_path} ({remote_len} bytes)")


def upload_file(ser, local_path, remote_path):
    with open(local_path, "rb") as f:
        data = f.read()
    upload_bytes(ser, data, remote_path, label=os.path.basename(local_path))


def check_port_busy(port):
    try:
        res = subprocess.run(["fuser", port], capture_output=True, text=True)
        pids = res.stdout.strip()
        if pids:
            print(f"[WARN] 检测到进程 {pids} 正在占用 {port}，建议先停止占用进程再刷入。")
    except Exception:
        pass


def monitor_serial(ser, duration_s=0):
    tip = f"观测 {duration_s}s 后自动退出" if duration_s > 0 else "按 Ctrl+C 仅退出监视，板子继续独立运行"
    print(f"\n=== 正在监视黑匣子开发板实时日志（{tip}）===")
    deadline = (time.monotonic() + duration_s) if duration_s > 0 else None
    try:
        while True:
            if deadline is not None and time.monotonic() >= deadline:
                print(f"\n[MONITOR] 已完成 {duration_s}s 观测并释放串口，开发板继续在后台独立运行。")
                break
            chunk = ser.read(256)
            if chunk:
                sys.stdout.write(chunk.decode("utf-8", errors="replace"))
                sys.stdout.flush()
            else:
                time.sleep(0.05)
    except KeyboardInterrupt:
        print("\n[MONITOR] 已退出日志监视。")


def main():
    parser = argparse.ArgumentParser(description="一键部署断网补传黑匣子固件到 UniKnect STM32 /flash")
    parser.add_argument("--port", default="/dev/ttyACM0")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--broker", default="", help="覆盖 bb_config.py 中的 MQTT_BROKER（例如 203.0.113.10 或 broker.emqx.io）")
    parser.add_argument("--mqtt-port", type=int, default=0, help="覆盖 bb_config.py 中的 MQTT_PORT")
    parser.add_argument("--ack-mode", choices=["broker", "app"], default="", help="覆盖 REQUIRE_APP_ACK: broker=False, app=True")
    parser.add_argument("--reset-store", action="store_true", help="部署后清空板载黑匣子旧 CSV 分片与元数据")
    parser.add_argument("--run-selftest", action="store_true", help="部署后在实机执行 ONLINE -> OFFLINE -> DRAIN 完整自测")
    parser.add_argument("--reboot", action="store_true", help="部署后软复位启动 main.py")
    parser.add_argument("--monitor", action="store_true", help="软复位后持续打印开发板串口输出")
    parser.add_argument("--monitor-seconds", type=int, default=0, help="与 --monitor 合用：观测指定秒数后自动退出并释放串口")
    parser.add_argument("--no-wait-reset", action="store_true", help="无响应时不等待手动按 RESET，直接报错退出")
    parser.add_argument("--clean-flash", action="store_true", help="刷入前强制清理 /flash 下其他项目的旧脚本")
    args = parser.parse_args()

    files = sorted(glob.glob(os.path.join(SRC_DIR, "*.py")))
    files.sort(
        key=lambda p: (
            2 if os.path.basename(p) == "main.py" else (0 if os.path.basename(p) == "boot.py" else 1),
            os.path.basename(p),
        )
    )
    if not files:
        print("No .py files found in", SRC_DIR)
        sys.exit(1)

    check_port_busy(args.port)
    ser = serial.Serial(args.port, args.baud, timeout=0.3)
    try:
        enter_raw_repl(ser, wait_reset=not args.no_wait_reset)
        # 静音底层 C 侧 AT 调试日志，防止污染 Raw REPL 流
        try:
            exec_raw(ser, "from quectel import Log\nLog().set_level(Log.NONE)\n", timeout=5.0)
        except Exception:
            pass

        # 检查 /flash 剩余空间；若空间不足（例如残留其他演示项目脚本）则自动清理非黑匣子文件
        keep_names = {os.path.basename(p) for p in files}
        need_bytes = sum(os.path.getsize(p) for p in files) + 32768
        free_out = exec_raw(ser, "import os\nst = os.statvfs('/flash')\nprint(st[0]*st[3])", timeout=5.0)
        free_bytes = int(free_out.strip().splitlines()[-1])
        if args.clean_flash or free_bytes < need_bytes:
            print(f"[FLASH] 当前 /flash 剩余 {free_bytes}B（需要 ~{need_bytes}B），自动清理其他项目残留文件...")
            clean_code = (
                "import os\n"
                f"keep = {sorted(keep_names)!r}\n"
                "removed = []\n"
                "for n in os.listdir('/flash'):\n"
                "    if n not in keep:\n"
                "        try:\n"
                "            os.remove('/flash/' + n)\n"
                "            removed.append(n)\n"
                "        except Exception:\n"
                "            pass\n"
                "try:\n    os.sync()\nexcept Exception:\n    pass\n"
                "st = os.statvfs('/flash')\n"
                "print('REMOVED:', removed, 'FREE_NOW:', st[0]*st[3])\n"
            )
            print(" ", exec_raw(ser, clean_code, timeout=8.0).strip())

        for fp in files:
            name = os.path.basename(fp)
            if name == "bb_config.py" and (args.ack_mode or args.broker or args.mqtt_port):
                import re
                with open(fp, "r", encoding="utf-8") as f:
                    text = f.read()
                tags = []
                if args.ack_mode:
                    target_val = "True" if args.ack_mode == "app" else "False"
                    text = re.sub(r"(?m)^REQUIRE_APP_ACK\s*=\s*(?:True|False)", f"REQUIRE_APP_ACK = {target_val}", text)
                    tags.append(f"ack={args.ack_mode}")
                if args.broker:
                    text = re.sub(r'(?m)^MQTT_BROKER\s*=\s*["\'][^"\']*["\']', f'MQTT_BROKER = "{args.broker}"', text)
                    tags.append(f"broker={args.broker}")
                if args.mqtt_port:
                    text = re.sub(r"(?m)^MQTT_PORT\s*=\s*\d+", f"MQTT_PORT = {args.mqtt_port}", text)
                    tags.append(f"port={args.mqtt_port}")
                upload_bytes(ser, text.encode("utf-8"), f"/flash/{name}", label=f"{name} ({', '.join(tags)})")
            else:
                upload_file(ser, fp, f"/flash/{name}")

        # 清理内存模块缓存，无需重启触发 main.py 抢占即可执行 reset/selftest
        exec_raw(
            ser,
            "import sys\nfor k in ('bb_config','bb_crypto','bb_clock','blackbox_store','bb_sensors','blackbox_app'):\n if k in sys.modules: del sys.modules[k]\n",
            timeout=5.0,
        )

        if args.reset_store:
            reset_code = """
from quectel import File
# 清理其他演示项目残留大文件（如 trip_log.jsonl 618KB），绝不触碰 boot/firm/gnss_* 系统文件
OTHER_DEMO_PREFIXES = ('trip_log', 'tts_', 'sos_', 'probe_', 'bb_')
removed_ufs = []
try:
    for info in list(File.listdir('*')):
        attr = getattr(info, 'name', None)
        raw_name = attr() if callable(attr) else (str(attr) if attr is not None else str(info))
        name = raw_name[4:] if raw_name.startswith('UFS:') else raw_name
        if name.startswith(OTHER_DEMO_PREFIXES):
            try:
                File.remove(name)
                removed_ufs.append(name)
            except Exception:
                pass
except Exception as e:
    print('UFS_CLEAN_WARN:', e)
if removed_ufs:
    print('UFS_CLEANED:', removed_ufs)
from blackbox_store import BlackboxStore
s = BlackboxStore()
s.reset_all()
print('STORE_RESET_OK', s.media_name)
"""
            out = exec_raw(ser, reset_code, timeout=15.0)
            print(out.strip())

        if args.run_selftest:
            print("[SELFTEST] Running real-hardware ONLINE -> OFFLINE -> DRAIN -> ONLINE verification...")
            test_code = """
import time
import bb_config as cfg
cfg.REQUIRE_APP_ACK = False
cfg.DRAIN_PACE_MS = 180
from blackbox_app import BlackboxApp
app = BlackboxApp()
app.store.reset_all()
app._boot()
print("=== STEP 1: ONLINE LIVE (seq #1, #2) ===")
app.step_sample()
time.sleep(2)
app.step_sample()
print("=== STEP 2: OFFLINE ANTENNA UNPLUGGED (seq #3, #4, #5) ===")
app.sim_offline = True
app._drop_mqtt("selftest_unplug")
app._set_state(app.STATE_OFFLINE, "selftest_unplug")
for _ in range(3):
    time.sleep(2)
    app.step_sample()
print("OFFLINE_CHECK:", "unacked=", app.store.unacked_count(), "bytes=", app.store.total_storage_bytes(), "overrun=", app.store.overrun_count)
print("=== STEP 3: ANTENNA RESTORED -> DRAIN ===")
app.sim_offline = False
ok = app._try_connect_network_and_mqtt()
print("RECONNECT_OK:", ok)
if ok and app.store.has_unacked():
    app._set_state(app.STATE_DRAIN, "selftest_restore")
    while app.state == app.STATE_DRAIN:
        app.step_drain_one_batch()
print("=== STEP 4: ONLINE RESUMED (seq #6) ===")
time.sleep(2)
app.step_sample()
print("FINAL:", "state=", app.state, "next_seq=", app.store.next_seq, "acked=", app.store.acked_seq, "unacked=", app.store.unacked_count(), "bytes=", app.store.total_storage_bytes(), "rtc_synced=", app.clock_synced)
app.cleanup()
"""
            out = exec_raw(ser, test_code, timeout=65.0)
            print(out)

        if args.reboot:
            ser.write(b"\x02")
            time.sleep(0.1)
            ser.write(b"\x04")
            print("[REBOOT] Soft reboot triggered (Ctrl-D), blackbox main.py is starting...")
            if args.monitor:
                monitor_serial(ser, duration_s=args.monitor_seconds)
        else:
            ser.write(b"\x02")
    finally:
        ser.close()


if __name__ == "__main__":
    main()
