# blackbox_serial_bridge.py - USB 串口实时桥接器（将开发板经 4G 成功发送的 [BB_TX_JSON] 与状态切换 [BB_STATUS_JSON] 实时同步到本地看板）
# 关键设计：
# - 仅转发开发板在 ONLINE 或 DRAIN 状态下经 4G 成功发送后打印的 [BB_TX_JSON]；
# - 断网 OFFLINE 期间开发板只写本地 TF/UFS、绝不输出 [BB_TX_JSON]，从而在看板上真实呈现红色空洞；
# - 复连 DRAIN 后逐条转发 backfill 帧，看板空洞实时愈合，即使宿主机防火墙屏蔽出站 1883 也能完整演示真机效果！

import argparse
import json
import sys
import time
import urllib.request
import serial


def _post_json(url, obj):
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=4.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def run_bridge(port="/dev/ttyACM0", baud=115200, base_url="http://127.0.0.1:8090"):
    base = base_url.rstrip("/")
    ingest_url = f"{base}/api/ingest"
    status_url = f"{base}/api/status"
    print(f"=== 黑匣子 USB 串口桥接启动: {port} ({baud}) -> {base} ===")

    while True:
        ser = None
        try:
            ser = serial.Serial(port, baud, timeout=0.5)
            print(f"[BRIDGE] 已连接 {port}，监听实机三态与 4G 上报帧（支持热插拔与按 RESET）...")
            buf = b""
            while True:
                chunk = ser.read(256)
                if not chunk:
                    continue
                buf += chunk
                while b"\n" in buf:
                    raw_line, buf = buf.split(b"\n", 1)
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue

                    if "[BB_TX_JSON]" in line:
                        js = line.split("[BB_TX_JSON]", 1)[1].strip()
                        try:
                            rec = json.loads(js)
                            res = _post_json(ingest_url, rec)
                            print(
                                f"[BRIDGE->INGEST] seq=#{rec.get('seq')} mode={rec.get('mode')} "
                                f"t={rec.get('temp')}C hash={str(rec.get('hash',''))[:8]} -> ok={res.get('ok')}"
                            )
                        except Exception as e:
                            print(f"[BRIDGE-WARN] ingest 转发失败: {e}")
                    elif "[BB_STATUS_JSON]" in line:
                        js = line.split("[BB_STATUS_JSON]", 1)[1].strip()
                        try:
                            st = json.loads(js)
                            _post_json(status_url, st)
                            print(
                                f"[BRIDGE->STATUS] state={st.get('state')} reason={st.get('reason')} "
                                f"media={st.get('media')} unacked={st.get('unacked')}"
                            )
                        except Exception as e:
                            print(f"[BRIDGE-WARN] status 转发失败: {e}")
                    elif line.startswith("[") or line.startswith("==="):
                        print(line)
        except KeyboardInterrupt:
            print("\n[BRIDGE] 已手动停止。")
            break
        except Exception as e:
            print(f"[BRIDGE] 串口待机/重连中 ({e})，2 秒后重试...")
            time.sleep(2.0)
        finally:
            if ser is not None:
                try:
                    ser.close()
                except Exception:
                    pass


def main():
    parser = argparse.ArgumentParser(description="将 UniKnect 黑匣子串口三态与 4G 上报帧实时镜像至看板后端")
    parser.add_argument("--port", default="/dev/ttyACM0")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--url", default="http://127.0.0.1:8090", help="看板后端根地址（默认 http://127.0.0.1:8090）")
    args = parser.parse_args()
    run_bridge(port=args.port, baud=args.baud, base_url=args.url)


if __name__ == "__main__":
    main()
