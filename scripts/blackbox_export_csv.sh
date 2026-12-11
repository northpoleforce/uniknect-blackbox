#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="/dev/ttyACM0"
SERVER_URL="http://127.0.0.1:8090"
OUT_DIR="$ROOT_DIR/exports"
OUT_FILE=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --port) PORT="$2"; shift 2 ;;
    --out) OUT_FILE="$2"; shift 2 ;;
    --server) SERVER_URL="$2"; shift 2 ;;
    -h|--help)
      cat <<EOF
用法: $0 [选项]
  --port <串口>        开发板串口（默认 /dev/ttyACM0）
  --out <CSV路径>      导出文件路径（默认 exports/blackbox_<时间戳>.csv）
  --server <URL>       看板服务地址，若在线则自动做云端对账（默认 http://127.0.0.1:8090）
EOF
      exit 0
      ;;
    *) echo "未知参数: $1"; exit 1 ;;
  esac
done

mkdir -p "$OUT_DIR"
if [[ -z "$OUT_FILE" ]]; then
  OUT_FILE="$OUT_DIR/blackbox_$(date +%Y%m%d_%H%M%S).csv"
fi

if [[ ! -e "$PORT" ]]; then
  echo "[ERR] 未检测到串口 $PORT。"
  exit 1
fi

ARGS=(--port "$PORT" --out "$OUT_FILE")
if curl -fsS "${SERVER_URL%/}/api/health" >/dev/null 2>&1; then
  echo "[INFO] 检测到本地看板在线 (${SERVER_URL})，导出后将自动执行云端对账。"
  ARGS+=(--verify-server "$SERVER_URL")
else
  echo "[INFO] 未检测到本地看板运行，导出后仅执行本地离线 SHA-256 证据链验真。"
fi

python3 -u "$ROOT_DIR/tools/export_blackbox_csv.py" "${ARGS[@]}"
