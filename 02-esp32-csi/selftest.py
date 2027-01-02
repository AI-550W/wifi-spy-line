"""自测：不依赖硬件也能验证 CSI 帧解析 / 能量 / 状态机 / 穿越判定。

用法：python selftest.py
"""
from __future__ import annotations

import json
import math
import random
import socket
import sys
import time
import traceback

from spyline import dsp
from spyline.csi import CsiSimulatorBackend, UdpCsiBackend
from spyline.core import Engine, mask_ssid


def test_hampel_and_energy():
    p = dsp.LinkPipeline("t")
    for _ in range(40):
        e = p.push(-50 + random.gauss(0, 0.25))
    assert e < 1.0, f"steady energy too high: {e}"
    peak = p.push(-35.0)
    assert peak < 3.0, f"spike not suppressed: {peak}"
    for i in range(20):
        e = p.push(-50 + 3.0 * math.sin(i * 1.3))
    assert e > 1.2, f"motion energy too low: {e}"
    print(f"[ok] Hampel/能量: steady<1, 摆动={e:.2f}")


def test_csi_simulator():
    b = CsiSimulatorBackend(seed=5)
    vals = []
    for _ in range(30):
        ls = b.sample()
        assert ls and ls[0]["id"] == "csi:esp32-s3", ls
        vals.append(ls[0]["rssi"])
    assert all(-90 < v < -20 for v in vals), vals
    print(f"[ok] CSI 模拟源: 30 帧取值 {vals[0]:.1f}..{vals[-1]:.1f}（id=csi:esp32-s3）")


def test_mask_ssid():
    """对外快照里的 WiFi 名称必须脱敏，防止真实 SSID 出现在截图 / 接口 / 文章里。"""
    assert mask_ssid("AI_WIFI") == "AI***"
    assert mask_ssid("ab") == "a***" and mask_ssid("") == "" and mask_ssid(None) is None and mask_ssid("?") == "?"
    eng = Engine(calibrate_secs=2)
    eng.start_calibration(now=0.0)
    for i in range(8):
        eng.step([{"id": "csi:esp32-s3", "rssi": -50.0 - (i % 2), "ssid": "HomeSecretWiFi"}], now=i * 0.2)
    s = eng.snapshot()
    assert s["links"] and s["links"][0]["ssid"] == "Ho***", s["links"]
    print("[ok] SSID 脱敏: 快照只给 前2位+***")


def test_udp_parse_and_receive():
    # 帧解析：rssi / amp / 非法包
    b = UdpCsiBackend(port=0)
    assert b.parse(b'{"seq":1,"rssi":-48.5}') == -48.5
    assert abs(b.parse(b'{"amp":[10,10,10,10]}') - 20.0) < 1e-6
    # ESP32-S3 HT 帧 128 值 = 前 64（L-LTF，稳定）+ 后 64（HT-LTF，随接收增益档位跳变）：
    # 标量只认前 64 个，且优先于 rssi 字段（旧固件的 rssi 是全 128 的均值，会台阶式误报）
    amp128 = [10.0] * 64 + [100.0] * 64
    v = b.parse(json.dumps({"seq": 1, "rssi": 35.0, "amp": amp128}).encode())
    assert abs(v - 20.0) < 1e-6, v
    assert b.parse(b"not json") is None
    assert b.parse(b'{"foo":1}') is None

    # 真实 UDP 收包：找一个空闲端口
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    rx = UdpCsiBackend(host="127.0.0.1", port=port)
    rx.start()
    time.sleep(0.3)
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    for i in range(5):
        tx.sendto(json.dumps({"seq": i, "rssi": -47.0 - i}).encode(), ("127.0.0.1", port))
        time.sleep(0.03)
    tx.close()
    time.sleep(0.4)
    rx.stop()
    assert rx.packet_count == 5, f"收包数不对: {rx.packet_count} err={rx.last_error}"
    links = rx.sample()
    assert links and links[0]["rssi"] == -49.0, links
    print(f"[ok] UDP 收包: 5 帧全部收到，窗口内多帧取中位数 {links[0]['rssi']}（-47..-51 的中位）")


