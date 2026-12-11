# export_blackbox_csv.py - 一键从开发板 SD/UFS 导出黑匣子 CSV 并执行本地 SHA-256 防篡改核验
# 对应 Notion 改进方向：「一键导出 U 盘式读卡给评委」

import argparse
import base64
import json
import os
import sys
import time
import urllib.request
import serial

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SERVER_DIR = os.path.join(ROOT_DIR, "server")
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from blackbox_engine import BlackboxEngine  # noqa: E402
from deploy_blackbox import enter_raw_repl, exec_raw  # noqa: E402


def pull_blackbox_csv(port="/dev/ttyACM0", baud=115200):
    ser = serial.Serial(port, baud, timeout=0.3)
    try:
        enter_raw_repl(ser)
        meta_out = exec_raw(
            ser,
            """
import json
from blackbox_store import BlackboxStore
s = BlackboxStore()
print(json.dumps({
    "media": s.media_name,
    "next_seq": s.next_seq,
    "acked_seq": s.acked_seq,
    "unacked": s.unacked_count(),
    "overrun": s.overrun_count,
    "segments": s.list_segment_paths(),
    "total_bytes": s.total_storage_bytes()
}))
""",
            timeout=12.0,
        )
        meta = json.loads(meta_out.strip().splitlines()[-1])
        merged_lines = []
        header = None

        for seg in meta["segments"]:
            b64_out = exec_raw(
                ser,
                f"""
import binascii
from quectel import File
f = File.open({seg!r}, 'r')
chunks = []
while True:
    d = f.read(256)
    if not d:
        break
    chunks.append(d if isinstance(d, bytes) else d.encode('utf-8'))
f.close()
print(binascii.b2a_base64(b''.join(chunks)).decode('ascii').strip())
""",
                timeout=20.0,
            )
            raw_b64 = "".join(b64_out.strip().splitlines())
            text = base64.b64decode(raw_b64).decode("utf-8", errors="replace")
            for ln in text.splitlines():
                s = ln.strip()
                if not s:
                    continue
                if s.startswith("dev,seq,"):
                    if header is None:
                        header = s
                else:
                    merged_lines.append(s)

        ser.write(b"\x02")
        csv_text = ((header or "dev,seq,captured_at,captured_iso,clock_synced,state,temp,humi,lux_v,acc_g,g_delta,rsrp,sinr,csq,lat,lon,fix,prev_hash,hash") + "\n" + "\n".join(merged_lines) + "\n")
        return meta, csv_text
    finally:
        ser.close()


def main():
    parser = argparse.ArgumentParser(description="一键从 UniKnect 开发板导出黑匣子 CSV 并核验 SHA-256 证据链")
    parser.add_argument("--port", default="/dev/ttyACM0")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--out", default=os.path.join(ROOT_DIR, "blackbox_export.csv"))
    parser.add_argument("--verify-server", default="", help="可选：提交至运行中的看板服务做云端对账，如 http://127.0.0.1:8090")
    args = parser.parse_args()

    meta, csv_text = pull_blackbox_csv(port=args.port, baud=args.baud)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(csv_text)

    print("==================================================")
    print(f"[EXPORT OK] 已保存黑匣子 CSV -> {args.out}")
    print(f"  介质: {meta['media']} | 分片: {meta['segments']} | 大小: {meta['total_bytes']} B")
    print(f"  已写最大序号: #{meta['next_seq'] - 1} | 已确认 ACK: #{meta['acked_seq']} | 待补传: {meta['unacked']} | 环形溢出: {meta['overrun']}")

    # 本地离线 SHA-256 证据链验真
    engine = BlackboxEngine(":memory:")
    report = engine.audit_csv_text(csv_text)
    engine.close()
    print(f"[SHA-256 AUDIT] 结论: {report['status']} | 校验通过: {report['valid_rows']}/{report['total_rows']}")
    if report["tampered_rows"]:
        print(f"  ❌ 发现篡改行: {report['tampered_rows']}")
    if report["broken_links"]:
        print(f"  ❌ 发现断链: {report['broken_links']}")

    if args.verify_server:
        url = args.verify_server.rstrip("/") + "/api/verify_csv"
        req = urllib.request.Request(
            url,
            data=json.dumps({"csv": csv_text}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            srv_rep = json.loads(resp.read().decode("utf-8"))
        print(f"[CLOUD RECONCILE] {json.dumps(srv_rep.get('cloud_reconcile'), ensure_ascii=False)}")
    print("==================================================")


if __name__ == "__main__":
    main()
