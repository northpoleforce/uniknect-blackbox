# 系统架构与协议说明

这份文档说明整套系统的分层结构、设备端状态机与控制面设计、本地存储与哈希规范，以及 MQTT 和 HTTP 接口约定，方便二次开发和排错。

## 系统总览

系统分成设备端、传输通道、汇聚审计服务和前端看板四层。设备端和云端默认走 4G LTE Cat.1 的 MQTT 3.1.1。为了兼容屏蔽宿主机出站 TCP 1883 端口的内网环境，同时提供了一条 USB 串口桥接通道，它只转发开发板经 4G 实际发包成功的帧，断网期间保持静默。

```mermaid
flowchart TB
    subgraph EDGE["设备端 (STM32 NUCLEO-F413ZH + QADP-EC200U)"]
        direction TB
        SENS["传感器层\nAHT20(0x38) / LIS2DH12(0x19) / GL5528(PC5)\n+ EC200U RSRP/SINR + 可选 GNSS"]
        CLK["时钟同步 (bb_clock.py)\n上电优先 HTTP HEAD Date 头校准硬件 RTC"]
        CRYPTO["防篡改签名 (bb_crypto.py)\nSHA-256 链式哈希 (prev_hash + 11个不可变字段)"]
        STORE["环形黑匣子存储 (blackbox_store.py)\n优先 SD: TF卡 / 自动降级 UFS:\n19列标准分段 CSV + bb_meta.json 掉电自恢复"]
        FSM["三态状态机 (blackbox_app.py)\nONLINE实时 / OFFLINE只写盘 / DRAIN限速补传\n控制面与数据面分离 + 15s PINGREQ 保活"]
        HWUI["板载交互 (bb_sensors.py)\n三色 LED + 蓝键 SW + 可选 ST7735 LCD"]
        SENS --> CRYPTO
        CLK --> CRYPTO
        CRYPTO --> STORE
        STORE <--> FSM
        FSM --> HWUI
    end

    subgraph NET["双轨传输通道"]
        LTE["通道 A (公网): 4G LTE Cat.1 MQTT 3.1.1\ntelemetry / status / ack / cmd"]
        USB["通道 B (内网): USB 串口实时桥接\nblackbox_serial_bridge.py 仅转发4G成功帧"]
    end

    subgraph CLOUD["汇聚审计服务 (Python 标准库 + SQLite WAL)"]
        MQTT["轻量 MQTT 客户端 (mqtt_lite.py)\n支持多 Broker 并行监听与落库回发 /ack"]
        ENG["审计引擎 (blackbox_engine.py)\n(dev,seq) 幂等去重 · 全链核验 · 本地 CSV 对账"]
        SRV["Web & REST 服务 (blackbox_server.py)\n静态托管 + API + 30s 演播导演台"]
        MQTT <--> ENG
        ENG <--> SRV
    end

    subgraph VIEW["可视化看板与导卡工具"]
        WEB["web/blackbox.html (单文件零外链)\n双时间轴曲线 · seq 矩阵 · 远程控制 · CSV 验真"]
        EXP["scripts/blackbox_export_csv.sh\n导出板载 CSV + 离线 SHA-256 校验 + 云端对账"]
    end

    FSM <--> LTE <--> MQTT
    FSM -.-> USB -.-> SRV
    SRV <--> WEB
    STORE -.->|"拔 TF 卡或 USB 导出"| EXP
```

## 硬件引脚分配

| 载板丝印 / 总线 | STM32 引脚 | 连接外设 | 备注 |
| :--- | :--- | :--- | :--- |
| `D0 / D1` (`USART6`) | `PG9 / PG14` | EC200U 4G 模组主串口 | 由 MicroPython 固件底层托管，应用层勿复用 |
| `D14 / D15` (`I2C(1)`) | `PB9 / PB8` | `AHT20 (0x38)` 与 `LIS2DH12 (0x19)` | `LIS2DH12` 地址为 `0x19`，需确保 `S502` 拨向 `MCU/ARDU` |
| `A5` (`ADC`) | `PC5` | `GL5528` 光敏电阻分压电路 | 用于监测箱体异常开盖或光照变化 |
| `LED_GREEN` | `PB0` | 绿色 LED | `ONLINE` 常亮；`DRAIN` 与红灯同亮 |
| `LED_RED` | `PB14` | 红色 LED | `OFFLINE` 常亮；`DRAIN` 与绿灯同亮 |
| `LED_BLUE` | `PB7` | 蓝色 LED | 写盘指示，在线单闪，离线双闪 |
| `SW (B1)` | `PC13` | 板载蓝色用户键 | 短按采样、长按切换模拟断网、按住上电进安全模式 |
| `D8 / D10` (`SPI1`) | `PF12 / PD14` | 可选 1.8" ST7735 LCD | 仅 V1.1 载板可用；V1.0 的 `D10` 连着模组复位脚 |

