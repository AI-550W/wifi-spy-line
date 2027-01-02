# 02-esp32-csi — WiFi 激光警戒线 · ESP32-S3 CSI 版（下篇配套程序）

> 上篇那台笔记本受限于 Windows 网卡 5–25 秒才刷新一次 RSSI。这一版用 ESP32-S3 当**第二接收端**，
> 采样变成每秒几十帧的 CSI 帧流，链路位置也能随板子摆放自由设计（放在门口，让线横穿门口）。

对应文章：《Wifi：在家拉了一根“看不见的激光线”（下）：加一块 ESP32-S3 板子》

## 运行（没板子也能先看效果）

需要 Python 3.8+，零第三方依赖（纯标准库）。

```bat
cd 02-esp32-csi

:: 1) 板子到了（推荐）：双击 start.bat，或在命令行运行 start.bat
::    等价于：python -m spyline --backend udp --udp-port 5005
start.bat
:: 打开 http://127.0.0.1:8732，右上角应显示 backend: udp

:: 2) 没板子先看效果：模拟 CSI 源（每 6–14 秒自动“生成”一次有人走过）
python -m spyline
:: 或：start.bat --backend simulate
:: 模拟模式下页面顶部有黄色提示条；报警是假数据，不是板子误报

:: 可选参数直接跟在 start.bat 后面（start.bat 已默认带 --backend udp）
start.bat --sensitivity 2.0
:: 探测包频率（默认 50Hz，发给板子 5004 端口触发 CSI；0=不发，靠板子自身/其它流量触发）
start.bat --probe-hz 50
:: 直接用完整命令也可以：
:: python -m spyline --backend udp --udp-port 5005 --sensitivity 2.0 --probe-hz 50

:: 可选：微信通知。推荐直接在仪表盘点右上角「微信推送」填 Server酱 SendKey（可随时开/关）；
:: 也可以用命令行（三选一即可，企业微信群机器人 / Server酱 / PushPlus 都认）：
start.bat --webhook "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=你的key"
start.bat --webhook "https://sctapi.ftqq.com/你的SENDKEY.send"
start.bat --webhook "https://www.pushplus.plus/send?token=你的token"
```

页面开关填的 SendKey 保存在本机 `02-esp32-csi/.notify.json`（已 gitignore，不进仓库），
下次启动自动沿用；优先级：命令行 `--webhook` > 页面保存的设置 > 环境变量 `SPYLINE_WEBHOOK`。

## 硬件

| 项 | 要求 |
|---|---|
| 开发板 | ESP32-S3 N16R8（16MB Flash + 8MB PSRAM），已焊排针、双 Type-C |
| 线材 | 能传数据的 Type-C 线（刷固件用） |
| WiFi | 2.4GHz，和电脑在同一 AP 下 |
| 固件 | 仓库自带 `firmware/`（ESP-IDF，刷一次即可）；也兼容按下面 UDP 协议发帧的其它固件（ESPectre、RuView 等） |

**摆放**：板子放在门口一侧、面向路由器，让「路由器 ↔ ESP32-S3」这条直线横穿你要守的位置。

## 固件（`firmware/`，ESP32-S3 刷一次即可）

固件做三件事：连上 2.4GHz WiFi → 打开 CSI 接收回调 → 每收到一个包就把该帧 CSI 压成
`{"seq","ts","rssi","amp":[...]}` 广播到 5005 端口；同时每秒广播一条 `{"hello":"csi-node","ip":"..."}`，
电脑上的本程序收到后按 `--probe-hz`（默认 50Hz）往板子 5004 端口发探测包，板子每收到一个包就回一帧
CSI（CSI 只在「收到包」时由驱动产生，所以需要这个 50Hz 的小闭环）。

刷固件（Windows，需先装 ESP-IDF v5.x，例如 `D:\esp-idf-v5.5.7` 的 `install.bat esp32s3`）：

```bat
cd 02-esp32-csi\firmware
flash.bat COM5        :: 一步完成：自动读本机当前 WiFi 生成配置 → 编译 → 烧录 → 串口日志
```

- `flash.bat` 会先调用 `gen_wifi_config.py`（缺 `main\wifi_config.h` 时）：只从本机当前连接的 WiFi 自动读取名称和密码，不需要手动输入，仓库里不保存任何人的 WiFi 信息（生成文件已被 `.gitignore` 忽略）。
- 等价的手动命令是 `python gen_wifi_config.py` + `idf.py -p COM5 build flash monitor`（`idf.py flash` 本身就会先 build；COM 口看设备管理器里的 USB-SERIAL CH340）。
- 没有 `idf.py` 环境时：先运行 ESP-IDF 的 `export.bat`（或用「ESP-IDF 命令提示符」），`flash.bat` 也会尝试调用 `%IDF_PATH%\export.bat`。
- 默认烧录参数已写在 `sdkconfig.defaults`：ESP32-S3、16MB Flash、单应用大分区。
- **会覆盖板子原来的出厂固件**（例如小智），刷之前确认板子里没有要保留的东西。
- 串口日志（115200）：看到 `已连上 WiFi，本板 IP: ...，开始 CSI 采集` 即联网成功；串口那个 Type-C 口就是 CH340 口。
- `main/wifi_config.h` 含 WiFi 密码，已加入 `.gitignore`，请勿提交、勿截图。ESP32-S3 只支持 2.4GHz。

