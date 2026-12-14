# bb_config.py - 断网补传「黑匣子」设备端集中配置

# 设备与 MQTT 主题配置
DEVICE_ID = "bb_01"
MQTT_BROKER = "broker.emqx.io"    # 默认使用公共测试 Broker；自建服务器时改为自己的公网 IP 或刷机时传 --broker
MQTT_PORT = 1883
MQTT_USER = None
MQTT_PASSWORD = None
MQTT_KEEPALIVE = 30

TOPIC_PREFIX = "uniknect/blackbox"
TOPIC_TELEMETRY = "%s/%s/telemetry" % (TOPIC_PREFIX, DEVICE_ID)
TOPIC_STATUS = "%s/%s/status" % (TOPIC_PREFIX, DEVICE_ID)
TOPIC_ACK = "%s/%s/ack" % (TOPIC_PREFIX, DEVICE_ID)
TOPIC_CMD = "%s/%s/cmd" % (TOPIC_PREFIX, DEVICE_ID)

# 采样策略配置（支持弱网/断网自适应密采）
INTERVAL_ONLINE_S = 5             # 正常在线采样周期（秒），对照文档最小 Demo: 每 5s 采样
INTERVAL_WEAK_OR_OFFLINE_S = 3    # 弱网或断网期间高密采样周期（秒）
ENABLE_ADAPTIVE_SAMPLING = True   # 是否启用弱网/断网自适应密采
WEAK_RSRP_DBM = -105              # 低于此 RSRP 视为弱网触发密采

# 存储与环形缓冲容量管理（优先 SD 卡，无卡自动降级 UFS）
SD_SEGMENT_BYTES = 131072         # TF 卡单分片上限 128 KB
SD_MAX_SEGMENTS = 8               # TF 卡最多保留 8 个分片（约 1 MB 环形日志）
UFS_SEGMENT_BYTES = 24576         # UFS 单分片上限 24 KB
UFS_MAX_SEGMENTS = 4              # UFS 最多保留 4 个分片（约 96 KB 环形日志）

# 补传（DRAIN）、确认与指数退避配置
DRAIN_BATCH_SIZE = 5              # 单轮补传最多读取条数
DRAIN_PACE_MS = 300               # 补传限速间隔（毫秒），防止复连瞬间打爆 Broker
BACKOFF_BASE_S = 2                # 断网重连初始退避（秒）
BACKOFF_MAX_S = 30                # 断网重连最大退避（秒）
REQUIRE_APP_ACK = False           # False: Broker 发布即确认（兼容串口桥接/内网）；True: 等待云端 SQLite 落库 /ack（刷机可传 --ack-mode app）
APP_ACK_TIMEOUT_MS = 6000         # 等待云端 ACK 超时（毫秒，适配公网 Broker 偶发 RTT 抖动）
MAX_CONSECUTIVE_ACK_MISS = 3      # 连续未收到 ACK 次数达到此值即判定断网进入 OFFLINE
ENABLE_SERIAL_JSON = True         # 经 4G 成功上报或状态切换时输出 [BB_TX_JSON]/[BB_STATUS_JSON] 供串口桥接看板使用（OFFLINE 期间不输出 TX）

# 时钟同步配置（上电优先校时，避免离线曲线时间轴歪斜）
TIME_SYNC_HOSTS = ("www.baidu.com", "www.aliyun.com", "example.com")
TIME_SYNC_TIMEOUT_S = 5
TIME_SYNC_RETRIES = 2

# 外设开关
ENABLE_GNSS = False               # 可选 GNSS 轨迹叠温（接无源 GNSS 天线后可改为 True）
ENABLE_LCD = False                # 可选 1.8" ST7735 LCD（接扩展板且为 V1.1 载板时可改为 True）
ENABLE_GC_LOG = False             # 调试时可设为 True 打印剩余堆内存