## 三态有限状态机（FSM）

设备端使用显式三态状态机隔离采样、本地落盘与网络传输：

```mermaid
stateDiagram-v2
    [*] --> OFFLINE: "上电挂载 SD/UFS 并自恢复元数据"
    OFFLINE --> ONLINE: "4G 附着 + RTC 校时 + MQTT 就绪且 unacked == 0"
    OFFLINE --> DRAIN: "4G 附着 + MQTT 就绪且存在积压 unacked > 0"
    ONLINE --> OFFLINE: "无线链路故障 / 发布失败 / 连续 ACK 超时 / 模拟断网"
    ONLINE --> DRAIN: "检测到未确认积压 unacked > 1"
    DRAIN --> OFFLINE: "补传途中再次断网 (保留 acked_seq 游标)"
    DRAIN --> ONLINE: "按 seq 升序排空全部积压 (unacked == 0)"
```

无论当前处于哪种状态，主循环都先写本地存储再走网络：

1. 正常 `ONLINE` 态按 `INTERVAL_ONLINE_S = 5s` 采样；处于 `OFFLINE` 或 `RSRP < -105 dBm` 的弱网环境时，自动切到 `INTERVAL_WEAK_OR_OFFLINE_S = 3s` 密采。
2. 真实断网时，重连计时器按 `2s -> 4s -> 8s -> 16s -> 30s` 指数退避，绝不在单次循环里长时间阻塞采样。
3. 恢复联网进入 `DRAIN` 态后，每次从存储读取 `DRAIN_BATCH_SIZE = 5` 条未确认记录，以 `DRAIN_PACE_MS = 300ms` 间隔逐条发送并等待确认，避免复连瞬间撑爆 STM32 堆内存或触发 Broker 限流。补传途中产生的新采样照常先落盘，排队等旧记录发完后按序号发出。

## 软件模拟断网的控制面与数据面分离

在现场做远程演示时，网页看板提供「下发断网」与「恢复联网」两个按钮。如果开启模拟断网时把整个 MQTT socket 一起断掉，设备就再也收不到后续的恢复指令，只能靠手按硬件按键脱困。

因此 `blackbox_app.py` 把模拟断网拆成了两层处理：

- 数据面（`/telemetry`、补传与常规状态上报）：`sim_offline = True` 时彻底阻断，`_publish_and_wait_ack()` 立即返回 `False`，串口也不输出 `[BB_TX_JSON]`。状态切为 `OFFLINE`，本地照常 3 秒密采写盘，看板拉出红色 `OFFLINE GAP` 空洞。
- 控制面（`/cmd` 下行监听与心跳保活）：进入模拟断网瞬间先通过控制面回报一条 `state="OFFLINE", reason="remote_sim_offline"` 状态帧（让看板 1 到 3 秒内变红），随后保留底层 `umqtt.simple.MQTTClient` 连接。主循环持续非阻塞调用 `check_msg()`，并每 `MQTT_KEEPALIVE // 2 = 15s` 自动发送一次 `ping()` 保持连接活跃，即使断网超过 Mosquitto 45 秒超时线也不会掉线。若期间因为运营商 NAT 老化导致控制面 socket 断开，后台按指数退避静默重建监听连接，但不改变 `OFFLINE` 状态，也不发送任何遥测。

收到 `{"cmd": "sim_offline", "enable": false}` 后，回调函数仅置位 `_pending_sim_offline = False`，交由主循环统一切换至 `DRAIN` 或 `ONLINE`，避免在 `check_msg()` 回调内部发生重入操作。

## 本地存储布局与 SHA-256 证据链

### 分段环形 CSV 与掉电自恢复

`BlackboxStore` 优先挂载 EC200U 的 `SD:`（FAT32 TF 卡），检测不到卡时自动降级到模组内置 `UFS:`：

| 存储介质 | 路径前缀 | 单分片上限 | 最大分片数 | 总环形容量 |
| :--- | :--- | :---: | :---: | :---: |
| MicroSD (TF) 卡 | `SD:` | `128 KB` | `8` | 约 `1 MB` |
| EC200U 内置 UFS | 无前缀 | `24 KB` | `4` | 约 `96 KB` |

文件命名为 `bb_0001.csv`、`bb_0002.csv` 依次递增，每个分片首行都写满 19 列标准 CSV 表头：

```text
dev,seq,captured_at,captured_iso,clock_synced,state,temp,humi,lux_v,acc_g,g_delta,rsrp,sinr,csq,lat,lon,fix,prev_hash,hash
```

游标状态保存在 `bb_meta.json`（包含 `next_seq`、`acked_seq`、`dropped_through_seq`、`overrun_count`、`last_hash`、`oldest_seg`、`active_seg`、`total_written`）。当分片数超限时，系统先扫描最旧分片，把其中序号大于 `max(acked_seq, dropped_through_seq)` 的记录数累加到 `overrun_count`，再删除该分片。