## 固件 ↔ 程序之间的小协议（探测包）

- 板子上电联网后每秒广播 `{"hello":"csi-node","ip":"192.168.x.x"}` 到 5005 端口；
- 本程序收到任意一包后记住板子 IP，按 `--probe-hz`（默认 50）往板子 `--probe-port`（默认 5004）发 1 字节 `p`；
- 板子每收到一个 `p` 触发一帧 CSI，回一帧 JSON；`--probe-hz 0` 可关闭探测。


## UDP 协议（ESP32-S3 → 本程序）

每个 UDP 数据报一个 UTF-8 JSON，发到本机 `5005` 端口（每帧一条，建议 5–50 帧/秒）：

```json
{"seq": 128, "ts": 1735632000.12, "rssi": -48.5, "amp": [12.3, 11.8, 11.4, "..."]}
```

- `rssi`（必填）：该帧的标量强度值（dBm 或自有幅度对数值均可）
- `amp`（可选）：子载波幅度数组；有 `amp` 时程序优先用 `20*log10(mean(|amp|))` 算标量（旧固件的 `rssi` 会被忽略，这样没重刷固件也不会误报），拿不到 `amp` 才用 `rssi`
  - ESP32-S3 的 HT 帧有 128 个值 = 前 64（L-LTF）+ 后 64（HT-LTF）。实测后 64 个的幅度会随接收增益档位整体跳 5–10 dB（三档 15 / 27 / 33 dB，形状也不同），前 64 个在三档间稳定在 ±0.3 dB 内，所以**只用前 64 个算标量**；否则静置时标量台阶式跳变，会误报「有人走动」
- `seq` / `ts` 可选，程序不依赖

本程序不关心具体固件：只要把每帧压成一个标量发过来，就能复用与上篇相同的
`Hampel → 去趋势 → RMS 运动能量 → 滞回状态机 → 穿越判定` 流水线。
每个处理节拍（默认 0.2 秒）先对这一拍收到的多帧标量取**中位数**再送流水线（实测单帧标量毛刺 ±0.5 dB，取中位后静置能量底噪从 ~0.3 降到 ~0.08）；`/api/state` 的 `udp` 字段给出实测帧率 `fps` 与收发计数。

## 和上篇的差别（为什么更准）

| | 上篇 01-laptop-wifi | 本篇 02-esp32-csi |
|---|---|---|
| 数据源 | Windows 网卡 RSSI | ESP32-S3 CSI 帧流（探测 50Hz 触发，本程序按 5Hz 节拍处理） |
| 采样 | 网卡 5–25 秒才刷新一个新值（程序每秒读一次，多数读到的是缓存值） | 每 0.2 秒处理一帧（`--interval`，探测频率 `--probe-hz` 可调） |
| 响应 | 人走一趟常落在刷新间隙 | 1–2 秒内看到连续能量波形 |
| 链路位置 | 路由器 ↔ 笔记本，被电脑钉死 | 路由器 ↔ ESP32-S3，板子想摆哪就摆哪 |

阈值与上篇一致：启动校准 6 秒，`motion_enter = clamp(2.2b, 0.8, 1.25) / sensitivity`、`active_enter = clamp(4.5b, 1.8, 2.8) / sensitivity`；
默认灵敏度 `1.2`（约 0.67 / 1.50），`--sensitivity 1.0` 回到标准档（0.8 / 1.8），`--sensitivity 2.0` 更敏感；
从非运动进入 `MOTION/ACTIVE` 记一次“穿越”；一次计数后有 `--cooldown` 秒冷却（默认 10 秒，期间再进 MOTION/ACTIVE 不重复计），今日穿越按天独立累加、不再被展示队列的 200 条上限截断；界面同时播放 `spyline/assets/alert.mp3` 警报音并混合英文播报 “Illegal intrusion detected!” 连续 3 遍（提示音默认开启；被浏览器拦截时，页面第一次点击/按键后自动解锁并补播，右上角按钮可静音）；每次警报一个 8-bit 小人自上而下慢慢穿过警戒线（约 5.6 秒一趟、仅走一趟，腿脚倒腾快）。

