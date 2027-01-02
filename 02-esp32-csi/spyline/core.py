"""感知引擎：把采集后端、信号处理与状态机串起来，维护可对外提供的快照。"""
from __future__ import annotations

import threading
import time
from collections import deque

from . import dsp
from .dsp import (
    ACTIVE, EMPTY, MOTION, STILL,
    AnomalyDetector, LinkConfig, LinkPipeline, RoomState, Thresholds,
)


def _median(vals: list[float]) -> float:
    s = sorted(vals)
    n = len(s)
    if n == 0:
        return 0.0
    m = n // 2
    return s[m] if n % 2 else 0.5 * (s[m - 1] + s[m])


def mask_ssid(ssid: str | None) -> str | None:
    """对外快照 / 界面展示前脱敏 WiFi 名称：只保留前 2 个字符，其余用 *** 代替。

    真实 SSID 属于家庭环境信息，不应出现在截图、公众号文章或接口返回里；
    内部逻辑只用链路 id，不使用 SSID，因此脱敏不影响检测。
    """
    if ssid is None:
        return None
    s = str(ssid)
    if s == "" or s == "?":
        return s
    return (s[:1] if len(s) <= 2 else s[:2]) + "***"


class Engine:
    # 灵敏度：>1 更敏感（判定阈值按比例调低），1.0 为原标准档
    SENS_MIN = 0.5
    SENS_MAX = 3.0
    SENS_DEFAULT = 1.2
    # 穿越冷却：一次计入后，这段时间内再进 MOTION/ACTIVE 不重复计数（默认 10 秒）
    CROSSING_COOLDOWN = 10.0

    def __init__(self, calibrate_secs: float = 30.0, history_len: int = 900,
                 sensitivity: float = SENS_DEFAULT,
                 crossing_cooldown: float = CROSSING_COOLDOWN):
        self.calibrate_secs = float(calibrate_secs)
        self.sensitivity = max(self.SENS_MIN, min(self.SENS_MAX, float(sensitivity)))
        self.crossing_cooldown = max(0.0, float(crossing_cooldown))
        self.thresholds = Thresholds()
        self.state = RoomState()
        self.anomaly = AnomalyDetector(z=self.thresholds.anomaly_z)
        self.pipelines: dict[str, LinkPipeline] = {}
        self.link_meta: dict[str, dict] = {}
        self.history: deque[dict] = deque(maxlen=history_len)
        self.calib: dict = {"active": True, "start": None, "values": [], "done_at": None}
        self.lock = threading.Lock()
        self._hour_slots: dict[int, list[float]] = {}  # slot -> [occupied_secs, total_secs]
        self._last_sample_t: float | None = None
        self._last_calib_energy: float | None = None
        self._last_state_t: float | None = None
        self._link_baseline: dict[str, float] = {}
        # 后端直接给出的运动能量（CSI 形状变化能量等）：有则优先用，没有就退回流水线从标量算
        self._link_energy: dict[str, float] = {}
        # 激光警戒线：每次从“无运动”进入 MOTION/ACTIVE 记一次“穿越”。
        # crossings 只保留最近 200 条供界面展示；今日计数单独累加，不受这个上限截断。
        self.crossings: deque[dict] = deque(maxlen=200)
        self._last_cross_t: float | None = None   # 上一次计入穿越的时间（冷却基准）
        self._cross_day: str = ""                 # 今日计数所属日期（本地时间 YYYY-MM-DD）
        self._today_crossings: int = 0
        self.on_crossing = None  # 可选回调 on_crossing(ev: dict)，用于微信推送

    # -- 校准 -----------------------------------------------------------
    def start_calibration(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self.lock:
            self.calib = {"active": True, "start": now, "values": [], "done_at": None}
            self._last_calib_energy = None
            self._last_state_t = now
            # 清空历史能量，避免校准前数据污染
            self.history.clear()
            for p in self.pipelines.values():
                p._raw.clear()
                p._filtered.clear()
                p.last_energy = 0.0
            self.state = RoomState(state=EMPTY, state_since=now, _last_motion=now)

    def _finish_calibration(self, now: float) -> None:
        vals = [v for v in self.calib["values"] if v > 0]
        if len(vals) >= 5:
            vals.sort()
            # 用 25 分位而非中位数：RSSI 整数化、刷新慢时，校准期偶尔的 1 dB 跳变
            # 会把中位数抬高，导致阈值过钝。
            base = vals[int(len(vals) * 0.25)]
            p90 = vals[int(len(vals) * 0.9)]
            self.calib["baseline"] = base
            self.calib["p90"] = p90
        else:
            # 纯 RSSI 在安静期常被量化成完全相同的整数（能量恒为 0），
            # 此时取一个合理的小基线兜底，而不是沿用偏高的默认阈值。
            base = 0.28
            p90 = 0.5
            self.calib["baseline"] = base
            self.calib["p90"] = p90
        # 阈值：
        # - 低端下限 0.8：1 dB 量化 + 慢刷新在安静时的能量底噪约 0.4–0.6，
        #   低于它会产生持续误报；
        # - 退出阈取 0.66 倍进入阈：太低会卡在 MOTION 出不来（慢刷新时能量衰减很慢）；
        # - 高端封顶：粗量化 RSSI 单步只有 1–2 dB，阈值过高会永不触发；
        # - 灵敏度：smoothed 阈值再整体除以 sensitivity（默认 1.2 → 0.8→0.67、1.8→1.50），
        #   下限保护防止调得太高后阈值低到噪声里。
        sens = self.sensitivity
        motion_enter = min(1.25, max(0.8, base * 2.2)) / sens
        active_enter = min(2.8, max(1.8, base * 4.5)) / sens
        motion_enter = max(0.25, motion_enter)
        active_enter = max(motion_enter * 1.8, active_enter)
        self.thresholds = Thresholds(
            motion_enter=motion_enter,
            motion_exit=motion_enter * 0.66,
            active_enter=active_enter,
            active_exit=active_enter * 0.66,
            anomaly_z=max(self.thresholds.anomaly_z, 5.0),
            empty_after=self.thresholds.empty_after,
        )
        self.anomaly.z = self.thresholds.anomaly_z
        self.calib["active"] = False
        self.calib["done_at"] = now
        self.calib["values"] = []  # 释放

    # -- 主循环单步 ------------------------------------------------------
    def step(self, links: list[dict], now: float | None = None) -> str:
        now = time.time() if now is None else now
        with self.lock:
            # 未见过的链路才建流水线；长期消失的链路保留（重连后接着用）
            alive = set()
            for lk in links:
                lid = lk["id"]
                alive.add(lid)
                self.link_meta[lid] = {"ssid": lk.get("ssid")}
                if lid not in self.pipelines:
                    self.pipelines[lid] = LinkPipeline(lid, LinkConfig())
                p = self.pipelines[lid]
                p.push(float(lk["rssi"]))
                e_ext = lk.get("energy")
                if isinstance(e_ext, (int, float)) and not isinstance(e_ext, bool):
                    self._link_energy[lid] = max(0.0, float(e_ext))
                else:
                    self._link_energy.pop(lid, None)
            for lid in list(self._link_energy):
                if lid not in alive:
                    del self._link_energy[lid]

            # 融合：各链路能量按「安静程度」加权，越安静的链路权重越高
            energies = []
            for lid in alive:
                p = self.pipelines.get(lid)
                if p is None or p.samples < 2:
                    continue
                energies.append((lid, self._link_energy.get(lid, p.last_energy)))
            if energies:
                weights = []
                for lid, e in energies:
                    w = 1.0 / (0.25 + self._link_baseline.get(lid, 0.5))
                    weights.append(w)
                total_w = sum(weights)
                energy = sum(e * w for (_, e), w in zip(energies, weights)) / total_w
            else:
                energy = 0.0

            in_calib = self.calib["active"]
            if in_calib:
                if self.calib["start"] is None:
                    self.calib["start"] = now
                self.calib["values"].append(energy)
                # 用校准期间的能量水平作为链路基线，供后续融合权重使用
                for lid, e in energies:
                    b = self._link_baseline.get(lid)
                    self._link_baseline[lid] = e if b is None else 0.8 * b + 0.2 * e
                if now - self.calib["start"] >= self.calibrate_secs:
                    self._finish_calibration(now)
                    in_calib = False

            if not in_calib:
                prev_state = self.state.state
                state = self.state.update(energy, now, self.thresholds)
                self.anomaly.push(energy, now, self.thresholds.anomaly_z)
                # 穿越判定：从“无运动”进入 MOTION/ACTIVE 记为一次有人穿过激光线；
                # 冷却时间内的重复进入不计数（避免能量在阈值附近抖动被反复计成多次）。
                if (prev_state not in (MOTION, ACTIVE) and state in (MOTION, ACTIVE)
                        and (self._last_cross_t is None
                             or now - self._last_cross_t >= self.crossing_cooldown)):
                    ev = {"t": round(now, 3), "state": state, "energy": round(energy, 2)}
                    self._last_cross_t = now
                    self.crossings.append(ev)
                    day = time.strftime("%Y-%m-%d", time.localtime(now))
                    if day != self._cross_day:
                        self._cross_day = day
                        self._today_crossings = 0
                    self._today_crossings += 1
                    cb = self.on_crossing
                    if cb is not None:
                        try:
                            cb(dict(ev))
                        except Exception:
                            pass

                # 24h 占用统计（按小时槽累加秒数）
                slot = int(now // 3600)
                dt = 0.0 if self._last_sample_t is None else min(now - self._last_sample_t, 5.0)
                self._last_sample_t = now
                occ = self._hour_slots.setdefault(slot, [0.0, 0.0])
                occ[1] += dt
                if state in (STILL, MOTION, ACTIVE):
                    occ[0] += dt
                # 只保留最近 25 个小时槽
                for k in list(self._hour_slots):
                    if k < slot - 25:
                        del self._hour_slots[k]
            else:
                state = EMPTY
                self._last_sample_t = now

            # 历史序列（用于曲线）：记录融合能量与最强链路的 RSSI
            rssi_main = None
            if links:
                rssi_main = max(l["rssi"] for l in links)
            self.history.append({
                "t": now,
                "e": round(energy, 3),
                "r": round(rssi_main, 1) if rssi_main is not None else None,
                "s": state,
            })
            return state

    # -- 对外快照 --------------------------------------------------------
    def _targets_locked(self) -> list[dict]:
        """当前检测到的活动目标（即“人”的活动源），供仪表盘雷达画点。

        现有后端只有一条连接链路、不含方向/距离信息，因此最多给出 1 个活动目标，
        bearing/dist 恒为 None（前端画在盘心附近，仅示意“有活动”，不代表真实方位）。
        """
        if self.calib["active"] or self.state.state not in (MOTION, ACTIVE):
            return []
        best_id, best_e = None, -1.0
        for lid, p in self.pipelines.items():
            e = self._link_energy.get(lid, p.last_energy)
            if p.samples >= 2 and e > best_e:
                best_id, best_e = lid, e
        if best_id is None or best_e < self.thresholds.motion_exit:
            return []
        return [{
            "id": "t:" + best_id,
            "level": self.state.state,
            "energy": round(best_e, 2),
            "bearing": None,   # 单链路 RSSI 无方向信息
            "dist": None,      # 无距离信息
            "since": self.state.state_since,
        }]

    def snapshot(self) -> dict:
        with self.lock:
            now = time.time()
            calib_progress = 0.0
            if self.calib["active"] and self.calib["start"] is not None:
                calib_progress = min(1.0, (now - self.calib["start"]) / max(self.calibrate_secs, 0.1))
            links_out = []
            for lid, p in self.pipelines.items():
                links_out.append({
                    "id": lid,
                    "ssid": mask_ssid(self.link_meta.get(lid, {}).get("ssid")),
                    "rssi": round(p.last_value, 1) if p.last_value is not None else None,
                    "energy": round(self._link_energy.get(lid, p.last_energy), 2),
                    "samples": p.samples,
                    "outliers": p.outliers,
                })
            links_out.sort(key=lambda x: -(x["rssi"] if x["rssi"] is not None else -999))

            # 24 小时占用：按当前小时对齐到 24 个槽位
            cur_slot = int(now // 3600)
            occ24 = []
            for i in range(23, -1, -1):
                slot = cur_slot - i
                rec = self._hour_slots.get(slot)
                occ24.append(round(rec[0] / rec[1], 3) if rec and rec[1] > 0 else None)

            return {
                "now": now,
                "state": self.state.state,
                "state_since": self.state.state_since,
                "calibrating": self.calib["active"],
                "calib_progress": round(calib_progress, 3),
                "calib_baseline": self.calib.get("baseline"),
                "sensitivity": round(self.sensitivity, 2),
                "energy": round(self.history[-1]["e"], 3) if self.history else 0.0,
                "thresholds": {
                    "motion_enter": round(self.thresholds.motion_enter, 2),
                    "motion_exit": round(self.thresholds.motion_exit, 2),
                    "active_enter": round(self.thresholds.active_enter, 2),
                    "active_exit": round(self.thresholds.active_exit, 2),
                    "empty_after": self.thresholds.empty_after,
                },
                "links": links_out,
                "history": list(self.history)[-600:],
                "occupancy": occ24,
                "events": self.state.events[-30:],
                "alarms": self.anomaly.alarms[-10:],
                "targets": self._targets_locked(),
                "last_motion_at": round(self.state._last_motion, 3) if self.state._last_motion else None,
                "crossings": list(self.crossings)[-30:],
                # 今日计数：独立累加（deque 只展示最近 200 条，不能拿它统计）；
                # 跨天后若还没有新穿越，返回 0。日期口径跟最近一次样本时间走
                # （真实运行等于当前时间；自测里是注入的模拟时间）。
                "crossings_today": (self._today_crossings
                                    if time.strftime(
                                        "%Y-%m-%d",
                                        time.localtime(self.history[-1]["t"] if self.history else now),
                                    ) == self._cross_day
                                    else 0),
                "crossing_cooldown": self.crossing_cooldown,
                "last_crossing_at": self.crossings[-1]["t"] if self.crossings else None,
            }