def test_csi_shape_energy():
    """CSI 形状变化能量：形状不变→0；形状变（有人走过）→大；坏帧/非 HT 帧丢弃；
    引擎优先用后端给的 energy（标量不动也能报警）。"""
    from spyline.csi import csi_shape_distance, csi_shape_vector
    from spyline.core import Engine

    def amp_of(ripple):
        """128 个槽：前 64（1..26 / 38..63 是 52 个有效子载波），后 64 填常数（不参与）。"""
        a = [0.0] * 128
        for k, i in enumerate(list(range(1, 27)) + list(range(38, 64))):
            a[i] = 10.0 * (1.0 + ripple * math.sin(k * 0.35))
        for i in range(64, 128):
            a[i] = 10.0
        return a

    v0 = csi_shape_vector(amp_of(0.2))
    assert v0 is not None and len(v0) == 52, v0
    assert abs(sum(v0)) < 1e-6, sum(v0)                 # 已减去帧均值（去掉整体增益）
    assert csi_shape_vector(amp_of(0.2)[:64]) is None   # 非 HT 帧（64 个值）不参与
    bad = amp_of(0.2)
    bad[10] = 0.0
    assert csi_shape_vector(bad) is None                # 死子载波 → 坏帧丢弃
    v1 = csi_shape_vector(amp_of(0.9))
    d_change = csi_shape_distance(v0, v1)
    assert d_change > 0.5, d_change

    # 真实 UDP：第一拍无能量；第二拍形状变 → 能量大；形状稳定后回落
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    rx = UdpCsiBackend(host="127.0.0.1", port=port)
    rx.start()
    time.sleep(0.2)
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def burst(ripple, n=6):
        raw = json.dumps({"seq": 1, "rssi": 21.0, "amp": amp_of(ripple)}).encode()
        for _ in range(n):
            tx.sendto(raw, ("127.0.0.1", port))
        time.sleep(0.15)

    try:
        burst(0.2)
        l0 = rx.sample()[0]
        assert "energy" not in l0, l0                   # 第一拍没有上一拍可比
        burst(0.9)
        l1 = rx.sample()[0]
        assert l1["energy"] > 0.6, l1
        burst(0.9)
        rx.sample()
        burst(0.9)
        l3 = rx.sample()[0]
        assert l3["energy"] < 0.3, l3                   # 形状稳定 2 拍后回落
    finally:
        tx.close()
        rx.stop()

    # 引擎优先用后端给的 energy：标量恒定 21.0，静置 0.2 → EMPTY；抬到 2.0 → 报警并计穿越
    eng = Engine(calibrate_secs=2)
    eng.start_calibration(now=0.0)
    now = 0.0
    for _ in range(30):
        now += 0.2
        eng.step([{"id": "csi:esp32-s3", "ssid": "x", "rssi": 21.0, "energy": 0.2}], now=now)
    s0 = eng.snapshot()
    assert s0["state"] == "EMPTY" and s0["crossings_today"] == 0, (s0["state"], s0["crossings_today"])
    for _ in range(5):
        now += 0.2
        eng.step([{"id": "csi:esp32-s3", "ssid": "x", "rssi": 21.0, "energy": 2.0}], now=now)
    s1 = eng.snapshot()
    assert s1["state"] in ("MOTION", "ACTIVE"), s1["state"]
    assert s1["crossings_today"] == 1, s1["crossings_today"]
    print(f"[ok] CSI 形状能量: 形状变化 {d_change:.2f} dB；静置 energy 0.2→EMPTY，2.0→{s1['state']} 计 1 次")


def test_probe_loop():
    """板子发来第一包（hello）后，程序要按 probe_hz 往板子 probe_port 发探测包。"""
    plate = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)   # 扮演板子的 5004
    plate.bind(("127.0.0.1", 0))
    probe_port = plate.getsockname()[1]

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()

    rx = UdpCsiBackend(host="127.0.0.1", port=port, probe_hz=50.0, probe_port=probe_port)
    rx.start()
    time.sleep(0.2)
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    tx.sendto(json.dumps({"hello": "csi-node", "ip": "127.0.0.1"}).encode(), ("127.0.0.1", port))
    tx.close()

    plate.settimeout(0.3)
    got = 0
    t0 = time.time()
    while time.time() - t0 < 0.8:
        try:
            data, _ = plate.recvfrom(64)
            if data == b"p":
                got += 1
        except socket.timeout:
            break
    rx.stop()
    plate.close()
    assert got >= 15, f"0.8 秒内探测包太少: {got}（probes_sent={rx.probes_sent}）"
    assert rx.probes_sent >= got, (rx.probes_sent, got)
    print(f"[ok] 探测包: hello 触发后 0.8 秒收到 {got} 个（{got / 0.8:.0f}Hz → 板子 {probe_port}）")


