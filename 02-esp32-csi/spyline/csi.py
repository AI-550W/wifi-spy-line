"""ESP32-S3 CSI 采集后端（UDP JSON 协议）+ 模拟 CSI 源。

第二篇《Wifi：在家拉了一根“看不见的激光线”（下）：加一块 ESP32-S3 板子》配套程序。

真实板子（ESPectre / RuView / 自定义固件）每帧发一个 UDP JSON 包到本机 5005 端口，例如：

    {"seq": 128, "rssi": -48.5, "amp": [12.3, 11.8, ...]}     # amp 可选
    {"rssi": -48.5}

有 amp 数组时（真实板子）：按 5Hz 节拍把这一拍收到的多帧 CSI 压成「形状向量」取中位数，
再算它与上一拍形状的 RMS 差作为「运动能量」交给引擎（实测静置 0.2~0.5，有人走过 1~3）；
标量 rssi 只用来显示。只有标量的旧格式（没有 amp）仍然走与上篇相同的「标量→流水线」。

没有板子时用 CsiSimulatorBackend（--backend simulate）跑通整条链路。
"""
from __future__ import annotations

import json
import math
import random
import socket
import threading
import time
from collections import deque

# 每帧 CSI 形状相关的常量（ESP32-S3 HT20 帧，实测）：
#   amp 长度 128 = 前 64 个槽（L-LTF，稳定）+ 后 64 个槽（HT-LTF，随接收增益档位跳 5~10dB，不能用）。
#   前 64 个槽里有效子载波是 1..26 和 38..63（槽 0 是直流、27..37 是保护带，恒为 0），共 52 个。
_CSI_LTF_SLOTS = 64
_CSI_TONES = tuple(range(1, 27)) + tuple(range(38, 64))
_SHAPE_HISTORY = 3        # 形状变化能量：最近 3 拍（0.6 秒）取中位数，压掉单拍毛刺
_SHAPE_GAP_RESET = 2.0    # 两拍间隔超过 2 秒（断流后恢复）重新起算，不跨空档比形状


def _median_vals(vals: list[float]) -> float:
    s = sorted(vals)
    n = len(s)
    if n == 0:
        return 0.0
    m = n // 2
    return s[m] if n % 2 else 0.5 * (s[m - 1] + s[m])


def csi_shape_vector(amp) -> list[float] | None:
    """把一帧 CSI 幅度数组压成「形状向量」：只用 L-LTF 的 52 个有效子载波，
    转成 dB 后减去这帧的均值（去掉整体增益/距离），只留信道的频率形状。

    静置时形状几乎不变，有人走过时多径被打乱、形状会变——这才是 CSI 真正的运动信号；
    整体均值（标量 rssi）只随快衰落变化，实测走动时只动 0.5~1 dB，太弱。
    非 HT 帧（长度不足 128）或带死子载波的坏帧（实测偶发：一帧里有子载波掉到 0）返回 None。
    """
    if not isinstance(amp, list) or len(amp) < 2 * _CSI_LTF_SLOTS:
        return None
    tones = []
    for i in _CSI_TONES:
        try:
            v = float(amp[i])
        except (IndexError, TypeError, ValueError):
            return None
        if v < 1.0:            # 正常子载波幅度约 10~20；<1 说明这一帧该子载波估计坏了
            return None
        tones.append(20.0 * math.log10(v))
    mu = sum(tones) / len(tones)
    return [t - mu for t in tones]


def csi_shape_distance(a: list[float], b: list[float]) -> float:
    """两拍形状向量的 RMS 差（dB）。实测静置 0.2~0.5，有人走过 1~3。"""
    n = min(len(a), len(b))
    if n <= 0:
        return 0.0
    return math.sqrt(sum((a[i] - b[i]) ** 2 for i in range(n)) / n)


