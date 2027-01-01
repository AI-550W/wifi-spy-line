"""命令行入口：python -m spyline [options]

第一篇《Wifi：在家拉了一根“看不见的激光线”（上）》配套程序：
只用一台笔记本的 WiFi（RSSI），把「路由器 ↔ 笔记本」这条链路当警戒线。
"""
from __future__ import annotations

import argparse
import sys
import time
import webbrowser

from .collector import PingBackend, SimulatorBackend, WindowsWifiBackend
from .core import Engine
from .runner import Runner
from .server import DashboardServer


def build_backend(name: str, scan: bool):
    if name == "simulate":
        return SimulatorBackend()
    if name == "windows":
        return WindowsWifiBackend(scan=scan)
    if name == "ping":
        return PingBackend()
    if name == "auto":
        if sys.platform == "win32":
            return WindowsWifiBackend(scan=scan)
        return PingBackend()
    raise SystemExit(f"unknown backend: {name}")


def term_bar(state: str, energy: float, th: dict, links: list) -> str:
    r = links[0]["rssi"] if links else None
    return (f"[{time.strftime('%H:%M:%S')}] {state:<6} energy={energy:5.2f} "
            f"(motion>{th['motion_enter']:.2f} active>{th['active_enter']:.2f}) "
            f"rssi={'' if r is None else f'{r:.1f}dBm'}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="spyline",
        description="WiFi 激光警戒线 · 特工模式（一台笔记本即可，零额外硬件、纯标准库）",
    )
    ap.add_argument("--backend", default="auto", choices=["auto", "windows", "ping", "simulate"])
    ap.add_argument("--simulate", action="store_true", help="等价于 --backend simulate")
    ap.add_argument("--calibrate", type=float, default=8.0, help="安静基线校准秒数（默认 8）")
    ap.add_argument("--sensitivity", type=float, default=Engine.SENS_DEFAULT,
                    help="灵敏度：>1 更敏感（阈值按比例调低），默认 1.5；标准档 1.0，可试 2.0–2.5")
    ap.add_argument("--interval", type=float, default=1.0, help="采样间隔秒（默认 1.0）")
    ap.add_argument("--scan", action=argparse.BooleanOptionalAction, default=True,
                    help="Windows 后端周期性扫描刷新 WiFi 信号（默认开启；--no-scan 关闭）")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8731)
    ap.add_argument("--headless", action="store_true", help="只在终端打印，不开 HTTP 服务")
    ap.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    args = ap.parse_args(argv)

    backend_name = "simulate" if args.simulate else args.backend
    try:
        backend = build_backend(backend_name, args.scan)
    except Exception as e:  # noqa: BLE001
        print(f"后端初始化失败: {e}", file=sys.stderr)
        return 1

    engine = Engine(calibrate_secs=args.calibrate, sensitivity=args.sensitivity)
    engine.calibrate_secs = args.calibrate
    engine.start_calibration()

    runner = Runner(backend, engine, interval=args.interval)

    server = None
    url = f"http://{args.host}:{args.port}"
    if not args.headless:
        server = DashboardServer(engine, host=args.host, port=args.port, runner=runner,
                                 backend_name=backend_name)
        server.start()
        print(f"警戒线仪表盘: {url}  (Ctrl+C 退出)")
        if not args.no_browser:
            try:
                webbrowser.open(url)
            except Exception:
                pass
    else:
        print("终端模式（Ctrl+C 退出）")

    print(f"后端: {backend_name} | 采样间隔 {args.interval}s | 校准 {args.calibrate}s | "
          f"灵敏度 ×{engine.sensitivity:g}")
    if backend_name in ("windows", "auto") and sys.platform == "win32" \
            and not getattr(backend, "current", lambda: [])():
        print("提示: 当前未检测到 WiFi 连接。请连接 WiFi 后重试，或使用 --backend simulate。")

    runner.start()

    try:
        last_print = 0.0
        while True:
            time.sleep(0.5)
            if not args.headless:
                continue
            now = time.time()
            if now - last_print >= 1.0:
                last_print = now
                snap = engine.snapshot()
                bar = term_bar(snap["state"], snap["energy"], snap["thresholds"], snap["links"])
                if snap["calibrating"]:
                    bar = f"[校准 {int(snap['calib_progress']*100)}%] " + bar
                bar += f" | 今日穿越 {snap['crossings_today']}"
                print("\r" + bar.ljust(120), end="", flush=True)
    except KeyboardInterrupt:
        print("\n退出中…")
    finally:
        runner.stop()
        if server:
            server.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
