"""信号处理与状态判定。

链路模型：对每条 WiFi 链路（一个 AP 与接收端之间）周期性采样 RSSI(dBm)，
从中提取「运动能量」，再融合成房间分数，经滞回状态机得到房间状态。

所有算法只依赖标准库，便于单测与移植。
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field

# 房间状态
EMPTY = "EMPTY"
STILL = "STILL"
MOTION = "MOTION"
ACTIVE = "ACTIVE"


def _median(vals: list[float]) -> float:
    s = sorted(vals)
    n = len(s)
    if n == 0:
        return 0.0
    m = n // 2
    return s[m] if n % 2 else 0.5 * (s[m - 1] + s[m])


def _mad(vals: list[float], med: float | None = None) -> float:
    if med is None:
        med = _median(vals)
    if not vals:
        return 0.0
    return _median([abs(v - med) for v in vals])


@dataclass
class LinkConfig:
    raw_window: int = 5        # Hampel 滤波窗口（样本数）
    detrend_window: int = 12   # 去趋势滑动均值窗口
    energy_window: int = 5     # 运动能量 RMS 窗口
    hampel_k: float = 3.0      # Hampel 阈值（MAD 倍数）


class LinkPipeline:
    """单条链路的信号处理流水线：Hampel -> 去趋势 -> 窗口 RMS。"""

    def __init__(self, link_id: str, cfg: LinkConfig | None = None):
        self.link_id = link_id
        self.cfg = cfg or LinkConfig()
        self._raw: deque[float] = deque(maxlen=max(self.cfg.detrend_window * 4, 60))
        self._filtered: deque[float] = deque(maxlen=max(self.cfg.detrend_window * 4, 60))
        self.last_value: float | None = None
        self.last_energy: float = 0.0
        self._hampel_replaced: int = 0
        self._total: int = 0

    # -- 单步处理 -------------------------------------------------------
    def push(self, value: float) -> float:
        """送入一个新样本，返回当前运动能量（dB RMS）。"""
        self._total += 1
        self._raw.append(float(value))

        # 1) Hampel 去脉冲：以最近 raw_window 个原始样本的中位数为基准
        win = list(self._raw)[-self.cfg.raw_window:]
        med = _median(win)
        mad = _mad(win, med)
        sigma = 1.4826 * mad
        filt = float(value)
        if sigma > 1e-9 and abs(filt - med) > self.cfg.hampel_k * sigma:
            filt = med
            self._hampel_replaced += 1
        self._filtered.append(filt)

        # 2) 去趋势：减去滑动均值
        det = list(self._filtered)[-self.cfg.detrend_window:]
        baseline = sum(det) / len(det)
        residual = [x - baseline for x in det]

        # 3) 运动能量：最近 energy_window 个残差的 RMS
        recent = residual[-self.cfg.energy_window:]
        energy = math.sqrt(sum(r * r for r in recent) / len(recent)) if recent else 0.0

        self.last_value = filt
        self.last_energy = energy
        return energy

    @property
    def outliers(self) -> int:
        return self._hampel_replaced

    @property
    def samples(self) -> int:
        return self._total


@dataclass
class Thresholds:
    motion_enter: float = 0.8   # 进入 MOTION 的能量阈值
    motion_exit: float = 0.53   # 退出 MOTION 的阈值（滞回）
    active_enter: float = 1.8   # 进入 ACTIVE 的阈值
    active_exit: float = 1.19   # 退出 ACTIVE 的阈值（滞回）
    anomaly_z: float = 6.0      # 异常报警 z 分数
    empty_after: float = 60.0   # 无运动持续多少秒后判 EMPTY（否则 STILL）


@dataclass
class RoomState:
    state: str = EMPTY
    state_since: float = 0.0
    _cand: str | None = None
    _cand_n: int = 0
    _cand_need: int = 1
    _last_motion: float = 0.0
    _anom_streak: int = 0
    _anom_until: float = 0.0
    events: list = field(default_factory=list)

    def _set(self, new: str, now: float) -> None:
        if new != self.state:
            self.events.append({"t": now, "from": self.state, "to": new})
            if len(self.events) > 200:
                del self.events[:-200]
            self.state = new
            self.state_since = now

    def update(self, energy: float, now: float, th: Thresholds) -> str:
        # 候选状态与所需连续样本数
        if energy >= th.active_enter:
            cand, need = ACTIVE, 2
        elif energy >= th.motion_enter:
            cand, need = MOTION, 2
        elif self.state in (MOTION, ACTIVE):
            # 能量回落：需要更连续的低值才降级，避免抖动
            if energy <= th.motion_exit:
                cand, need = STILL, 4
            else:
                cand, need = self.state, 1
        else:
            cand, need = self.state, 1

        # STILL / EMPTY 之间按「最近一次运动」的时间距离区分
        if cand == STILL and energy <= th.motion_exit:
            cand = STILL if (now - self._last_motion) < th.empty_after else EMPTY

        if cand == self.state:
            self._cand, self._cand_n = None, 0
        else:
            if cand == self._cand:
                self._cand_n += 1
            else:
                self._cand, self._cand_n = cand, 1
            if self._cand_n >= need:
                self._set(cand, now)
                self._cand, self._cand_n = None, 0

        if self.state in (MOTION, ACTIVE):
            self._last_motion = now
        # 静默超时：从 MOTION/ACTIVE 一直没再动，最终也回 EMPTY
        if self.state in (STILL, MOTION, ACTIVE) and (now - self._last_motion) >= th.empty_after:
            if self.state != STILL:
                self._set(STILL, now)
            else:
                self._set(EMPTY, now)

        return self.state


class AnomalyDetector:
    """对运动能量做稳健 z 分数异常检测（防抖 + 冷却）。"""

    def __init__(self, window: int = 300, z: float = 6.0, debounce: int = 3, cooldown: float = 30.0):
        self.hist: deque[float] = deque(maxlen=window)
        self.z = z
        self.debounce = debounce
        self.cooldown = cooldown
        self._streak = 0
        self._until = 0.0
        self.alarms: list = []

    def push(self, energy: float, now: float, z: float | None = None) -> bool:
        thr_z = self.z if z is None else z
        self.hist.append(energy)
        if len(self.hist) < 20:
            return False
        med = _median(list(self.hist))
        mad = _mad(list(self.hist), med)
        robust_sigma = 1.4826 * mad
        score = 0.0 if robust_sigma < 1e-9 else (energy - med) / robust_sigma
        if score > thr_z:
            self._streak += 1
        else:
            self._streak = 0
        if self._streak >= self.debounce and now >= self._until:
            self._until = now + self.cooldown
            self._streak = 0
            self.alarms.append({"t": now, "z": round(score, 2), "energy": round(energy, 2)})
            if len(self.alarms) > 50:
                del self.alarms[:-50]
            return True
        return False
