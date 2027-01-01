# 01-laptop-wifi — WiFi 激光警戒线（上篇配套程序）

> 只用一台笔记本的 WiFi（RSSI），把「路由器 ↔ 笔记本」这条链路当一根**看不见的激光线**：人穿过 → 线闪红 + 警报音 + 今日穿越 +1（微信推送放到下篇 `02-esp32-csi/`）。

对应文章：《Wifi：在家拉了一根“看不见的激光线”（上）》

## 运行

需要 Python 3.8+，零第三方依赖（纯标准库）。

```bat
cd 01-laptop-wifi

:: 真实 WiFi（自动选后端；Windows 用 netsh，校准 8 秒后打开 http://127.0.0.1:8731）
python -m spyline

:: 没有 WiFi / 想先看效果：物理模拟器（会随机出现“有人走过”）
python -m spyline --simulate
```

可选参数：

```bat
python -m spyline --backend windows --calibrate 10 --port 8731
python -m spyline --sensitivity 2.0          :: 更敏感（阈值按比例调低，默认 1.2；标准档 1.0）
python -m spyline --backend ping            :: 万能回退：ping 网关 RTT 抖动
python -m spyline --headless                :: 只在终端打印
```

## 界面说明

- **实时警戒线**：左侧路由器（AP）——右侧笔记本（接收端），中间那条线就是感知链路。
  - 待命：青色虚线 + 沿线扫描光点
  - 检测到活动：线变红脉冲
  - 警报时的小人：一个 8-bit 火柴人从上方慢慢走下来、自上而下穿过警戒线（每次警报只走一趟：约 5.6 秒穿过一次，腿脚倒腾得快、整体移动慢；走完自然淡出，不循环，留给下一次警报；仅为示意，不代表真实方位与方向）
  - 刚刚穿越：红线闪亮 + 中心涟漪扩散 + 顶部“⚠ 有人穿过！”
- **今日穿越 / 最近穿越 / 房间状态 / 运动能量**：状态 `EMPTY 无人 / STILL 静止 / MOTION 有人走动 / ACTIVE 活动明显`
- **特工模式**：不用按按钮、也没有计时开关——有人偷偷穿过警戒线就自动报警（线闪红 + 小人走过 + 警报音），等于“抓到偷袭者”；想加难度调 `--sensitivity`。
- **提示音默认开启**：每次穿越都会同时播放警报音（`spyline/assets/alert.mp3` 循环垫底）与英文语音播报 “Illegal intrusion detected!” 连续 3 遍，两者**同时混合播放**，播完自动停（另有 12 秒看门狗兜底）；英文播报用系统自带语音合成（优先 en-US 音色），无需额外音频文件。右上角按钮「提示音：开」可静音，关掉后再点即试听一轮。
- **浏览器自动播放限制**：首次打开若还没点过页面，浏览器会拦下自动出声（按钮显示「提示音：开（点一下页面发声）」）；在页面任意处点一下或按任意键即自动解锁并补播被拦下的那轮警报，无需再专门去点按钮。

## 判定逻辑（与文章一致）

```
Windows netsh wlan 读当前连接 RSSI（实测 5–25 秒才刷新一次）
  → Hampel 滤波（去毛刺）
  → 去趋势（减最近 12 个样本均值）
  → 最近 5 个残差的 RMS = 运动能量
  → 能量 ≥ 0.67 连续 2 个点 → MOTION（≥1.50 连续 2 点 → ACTIVE）   ← 默认灵敏度 ×1.2
  → 从非运动进入 MOTION/ACTIVE = 记一次“穿越” → 界面闪红 + 小人走过 + 警报音 + 计数
  → 能量 ≤ 进入阈值×0.66 连续 4 个点才退出（滞回）
  → 60 秒无运动 → EMPTY
```

启动先静默校准 8 秒，按安静基线自动定阈值：`motion_enter = clamp(2.2b, 0.8, 1.25) / sensitivity`、`active_enter = clamp(4.5b, 1.8, 2.8) / sensitivity`。
默认灵敏度 `1.2`（阈值约 0.67 / 1.50，比标准档 1.0 略敏感、误报比 1.5 少）；`--sensitivity 2.0` 更敏感、`--sensitivity 1.0` 回到标准档（0.8 / 1.8）。调得太高会把安静时的底噪也当成运动（误报变多），程序有下限保护（`motion_enter ≥ 0.25`，`active_enter ≥ motion_enter×1.8`）。

## 能力边界

- 只能判断“路由器 ↔ 笔记本这条链路附近有没有明显动作”，**没有方向、距离、人数、身份**；
- 坐着不动基本测不到；安静 60 秒后才从 STILL 落到 EMPTY；
- 网卡刷新间隔 5–25 秒，人快速走过可能落在刷新间隙里 —— 这不是 bug，是 RSSI 的物理上限；
- 仅用于自家室内实验，不是安防设备，不采集图像和声音，数据全部本地。

## 文件结构

```
01-laptop-wifi/
  spyline/
    __main__.py      CLI：--simulate / --sensitivity / --port …
    collector.py     Windows(netsh) / ping / simulate 三种采集后端
    dsp.py           Hampel、去趋势、RMS 能量、滞回状态机
    core.py          Engine：校准、融合、穿越计数、快照
    runner.py        固定节拍采样线程
    server.py        本地 HTTP（/、/api/state、/api/recalibrate、/assets/alert.mp3）
    dashboard.html   激光警戒线界面（纯原生 JS + Canvas）
    assets/alert.mp3 警报音（用户提供，穿越时循环垫底 + 混合英文播报）
  selftest.py        自测：python selftest.py
  start.bat          双击启动（默认 --simulate 可改）
```

## 自测

```bat
python selftest.py
```