每次追加一行 CSV 后立即关闭文件刷盘。如果恰好在写完 CSV、尚未写回 `bb_meta.json` 时断电，下次启动执行 `_reconcile_active_segment()` 会遍历活跃分片末尾，自动修正 `next_seq` 与 `last_hash`。

### 链式哈希计算规则

设备端 MicroPython 与云端 CPython 共用 [micropython/blackbox/bb_crypto.py](../micropython/blackbox/bb_crypto.py)。哈希只对采集瞬间不可变的 12 个字段做规范拼接，不包含 `mode`（`live`/`backfill`）、`unacked`、`overrun` 这类传输态字段：

```python
canonical = "|".join([
    prev_hash,          # 第 1 条记录固定为 "0000000000000000"
    dev, seq, captured_at,
    temp, humi, lux_v,  # 保留 2 位小数，空值拼 ""
    acc_g, g_delta,     # 保留 2 位小数，空值拼 ""
    rsrp,               # 整数，离线时为 ""
    lat, lon,           # 保留 6 位小数，无定位时为 ""
])
hash_16 = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
```

## MQTT 主题协议

默认主题前缀为 `uniknect/blackbox`（可在 `bb_config.py` 中修改 `TOPIC_PREFIX`）：

| 方向 | 主题 | 用途 | 关键载荷字段 |
| :--- | :--- | :--- | :--- |
| 设备 -> 云端 | `uniknect/blackbox/<dev>/telemetry` | 实时上报与补传记录 | `dev`, `seq`, `captured_at`, `captured_iso`, `clock_synced`, `state`, `mode` (`live`/`backfill`), `temp`, `humi`, `lux_v`, `acc_g`, `g_delta`, `rsrp`, `sinr`, `csq`, `lat`, `lon`, `fix`, `media`, `unacked`, `overrun`, `prev_hash`, `hash` |
| 设备 -> 云端 | `uniknect/blackbox/<dev>/status` | 三态跃迁通知 | `dev`, `state` (`ONLINE`/`OFFLINE`/`DRAIN`), `reason`, `media`, `clock_synced`, `seq`, `acked_seq`, `unacked`, `overrun`, `rsrp`, `csq`, `ts` |
| 云端 -> 设备 | `uniknect/blackbox/<dev>/ack` | SQLite 落库端到端确认 | `dev`, `ack_seq`, `ok`, `dup`, `chain_ok`, `server_ts` |
| 云端 -> 设备 | `uniknect/blackbox/<dev>/cmd` | 远程控制指令 | `{"cmd":"sim_offline","enable":true\|false}` 或 `{"cmd":"sync_time","ts":1796890000}` |

## 后端 HTTP API

`server/blackbox_server.py` 同时兼容根路径 `/` 与反向代理子路径 `/blackbox/`，所有 JSON 响应默认带 `Cache-Control: no-store` 与 `X-Content-Type-Options: nosniff`，单次请求体上限 2 MiB：

| 方法 | 路径 | 说明 |
| :--- | :--- | :--- |
| `GET` | `/` | 返回单文件看板 `web/blackbox.html` |
| `GET` | `/api/health` | 返回服务运行状态、已连接 Broker 列表与设备数 |
| `GET` | `/api/time` | 返回当前服务器 Unix UTC 时间与 ISO 字符串 |
| `GET` | `/api/state?dev=<id>&axis=captured_at\|received_at` | 返回看板渲染所需的全量数据：设备列表、元数据、静默秒数、统计、链校验结论、记录与事件流 |
| `GET` | `/api/records?dev=<id>&axis=...&limit=2000` | 查询指定设备的时序记录（`limit` 上限 5000） |
| `GET` | `/api/export.csv?dev=<id>` | 导出与板载黑匣子同格式的 19 列 CSV 文件 |
| `GET` | `/api/demo/tf_csv` | 读取内置演播仿真器模拟 TF 卡中的原始合并 CSV |
| `POST` | `/api/ingest` | 入库单条记录或 `{"records":[...]}` 批量记录（串口桥接器使用，单批上限 1000 条） |
| `POST` | `/api/status` | 上报设备三态跃迁（串口桥接器使用） |
| `POST` | `/api/verify_csv` | 提交 `{"csv":"...","dev":"..."}`，返回逐行 SHA-256 核验与云端 SQLite 对账报告 |
| `POST` | `/api/clear` | 清空指定设备或全部设备的云端记录与事件 |
| `POST` | `/api/demo/action` | 执行演示控制（`play_drama` / `start_manual` / `unplug_antenna` / `plug_antenna` / `stop` / `reset`）或下发实机指令（`action="remote_cmd"`） |
