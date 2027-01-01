"""RSSI 采集后端（Windows / 模拟器 / ping 回退）。

每个后端提供 sample() -> list[Link]，Link = {"id": str, "rssi": float, "ssid": str|None}
Windows 后端依赖系统自带 netsh，无需第三方库。
"""
from __future__ import annotations

import random
import re
import subprocess
import time


def _run(cmd: list[str], timeout: float = 6.0) -> str:
    """执行命令并解码输出。Windows 上 netsh 重定向时可能是 UTF-16LE（带 BOM），
    也可能是 GBK/UTF-8，这里统一按字节读取后判别编码。"""
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        return ""
    raw = r.stdout or b""
    if not raw:
        return ""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", "ignore")
    for enc in ("utf-8", "gbk", "mbcs"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "ignore")


def _kv(line: str) -> tuple[str, str]:
    if ":" not in line:
        return "", ""
    k, v = line.split(":", 1)
    return k.strip(), v.strip()


_IPV4 = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")


class WindowsWifiBackend:
    """用 netsh wlan 读取当前连接的 RSSI，并周期性扫描周边 BSSID。

    注意：部分网卡驱动（如 Intel AX211）的 RSSI 只有在触发扫描时才刷新，
    单纯轮询 `netsh wlan show interfaces` 会一直得到同一个缓存值，
    因此扫描默认开启（每个扫描约 1 秒，Windows 本身也有扫描节流）。
    """

    def __init__(self, scan: bool = True, scan_interval: float = 2.5):
        self.scan = scan
        self.scan_interval = scan_interval
        self._last_scan = 0.0
        self._scan_links: list[dict] = []
        self._iface: str | None = None

    # -- 当前连接 -------------------------------------------------------
    def current(self) -> list[dict]:
        out = _run(["netsh", "wlan", "show", "interfaces"])
        if not out.strip():
            return []
        info: dict[str, str] = {}
        for line in out.splitlines():
            k, v = _kv(line)
            if k:
                info[k] = v
        # 中文/英文系统字段兼容
        def pick(*names: str) -> str | None:
            for n in names:
                if n in info and info[n]:
                    return info[n]
            return None

        state = pick("状态", "State") or ""
        connected = ("已连接" in state) or state.lower().startswith("connected")
        if not connected:
            return []

        rssi = None
        r_raw = pick("Rssi", "RSSI", "rssi")
        if r_raw:
            m = re.search(r"-?\d+", r_raw)
            if m:
                rssi = float(m.group())
        if rssi is None:
            pct = pick("信号", "Signal")
            if pct:
                m = re.search(r"(\d+)", pct)
                if m:
                    # Windows 百分比 -> 近似 dBm
                    rssi = float(m.group()) / 2.0 - 100.0
        if rssi is None:
            return []

        bssid = pick("AP BSSID", "BSSID", "接入点 BSSID") or "current"
        ssid = pick("SSID") or "?"
        return [{"id": f"conn:{bssid}", "rssi": rssi, "ssid": ssid}]

    # -- 周边 AP 扫描（较慢，可选） ---------------------------------------
    def _scan(self) -> list[dict]:
        out = _run(["netsh", "wlan", "show", "networks", "mode=bssid"], timeout=15.0)
        links: list[dict] = []
        if not out.strip():
            return links
        cur_ssid = "?"
        cur_ap: dict | None = None
        for line in out.splitlines():
            k, v = _kv(line)
            if not k:
                continue
            ku = k.upper()
            if ku == "SSID" or ku.startswith("SSID "):
                cur_ssid = v
                cur_ap = None
            elif "BSSID" in ku:
                # "AP BSSID" 在接口输出出现；扫描输出里是 "BSSID N"
                cur_ap = {"id": f"ap:{v}", "rssi": None, "ssid": cur_ssid}
                links.append(cur_ap)
            elif cur_ap is not None and ku in ("RSSI",):
                m = re.search(r"-?\d+", v)
                if m:
                    cur_ap["rssi"] = float(m.group())
            elif cur_ap is not None and ku in ("信号", "SIGNAL"):
                m = re.search(r"(\d+)", v)
                if m:
                    # 扫描结果通常只有百分比
                    cur_ap["rssi"] = float(m.group()) / 2.0 - 100.0
        return [l for l in links if l["rssi"] is not None]

    def sample(self) -> list[dict]:
        links = self.current()
        if self.scan:
            now = time.time()
            if now - self._last_scan >= self.scan_interval:
                self._last_scan = now
                # 扫描主要用于「触发网卡驱动刷新 RSSI」：
                # 实测 AX211 只在扫描后更新接口 RSSI，而扫描列表里其它 BSSID
                # 的数值长时间不变，混进感知链路反而会稀释运动能量。
                self._scan_links = self._scan()
        return links

    @property
    def scan_links(self) -> list[dict]:
        """最近一次周边扫描得到的 AP 列表（供雷达界面显示点数）。"""
        return [dict(a) for a in self._scan_links]


