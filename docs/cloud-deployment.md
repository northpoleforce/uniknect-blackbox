# 云端 HTTPS 部署指南

这份指南说明如何把黑匣子汇聚服务、私有 MQTT Broker 和网页看板部署到一台公网 Linux VPS 上（以 Debian 12/13 或 Ubuntu 22.04/24.04 为例）。

`scripts/deploy_blackbox_cloud.sh` 支持两种部署形态：

1. 独立站点部署：在全新 VPS 上，把看板直接托管在 `https://<你的域名>/`。
2. 子路径共存部署：如果这台 VPS 的 443 端口已经托管了别的网站，可以把黑匣子挂在 `https://<你的域名>/blackbox/` 下，完全不动原有站点路由和数据库。

## 前置准备

一台公网 Linux 主机（1 核 1G 内存即可），防火墙与云服务商安全组放行以下端口：

| 端口 | 协议 | 用途 |
| :---: | :---: | :--- |
| `22` | TCP | SSH 远程运维与部署 |
| `80` | TCP | Let's Encrypt 证书申请与 HTTP 跳转 |
| `443` | TCP | HTTPS 看板与 REST API 访问 |
| `1883` | TCP | 供开发板 4G 直连的私有 Mosquitto MQTT Broker |

如果你还没有自己的域名，可以直接用 `<IP 换横线>.sslip.io`（例如 IP 为 `203.0.113.10` 时使用 `203-0-113-10.sslip.io`），它会自动解析到对应公网 IP，可以直接签发 Let's Encrypt 免费证书。

## 第一步：在 VPS 上安装基础软件

SSH 登录到服务器，安装 Python 3、Nginx、Mosquitto 和 Certbot：

```bash
sudo apt update
sudo apt install -y python3 nginx mosquitto certbot python3-certbot-nginx rsync
```

配置 Mosquitto 监听 `1883` 端口（如需账号密码鉴权，可再配合 `mosquitto_passwd` 并在 `bb_config.py` 中填写 `MQTT_USER` 与 `MQTT_PASSWORD`）：

```bash
sudo tee /etc/mosquitto/conf.d/blackbox.conf >/dev/null <<'EOF'
listener 1883 0.0.0.0
allow_anonymous true
EOF
sudo systemctl enable --now mosquitto
```

## 第二步：签发 HTTPS 证书（全新 VPS 执行）

如果服务器上还没有给你的域名签发过证书，先在服务器上跑一次 Certbot（把 `blackbox.example.com` 换成你的域名或 `sslip.io` 域名）：

```bash
sudo mkdir -p /var/www/html
sudo certbot certonly --webroot -w /var/www/html -d blackbox.example.com
```

证书存放在 `/etc/letsencrypt/live/<你的域名>/` 下，Certbot 会自动注册 systemd 定时任务续期。如果服务器上已经为现有站点签好证书，直接跳过这一步即可。

## 第三步：在本地一键推送并部署

先确认本机可以通过 SSH 免密登录到服务器（例如 `ssh my-vps` 能直接进 root 或具备 sudo 权限）。

### 形态 A：全新 VPS 独立部署（托管在根路径 `/`）

```bash
./scripts/deploy_blackbox_cloud.sh my-vps 203.0.113.10 blackbox.example.com
```

如果不传第三个域名参数，脚本会自动拼出 `203-0-113-10.sslip.io`。脚本会自动做完下面几件事：

1. 先在本地校验 Python 语法和 `web/blackbox.html` 的内联 JS 语法。
2. 通过 `rsync` 把 `server/`、`web/blackbox.html` 和跨平台共享的 `micropython/blackbox/{bb_crypto,bb_clock,bb_config,blackbox_store}.py` 同步到服务器的 `/opt/uniknect-blackbox/`。
3. 生成并启动 `uniknect-blackbox.service`（后端绑定 `127.0.0.1:8090`，SQLite WAL 数据库落在 `/opt/uniknect-blackbox/data/blackbox_data.db`，同时桥接本机 `127.0.0.1:1883` 和可选的 `broker.emqx.io:1883`）。
4. 检测到对应域名的 Let's Encrypt 证书后自动生成 HTTP 跳 HTTPS 与 TLS 1.2/1.3 反向代理配置，运行 `nginx -t` 通过后再重载 Nginx。

### 形态 B：挂载到已有 HTTPS 网站的 `/blackbox/` 子路径共存

假设服务器上的 `/etc/nginx/sites-available/existing-site` 已经在 443 端口托管了别的业务，加上 `--coexist` 参数即可把黑匣子安全挂在 `/blackbox/` 下：

```bash
./scripts/deploy_blackbox_cloud.sh my-vps 203.0.113.10 blackbox.example.com \
  --coexist /etc/nginx/sites-available/existing-site
```

共存模式的具体做法：

- 后端程序独立运行在 `127.0.0.1:8090` 和 `/opt/uniknect-blackbox/`，不碰其他服务的进程、端口和数据库。
- 脚本写入独立的片段文件 `/etc/nginx/snippets/uniknect-coexist-blackbox.conf`，并在修改已有站点配置前自动备份；若 `nginx -t` 检查未通过会立刻回滚原配置，不中断在线站点。
- `web/blackbox.html` 所有 API 请求全部由 `apiUrl("api/...")` 根据当前路径动态拼接，`server/blackbox_server.py` 内置了 `/blackbox/` 前缀归一化，因此无论挂在 `/` 还是 `/blackbox/` 都能直接工作。

如果不想同时桥接公共服务器 `broker.emqx.io`，追加 `--extra-broker none` 只监听私有 Mosquitto 即可。

## 第四步：让开发板指向私有云端

本地把开发板刷入指向你云服务器 IP 的配置，并打开端到端 SQLite 落库确认模式：

```bash
./scripts/blackbox_flash_and_run.sh --broker 203.0.113.10 --ack-mode app
```

连上 4G 后，打开 `https://blackbox.example.com/`（或共存路径 `https://blackbox.example.com/blackbox/`），右上角选中你的 `DEVICE_ID`，就能看到实时曲线，也能直接点击「下发断网」和「恢复联网」远程控制开发板。

## 常用线上运维命令

```bash
# 查看黑匣子后端运行状态与最近日志
ssh my-vps "systemctl status uniknect-blackbox --no-pager && journalctl -u uniknect-blackbox -n 40 --no-pager"

# 健康检查（独立模式去掉 /blackbox）
curl -fsS https://blackbox.example.com/blackbox/api/health

# 查看 Mosquitto 设备连接与掉线日志
ssh my-vps "tail -n 30 /var/log/mosquitto/mosquitto.log"

# 备份 SQLite 数据库（WAL 模式下推荐使用 sqlite3 .backup）
ssh my-vps "sqlite3 /opt/uniknect-blackbox/data/blackbox_data.db \".backup '/tmp/blackbox_backup.db'\""
```