class CsiSimulatorBackend:
    """模拟 CSI 帧流：5Hz（每 0.2s 一帧），静默 + 随机“人走过”事件。"""

    def __init__(self, seed: int | None = None):
        self.rng = random.Random(seed)
        self.t0 = time.time()
        self._base = -50.0
        self._phase = "idle"
        self._until = self.t0 + self.rng.uniform(3, 6)
        self._walk_amp = 0.0

    @property
    def scan_links(self):
        return None

    def sample(self) -> list[dict]:
        now = time.time()
        t = now - self.t0
        if now >= self._until:
            if self._phase == "idle":
                self._phase = "motion"
                self._walk_amp = self.rng.uniform(2.2, 3.8)
                self._until = now + self.rng.uniform(4, 9)
            else:
                self._phase = "idle"
                self._walk_amp = 0.0
                self._until = now + self.rng.uniform(6, 14)

        drift = 0.5 * math.sin(t / 19.0)
        noise = self.rng.gauss(0, 0.3)
        wiggle = 0.0
        if self._phase == "motion":
            wiggle = self._walk_amp * (
                0.6 * math.sin(t * 2.3)
                + 0.4 * math.sin(t * 4.1 + 1.1)
                + 0.25 * self.rng.gauss(0, 1)
            )
        val = self._base + drift + noise + wiggle
        return [{"id": "csi:esp32-s3", "ssid": "ESP32-S3-CSI", "rssi": round(val, 2)}]


