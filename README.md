# UniKnect 断网补传黑匣子（UniKnect Blackbox）

> **安全风险：**HTTP API 没有内建身份认证，能访问的人可读取或修改数据。默认公共 MQTT 使用明文连接，云部署示例还允许匿名接入，数据可能被读取或伪造。请只在隔离环境中使用；公网部署及处理真实数据前，需要自行配置访问控制、MQTT 认证、主题权限和加密传输。

用一块 4G Cat.1 开发板做一套能把断网期间的数据原样补回来的终端装置。正常有网时，板子每 5 秒读一次温湿度、三轴震动、环境光和蜂窝信号，一边经 MQTT 发到服务端，一边写成带 SHA-256 链式摘要的本地 CSV 文件。长按 `SW` 或用网页指令模拟断网后，板子切到离线写盘模式，采样间隔自动缩到 3 秒继续往 TF 卡（没插卡就降级到模组 UFS）里记。网络恢复后，固件按序号限速补传，网页看板把红色空洞区一点点填平，事后导出本地 CSV 放进验真台，改动任意一行里的 0.01°C 都会立刻标红。

硬件使用移远 UniKnect Gen1 Pro（STM32 NUCLEO-F413ZH 主控叠加 QADP-EC200UCNAA-Arduino 4G 载板），设备端运行 MicroPython，后端只依赖 Python 标准库和 SQLite，前端看板是单文件 HTML，不连外部 CDN，断网也能直接打开。

## 它能做什么

设备端用一套三态状态机（`ONLINE`、`OFFLINE`、`DRAIN`）把采集、写盘和上传拆开。无论网络好坏，每条采样先落盘再发网络，已确认序号 `acked_seq` 只有收到确认后才往后推，中途拔电源也不会丢数据或重号。

本地存储存成 19 列带表头的标准分段 CSV（`bb_0001.csv`、`bb_0002.csv` 依次递增），超过容量上限时按环形方式淘汰最旧分片，同时把被覆盖的未确认条数记进 `overrun_count`。拔下 TF 卡插进电脑就能用 Excel 或记事本直接翻看，不需要装专门的解包工具。

每条记录对采集瞬间不可变的 12 个字段做规范拼接，连同上一条的摘要一起算 16 位十六进制 SHA-256 链式哈希。STM32 里的 MicroPython 和电脑上的 CPython 共用同一份 `bb_crypto.py`，离线写盘算出的指纹和补传上云后服务端重算的结果逐位一致。

软件模拟断网会停止遥测上报，但会尽量保留 MQTT 控制连接；它可用于演示离线写盘和补传，不能验证真实无线掉线及重连。接拆 4G 或 GNSS 天线前，先断开独立电源和 USB 供电。

网页看板按原始采集时间 `captured_at` 绘曲线，右上角提供切换到服务器接收时间 `received_at` 的对比按钮，方便直观看出“按接收时间画图会把补传点全挤在同一秒”的失真现象。看板还支持远程下发模拟断网和恢复联网指令：开启模拟断网后，固件会阻断所有遥测数据面、拉出离线空洞，同时保留轻量控制面监听 `/cmd` 并每 15 秒发送 `PINGREQ` 保活，断网超过 45 秒后远程点恢复依然能秒级切入 `DRAIN` 补传。

## 三种运行方式

不用先买云服务器，按手头条件选一种就可以跑通：

| 运行方式 | 适合场景 | 需要准备 |
| :--- | :--- | :--- |
| 纯软件演播模式 | 没带板子、第一次了解项目、课堂或会议演示 | 一台装有 Python 3.8+ 的电脑 |
| USB 串口桥接真机模式 | 公司或校园内网封锁了出站 TCP 1883 端口 | 电脑 + 开发板 + 一根 Micro-USB 数据线 + 5V/2A 电源 |
| 4G 公网直连或自有 VPS 模式 | 拔掉 USB 线纯 4G 跑、手机远程看看板、测远程断网/恢复 | 开发板 + 5V/2A 电源（连 `broker.emqx.io` 或自建 Linux VPS） |

## 快速开始

### 1. 没有硬件，先在电脑上跑一遍完整演示

