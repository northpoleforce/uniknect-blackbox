# 参与贡献与维护说明

欢迎提 Issue 反馈载板兼容差异、固件边界问题，或者直接提 PR 改进存储引擎、前端交互和文档。

## 本地开发环境

`server/` 里的汇聚后端与 `web/blackbox.html` 看板不依赖第三方包，有 Python 3.8+ 就能直接跑。如果你要使用串口刷机工具、导卡脚本或跑测试，装一下 `requirements.txt` 里的两个包：

```bash
pip install -r requirements.txt
```

前端内联脚本语法检查会用到 Node.js（`node --check`），建议安装 Node 18 或更高版本。

## 改动代码时的几个约定

### 1. 保持设备端和云端共用同一份 `bb_crypto.py`

`server/blackbox_engine.py` 和 `server/blackbox_server.py` 直接引用了 `micropython/blackbox/bb_crypto.py` 和 `blackbox_store.py`。改这两个文件时要注意兼容 MicroPython 1.27 语法：不要引入 CPython 独有的标准库、f-string 以外的复杂类型注解依赖或第三方模块，确保改完后在 CPython 测试和 STM32 真机上都能直接导入。

### 2. 保持服务端零第三方依赖

`server/` 下的代码只使用 Python 3.8+ 标准库。这样把目录拷贝到树莓派或刚装好系统的 Linux VPS 上就能起服务，不用维护虚拟环境和依赖冲突。

### 3. 保持前端单文件离线可用

`web/blackbox.html` 把样式、SVG 图标和绘图逻辑全部内联在一个文件里，不请求外部 CDN 字体或脚本库。新增前端接口调用统一走 `apiUrl("api/...")`，不要写死 `"/api/..."`，否则挂载到 `/blackbox/` 这类反向代理子路径时会 404。

### 4. 不要提交运行期产物和隐私配置

`.gitignore` 已经屏蔽了常见临时文件，提交前还是建议执行 `git status` 扫一遍，确认没有带进以下内容：

- `*.db`、`*.db-wal`、`*.db-shm`、`*.csv`、`exports/` 等本地数据文件
- 真实云服务器 IP、私有域名、SSH 配置别名或 MQTT 账号密码
- 带有个人家庭或办公精确位置的真实 GNSS 轨迹

### 5. 提交前跑通全量自检

发起 PR 前请确保下面两条命令全部通过：

```bash
./scripts/blackbox_verify.sh
python3 -m pytest -v tests/test_blackbox_pipeline.py
```

## 分支与提交建议

- 修 Bug 或加功能建议从 `main` 切短分支，比如 `fix/drain-backoff` 或 `feat/export-json`。
- 提交信息直接写清楚改动点和原因，中文或英文都可以，例如 `Keep MQTT control channel alive during simulated offline`。

## 提交 Issue 时建议附带的信息

如果是硬件、串口或 4G 联网问题，附上这四项能帮我们很快复现：

1. 载板丝印版本（例如 QADP-EC200U-Arduino V1.0 还是 V1.1）与 MicroPython 固件版本号
2. `S201`、`S501`、`S502`、`J308`、`J202` 五处开关和跳线的实际位置
3. 当前使用的存储介质（`SD` 还是降级 `UFS`）和网络模式（串口桥接还是 4G 直连）
4. 完整的串口输出日志或 `./scripts/blackbox_verify.sh` 的报错信息