class UdpCsiBackend:
    """监听 UDP 端口收 ESP32-S3 的 CSI 帧（JSON）。板子到手后用 --backend udp。

    协议：每个 UDP 数据报一个 JSON 对象，字段：
      rssi : float（必填）每帧标量（dBm 或任意幅度对数值均可）
      seq  : int（可选）
      ts   : float（可选，设备端时间戳）
      amp  : list[float]（可选，子载波幅度数组；128 个值时只取前 64 个（L-LTF）——后 64 个（HT-LTF）
             会随接收增益档位整体跳变）。有 amp 时还会算「形状变化能量」（相邻两拍形状 RMS 差）
             作为该链路的 motion energy（link["energy"]），比标量 rssi 灵敏得多。

    探测包：CSI 只在「收到包」时产生。收到板子发来的第一包（固件每秒广播
    {"hello":"csi-node","ip":"..."}）后，本后端记住板子 IP，并按 probe_hz 的节拍
    往板子的 probe_port（默认 5004）发 1 字节探测包 "p"；板子收到探测包就回一帧 CSI。
    """

    def __init__(self, host: str = "0.0.0.0", port: int = 5005,
                 probe_hz: float = 50.0, probe_port: int = 5004):
        self.host = host
        self.port = int(port)
        self.probe_hz = float(probe_hz)
        self.probe_port = int(probe_port)
        self.probes_sent = 0
        self._peer_ip: str | None = None
        self._pending: list[float] = []      # 两次 sample() 之间收到的标量，sample() 时取中位数
        self._pending_shapes: list[list[float]] = []   # 同一拍收到的形状向量（算形状变化能量用）
        self._prev_shape: list[float] | None = None
        self._prev_shape_t: float = 0.0
        self._shape_hist: deque[float] = deque(maxlen=_SHAPE_HISTORY)
        self._last_energy: float | None = None
        self._last_val: float | None = None
        self._last_t: float = 0.0
        self.packet_count = 0
        self._pkt_times: deque[float] = deque(maxlen=600)
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._probe_thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.last_error: str | None = None

    @property
    def scan_links(self):
        return None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="csi-udp", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def parse(self, raw: bytes) -> float | None:
        """解析一帧 JSON，返回标量值（解析失败返回 None）。"""
        try:
            obj = json.loads(raw.decode("utf-8", "ignore"))
        except Exception:
            return None
        return self._scalar_of(obj)

    @staticmethod
    def _scalar_of(obj) -> float | None:
        """一帧 JSON 对象的标量（用于显示 / 没有 amp 时的老路径）。"""
        if isinstance(obj, (int, float)):
            return float(obj)
        if not isinstance(obj, dict):
            return None
        amp = obj.get("amp")
        if isinstance(amp, list) and amp:
            try:
                # ESP32-S3 的 HT 帧 CSI 是 128 个值 = 前 64（L-LTF）+ 后 64（HT-LTF）。
                # 后 64 个的幅度会随接收增益档位整体跳 5~10dB（实测三档 15/27/33dB，形状也不同），
                # 而前 64 个在三档之间稳定在 ±0.3dB 内。必须只用前 64 个算标量，
                # 否则静置时标量也会台阶式跳变 → 误报「有人走动」。旧固件也在这里兜底。
                use = amp[:64] if len(amp) >= 128 else amp
                mean = sum(abs(float(x)) for x in use) / len(use)
                if mean > 0:
                    return 20.0 * math.log10(mean)
            except (TypeError, ValueError):
                return None
        v = obj.get("rssi")
        if isinstance(v, (int, float)):
            return float(v)
        return None

    def _loop(self) -> None:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((self.host, self.port))
            sock.settimeout(0.5)
            self._sock = sock
        except OSError as e:
            self.last_error = f"UDP 绑定 {self.host}:{self.port} 失败: {e}"
            return
        while not self._stop.is_set():
            try:
                data, addr = sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            # 记住板子 IP；收到第一包（hello 或 CSI 帧）就开始给它发探测包
            if addr and addr[0]:
                self._peer_ip = addr[0]
                if self.probe_hz > 0 and self._probe_thread is None:
                    self._start_probe()
            try:
                obj = json.loads(data.decode("utf-8", "ignore"))
            except Exception:
                continue
            v = self._scalar_of(obj)
            if v is None:
                continue
            shape = csi_shape_vector(obj.get("amp")) if isinstance(obj, dict) else None
            with self._lock:
                self._pending.append(v)
                if len(self._pending) > 200:
                    del self._pending[:-200]
                if shape is not None:
                    self._pending_shapes.append(shape)
                    if len(self._pending_shapes) > 200:
                        del self._pending_shapes[:-200]
                self._last_t = time.time()
                self.packet_count += 1
                self._pkt_times.append(self._last_t)
        try:
            sock.close()
        except OSError:
            pass

    # -- 给板子发探测包（触发 CSI 回帧） ----------------------------------
    def _start_probe(self) -> None:
        self._probe_thread = threading.Thread(target=self._probe_loop, name="csi-probe", daemon=True)
        self._probe_thread.start()

    def _probe_loop(self) -> None:
        """按 probe_hz 节拍往板子 probe_port 发 1 字节探测包：每包触发板子回一帧 CSI。"""
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        except OSError:
            return
        period = 1.0 / self.probe_hz
        nxt = time.time()
        while not self._stop.is_set():
            ip = self._peer_ip
            if ip:
                try:
                    sock.sendto(b"p", (ip, self.probe_port))
                    self.probes_sent += 1
                except OSError:
                    pass
            nxt += period
            delay = nxt - time.time()
            if delay > 0:
                self._stop.wait(delay)
            else:
                nxt = time.time()
        try:
            sock.close()
        except OSError:
            pass

    def recent_fps(self, window: float = 2.0) -> float:
        """最近 window 秒实际收到的 CSI 帧速率（帧/秒）。"""
        now = time.time()
        with self._lock:
            n = sum(1 for t in self._pkt_times if now - t <= window)
        return round(n / window, 1)

    def _tick_energy(self, shapes: list[list[float]], now: float) -> float | None:
        """把这一拍（约 0.2s、6~10 帧）的形状向量逐点取中位数，与上一拍比 RMS 差，
        再用最近 3 拍的中位数当运动能量（dB）。"""
        n = len(shapes[0])
        cur = [_median_vals([s[j] for s in shapes]) for j in range(n)]
        prev, prev_t = self._prev_shape, self._prev_shape_t
        self._prev_shape, self._prev_shape_t = cur, now
        if prev is None or now - prev_t > _SHAPE_GAP_RESET:
            self._shape_hist.clear()       # 断流后第一次：只记形状，不产生能量
            return None
        d = csi_shape_distance(cur, prev)
        self._shape_hist.append(d)
        return _median_vals(list(self._shape_hist))

    def sample(self) -> list[dict]:
        """本采样周期的代表值：
        - rssi：窗口内多帧标量取中位数（显示 / 兼容用）
        - energy：窗口内多帧 CSI 形状向量取中位数，与上一拍的形状 RMS 差（最近 3 拍中位数），
          作为运动能量直接交给引擎（实测静置 0.2~0.5，有人走过 1~3）。
        """
        now = time.time()
        with self._lock:
            if self._last_t == 0.0 or now - self._last_t > 5.0:
                # 断流：清掉上一拍形状历史，恢复后重新起算
                self._prev_shape = None
                self._shape_hist.clear()
                return []   # 板子还没发数据 / 断流
            if self._pending:
                vals = sorted(self._pending)
                self._pending.clear()
                mid = len(vals) // 2
                self._last_val = vals[mid] if len(vals) % 2 else 0.5 * (vals[mid - 1] + vals[mid])
            v = self._last_val
            shapes = self._pending_shapes
            self._pending_shapes = []
        if v is None:
            return []
        if shapes:
            e = self._tick_energy(shapes, now)
            if e is not None:
                self._last_energy = e
        link = {"id": "csi:esp32-s3", "ssid": "ESP32-S3-CSI", "rssi": round(v, 2)}
        if self._last_energy is not None:
            link["energy"] = round(self._last_energy, 2)
        return [link]
