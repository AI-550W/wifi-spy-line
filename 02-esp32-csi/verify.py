"""实测记录器：从仪表盘 HTTP 接口按 5Hz 采样 energy / 状态 / 帧率，打印量化指标并导出 CSV。

用法（被测主程序要先跑起来）：
  下篇（ESP32-S3）：python -m spyline --backend udp --udp-port 5005   # 页面 8732
  上篇（笔记本对比）：01-laptop-wifi 里 python -m spyline            # 页面 8731

  python verify.py --seconds 60              # 默认连 8732（下篇）
  python verify.py --seconds 60 --port 8731  # 对比上篇

测试动作（例如：在链路中间来回走 10 趟）和脚本同时开始即可：
  - 「能量波形更新率」：相邻 0.2s 样本能量变化 > 0.05 的占比。上篇在两次网卡刷新之间能量不动（低）；
    下篇 5Hz 连续出波形（高）。
  - 「高能量段数」：energy 连续 > motion_enter 的段数（段时间隔 < 1.5s 会合并），≈ 检出次数。
  - 「处理速率」：links[0].samples 的增速（上篇 ≈ 1 次/秒，下篇 ≈ 5 次/秒）。
  - 「UDP 帧率」（仅下篇）：/api/state 里 udp.fps，实测板子回帧速率。
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import time
import urllib.request

IDLE = ("EMPTY", "STILL")


def fetch(base: str) -> dict | None:
    try:
        with urllib.request.urlopen(base + "/api/state", timeout=1.5) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def main() -> int:
    ap = argparse.ArgumentParser(description="实测记录器（读 /api/state，按 5Hz 采样）")
    ap.add_argument("--base", default="", help="仪表盘地址；默认 http://127.0.0.1:<port>")
    ap.add_argument("--port", type=int, default=8732, help="端口（下篇 8732，上篇 8731）")
    ap.add_argument("--seconds", type=float, default=60.0, help="记录时长（秒，默认 60）")
    ap.add_argument("--hz", type=float, default=5.0, help="记录频率（默认 5Hz）")
    ap.add_argument("--csv", default="", help="CSV 输出路径（默认 verify_<时间>.csv）")
    args = ap.parse_args()

    base = args.base or f"http://127.0.0.1:{args.port}"
    s0 = fetch(base)
    if s0 is None:
        print(f"连不上 {base}/api/state：请先把被测程序跑起来（python -m spyline ...）")
        return 1
    if s0.get("calibrating"):
        print("注意：被测程序还在校准中，建议等校准完成再测。")

    csv_path = args.csv or time.strftime("verify_%Y%m%d-%H%M%S.csv")
    rows: list[dict] = []
    t0 = time.time()
    period = 1.0 / args.hz
    nxt = t0
    last = None
    while time.time() - t0 < args.seconds:
        snap = fetch(base)
        if snap is not None:
            t = time.time() - t0
            links = snap.get("links") or [{}]
            l0 = links[0] if links else {}
            udp = snap.get("udp") or {}
            rows.append({
                "t": round(t, 2),
                "state": snap.get("state", ""),
                "energy": float(snap.get("energy", 0.0)),
                "rssi": l0.get("rssi"),
                "link_samples": l0.get("samples"),
                "crossings_today": snap.get("crossings_today", 0),
                "udp_fps": udp.get("fps"),
                "packets": udp.get("packets"),
                "probes_sent": udp.get("probes_sent"),
                "motion_enter": (snap.get("thresholds") or {}).get("motion_enter"),
                "active_enter": (snap.get("thresholds") or {}).get("active_enter"),
            })
            last = snap
        nxt += period
        delay = nxt - time.time()
        if delay > 0:
            time.sleep(delay)
        else:
            nxt = time.time()

    if not rows or last is None:
        print("没有采集到任何样本")
        return 1

    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    th = last.get("thresholds") or {}
    motion_enter = float(th.get("motion_enter", 0.0))
    e = [r["energy"] for r in rows]
    n = len(rows)
    changed = sum(1 for i in range(1, n) if abs(e[i] - e[i - 1]) > 0.05)
    # 高能量段（energy > motion_enter），间隔 > 1.5s 断开算新段
    segs = 0
    last_hi_t = -99.0
    for r in rows:
        if r["energy"] > motion_enter:
            if r["t"] - last_hi_t > 1.5:
                segs += 1
            last_hi_t = r["t"]

    dur = rows[-1]["t"] - rows[0]["t"]
    states: dict[str, int] = {}
    for r in rows:
        states[r["state"]] = states.get(r["state"], 0) + 1
    rssi = [r["rssi"] for r in rows if isinstance(r["rssi"], (int, float))]
    ls = [r["link_samples"] for r in rows if isinstance(r["link_samples"], (int, float))]
    proc_rate = ((ls[-1] - ls[0]) / dur) if len(ls) > 1 and dur > 0 else None
    cs = [r["crossings_today"] for r in rows]
    cross_delta = cs[-1] - cs[0]
    upk = [r["packets"] for r in rows if r["packets"] is not None]
    pps = None
    if len(upk) > 1 and dur > 0:
        pps = (upk[-1] - upk[0]) / dur
    fps_vals = [r["udp_fps"] for r in rows if isinstance(r["udp_fps"], (int, float))]

    print("\n===== 实测汇总 =====")
    print(f"地址: {base}   时长: {dur:.1f}s   样本: {n}（{args.hz:g}Hz）")
    print(f"灵敏度: ×{last.get('sensitivity')}   阈值: motion_enter={motion_enter:.2f} "
          f"active_enter={th.get('active_enter')} exit={th.get('motion_exit')}")
    if rssi:
        print(f"链路标量(rssi 字段): min={min(rssi):.1f}  max={max(rssi):.1f}  均值={sum(rssi) / len(rssi):.2f}"
              f"   极差={max(rssi) - min(rssi):.1f} dB")
    print(f"能量 energy: min={min(e):.2f}  均值={sum(e) / len(e):.2f}  max={max(e):.2f}")
    print(f"能量波形更新率: {changed}/{max(1, n - 1)} = {100.0 * changed / max(1, n - 1):.0f}%"
          f"（相邻 0.2s 样本 |Δenergy|>0.05 的占比）")
    print(f"高能量段数(>motion_enter): {segs}    今日穿越计数增量: +{cross_delta}"
          f"（末值 {cs[-1]}）")
    if proc_rate is not None:
        print(f"程序处理速率: {proc_rate:.2f} 帧/秒（links.samples 增速）")
    if pps is not None:
        print(f"板子回帧速率: {pps:.1f} 帧/秒（UDP packets 增速）   udp.fps 末值: {fps_vals[-1] if fps_vals else None}")
    print("状态分布: " + ", ".join(f"{k}={states[k]}" for k in sorted(states)))
    print(f"CSV 已写出: {csv_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
