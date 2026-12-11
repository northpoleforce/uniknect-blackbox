#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WITH_HW=0
SERIAL_PORT="/dev/ttyACM0"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --with-hw) WITH_HW=1; shift ;;
    --port) SERIAL_PORT="$2"; shift 2 ;;
    -h|--help)
      cat <<EOF
用法: $0 [选项]
  --with-hw            在软件闭环验收之后，额外自动执行真机刷入 + ONLINE->OFFLINE->DRAIN 自测 + 跨平台 SHA-256 CSV 验真
  --port <串口>        指定真机串口（默认 /dev/ttyACM0）
EOF
      exit 0
      ;;
    *) echo "未知参数: $1"; exit 1 ;;
  esac
done

echo "============================================================"
echo "  UniKnect 断网补传「黑匣子」· 一键全自动验收流水线"
echo "============================================================"

echo ""
echo "[1/5] 静态语法校验 (Python py_compile + 前端 JS node --check)..."
python3 -m py_compile \
  "$ROOT_DIR"/micropython/blackbox/*.py \
  "$ROOT_DIR"/server/blackbox_*.py \
  "$ROOT_DIR"/server/mqtt_lite.py \
  "$ROOT_DIR"/tools/deploy_blackbox.py \
  "$ROOT_DIR"/tools/export_blackbox_csv.py \
  "$ROOT_DIR"/tools/blackbox_serial_bridge.py \
  "$ROOT_DIR"/tests/test_blackbox_pipeline.py
echo "  -> Python 语法校验 PASS"

if command -v node >/dev/null 2>&1; then
  python3 - "$ROOT_DIR" <<'PY'
import os, re, subprocess, sys, tempfile
root = sys.argv[1]
html = open(os.path.join(root, "web", "blackbox.html"), encoding="utf-8").read()
blocks = re.findall(r"<script>([\s\S]*?)</script>", html)
with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as tf:
    tf.write("\n".join(blocks))
    path = tf.name
try:
    subprocess.run(["node", "--check", path], check=True)
finally:
    os.remove(path)
PY
  echo "  -> Web 看板 blackbox.html 内联 JS 语法校验 PASS"
else
  echo "  -> 跳过 JS 校验（未检测到 node）"
fi

echo ""
echo "[2/5] 运行黑匣子与公共库全套 pytest 自动化测试..."
python3 -m pytest -v "$ROOT_DIR/tests/test_blackbox_pipeline.py"

echo ""
echo "[3/5] 临时后端全接口闭环验收 (ONLINE->OFFLINE->DRAIN + 双轴 + 防篡改)..."
python3 - "$ROOT_DIR" <<'PY'
import json, os, sys, threading, time, urllib.request
root = sys.argv[1]
sys.path.insert(0, os.path.join(root, "server"))
from blackbox_server import create_server

httpd = create_server(host="127.0.0.1", port=0, db_path=":memory:", enable_mqtt=False)
port = httpd.server_address[1]
threading.Thread(target=httpd.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{port}"

try:
    health = json.loads(urllib.request.urlopen(base + "/api/health", timeout=5).read().decode())
    assert health["ok"] is True

    html = urllib.request.urlopen(base + "/", timeout=5).read().decode("utf-8")
    assert "UniKnect" in html and "黑匣子" in html and "apiUrl(" in html

    demo = httpd.ctx.demo
    base_ts = int(time.time()) - 80
    demo.state = "ONLINE"
    for i in range(4):
        demo._emit_live_or_offline(base_ts + i * 5, is_offline=False)
    demo.set_antenna(False)
    for i in range(4, 10):
        demo._emit_live_or_offline(base_ts + i * 5, is_offline=True)

    mid = json.loads(urllib.request.urlopen(base + "/api/state?dev=bb_demo", timeout=5).read().decode())
    assert mid["stats"]["total"] == 4 and mid["demo"]["local_unacked"] == 6

    demo.set_antenna(True)
    while demo._drain_one(time.time()):
        pass
    demo.state = "ONLINE"
    demo._emit_live_or_offline(base_ts + 10 * 5, is_offline=False)

    fin = json.loads(urllib.request.urlopen(base + "/api/state?dev=bb_demo&axis=captured_at", timeout=5).read().decode())
    assert fin["stats"]["total"] == 11
    assert fin["stats"]["live"] == 5 and fin["stats"]["backfill"] == 6
    assert fin["chain"]["status"] == "VERIFIED" and fin["chain"]["seq_continuous"] is True

    tf_csv = json.loads(urllib.request.urlopen(base + "/api/demo/tf_csv", timeout=5).read().decode())["csv"]
    req = urllib.request.Request(
        base + "/api/verify_csv",
        data=json.dumps({"csv": tf_csv, "dev": "bb_demo"}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    ok_rep = json.loads(urllib.request.urlopen(req, timeout=5).read().decode())
    assert ok_rep["status"] == "VERIFIED" and ok_rep["cloud_reconcile"]["matched_cloud"] == 11

    # 篡改第 6 条温度，验证必报 TAMPERED
    lines = tf_csv.strip().splitlines()
    cols = lines[6].split(",")
    cols[6] = "99.99"
    lines[6] = ",".join(cols)
    req2 = urllib.request.Request(
        base + "/api/verify_csv",
        data=json.dumps({"csv": "\n".join(lines), "dev": "bb_demo"}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    bad_rep = json.loads(urllib.request.urlopen(req2, timeout=5).read().decode())
    assert bad_rep["status"] == "TAMPERED" and bad_rep["tampered_rows"][0]["seq"] == 6
    print(f"  -> 后端全接口 + 空洞愈合 + 防篡改验真 PASS (total=11, live=5, backfill=6, tamper_caught=seq#6)")
finally:
    httpd.shutdown()
    httpd.ctx.demo.cleanup()
    httpd.ctx.engine.close()
    httpd.server_close()
PY

echo ""
echo "[4/5] 硬件串口与宿主机 MQTT 1883 连通性体检..."
if [[ -e "$SERIAL_PORT" ]]; then
  echo "  -> 已检测到串口 $SERIAL_PORT"
else
  echo "  -> 未检测到串口 $SERIAL_PORT（仅验收软件/看板演示可忽略）"
fi

python3 - "$ROOT_DIR" <<'PY'
import os, sys
sys.path.insert(0, os.path.join(sys.argv[1], "server"))
from mqtt_lite import MQTTLiteClient
c = MQTTLiteClient("bb_acc_chk", "broker.emqx.io", 1883)
try:
    c.connect(timeout=3.0)
    print("  -> 宿主机出站 MQTT (broker.emqx.io:1883) 连通 PASS（支持公网 MQTT + 云端 E2E ACK 模式）")
    c.stop()
except Exception as e:
    print(f"  -> 宿主机出站 MQTT 1883 受限 ({e})；真机联调请使用: ./scripts/blackbox_start_dashboard.sh --flash --no-mqtt")
PY

echo ""
if [[ "$WITH_HW" -eq 1 ]]; then
  echo "[5/5] 真机全闭环验收 (自动刷入 + ONLINE->OFFLINE->DRAIN + 导卡跨平台 SHA-256 验真)..."
  if [[ ! -e "$SERIAL_PORT" ]]; then
    echo "  -> [FAIL] 已指定 --with-hw 但未检测到串口 $SERIAL_PORT"
    exit 1
  fi
  python3 -u "$ROOT_DIR/tools/deploy_blackbox.py" --port "$SERIAL_PORT" --run-selftest
  python3 - "$ROOT_DIR" "$SERIAL_PORT" <<'PY'
import os, sys
root, port = sys.argv[1], sys.argv[2]
sys.path.insert(0, os.path.join(root, "tools"))
sys.path.insert(0, os.path.join(root, "server"))
from export_blackbox_csv import pull_blackbox_csv
from blackbox_engine import BlackboxEngine

meta, csv_text = pull_blackbox_csv(port=port)
eng = BlackboxEngine(":memory:")
rep = eng.audit_csv_text(csv_text)
assert rep["status"] == "VERIFIED", f"真机 CSV 验真失败: {rep}"
assert rep["total_rows"] >= 6 and rep["valid_rows"] == rep["total_rows"]

lines = csv_text.strip().splitlines()
cols = lines[3].split(",")
cols[6] = "99.99"
lines[3] = ",".join(cols)
bad = eng.audit_csv_text("\n".join(lines))
assert bad["status"] == "TAMPERED" and bad["tampered_rows"][0]["seq"] == 3
eng.close()
print(f"  -> 真机全闭环 + 跨平台 SHA-256 验真 + 篡改注入 PASS (media={meta['media']}, rows={rep['total_rows']}, unacked={meta['unacked']})")
PY
else
  echo "[5/5] 跳过真机刷入验收（如需连同开发板一起自动验收，请运行: $0 --with-hw）"
fi

echo ""
echo "============================================================"
echo "  ✅ 黑匣子自动化验收全部通过！"
echo "============================================================"
