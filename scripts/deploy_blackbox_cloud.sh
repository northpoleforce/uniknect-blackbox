#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REMOTE_HOST="${BLACKBOX_SSH_HOST:-}"
PUBLIC_IP="${BLACKBOX_PUBLIC_IP:-}"
HTTPS_DOMAIN="${BLACKBOX_HTTPS_DOMAIN:-}"
EXTRA_BROKER="${BLACKBOX_EXTRA_BROKER:-broker.emqx.io:1883}"
COEXIST_SITE=""
SUBPATH=""

usage() {
  cat <<EOF
用法:
  $0 <ssh-host> <public-ip> [https-domain] [选项]

示例（在全新 Linux VPS 上独立部署，托管在根路径 /）:
  $0 my-vps 203.0.113.10 203-0-113-10.sslip.io
  $0 root@203.0.113.10 203.0.113.10 blackbox.example.com

示例（挂到已有 HTTPS Nginx 站点的 /blackbox/ 子路径，不干扰原服务）:
  $0 my-vps 203.0.113.10 blackbox.example.com --coexist /etc/nginx/sites-available/existing-site

选项:
  --extra-broker <host:port|none>  额外同时监听的公网 MQTT Broker（默认 broker.emqx.io:1883，传 none 关闭）
  --coexist <nginx-site-path>      以 /blackbox/ 子路径共存模式挂载到已有 Nginx 443 server 块
  -h, --help                       显示帮助

也可通过环境变量传入:
  BLACKBOX_SSH_HOST=my-vps BLACKBOX_PUBLIC_IP=203.0.113.10 BLACKBOX_HTTPS_DOMAIN=blackbox.example.com $0
EOF
}

POSITIONAL=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --extra-broker) EXTRA_BROKER="$2"; shift 2 ;;
    --coexist) COEXIST_SITE="$2"; SUBPATH="/blackbox/"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    -*) echo "[ERROR] 未知参数: $1" >&2; usage; exit 1 ;;
    *) POSITIONAL+=("$1"); shift ;;
  esac
done

if [[ "${#POSITIONAL[@]}" -ge 1 ]]; then REMOTE_HOST="${POSITIONAL[0]}"; fi
if [[ "${#POSITIONAL[@]}" -ge 2 ]]; then PUBLIC_IP="${POSITIONAL[1]}"; fi
if [[ "${#POSITIONAL[@]}" -ge 3 ]]; then HTTPS_DOMAIN="${POSITIONAL[2]}"; fi

if [[ -z "$REMOTE_HOST" || -z "$PUBLIC_IP" ]]; then
  usage
  exit 1
fi

if [[ -z "$HTTPS_DOMAIN" ]]; then
  HTTPS_DOMAIN="${PUBLIC_IP//./-}.sslip.io"
fi

REMOTE_DIR="/opt/uniknect-blackbox"
SERVICE_NAME="uniknect-blackbox"
BIND_HOST="127.0.0.1"
BIND_PORT="8090"
PUBLIC_URL="https://${HTTPS_DOMAIN}${SUBPATH:-/}"

echo "=== 一键部署 UniKnect 断网补传黑匣子云端服务 -> ${REMOTE_HOST} (${PUBLIC_URL}) ==="

# 1. 部署前做本地静态检查，避免把语法错误推到线上
python3 -m py_compile \
  "$ROOT_DIR/micropython/blackbox/bb_crypto.py" \
  "$ROOT_DIR/micropython/blackbox/blackbox_store.py" \
  "$ROOT_DIR/server/mqtt_lite.py" \
  "$ROOT_DIR/server/blackbox_engine.py" \
  "$ROOT_DIR/server/blackbox_server.py"

if command -v node >/dev/null 2>&1; then
  python3 - "$ROOT_DIR/web/blackbox.html" <<'PYEOF'
import re, subprocess, sys
html = open(sys.argv[1], encoding="utf-8").read()
scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html, flags=re.S | re.I)
js = "\n".join(s for s in scripts if s.strip())
p = subprocess.run(["node", "--check"], input=js, text=True, capture_output=True)
if p.returncode != 0:
    sys.stderr.write(p.stderr)
    sys.exit(p.returncode)
PYEOF
  echo "[OK] 本地 Python + 前端 JS 静态语法校验通过"
fi

