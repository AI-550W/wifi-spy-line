"""ESP32-S3 CSI 采集后端（UDP JSON 协议）+ 模拟 CSI 源。

第二篇《Wifi：在家拉了一根“看不见的激光线”（下）：加一块 ESP32-S3 板子》配套程序。

真实板子（ESPectre / RuView / 自定义固件）每帧发一个 UDP JSON 包到本机 5005 端口，例如：

    {"seq": 128, "rssi": -48.5, "amp": [12.3, 11.8, ...]}     # amp 可选
    {"rssi": -48.5}

本程序只用「每帧一个标量」喂给与上篇相同的流水线；20–50 帧/秒的采样密度
才是 CSI 相比笔记本 RSSI（5–25 秒刷新一次）的关键差别。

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
      amp  : list[float]（可选，子载波幅度数组；有 amp 时优先用 20*log10(mean(|amp|)) 算标量，
             128 个值时只取前 64 个（L-LTF）——后 64 个（HT-LTF）会随接收增益档位整体跳变）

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
            v = self.parse(data)
            if v is None:
                continue
            with self._lock:
                self._pending.append(v)
                if len(self._pending) > 200:
                    del self._pending[:-200]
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

    def sample(self) -> list[dict]:
        """本采样周期（默认 0.2s）的代表值：窗口内收到的多帧标量取中位数，抗单帧毛刺/突发。"""
        now = time.time()
        with self._lock:
            if self._last_t == 0.0 or now - self._last_t > 5.0:
                return []   # 板子还没发数据 / 断流
            if self._pending:
                vals = sorted(self._pending)
                self._pending.clear()
                mid = len(vals) // 2
                self._last_val = vals[mid] if len(vals) % 2 else 0.5 * (vals[mid - 1] + vals[mid])
            v = self._last_val
        if v is None:
            return []
        return [{"id": "csi:esp32-s3", "ssid": "ESP32-S3-CSI", "rssi": round(v, 2)}]
