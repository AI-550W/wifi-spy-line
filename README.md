# wifi-spy-line · 在家拉一根“看不见的激光线”

用 WiFi 感知“有没有人走过”的两套独立程序，对应公众号「动手做」合集的两篇文章：

| 文件夹 | 对应文章 | 硬件 | 一句话 |
|---|---|---|---|
| [`01-laptop-wifi/`](01-laptop-wifi) | 《Wifi：在家拉了一根“看不见的激光线”（上）》 | 只要一台笔记本 | 读取 WiFi 信号强度（RSSI），把「路由器 ↔ 笔记本」这条链路当警戒线：人穿过 → 线闪红 + 小人走过 + 警报音 + 今日穿越 +1 |
| [`02-esp32-csi/`](02-esp32-csi) | 《Wifi：在家拉了一根“看不见的激光线”（下）：加一块 ESP32-S3 板子》 | 笔记本 + ESP32-S3 | ESP32-S3 当第二接收端，采样从 5–25 秒一次升级成 CSI 帧流，响应更快、链路位置随板子摆放；带微信通知（实用化） |

两个文件夹**完全独立**：想实现第一篇就用 `01-laptop-wifi/`，想实现第二篇就用 `02-esp32-csi/`，互不依赖。都只用 Python 3.8+ 标准库，零第三方依赖。

## 快速开始

### 第一篇：只要笔记本

```bat
cd 01-laptop-wifi
python -m spyline                :: 真实 WiFi，校准 8 秒后打开 http://127.0.0.1:8731
python -m spyline --simulate     :: 没有 WiFi / 先看效果：模拟器随机“有人走过”
```

### 第二篇：加一块 ESP32-S3

```bat
cd 02-esp32-csi
python -m spyline                        :: 先看效果：模拟 CSI 源，打开 http://127.0.0.1:8732
python -m spyline --backend udp --udp-port 5005   :: 板子到了：监听 ESP32-S3 发来的 CSI 帧（JSON over UDP）
```

板子固件也在仓库里：`02-esp32-csi/firmware/`（ESP-IDF 工程，刷一次即可；电脑端程序会自动往板子 5004 端口发探测包触发 CSI 帧）。烧录步骤见 `02-esp32-csi/README.md` 的「固件」一节。

### 微信通知（可选，仅第二篇 `02-esp32-csi` 支持）

```bat
cd 02-esp32-csi
python -m spyline --webhook "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=你的key"
:: 或 Server酱（第三方）：--webhook "https://sctapi.ftqq.com/你的SENDKEY.send"
:: 或 PushPlus（第三方）：--webhook "https://www.pushplus.plus/send?token=你的token"
```

每次判定“有人穿过”发送 `【警戒线】有人穿过 · 14:32`，默认 30 秒冷却。个人微信没有官方主动推送接口，请用企业微信群机器人（腾讯官方）或 Server酱 / PushPlus（第三方服务，借服务号推到个人微信），**不要**用外挂机器人。Webhook 地址只通过参数/环境变量传入，别提交到 git。

### 警报音 + 英文播报 + 小人（两套都有）

- 提示音默认开启：每次穿越同时播放 `spyline/assets/alert.mp3`（循环垫底）和英文语音播报 `Illegal intrusion detected!` 连续 3 遍，播完自动停；被浏览器自动播放策略拦下时，页面第一次点击/按键后自动解锁并补播；右上角按钮可静音；
- 每次警报出现一个 8-bit 火柴人，自上而下慢慢穿过警戒线（约 5.6 秒一趟，只走一趟、不循环；腿脚倒腾快、位移慢；仅为示意动画，不代表真实方位/方向）；
- `--sensitivity`：默认 1.2（阈值 0.67 / 1.50），`1.0` 为标准档（0.8 / 1.8），2.0 更敏感。

## 它是什么、不是什么

- **是**：一台笔记本（或加一块 ESP32-S3）对「路由器 ↔ 接收端」这条无线链路的扰动探测器——能告诉你**这条链路附近有没有明显动作、动作强度多少**。
- **不是毫米波雷达**：原理同源（都靠无线电波被人体反射后的变化），但家用 WiFi 是 2.4GHz / 5GHz（波长约 12.5cm / 6cm，属厘米波）；毫米波雷达工作在 30–300GHz（波长 1–10mm）。更准确的名字是 **WiFi 感知（WiFi Sensing）/ 无线电感知**。
- **不是**：雷达、摄像头、安防设备。**不知道方向、距离、人数、身份**；坐着不动基本测不到（单链路 RSSI/CSI 标量没有空间信息，多节点才谈得上粗略区域）。
- 笔记本版受限于 Windows 网卡驱动：RSSI 约 **5–25 秒**才刷新一次，人快速走过常落在刷新间隙里（这不是 bug）；ESP32-S3 版用 5Hz 的 CSI 帧流把响应压到 1–2 秒级。
- **仅限自家室内实验**：不采集图像和声音，数据全部本地，不涉及他人住所或个人信息。

## 自测

```bat
cd 01-laptop-wifi && python selftest.py
cd 02-esp32-csi   && python selftest.py
```

## 许可

MIT