CTRL_SOCK="/tmp/ssh-uniknect-bb-deploy-$$.sock"
SSH_OPTS="-o BatchMode=yes -o ConnectTimeout=25 -o ServerAliveInterval=10 -o ServerAliveCountMax=3 -o ControlMaster=auto -o ControlPath=${CTRL_SOCK} -o ControlPersist=60"
cleanup_ssh() {
  ssh -o ControlPath="${CTRL_SOCK}" -O exit "$REMOTE_HOST" >/dev/null 2>&1 || true
  rm -f "$CTRL_SOCK"
}
trap cleanup_ssh EXIT

for attempt in 1 2 3; do
  if ssh $SSH_OPTS "$REMOTE_HOST" "mkdir -p ${REMOTE_DIR}/data ${REMOTE_DIR}/server ${REMOTE_DIR}/web ${REMOTE_DIR}/micropython/blackbox /etc/nginx/snippets /var/www/html"; then
    break
  fi
  if [ "$attempt" -eq 3 ]; then
    echo "[ERROR] SSH 连接 ${REMOTE_HOST} 连续 3 次失败" >&2
    exit 1
  fi
  echo "[WARN] 第 ${attempt} 次 SSH 握手超时，2 秒后重试..." >&2
  sleep 2
done

# 2. 同步服务端、前端与跨平台共享加密/存储模块
rsync -az -e "ssh $SSH_OPTS" \
  "$ROOT_DIR/server/blackbox_server.py" \
  "$ROOT_DIR/server/blackbox_engine.py" \
  "$ROOT_DIR/server/blackbox_sim.py" \
  "$ROOT_DIR/server/mqtt_lite.py" \
  "${REMOTE_HOST}:${REMOTE_DIR}/server/"

rsync -az -e "ssh $SSH_OPTS" \
  "$ROOT_DIR/web/blackbox.html" \
  "${REMOTE_HOST}:${REMOTE_DIR}/web/"

rsync -az -e "ssh $SSH_OPTS" \
  "$ROOT_DIR/micropython/blackbox/bb_crypto.py" \
  "$ROOT_DIR/micropython/blackbox/bb_clock.py" \
  "$ROOT_DIR/micropython/blackbox/bb_config.py" \
  "$ROOT_DIR/micropython/blackbox/blackbox_store.py" \
  "${REMOTE_HOST}:${REMOTE_DIR}/micropython/blackbox/"

# 3. 远端配置 systemd 与 Nginx（独立模式或子路径共存模式）
ssh $SSH_OPTS "$REMOTE_HOST" bash -s -- "$REMOTE_DIR" "$SERVICE_NAME" "$BIND_HOST" "$BIND_PORT" "$HTTPS_DOMAIN" "$PUBLIC_URL" "$EXTRA_BROKER" "$COEXIST_SITE" <<'REMOTE_EOF'
set -euo pipefail
REMOTE_DIR="$1"
SERVICE_NAME="$2"
BIND_HOST="$3"
BIND_PORT="$4"
HTTPS_DOMAIN="$5"
PUBLIC_URL="$6"
EXTRA_BROKER="$7"
COEXIST_SITE="$8"

EXTRA_ARGS=""
if [ -n "$EXTRA_BROKER" ] && [ "$EXTRA_BROKER" != "none" ]; then
  EXTRA_ARGS="--extra-broker ${EXTRA_BROKER}"
fi

cat >/etc/systemd/system/${SERVICE_NAME}.service <<EOF
[Unit]
Description=UniKnect Offline-Backfill Blackbox Backend & Web Dashboard
After=network-online.target mosquitto.service
Wants=network-online.target mosquitto.service

[Service]
Type=simple
WorkingDirectory=${REMOTE_DIR}/server
ExecStart=/usr/bin/python3 -u ${REMOTE_DIR}/server/blackbox_server.py --host ${BIND_HOST} --port ${BIND_PORT} --broker 127.0.0.1 --mqtt-port 1883 ${EXTRA_ARGS} --db ${REMOTE_DIR}/data/blackbox_data.db --public-url ${PUBLIC_URL}
Restart=always
RestartSec=3
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

if [ -n "$COEXIST_SITE" ]; then
  SNIPPET_FILE="/etc/nginx/snippets/uniknect-coexist-blackbox.conf"
  cat >"$SNIPPET_FILE" <<EOF
# UniKnect 断网补传黑匣子看板共存路由（托管于 /blackbox/）
location = /blackbox {
    return 301 https://\$host/blackbox/;
}