> 说明：本仓库处理的是「每帧标量」版本，不解析 CSI 子载波相位，因此**仍然不能给出方位/距离/人数**；
> 要判方向需要 2–3 块节点并做现场标定。它也不是毫米波雷达：WiFi 是 2.4GHz/5GHz 厘米波，毫米波雷达在 30–300GHz；准确叫法是 **WiFi 感知（WiFi Sensing）/ 无线电感知**。
>
> 界面：每次警报会出现一个 8-bit 火柴人，自上而下慢慢穿过警戒线（约 5.6 秒一趟，仅走一趟，腿脚倒腾快；仅为示意动画，不代表真实方位/方向）。

## 文件结构

```
02-esp32-csi/
  spyline/
    __main__.py      CLI：--backend simulate|udp / --udp-port / --probe-hz / --webhook …
    csi.py           UdpCsiBackend（UDP JSON 收帧 + 探测包）+ CsiSimulatorBackend
    dsp.py           Hampel、去趋势、RMS 能量、滞回状态机
    core.py          Engine：校准、穿越计数、快照
    notify.py        微信 Webhook（企业微信 / Server酱 / PushPlus / 通用 JSON，带冷却）
    runner.py        固定节拍处理线程
    server.py        本地 HTTP（/、/api/state、/api/recalibrate、/assets/alert.mp3）
    dashboard.html   激光警戒线界面（纯原生 JS + Canvas）
    assets/alert.mp3 警报音（用户提供，穿越时循环垫底 + 混合英文播报）
  firmware/          ESP32-S3 固件（ESP-IDF 工程）
    main/main.c      WiFi STA + CSI 回调 + UDP JSON 广播 + 5004 探测包接收
    main/wifi_config.example.h   占位示例（真实配置由 gen_wifi_config.py 自动生成，不进库）
    gen_wifi_config.py  自动读取本机当前 WiFi 生成 main/wifi_config.h（已 gitignore）
    flash.bat        一键：自动生成 WiFi 配置 + 编译 + 烧录 + 串口监视（idf.py -p COM5 build flash monitor）
    sdkconfig.defaults  ESP32-S3 / 16MB Flash / 单应用大分区 / 1kHz tick
  verify.py          实测记录器：读 /api/state 打印帧率/能量/命中并导出 CSV（上篇也能用）
  selftest.py        自测：python selftest.py
  start.bat          双击启动（默认 --backend udp 接板子；看模拟效果用 start.bat --backend simulate）
```

## 验证「更强了」

### 1) 先确认板子在出数（不用人动）

跑起 `python -m spyline --backend udp --udp-port 5005` 后看 `http://127.0.0.1:8732/api/state` 里的 `udp`：
`peer` 是板子 IP，`fps` 稳定在 30–50，`packets` 持续增长；静置时 `energy` 低于阈值（约 0.05–0.3），`crossings_today` 不增加。
（本机实测：板子 `192.168.x.x`，回帧 30–45 帧/秒；静置 45 秒 energy 均值 0.078 / P95 0.335 / 最大 0.503，阈值 0.67，0 次误触发。）

### 2) 走动 10 趟：和上篇用同一把尺子对比

两边各跑一次 `verify.py`（记 90 秒，记完把 CSV 存下来对比；板子版 8732，上篇笔记本版 8731）：

```bat
:: 下篇（板子版，先在 02-esp32-csi 里跑起 python -m spyline --backend udp --udp-port 5005）
python verify.py --seconds 90 --port 8732
:: 上篇（在 01-laptop-wifi 里跑起 python -m spyline，页面 8731）
python verify.py --seconds 90 --port 8731
```

开跑后马上在「路由器 ↔ 接收端」连线中间来回走 10 趟（每趟间隔 3–5 秒等状态回落），看打印结果：

| 指标 | 上篇（笔记本 RSSI） | 下篇（ESP32-S3 CSI） |
|---|---|---|
| 底层出新值的节奏 | 5–25 秒一次（40 秒实测只变 2 次，间隔 20.9 秒） | 板子每秒回 36–39 帧（50Hz 探测触发） |
| 程序处理速率（links.samples 增速） | ≈ 1 帧/秒 | ≈ 5 帧/秒（每 0.2 秒一拍） |
| 能量波形更新率 | 低，两次刷新之间是平的 | 高，几乎每拍都在变 |
| 高能量段数 / 今日穿越增量 | 常漏，看刷新正好落在哪 | 目标 10 趟 10 段，每趟 1–2 秒内起峰 |
| 静置 45 秒误触发 | — | 0 次（energy max 0.50 < 0.67） |

`verify.py` 同时写出 `verify_<时间>.csv`（每 0.2 秒一行：`t, state, energy, rssi, crossings_today, udp_fps…`），
用 Excel 画 `energy`：下篇是有峰有谷的连续曲线，上篇是台阶状折线。

## 自测

```bat
python selftest.py
```

覆盖：Hampel/能量、CSI 模拟源、UDP 收包解析（含 amp）、探测包触发、SSID 脱敏、穿越计数、灵敏度、22 秒全链路。
