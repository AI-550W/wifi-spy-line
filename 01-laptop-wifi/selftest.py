"""自测：不依赖 WiFi 硬件也能验证 DSP / 状态机 / 穿越判定 / 通知 / 后端解析。

用法：python selftest.py
"""
from __future__ import annotations

import json
import math
import random
import sys
import traceback

from spyline import dsp
from spyline.collector import SimulatorBackend, WindowsWifiBackend
from spyline.core import Engine, mask_ssid


def test_hampel_and_energy():
    p = dsp.LinkPipeline("t")
    # 稳定链路：能量应保持低位
    for _ in range(40):
        e = p.push(-55 + random.gauss(0, 0.25))
    assert e < 1.0, f"steady energy too high: {e}"
    # 注入尖峰：不应把能量抬得太高（Hampel 会削掉）
    peak = p.push(-40.0)
    assert peak < 3.0, f"spike not suppressed: {peak}"
    # 连续摆动：能量应显著上升
    for i in range(20):
        e = p.push(-55 + 3.0 * math.sin(i * 1.3))
    assert e > 1.2, f"motion energy too low: {e}"
    print(f"[ok] Hampel/能量: steady<1, 摆动={e:.2f}")


def test_state_machine():
    eng = Engine(calibrate_secs=10)
    eng.start_calibration(now=0.0)
    rng = random.Random(1)
    now = 0.0
    seen = []

    def feed(rssi, secs, step=1.0):
        nonlocal now
        t = 0.0
        while t < secs:
            now += step
            t += step
            s = eng.step([{"id": "sim:AP", "rssi": rssi(t), "ssid": "x"}], now=now)
            seen.append((now, s))

    # 0-11s 校准（静止）
    feed(lambda t: -55 + rng.gauss(0, 0.25), 11)
    # 11-18s 走动（大摆动）
    feed(lambda t: -55 + 3.0 * math.sin(t * 2.4) + rng.gauss(0, 0.3), 7)
    # 18-25s 安静（短暂）
    feed(lambda t: -55 + rng.gauss(0, 0.25), 7)
    # 25-95s 长时间安静 -> 应回到 EMPTY
    feed(lambda t: -55 + rng.gauss(0, 0.25), 70)

    states = [s for _, s in seen]
    assert "MOTION" in states or "ACTIVE" in states, f"未检出运动: {set(states)}"
    tail = states[-10:]
    assert all(s in ("EMPTY", "STILL") for s in tail), f"尾段未回落: {tail}"
    assert "EMPTY" in tail, f"长期安静未回到 EMPTY: {tail}"
    print(f"[ok] 状态机: 序列含 MOTION/ACTIVE，尾段={tail[-1]}，阈值 motion={eng.thresholds.motion_enter:.2f} active={eng.thresholds.active_enter:.2f}")


def test_crossings():
    """穿越 = 从无运动进入 MOTION/ACTIVE：一次走动记 1 次，回调触发，安静后再走再记 1 次。"""
    eng = Engine(calibrate_secs=5)
    eng.start_calibration(now=0.0)
    fired: list[dict] = []
    eng.on_crossing = lambda ev: fired.append(ev)
    rng = random.Random(7)
    now = 0.0

    def feed(rssi, secs, step=1.0):
        nonlocal now
        t = 0.0
        while t < secs:
            now += step
            t += step
            eng.step([{"id": "sim:AP", "rssi": rssi(t), "ssid": "x"}], now=now)

    # 校准 + 安静：0 次穿越
    feed(lambda t: -55 + rng.gauss(0, 0.25), 8)
    s0 = eng.snapshot()
    assert s0["crossings"] == [] and s0["crossings_today"] == 0 and s0["last_crossing_at"] is None, s0["crossings"]

    # 第一趟走动：+1 次，回调触发，带能量与时间
    feed(lambda t: -55 + 3.0 * math.sin(t * 2.4) + rng.gauss(0, 0.3), 8)
    s1 = eng.snapshot()
    assert s1["state"] in ("MOTION", "ACTIVE"), s1["state"]
    assert s1["crossings_today"] == 1, f"应记 1 次穿越: {s1['crossings']}"
    assert len(fired) == 1 and fired[0]["state"] in ("MOTION", "ACTIVE"), fired
    assert fired[0]["energy"] > 0.5, fired
    assert s1["last_crossing_at"] == round(fired[0]["t"], 3), (s1["last_crossing_at"], fired)

    # 长时间安静：回无人，但历史穿越仍保留
    feed(lambda t: -55 + rng.gauss(0, 0.25), 80)
    s2 = eng.snapshot()
    assert s2["state"] == "EMPTY" and len(s2["crossings"]) == 1, (s2["state"], s2["crossings"])

    # 第二趟走动：再 +1 次
    feed(lambda t: -55 + 3.0 * math.sin(t * 2.4) + rng.gauss(0, 0.3), 8)
    s3 = eng.snapshot()
    assert s3["crossings_today"] == 2 and len(fired) == 2, (s3["crossings_today"], fired)
    print(f"[ok] 穿越: 安静=0 → 走动=1 次(e={fired[0]['energy']}) → 安静保留 → 再走=2 次")


