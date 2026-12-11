# 实机踩坑记录与排障手册

这部分内容全部来自在真实 `STM32 NUCLEO-F413ZH + QADP-EC200UCNAA-Arduino` 开发板上反复拔天线、拔电源、刷机和跑远程指令时踩出来的坑。大部分问题已经在当前代码里做了规避，记在这里方便你改代码或换板子时少走弯路。

## 开发中踩过的 8 个真实工程坑

### 1. `usocket.recv()` 自动按 UTF-8 解码，二进制 NTP 校时抛 `UnicodeError`

按常规做法往 UDP 123 发 48 字节二进制 SNTP 包时，UniKnect 固件里的 `usocket.recv()` 会尝试把收到的字节直接按 UTF-8 转成 `str`，遇到非 ASCII 字节立刻抛 `UnicodeError()`。

解决办法：在 [bb_clock.py](../micropython/blackbox/bb_clock.py) 里改发纯 ASCII 的 `HEAD / HTTP/1.0` 请求，从响应头里的 `Date:` 行解析 UTC 时间，同时兼容 `str` 和 `bytes`。实机走 4G 访问 `www.baidu.com` 或 `www.aliyun.com` 不到 1 秒就能校好硬件 RTC，也避开了部分运营商屏蔽 UDP 123 端口的问题。

### 2. `quectel.File.listdir("*")` 返回被截断，查不到刚写入的 CSV

板载 UFS 里明明存了 `bb_0001.csv` 和 `bb_meta.json`，调 `File.listdir("*")` 却可能只返回第一条 `'UFS:boot'`，导致依赖 `listdir` 判断文件是否存在和读文件大小的逻辑全返回 `0`。

解决办法：[blackbox_store.py](../micropython/blackbox/blackbox_store.py) 放弃用 `listdir` 查文件，改为 `File.open(path, "r")` 判定存在性，再用 `f.seek(0, File.SEEK_END)` 配合 `f.tell()` 读取精确字节数。

### 3. `quectel.File.open(path, "a")` 追加模式文件指针停在偏移 `0`

EC200U 底层 `ql_fopen("a")` 打开已有文件后，写指针没有自动挪到末尾，直接 `write()` 会把第一行 CSV 表头覆写掉。

解决办法：`QuectelFileBackend.append_bytes()` 每次以 `"a"` 打开后，先显式执行 `f.seek(0, File.SEEK_END)` 再写入，写完立刻 `f.close()` 刷盘。

### 4. `Network.is_connected()` 在未附着基站前就返回 `True`

模组刚初始化完、还没真正拨号上网时，`net.is_connected()` 有时会返回 `True`，但 `net.get_ip()` 拿到的是回环地址 `127.0.0.1`。

解决办法：`blackbox_app.py` 的 `_phy_network_has_ip()` 做双重核验，只有 `is_connected()` 为真且 IP 不在 `(None, "", "127.0.0.1", "0.0.0.0")` 中时，才认为 4G 真正连上。

### 5. STM32 MicroPython 纪元从 `2000-01-01` 起算

STM32 端口的 `time.time()` 起点是 2000 年而不是 1970 年，直接用会导致记录时间戳全落后 30 年（显示成 1996 年）。

解决办法：`bb_clock.py` 加载时检测 `time.gmtime(0)[0] == 2000`，命中则统一加上 `946684800` 秒偏移，保证 CSV 和云端收到的 `captured_at` 都是标准 Unix UTC 秒级时间戳。

### 6. `umqtt.robust` 内部阻塞重连且丢失订阅

早期引用了 `umqtt.robust.MQTTClient`。真机 REPL 检查发现固件版 `umqtt.robust` 覆写了 `check_msg`、`publish` 和 `wait_msg`，socket 异常时会在内部进入阻塞重连循环，既会卡住本地 3 秒传感器写盘，重连成功后也不会重新 `subscribe` `/ack` 和 `/cmd` 主题。

解决办法：改为优先导入 `umqtt.simple.MQTTClient`。真机实测它的 `check_msg()` 仅耗时 0 到 1ms 且异常即抛 `OSError`，断链检测、退避重连和重订主题全部交回 `BlackboxApp` 自主控制。

### 7. 远程下发断网后，再点「恢复联网」没反应

