# main.py - 断网补传「黑匣子」上电自启入口（预留 1.5 秒刷机宽限期，防新手变砖）

import time


def main():
    print("[BOOT] UniKnect Blackbox starting in 1.5s (Ctrl-C to stay in REPL)...")
    time.sleep_ms(1500)
    from blackbox_app import BlackboxApp

    app = BlackboxApp()
    app.run()


if __name__ == "__main__":
    main()