def test_crossings():
    eng = Engine(calibrate_secs=4)
    eng.start_calibration(now=0.0)
    fired: list[dict] = []
    eng.on_crossing = lambda ev: fired.append(ev)
    rng = random.Random(3)
    now = 0.0

    def feed(val, secs, step=0.2):
        nonlocal now
        t = 0.0
        while t < secs:
            now += step
            t += step
            eng.step([{"id": "csi:esp32-s3", "rssi": val(t), "ssid": "ESP32-S3-CSI"}], now=now)

    feed(lambda t: -50 + rng.gauss(0, 0.3), 6)
    s0 = eng.snapshot()
    assert s0["crossings_today"] == 0, s0["crossings"]

    feed(lambda t: -50 + 3.0 * math.sin(t * 2.4) + rng.gauss(0, 0.3), 6)
    s1 = eng.snapshot()
    assert s1["state"] in ("MOTION", "ACTIVE"), s1["state"]
    assert s1["crossings_today"] == 1 and len(fired) == 1, (s1["crossings"], fired)
    print(f"[ok] CSI 穿越: 安静=0 → 走动=1 次（e={fired[0]['energy']}，5Hz 节拍）")


def test_crossing_cooldown_and_daily_count():
    """冷却：一次计数后 10 秒内不重复计；今日计数独立累加，不被 deque(200) 截断。"""
    def run(eng, now, val_fn, secs, step=0.2):
        t = 0.0
        while t < secs - 1e-9:
            now += step
            t += step
            eng.step([{"id": "csi:esp32-s3", "rssi": val_fn(t), "ssid": "ESP32-S3-CSI"}], now=now)
        return now

    rng = random.Random(11)
    quiet = lambda t: -50 + rng.gauss(0, 0.3)
    active = lambda t: -50 + 3.0 * math.sin(t * 2.4) + rng.gauss(0, 0.3)

    # 1) 冷却：第 1 次后安静 4 秒再扰动（距上次约 5–8 秒）不重复计；过了 10 秒再扰动恢复计数
    eng = Engine(calibrate_secs=4, crossing_cooldown=10.0)
    eng.start_calibration(now=0.0)
    now = run(eng, 0.0, quiet, 6)
    assert eng.snapshot()["crossings_today"] == 0
    now = run(eng, now, active, 4)
    assert eng.snapshot()["crossings_today"] == 1, eng.snapshot()["crossings"]
    t1 = eng._last_cross_t
    now = run(eng, now, quiet, 4)
    now = run(eng, now, active, 3)
    # 这段活跃里状态机重新进了 MOTION，但距上次计数约 5 秒 < 10 秒：不计数、基准时间也不变
    assert eng._last_cross_t == t1, (t1, eng._last_cross_t)
    assert eng.snapshot()["crossings_today"] == 1, (eng.snapshot()["crossings_today"], now - t1)
    now = run(eng, now, quiet, 6)
    now = run(eng, now, active, 4)
    assert eng.snapshot()["crossings_today"] == 2, (eng.snapshot()["crossings_today"], now - t1)

    # 2) 不封顶：冷却关闭时连续 205 次动作，今日计数 = 205，展示队列仍是 200 条
    eng2 = Engine(calibrate_secs=4, crossing_cooldown=0.0)
    eng2.start_calibration(now=0.0)
    rng2 = random.Random(7)
    q2 = lambda t: -50 + rng2.gauss(0, 0.3)
    a2 = lambda t: -50 + 3.0 * math.sin(t * 2.4) + rng2.gauss(0, 0.3)
    now2 = run(eng2, 0.0, q2, 6)
    for _ in range(205):
        now2 = run(eng2, now2, a2, 2.4)
        now2 = run(eng2, now2, q2, 5.0)
    s2 = eng2.snapshot()
    assert s2["crossings_today"] == 205, (s2["crossings_today"], len(eng2.crossings))
    assert len(eng2.crossings) == 200 and len(s2["crossings"]) == 30, (len(eng2.crossings), len(s2["crossings"]))
    print(f"[ok] 穿越冷却: 10s 内重复扰动不计数（1→1），过冷却再计（2）；"
          f"205 次动作今日计数=205（展示队列仍 {len(eng2.crossings)} 条，不再封顶 200）")