最早的实现里，收到 `sim_offline: true` 后设备直接调用 `_drop_mqtt()` 断开了 MQTT，主循环也不再轮询和重连。结果网页再发 `sim_offline: false` 时 Broker 上已经没有订阅者，指令直接丢失，板子被锁死在离线态。就算留着连接，如果断网持续超过 `1.5 × 30s = 45s`，缺乏 `PINGREQ` 保活同样会被 Mosquitto 踢掉。

解决办法：`blackbox_app.py` 改为控制面与数据面分离。进入模拟断网时只阻断遥测数据面、保留 `/cmd` 控制通道并每 15 秒发一次 `ping()` 保活，万一 NAT 老化断链还会静默重连控制面。实机经 50 秒断网实测，恢复指令 2.2 秒内即触发 `DRAIN` 补传。

### 8. STM32 `/flash` 仅 227 KB，切项目刷机报 `ENOSPC` 或旧脚本占串口

如果板子上还留着别的项目代码，刷入新文件容易报 `OSError: 28 (ENOSPC)`，或者旧的死循环占着串口导致无法进 REPL。另外如果 UFS 里留着几十万字节的旧日志文件，写入 `bb_0001.csv` 也会报 `OSError: can not open or create file`。

解决办法：[deploy_blackbox.py](../tools/deploy_blackbox.py) 集成了 UART Break 自动复位（无需手按 `RESET`）、`/flash` 剩余空间体检与非黑匣子旧脚本清理、Raw-Paste 流控写入和 `os.sync()`；加 `--reset-store` 时还会清掉 UFS 中其他演示项目的残留大文件（如 `trip_log*`、`probe_*`），不触碰系统文件。

## 常见现象速查表

| 现象 | 常见原因 | 处理办法 |
| :--- | :--- | :--- |
| 4G 一发包板子就重启 | 只插了电脑 USB，或者 `S201` 拨在 `ARDU` 侧导致供电不足 | 给 QADP `J403/J201` 接独立 5V/2A 电源或充电宝，把 `S201` 拨到 `DC/USB` |
| 温湿度和震动读数全是 `None` | `S502` 拨错了方向，I2C1 没连到 STM32 | 把 `S502` 拨到 `MCU`（或 `ARDU`）侧后复位 |
| 上电后模组完全无响应 | `J202` 未短接，模组没有自动开机；或 `J308` 跳线帽掉了 | 短接 `J202`（或长按 `S204` 两秒开机），核对 `J308` 保持 `1-3`、`2-4` 短接 |
| 串口打印 `Media: UFS` 而不是 `SD` | `SD1` 没插卡、卡片松动，或文件系统是 exFAT/NTFS | 换一张 FAT32 格式的 8~32GB TF 卡插紧重启；不插卡时用 `UFS` 全部功能也正常 |
| 需要演示 `OFFLINE` 和补传 | 以往测试发现 `J101` 裸座也可能接收到弱信号；`J102` 是 GNSS 接口 | 保持天线连接，长按 `SW` 至少 1.5 秒；实机 MQTT 控制链路可用时也可点网页 `下发断网`。接拆天线前先断开独立电源和 USB 供电 |
| 电脑启动看板连不上 `broker.emqx.io` | 公司或校园防火墙屏蔽了宿主机出站 TCP 1883 端口 | 本地改用 `./scripts/blackbox_start_dashboard.sh --flash --no-mqtt` 走串口桥接，或连手机热点 / 自建云端 |
| 串口刷机一直卡在等待 REPL | 上一次程序死循环占着串口，或别的终端窗口正开着 `/dev/ttyACM0` | 关闭其他串口监视程序；若仍无响应，按住板载蓝色 `SW` 键同时按一下黑色 `RESET` 键进安全模式 |
| 刷完 `bb_config.py` 但连的还是旧 Broker | 刷机命令带了旧参数或旧终端进程占着板子 | 显式运行 `./scripts/blackbox_flash_and_run.sh --broker <新地址> --ack-mode app` |
| 验真台报 `TAMPERED` | CSV 文件被手工修改、截断，或用 Excel 保存时改了数字小数位 | 原始文件不要用 Excel 覆写保存（Excel 会抹掉末尾 `.00` 和长数字精度），直接用原始 CSV 文件验真 |
