# 更新日志

本文件记录项目版本发布与关键改动，格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)。

## [1.1.1] - 2026-12-14

### 修复

- 存储引擎 O(1) 字节游标与同步句柄释放（`micropython/blackbox/blackbox_store.py`）：`read_unacked_batch()` 改为基于持久化 `(acked_seg, acked_offset)` 精准跳转，并用单次打开同步流式读取取代每 256B 反复 `open/seek/read/close`，解决分片接近 24KB 或跨分片进入 `DRAIN` 时读盘阻塞超时甚至卡死的问题，同时彻底消除 MicroPython 提前退出生成器导致的硬件文件句柄泄漏。
- 坏行容错与主循环异常自愈（`bb_crypto.py`、`blackbox_app.py`）：`csv_line_to_record()` 遇到掉电截断或损坏行安全跳过不再抛 `ValueError`；`step_drain_one_batch()` 与 `BlackboxApp.run()` 补全异常隔离与极端坏块脱困逻辑，避免单次偶发 I/O 错误导致固件退出到 REPL。
- 公网 MQTT 抗抖动加固（`bb_config.py`、`blackbox_app.py`）：`APP_ACK_TIMEOUT_MS` 放宽至 6000ms，`MAX_CONSECUTIVE_ACK_MISS` 设为 3，客户端 ID 附加芯片唯一后缀防碰撞，单次 ACK 抖动但连接存活时留在 `DRAIN` 重试而不误报 `OFFLINE`。
- 自动化测试（`tests/test_blackbox_pipeline.py`）：新增跨分片 O(1) 游标、句柄归零与损坏行容错回归用例（共 8 项）。

## [1.1.0] - 2026-12-11

### 安全与部署加固

- `server/blackbox_server.py` 与 `scripts/blackbox_start_dashboard.sh` 默认监听收紧为 `127.0.0.1`；移除通配 CORS 响应头，`OPTIONS` 改为 `405`，补充安全响应头与 JSON `Content-Type` 校验。
- `scripts/deploy_blackbox_cloud.sh` 改为强制显式指定 `--extra-broker`（`host:port` 或 `none`），独立站点同步前校验完整 HTTPS 证书对，不再删除系统默认站点配置，Nginx 变更失败自动回滚；共存代理拒绝非 HTTPS 请求。
- 文档同步补充安全风险边界与部署说明。
- 新增 `tests/test_cloud_deploy_safety.py` 与 `tests/test_http_security.py`，并接入 `scripts/blackbox_verify.sh` 与 GitHub Actions CI。

## [1.0.0] - 2026-12-11

首次作为独立开源仓库发布，包含设备端 MicroPython 固件、零依赖 Python 后端、单文件离线可用看板、刷机与导卡工具、自动化测试与完整技术文档。

### 新增

- 设备端固件（`micropython/blackbox/`）：支持 AHT20 温湿度、LIS2DH12 三轴加速度、GL5528 光敏电阻、EC200U 蜂窝 RSRP/SINR 和可选 GNSS 采集；通过纯 ASCII HTTP `HEAD` 响应头同步硬件 RTC 并修正 STM32 的 2000 纪元偏移。
- 掉电安全本地存储（`blackbox_store.py` 与 `bb_crypto.py`）：优先使用 FAT32 TF 卡，无卡自动降级至模组 UFS；按 19 列带表头 CSV 分片环形写入，记录被覆盖的未确认溢出计数 `overrun_count`，重启自动扫描活跃分片末尾修正元数据；对 12 个不可变字段计算跨平台一致的 16 位 SHA-256 链式哈希。
- 三态主控状态机与远程控制（`blackbox_app.py`）：实现 `ONLINE`、`OFFLINE`、`DRAIN` 状态流转、2s 至 30s 指数退避重连、弱网/断网采样提频（5s 缩至 3s）与限速补传（每批 5 条、间隔 300ms）；软件模拟断网采用控制面与数据面分离设计，阻断遥测数据面的同时保持轻量 `/cmd` 监听和 15 秒 `PINGREQ` 保活，确保长时断网后远程恢复指令仍可即时送达。
- 零依赖汇聚后端（`server/`）：仅用 Python 标准库加 SQLite WAL 实现 `(device_id, seq)` 幂等去重、多 Broker 并行监听、落库回发端到端 `/ack`、全链 SHA-256 审计、本地 CSV 对账接口与内置 30 秒演播仿真器。
- 交互看板（`web/blackbox.html`）：单文件零外链部署，明亮液态玻璃视觉风格；提供实时绿线、断网红斜纹空洞、补传橙色菱形点、采集时间与接收时间双轴对比、序列号矩阵、GNSS 轨迹叠加温度、实机远程断网/恢复控制与本地 CSV 篡改验真台。
- 宿主机工具与脚本（`tools/`、`scripts/`）：支持 UART Break 免按键自动复位、`/flash` 与 UFS 残留自动清理、Raw-Paste 流控分片刷机、USB 串口实时桥接、一键导出板载 CSV 并校验、自动化验收脚本以及参数化 VPS 云端部署脚本。
- 测试与 CI：7 项 `pytest` 单元测试与环回 Broker 集成用例，配套 GitHub Actions CI 工作流（`.github/workflows/ci.yml`）。

### 开源整理与脱敏

- 从多项目工作区抽离为独立仓库，清理构建缓存、SQLite 数据库文件与本地导出 CSV。
- `micropython/blackbox/bb_config.py` 默认 Broker 设为公共测试服务器 `broker.emqx.io`，默认确认模式设为 `REQUIRE_APP_ACK = False` 以兼容串口桥接与公共测试环境，刷机时可通过 `--broker` 与 `--ack-mode app` 切换私有服务器端到端确认。
- `scripts/deploy_blackbox_cloud.sh` 改为显式接收 `<ssh-host> <public-ip> [https-domain]` 参数，移除私有服务器地址，同时支持独立根路径部署和 `--coexist` 子路径共存部署。