后端全用 Python 标准库，克隆后直接启动，不用装第三方包：

```bash
git clone https://github.com/northpoleforce/uniknect-blackbox.git
cd uniknect-blackbox
./scripts/blackbox_start_dashboard.sh --demo --no-mqtt
```

浏览器打开 `http://127.0.0.1:8090/`，内置导演台会自动用真实的 `BlackboxStore` 跑一遍 30 秒完整流程：先实时上报 8 条绿点，再模拟拔天线写入 10 条本地离线升温数据拉出红色 `OFFLINE GAP`，接着按序补传 10 条橙色菱形点把空洞填平，最后回到 `ONLINE`。页面左下角可以点「载入当前数据」和「篡改一行测试」体验 SHA-256 验真。

### 2. 接上开发板，一键刷机并连到看板

宿主机刷机和测试需要 `pyserial` 和 `pytest`：

```bash
pip install -r requirements.txt
```

先按 [docs/quickstart.md](docs/quickstart.md) 核对载板 6 处拨码与跳线（特别是 `S201` 拨到 `DC/USB`、`S502` 拨到 `MCU/ARDU`、断电时在 `J101` 接好 4G 主天线、再接上独立 5V/2A 电源）。默认设备号为 `bb_01`，默认 Broker 为 `broker.emqx.io`；建议把 `micropython/blackbox/bb_config.py` 里的 `DEVICE_ID` 改成你自己的编号，避免和公共服务器上的其他板子重名。

用 Micro-USB 线接上 NUCLEO 顶部的 `CN1` 接口，一条命令刷入固件、启动看板并挂起串口桥接：

```bash
./scripts/blackbox_start_dashboard.sh --flash --no-mqtt
```

如果电脑所在网络能正常访问公网 1883 端口（或连着自己的云服务器），可以开启端到端云端 SQLite 落库确认模式：

```bash
./scripts/blackbox_flash_and_run.sh --broker broker.emqx.io --ack-mode app
./scripts/blackbox_start_dashboard.sh --broker broker.emqx.io
```

刷入后随时可以用 USB 导出板载 CSV 并做跨平台 SHA-256 核验与云端对账：

```bash
./scripts/blackbox_export_csv.sh
```

### 3. 运行自动化验收

改代码或发布前，跑一遍一键验收脚本检查 Python 语法、前端 JS 语法、7 项 `pytest` 单元测试与全接口闭环：

```bash
./scripts/blackbox_verify.sh
```

接上开发板后，追加 `--with-hw` 可以连同自动刷机、真机三态补传自测和导卡 SHA-256 验真一起跑完：

```bash
./scripts/blackbox_verify.sh --with-hw
```

## 目录结构

```text
uniknect-blackbox/
├── micropython/blackbox/            # STM32 + EC200U 开发板 MicroPython 固件
│   ├── boot.py                      # 启动钩子（按住蓝键 SW 上电直达安全模式 REPL）
│   ├── main.py                      # 预留 1.5s 宽限期后自动拉起 BlackboxApp
│   ├── bb_config.py                 # 设备 ID、MQTT、5s/3s 采样周期、分片上限与外设开关
│   ├── bb_clock.py                  # HTTP HEAD Date 头 / GNSS / MQTT 校时与 2000 纪元修正
│   ├── bb_crypto.py                 # 12 字段规范化 SHA-256 链式摘要与 19 列 CSV 编解码
│   ├── bb_sensors.py                # AHT20、LIS2DH12、GL5528、三色 LED、SW 按键与可选 LCD
│   ├── blackbox_store.py            # SD 优先/UFS 降级分段环形 CSV 引擎与掉电自恢复
│   └── blackbox_app.py              # ONLINE/OFFLINE/DRAIN 状态机与控制面/数据面分离
├── server/                          # 零第三方依赖汇聚后端（Python 标准库 + SQLite WAL）
│   ├── mqtt_lite.py                 # 轻量级 MQTT 3.1.1 客户端（自动重连与心跳保活）
│   ├── blackbox_engine.py           # (dev, seq) 幂等去重、哈希链审计与本地 CSV 对账
│   ├── blackbox_server.py           # REST API、多 Broker 桥接、端到端 ACK 与演播导演台
│   └── blackbox_sim.py              # 命令行 MQTT 断网补传仿真器
├── web/
│   └── blackbox.html                # 单文件离线可用看板（曲线、双轴对比、seq 矩阵、验真台）
├── tools/                           # 宿主机辅助工具
│   ├── deploy_blackbox.py           # UART Break 免按键复位、空间清理、Raw-Paste 分片刷机
│   ├── export_blackbox_csv.py       # 合并拉取板载 CSV 分片并做 SHA-256 校验与云端对账
│   └── blackbox_serial_bridge.py    # 仅转发 4G 成功帧的 USB 串口桥接器
├── scripts/                         # 一键刷机、启动看板、导卡验真、验收与 VPS 部署脚本
├── tests/
│   └── test_blackbox_pipeline.py    # 7 项单元测试与环回 Broker 端到端集成测试
└── docs/                            # 按场景拆分的技术与运维文档
```

