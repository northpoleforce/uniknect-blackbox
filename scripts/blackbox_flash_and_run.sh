#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="/dev/ttyACM0"
KEEP_STORE=0
ACK_MODE=""
MONITOR=1
EXTRA_ARGS=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --port) PORT="$2"; shift 2 ;;
    --keep-store) KEEP_STORE=1; shift ;;
    --ack-mode) ACK_MODE="$2"; shift 2 ;;
    --no-monitor) MONITOR=0; shift ;;
    -h|--help)
      cat <<EOF
用法: $0 [选项] [-- 透传给 deploy_blackbox.py 的参数]
  --port <串口>         开发板 MicroPython REPL 串口（默认 /dev/ttyACM0）
  --keep-store          保留板载旧黑匣子 CSV 与元数据（用于掉电断点续传验收）
  --ack-mode <模式>     broker（默认，兼容串口桥接/内网）或 app（端到端云端 SQLite ACK）
  --no-monitor          刷入并重启后不驻留监视串口，立即返回
EOF
      exit 0
      ;;
    *) EXTRA_ARGS+=("$1"); shift ;;
  esac
done

echo "=== UniKnect 断网补传「黑匣子」· 一键刷入并启动 ==="
echo "项目目录: $ROOT_DIR"
echo "目标串口: $PORT"

if [[ ! -e "$PORT" ]]; then
  echo "[ERR] 未检测到串口 $PORT，请确认已用 Micro-USB 连接 NUCLEO-F413ZH 的 CN1 口。"
  exit 1
fi

if [[ ! -r "$PORT" || ! -w "$PORT" ]]; then
  echo "[WARN] 当前用户对 $PORT 缺少读写权限，尝试使用 setfacl 授权..."
  sudo setfacl -m "u:${USER}:rw" "$PORT"
fi

CMD=(python3 -u "$ROOT_DIR/tools/deploy_blackbox.py" --port "$PORT" --reboot)
if [[ "$KEEP_STORE" -eq 0 ]]; then
  CMD+=(--reset-store)
fi
if [[ -n "$ACK_MODE" ]]; then
  CMD+=(--ack-mode "$ACK_MODE")
fi
if [[ "$MONITOR" -eq 1 ]]; then
  CMD+=(--monitor)
fi
if [[ "${#EXTRA_ARGS[@]}" -gt 0 ]]; then
  CMD+=("${EXTRA_ARGS[@]}")
fi

exec "${CMD[@]}"