def test_mask_ssid():
    """对外快照里的 WiFi 名称必须脱敏，防止真实 SSID 出现在截图 / 接口 / 文章里。"""
    assert mask_ssid("AI_WIFI") == "AI***"
    assert mask_ssid("ab") == "a***" and mask_ssid("") == "" and mask_ssid(None) is None and mask_ssid("?") == "?"
    eng = Engine(calibrate_secs=3)
    eng.start_calibration(now=0.0)
    for i in range(6):
        eng.step([{"id": "conn:3c:ff:d8:c1:3e:04", "rssi": -50.0 - (i % 2), "ssid": "HomeSecretWiFi"}], now=float(i))
    s = eng.snapshot()
    assert s["links"] and s["links"][0]["ssid"] == "Ho***", s["links"]
    print("[ok] SSID 脱敏: 快照只给 前2位+***")


def test_sensitivity():
    """灵敏度 >1 时阈值按比例降低；默认 1.2 比标准档 1.0 更敏感，且受下限保护。"""
    def th(sens):
        e = Engine(calibrate_secs=1, sensitivity=sens)
        e.start_calibration(now=0.0)
        for i in range(4):   # 恒定 RSSI → 能量恒 0，走兜底基线 0.28
            e.step([{"id": "conn:AP", "rssi": -55.0, "ssid": "x"}], now=float(i + 1))
        return e.thresholds, e.snapshot()

    t_std, _ = th(1.0)
    t_def, s_def = th(Engine.SENS_DEFAULT)
    t_hi, _ = th(3.0)
    assert abs(t_std.motion_enter - 0.8) < 1e-6, t_std
    assert abs(t_def.motion_enter - 0.8 / 1.2) < 1e-6, t_def
    assert t_def.motion_enter < t_std.motion_enter and t_def.active_enter < t_std.active_enter, (t_std, t_def)
    assert t_hi.motion_enter >= 0.25 and t_hi.active_enter >= t_hi.motion_enter * 1.8 - 1e-9, t_hi
    assert s_def["sensitivity"] == 1.2, s_def["sensitivity"]
    print(f"[ok] 灵敏度: 标准 motion={t_std.motion_enter:.2f} active={t_std.active_enter:.2f} → "
          f"默认×1.2 motion={t_def.motion_enter:.2f} active={t_def.active_enter:.2f}")


def test_windows_backend():
    if sys.platform != "win32":
        print("[skip] 非 Windows")
        return
    b = WindowsWifiBackend()
    links = b.sample()
    avail = b.current()
    assert avail == [] or links, "current() 有值但 sample() 为空"
    if links:
        lk = links[0]
        assert -110 <= lk["rssi"] <= -10, f"RSSI 异常: {lk}"
        print(f"[ok] Windows 后端: {lk['id']} ssid={mask_ssid(lk['ssid'])} rssi={lk['rssi']}dBm")
    else:
        print("[warn] Windows 后端当前未取到 WiFi 连接（未连 WiFi？）")


def test_simulator_backend():
    b = SimulatorBackend(seed=42)
    vals = [b.sample()[0]["rssi"] for _ in range(10)]
    assert all(-95 < v < -30 for v in vals), vals
    print(f"[ok] 模拟器后端起值: {vals[0]:.1f}..{vals[-1]:.1f}")


if __name__ == "__main__":
    ok = True
    for fn in (test_hampel_and_energy, test_state_machine, test_crossings,
               test_mask_ssid, test_sensitivity, test_simulator_backend, test_windows_backend):
        try:
            fn()
        except Exception:
            ok = False
            print(f"[FAIL] {fn.__name__}")
            traceback.print_exc()
    print("ALL PASS" if ok else "SOME FAILED")
    sys.exit(0 if ok else 1)
