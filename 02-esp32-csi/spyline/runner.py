"""采样循环：定时向后端取样本并喂给引擎。"""
from __future__ import annotations

import threading
import time
import traceback

from .core import Engine
from .dsp import EMPTY


class Runner:
    def __init__(self, backend, engine: Engine, interval: float = 1.0):
        self.backend = backend
        self.engine = engine
        self.interval = float(interval)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_error: str | None = None
        self.last_sample_at: float | None = None
        self.no_link_since: float | None = None
        self.scan_supported = hasattr(backend, "scan_links")
        self.scan_aps: list[dict] = []
        self.scan_at: float | None = None
        self._last_vals: dict[str, float] = {}
        self._changed_at: dict[str, float] = {}

    @property
    def stale_seconds(self) -> float | None:
        """主链路 RSSI 距离上次变化过了多少秒（判断驱动是否在刷新）。"""
        if not self._changed_at:
            return None
        return round(time.time() - max(self._changed_at.values()), 1)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="wifi-sense-runner", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)

    def _loop(self) -> None:
        while not self._stop.is_set():
            t0 = time.time()
            try:
                links = self.backend.sample()
                if links:
                    self.no_link_since = None
                    self.last_sample_at = t0
                    for lk in links:
                        lid, val = lk["id"], float(lk["rssi"])
                        if lid not in self._last_vals or abs(self._last_vals[lid] - val) >= 0.4:
                            self._last_vals[lid] = val
                            self._changed_at[lid] = t0
                else:
                    self.no_link_since = self.no_link_since or t0
                if self.scan_supported:
                    aps = getattr(self.backend, "scan_links", None)
                    if aps is not None:
                        self.scan_aps = aps
                        self.scan_at = t0
                self.engine.step(links, t0)
                self.last_error = None
            except Exception:
                self.last_error = traceback.format_exc(limit=3)
            # 固定节拍
            dt = self.interval - (time.time() - t0)
            if dt > 0:
                self._stop.wait(dt)