location ^~ /blackbox/ {
    proxy_pass http://${BIND_HOST}:${BIND_PORT}/;
    proxy_http_version 1.1;
    proxy_set_header Host \$host;
    proxy_set_header X-Real-IP \$remote_addr;
    proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto \$scheme;
    proxy_read_timeout 60s;
}
EOF

  if [ ! -f "$COEXIST_SITE" ]; then
    echo "[ERROR] 指定的共存站点配置不存在: $COEXIST_SITE" >&2
    exit 1
  fi
  BACKUP_SITE="/tmp/uniknect-blackbox-nginx.bak.$$"
  cp -a "$COEXIST_SITE" "$BACKUP_SITE"

  python3 - "$COEXIST_SITE" <<'PYEOF'
import sys
path = sys.argv[1]
txt = open(path, encoding="utf-8").read()
inc = "    include /etc/nginx/snippets/uniknect-coexist-blackbox.conf;\n"
if "uniknect-coexist-blackbox.conf" not in txt:
    anchor = "    location / {"
    idx = txt.rfind(anchor)
    if idx < 0:
        raise SystemExit(f"[ERROR] 未在 {path} 中找到 location / 锚点，已停止修改")
    txt = txt[:idx] + inc + "\n" + txt[idx:]
    open(path, "w", encoding="utf-8").write(txt)
    print(f"[OK] 已向 {path} 注入 /blackbox/ 共存路由")
else:
    print(f"[OK] {path} 已包含 /blackbox/ 共存路由")
PYEOF

  if ! nginx -t; then
    echo "[ERROR] nginx -t 校验失败，已回滚原配置" >&2
    cp -a "$BACKUP_SITE" "$COEXIST_SITE"
    rm -f "$SNIPPET_FILE" "$BACKUP_SITE"
    exit 1
  fi
  rm -f "$BACKUP_SITE"
else
  CERT_DIR="/etc/letsencrypt/live/${HTTPS_DOMAIN}"
  HAS_CERT=0
  if [ -f "${CERT_DIR}/fullchain.pem" ] && [ -f "${CERT_DIR}/privkey.pem" ]; then
    HAS_CERT=1
  fi

  if [ "$HAS_CERT" -eq 1 ]; then
    cat >/etc/nginx/sites-available/uniknect-blackbox <<EOF
server {
    listen 80 default_server;
    listen [::]:80 default_server;
    server_name _ ${HTTPS_DOMAIN};

    location /.well-known/acme-challenge/ {
        root /var/www/html;
    }

    location / {
        return 302 https://${HTTPS_DOMAIN}\$request_uri;
    }
}

server {
    listen 443 ssl default_server;
    listen [::]:443 ssl default_server;
    http2 on;
    server_name ${HTTPS_DOMAIN} _;

    ssl_certificate ${CERT_DIR}/fullchain.pem;
    ssl_certificate_key ${CERT_DIR}/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_prefer_server_ciphers on;
    ssl_session_cache shared:SSL:10m;
    ssl_session_timeout 1d;

    client_max_body_size 4m;
    gzip on;
    gzip_comp_level 6;
    gzip_min_length 512;
    gzip_types text/plain text/css application/javascript application/json text/csv;

    location / {
        proxy_pass http://${BIND_HOST}:${BIND_PORT};
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 60s;
    }
}
EOF
  else
    cat >/etc/nginx/sites-available/uniknect-blackbox <<EOF
server {
    listen 80 default_server;
    listen [::]:80 default_server;
    server_name _;

    client_max_body_size 4m;
    gzip on;
    gzip_comp_level 6;
    gzip_min_length 512;
    gzip_types text/plain text/css application/javascript application/json text/csv;

    location /.well-known/acme-challenge/ {
        root /var/www/html;
    }

    location / {
        proxy_pass http://${BIND_HOST}:${BIND_PORT};
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_read_timeout 60s;
    }
}
EOF
  fi

  rm -f /etc/nginx/sites-enabled/default
  ln -sf /etc/nginx/sites-available/uniknect-blackbox /etc/nginx/sites-enabled/uniknect-blackbox
  nginx -t
fi

systemctl daemon-reload
systemctl enable --now mosquitto "${SERVICE_NAME}" nginx
systemctl restart "${SERVICE_NAME}"
systemctl reload nginx

sleep 1.5
curl -fsS "http://${BIND_HOST}:${BIND_PORT}/api/health"
echo ""
ss -tlnp | grep -E ":80 |:443 |:${BIND_PORT} |:1883 " || true
REMOTE_EOF

echo ""
echo "=== 云端部署完成 ==="
echo "  看板访问地址:   ${PUBLIC_URL}"
echo "  私有 MQTT 地址: ${PUBLIC_IP}:1883 (topic: uniknect/blackbox/+/telemetry)"
echo "  开发板刷机命令: ./scripts/blackbox_flash_and_run.sh --broker ${PUBLIC_IP} --ack-mode app"