## 真机实测参考

在一套 STM32 NUCLEO-F413ZH + QADP-EC200UCNAA-Arduino 实机上，使用 4G 蜂窝网络直连自有 VPS Mosquitto（开启端到端云端 ACK）完成了一轮跨心跳超时红线的端到端测试：

- 附着 4G 后经 HTTP `Date` 头在 1 秒内校准硬件 RTC，RSRP 稳定在 -87 dBm，在线采集 `seq #1` 到 `#4` 均收到云端确认。
- 从公网 HTTPS 看板点击「下发断网」，2.76 秒内看板状态切为 `OFFLINE (remote_sim_offline)`。
- 刻意保持断网 50 秒（超过 `MQTT_KEEPALIVE=30s × 1.5 = 45s` 的 Broker 断开阈值）。期间设备本地 UFS 每 3 秒写入一条记录，共落盘 `seq #5` 到 `#21`（17 条），云端记录总数始终停在 4 条，Mosquitto 侧无断链日志。
- 第 50 秒从网页点击「恢复联网」，2.20 秒内云端切入 `DRAIN (remote_resume_with_backlog)`。设备按 `seq` 升序将 17 条离线记录连同补传期间新采样的 3 条（共 20 条）全部补齐，最终回到 `ONLINE (gap_healed)`，24 条记录序号连续，SHA-256 链校验状态为 `VERIFIED`。
- 将开发板本地 `bb_0001.csv` 导出至 PC 重算链式哈希，校验全部通过；手工将其中一条温度改为 `99.99` 后，验真器当场报出 `TAMPERED` 及对应行号和哈希差异。

## 文档导航

| 文档 | 内容说明 |
| :--- | :--- |
| [docs/README.md](docs/README.md) | 文档总目录与阅读顺序建议 |
| [docs/quickstart.md](docs/quickstart.md) | 物料清单、硬件叠插与拨码核对、刷机命令和 8 步真机验证清单 |
| [docs/architecture.md](docs/architecture.md) | 系统与硬件框图、三态状态机、控制面/数据面分离设计、CSV 与哈希协议、MQTT/HTTP 接口 |
| [docs/cloud-deployment.md](docs/cloud-deployment.md) | 自有 Linux VPS 部署 Mosquitto、systemd 与 Nginx HTTPS（支持独立站点和 `/blackbox/` 共存） |
| [docs/troubleshooting.md](docs/troubleshooting.md) | 实机开发遇到的 8 个工程坑，以及常见报错的排查表 |
| [docs/project-story.md](docs/project-story.md) | 从立项、写代码、调真机到远程控制修复的完整复盘 |
| [CHANGELOG.md](CHANGELOG.md) | 版本发布与主要改动记录 |
| [CONTRIBUTING.md](CONTRIBUTING.md) | 本地开发环境、代码约定、脱敏规则与提 Issue 建议 |

## 上游依赖与许可

- 硬件底层 MicroPython 固件参考移远官方仓库：[quectel-develop/uniknect-micropython](https://github.com/quectel-develop/uniknect-micropython)
- 本仓库代码采用 [MIT License](LICENSE) 开源。