class PingBackend:
    """通用回退：ping 默认网关，用 RTT（ms）的抖动代替 RSSI。"""

    def __init__(self):
        self.gateway = self._find_gateway()

    @staticmethod
    def _find_gateway() -> str | None:
        out = _run(["ipconfig"])
        for line in out.splitlines():
            if "默认网关" in line or "Default Gateway" in line:
                m = _IPV4.search(line)
                if m:
                    return m.group(1)
        out = _run(["route", "print", "0.0.0.0"])
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 3 and _IPV4.fullmatch(parts[2] or ""):
                return parts[2]
        return None

    def sample(self) -> list[dict]:
        if not self.gateway:
            return []
        out = _run(["ping", "-n", "1", "-w", "1000", self.gateway], timeout=4.0)
        m = re.search(r"(?:时间|time)\s*[=<]\s*(\d+)\s*ms", out, re.IGNORECASE)
        if not m:
            return []
        rtt = float(m.group(1))
        return [{"id": f"ping:{self.gateway}", "rssi": rtt, "ssid": None}]


class SimulatorBackend:
    """物理模拟器：无 WiFi 硬件也能预览整条链路与仪表盘。

    生成 1-2 条链路，随机出现「有人走动」事件（RSSI 高频起伏），
    其余时间只有缓慢漂移与小噪声。
    """

    def __init__(self, seed: int | None = None):
        self.rng = random.Random(seed)
        self.t0 = time.time()
        self.links = [
            {"id": "sim:AP-01", "base": -55.0, "ssid": "SimNet-2.4G"},
            {"id": "sim:AP-02", "base": -68.0, "ssid": "SimNet-5G"},
        ]
        # 周边 AP（扫描点）：雷达上「扫到几个就出现几个点」
        self._aps = [
            {"id": "ap:sim-01", "ssid": "SimNet-2.4G", "rssi": -55.0},
            {"id": "ap:sim-02", "ssid": "SimNet-5G", "rssi": -68.0},
            {"id": "ap:sim-03", "ssid": "Neighbor-A", "rssi": -74.0},
            {"id": "ap:sim-04", "ssid": "Neighbor-B", "rssi": -81.0},
            {"id": "ap:sim-05", "ssid": "Cafe-Guest", "rssi": -86.0},
            {"id": "ap:sim-06", "ssid": "Hidden-6", "rssi": -91.0},
        ]
        self._ap_base = [a["rssi"] for a in self._aps]
        self._hidden: str | None = None
        self._aps_next_toggle = self.t0 + self.rng.uniform(10, 18)
        self._phase = "idle"
        self._until = self.t0 + self.rng.uniform(4, 10)
        self._walk_amp = 0.0

    def _tick_aps(self, now: float, t: float) -> None:
        """周边 AP 信号小幅漂移；每隔十几秒随机隐藏/恢复一个弱 AP（模拟扫描漏检）。"""
        for i, ap in enumerate(self._aps):
            drift = 1.2 * math_sin(t / 17.0 + i * 1.7) + self.rng.gauss(0, 0.4)
            if self._phase == "motion":
                drift += 1.5 * math_sin(t * 1.9 + i)
            ap["rssi"] = round(max(-96.0, min(-35.0, self._ap_base[i] + drift)), 1)
        if now >= self._aps_next_toggle:
            self._aps_next_toggle = now + self.rng.uniform(10, 18)
            if self._hidden is None:
                self._hidden = self.rng.choice(self._aps[3:])["id"]
            else:
                self._hidden = None

    @property
    def scan_links(self) -> list[dict]:
        return [dict(a) for a in self._aps if a["id"] != self._hidden]

    def sample(self) -> list[dict]:
        now = time.time()
        t = now - self.t0
        # 事件调度
        if now >= self._until:
            if self._phase == "idle":
                if self.rng.random() < 0.75:
                    self._phase = "motion"
                    self._walk_amp = self.rng.uniform(2.2, 4.2)
                    self._until = now + self.rng.uniform(5, 12)
                else:
                    self._until = now + self.rng.uniform(4, 8)
            elif self._phase == "motion":
                self._phase = "idle"
                self._walk_amp = 0.0
                self._until = now + self.rng.uniform(8, 20)

        self._tick_aps(now, t)

        out = []
        for i, lk in enumerate(self.links):
            drift = 0.8 * math_sin(t / 23.0 + i)
            noise = self.rng.gauss(0, 0.28)
            wiggle = 0.0
            if self._phase == "motion":
                # 运动：多频正弦叠加 + 更强噪声，模拟多径扰动
                wiggle = self._walk_amp * (
                    0.6 * math_sin(t * 2.1 + i)
                    + 0.4 * math_sin(t * 3.7 + 1.3 * i)
                    + 0.25 * self.rng.gauss(0, 1)
                )
            out.append({
                "id": lk["id"],
                "ssid": lk["ssid"],
                "rssi": lk["base"] + drift + noise + wiggle,
            })
        return out


def math_sin(x: float) -> float:
    import math
    return math.sin(x)
