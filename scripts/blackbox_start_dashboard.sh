#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOST="${BLACKBOX_HOST:-127.0.0.1}"
PORT="8090"
BROKER="broker.emqx.io"
NO_MQTT=0
WITH_DEMO=0
WITH_SERIAL=0
DO_FLASH=0
KEEP_STORE=0
SERIAL_PORT="/dev/ttyACM0"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host) HOST="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --broker) BROKER="$2"; shift 2 ;;
    --no-mqtt) NO_MQTT=1; shift ;;
    --demo) WITH_DEMO=1; shift ;;
    --serial) WITH_SERIAL=1; shift ;;
    --serial-port) SERIAL_PORT="$2"; WITH_SERIAL=1; shift 2 ;;
    --flash) DO_FLASH=1; WITH_SERIAL=1; shift ;;
    --keep-store) KEEP_STORE=1; shift ;;
    -h|--help)
      cat <<EOF
用法: $0 [选项]
  --host <地址>          Web 看板监听地址（默认 127.0.0.1；非回环监听前请配置访问控制）
  --port <端口号>        Web 看板监听端口（默认 8090）
  --broker <主机>        MQTT Broker（默认 broker.emqx.io）
  --no-mqtt              关闭公网 MQTT 订阅（适合内网屏蔽 1883 / 串口桥接 / 纯演示模式）
  --demo                 启动后自动触发 30 秒完整断网空洞愈合演播剧本（无需硬件）
  --serial               同时启动 USB 串口桥接器，将实机 4G 上报与状态切变实时推送到看板
  --serial-port <设备>   指定串口路径（默认 /dev/ttyACM0，隐含 --serial）
  --flash                一条龙模式：先自动刷入并重启板子 -> 启动看板 -> 启动串口桥接
  --keep-store           配合 --flash 使用，保留板载旧黑匣子 CSV（验证断电续传）
EOF
      exit 0
      ;;
    *) echo "未知参数: $1"; exit 1 ;;
  esac
done

if [[ "$DO_FLASH" -eq 1 ]]; then
  echo "=== [1/3] 一条龙模式：正在刷入并重启 UniKnect 黑匣子固件 ==="
  FLASH_ARGS=(--port "$SERIAL_PORT" --no-monitor)
  if [[ "$KEEP_STORE" -eq 1 ]]; then
    FLASH_ARGS+=(--keep-store)
  fi
  "$ROOT_DIR/scripts/blackbox_flash_and_run.sh" "${FLASH_ARGS[@]}"
fi

SERVER_PID=""
BRIDGE_PID=""
CLEANED=0
cleanup() {
  if [[ "$CLEANED" -eq 1 ]]; then
    return
  fi
  CLEANED=1
  echo ""
  echo "[STOP] 正在关闭黑匣子看板及桥接后台进程..."
  [[ -n "$BRIDGE_PID" ]] && kill "$BRIDGE_PID" 2>/dev/null || true
  [[ -n "$SERVER_PID" ]] && kill "$SERVER_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

ARGS=(--host "$HOST" --port "$PORT" --broker "$BROKER")
if [[ "$NO_MQTT" -eq 1 ]]; then
  ARGS+=(--no-mqtt)
fi

echo "=== 启动断网补传「黑匣子」云端汇聚后端与 Web 看板 ==="
echo "  监听地址: ${HOST}:${PORT}（控制台没有内建认证；非回环监听前请设置访问控制）"
python3 -u "$ROOT_DIR/server/blackbox_server.py" "${ARGS[@]}" &
SERVER_PID=$!

for _ in $(seq 1 30); do
  if curl -fsS "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
    break
  fi
  sleep 0.2
done

if ! curl -fsS "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
  echo "[ERR] 后端启动失败，请检查端口 ${PORT} 是否被占用。"
  exit 1
fi

if [[ "$WITH_DEMO" -eq 1 ]]; then
  curl -fsS -X POST "http://127.0.0.1:${PORT}/api/demo/action" \
    -H "Content-Type: application/json" \
    -d '{"action":"play_drama"}' >/dev/null
  echo "[DEMO] 已触发一键断网空洞愈合演播剧本（设备 bb_demo）！"
fi

if [[ "$WITH_SERIAL" -eq 1 ]]; then
  if [[ -e "$SERIAL_PORT" ]]; then
    python3 -u "$ROOT_DIR/tools/blackbox_serial_bridge.py" \
      --port "$SERIAL_PORT" \
      --url "http://127.0.0.1:${PORT}" &
    BRIDGE_PID=$!
  else
    echo "[WARN] 未检测到串口 $SERIAL_PORT，跳过串口桥接。"
  fi
fi

echo ""
echo "============================================================="
echo "  黑匣子空洞愈合与证据链看板已就绪: http://127.0.0.1:${PORT}/"
if [[ "$WITH_SERIAL" -eq 1 ]]; then
  echo "  实机串口桥接已开启: $SERIAL_PORT -> http://127.0.0.1:${PORT}"
fi
echo "  按 Ctrl+C 停止服务"
echo "============================================================="
echo ""

if command -v xdg-open >/dev/null 2>&1 && [[ -n "${DISPLAY:-}" ]]; then
  xdg-open "http://127.0.0.1:${PORT}/" >/dev/null 2>&1 || true
fi

wait "$SERVER_PID"