def test_sensitivity():
    """灵敏度 >1 时阈值按比例降低；默认 1.2 比标准档 1.0 更敏感，且受下限保护。"""
    def th(sens):
        e = Engine(calibrate_secs=1, sensitivity=sens)
        e.start_calibration(now=0.0)
        for i in range(4):   # 恒定 RSSI → 能量恒 0，走兜底基线 0.28
            e.step([{"id": "csi:esp32-s3", "rssi": -50.0, "ssid": "x"}], now=float(i + 1))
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


def test_webhook_ui_api():
    """页面开关：SendKey 规范成 Server酱地址；接口能开/关；设置落本地文件（不回显 key）。"""
    import os
    import tempfile
    import urllib.error
    import urllib.request

    from spyline.notify import Notifier, load_saved_webhook, normalize_webhook
    from spyline.server import DashboardServer

    assert normalize_webhook("SCTtest12345678") == "https://sctapi.ftqq.com/SCTtest12345678.send"
    assert normalize_webhook("  ") is None
    full = "https://www.pushplus.plus/send?token=abc"
    assert normalize_webhook(full) == full
    for bad in ("SCT test", "abc/def", "短", "x" * 200):
        try:
            normalize_webhook(bad)
            raise AssertionError(f"应拒绝: {bad!r}")
        except ValueError:
            pass

    eng = Engine(calibrate_secs=1)
    notifier = Notifier("")
    tmp = os.path.join(tempfile.mkdtemp(), ".notify.json")
    srv = DashboardServer(eng, host="127.0.0.1", port=0, notifier=notifier, notify_path=tmp)
    srv.start()
    port = srv.httpd.server_address[1]

    def post(body):
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/notify",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=3) as r:
            return json.loads(r.read().decode("utf-8"))

    try:
        r = post({"key": "SCTtest12345678"})
        assert r == {"ok": True, "enabled": True}, r
        assert notifier.enabled and notifier.url.endswith("SCTtest12345678.send")
        assert load_saved_webhook(tmp) == (True, "https://sctapi.ftqq.com/SCTtest12345678.send")
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=3) as resp:
            st = json.loads(resp.read().decode("utf-8"))
        assert st["webhook"] is True and "SCTtest12345678" not in json.dumps(st), st.get("webhook")

        r = post({"key": "", "enabled": False})
        assert r == {"ok": True, "enabled": False}, r
        assert not notifier.enabled
        assert load_saved_webhook(tmp) == (True, None), load_saved_webhook(tmp)

        try:
            post({"key": "bad key!"})
            raise AssertionError("非法 key 应返回 400")
        except urllib.error.HTTPError as e:
            assert e.code == 400, e.code
            assert not notifier.enabled
    finally:
        srv.stop()
        try:
            os.remove(tmp)
        except OSError:
            pass
    print("[ok] 微信推送开关: SendKey→Server酱地址、接口开/关、本地保存、非法输入 400、状态不回显 key")


def test_simulator_full_flow():
    """整条链路：模拟源 → 引擎，20 秒内应至少检出一次运动。"""
    b = CsiSimulatorBackend(seed=11)
    eng = Engine(calibrate_secs=2)
    eng.start_calibration(now=time.time())
    t0 = time.time()
    seen = set()
    while time.time() - t0 < 22:
        ls = b.sample()
        s = eng.step(ls, time.time())
        seen.add(s)
        time.sleep(0.2)
    assert ("MOTION" in seen or "ACTIVE" in seen), f"20 秒内未检出运动: {seen}"
    print(f"[ok] 全链路: 22 秒内状态集合 {sorted(seen)}")


if __name__ == "__main__":
    ok = True
    for fn in (test_hampel_and_energy, test_csi_simulator, test_mask_ssid,
               test_udp_parse_and_receive, test_csi_shape_energy, test_probe_loop, test_crossings,
               test_crossing_cooldown_and_daily_count, test_sensitivity,
               test_webhook_ui_api, test_simulator_full_flow):
        try:
            fn()
        except Exception:
            ok = False
            print(f"[FAIL] {fn.__name__}")
            traceback.print_exc()
    print("ALL PASS" if ok else "SOME FAILED")
    sys.exit(0 if ok else 1)
