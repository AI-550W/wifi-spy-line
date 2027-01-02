"""命令行入口：python -m spyline [options]

第二篇《Wifi：在家拉了一根“看不见的激光线”（下）：加一块 ESP32-S3 板子》配套程序：
ESP32-S3 作为第二接收端，把采样从「5–25 秒刷新一次」升级成 CSI 帧流（本程序按 5Hz 处理）。

没有板子：python -m spyline                    （模拟 CSI 源，先看效果）
板子到了：python -m spyline --backend udp --udp-port 5005
"""
from __future__ import annotations

import argparse
import os
import sys
import time
import webbrowser

from .core import Engine
from .csi import CsiSimulatorBackend, UdpCsiBackend
from .notify import Notifier, load_saved_webhook
from .runner import Runner
from .server import DashboardServer


def build_backend(name: str, udp_host: str, udp_port: int,
                  probe_hz: float = 50.0, probe_port: int = 5004):
    if name == "simulate":
        return CsiSimulatorBackend()
    if name == "udp":
        return UdpCsiBackend(host=udp_host, port=udp_port,
                             probe_hz=probe_hz, probe_port=probe_port)
    raise SystemExit(f"unknown backend: {name}")


def acquire_single_lock(key: int):
    """同一端口只允许一个 spyline 实例运行；已有实例时返回 None。

    两个实例同时跑会给板子发双倍探测包（50Hz×2），还会让两边都发微信通知。
    锁文件放在系统临时目录，进程退出（含崩溃）时由操作系统自动释放。
    """
    import tempfile

    path = os.path.join(tempfile.gettempdir(), f"spyline-{key}.lock")
    f = None
    try:
        f = open(path, "a+")
        f.seek(0)
        if f.read(1) == "":
            f.write("0")
            f.flush()
        f.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except OSError:
        if f is not None:
            try:
                f.close()
            except OSError:
                pass
        return None


def term_bar(state: str, energy: float, th: dict, links: list) -> str:
    r = links[0]["rssi"] if links else None
    return (f"[{time.strftime('%H:%M:%S')}] {state:<6} energy={energy:5.2f} "
            f"(motion>{th['motion_enter']:.2f} active>{th['active_enter']:.2f}) "
            f"csi={'' if r is None else f'{r:.1f}'}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="spyline",
        description="WiFi 激光警戒线 · ESP32-S3 CSI 版（采样更快、链路可摆位）",
    )
    ap.add_argument("--backend", default="simulate", choices=["simulate", "udp"],
                    help="simulate=模拟 CSI 源；udp=监听 ESP32-S3 发来的 CSI 帧（默认 5005 端口）")
    ap.add_argument("--udp-host", default="0.0.0.0", help="UDP 监听地址（默认 0.0.0.0）")
    ap.add_argument("--udp-port", type=int, default=5005, help="UDP 监听端口（默认 5005）")
    ap.add_argument("--probe-hz", type=float, default=50.0,
                    help="往 ESP32-S3 探测端口发探测包的频率（默认 50；0=不发，靠板子自身/其它流量触发 CSI）")
    ap.add_argument("--probe-port", type=int, default=5004, help="板子接收探测包的 UDP 端口（默认 5004）")
    ap.add_argument("--calibrate", type=float, default=6.0, help="安静基线校准秒数（默认 6）")
    ap.add_argument("--sensitivity", type=float, default=Engine.SENS_DEFAULT,
                    help="灵敏度：>1 更敏感（阈值按比例调低），默认 1.2；标准档 1.0，可试 2.0–2.5")
    ap.add_argument("--cooldown", type=float, default=Engine.CROSSING_COOLDOWN,
                    help="穿越冷却秒数：一次计数后这段时间内不重复计（默认 10；0=关闭冷却）")
    ap.add_argument("--interval", type=float, default=0.2, help="处理节拍秒（默认 0.2，即 5Hz）")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8732)
    ap.add_argument("--webhook", default=None,
                    help="微信通知地址（Server酱 SendKey / 完整地址 / 企业微信群机器人）；"
                         "不传时优先用页面里的开关设置，其次读环境变量 SPYLINE_WEBHOOK")
    ap.add_argument("--webhook-cooldown", type=float, default=30.0,
                    help="两次微信通知的最小间隔秒数（默认 30，防刷屏）")
    ap.add_argument("--headless", action="store_true", help="只在终端打印，不开 HTTP 服务")
    ap.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    args = ap.parse_args(argv)

    # 单实例保护：重复启动会让探测包翻倍、板子帧流抖动，出现“没人也一直报警”
    lock_key = args.udp_port if args.backend == "udp" else args.port
    _lock = acquire_single_lock(lock_key)
    if _lock is None:
        hint = (f"UDP {lock_key} 已被占用，请先关闭已经打开的 spyline 窗口（或旧的后台进程）再启动。"
                if args.backend == "udp" else f"端口 {args.port} 已被另一个 spyline 占用，请先关闭它。")
        print(f"[错误] 已有另一个 spyline 在运行：{hint}", file=sys.stderr)
        return 1

    backend_name = args.backend
    try:
        backend = build_backend(backend_name, args.udp_host, args.udp_port,
                                probe_hz=args.probe_hz, probe_port=args.probe_port)
    except Exception as e:  # noqa: BLE001
        print(f"后端初始化失败: {e}", file=sys.stderr)
        return 1

    engine = Engine(calibrate_secs=args.calibrate, sensitivity=args.sensitivity,
                    crossing_cooldown=args.cooldown)
    engine.calibrate_secs = args.calibrate
    engine.start_calibration()

    # 推送地址优先级：命令行显式 --webhook > 页面保存的开关（.notify.json）> 环境变量
    saved_ok, saved_url = load_saved_webhook()
    if args.webhook is not None:
        webhook_url = args.webhook
    elif saved_ok:
        webhook_url = saved_url or ""
    else:
        webhook_url = os.environ.get("SPYLINE_WEBHOOK", "")
    notifier = Notifier(webhook_url, cooldown=args.webhook_cooldown)

    def on_crossing(ev: dict) -> None:
        stamp = time.strftime("%H:%M", time.localtime(ev["t"]))
        notifier.send(f"【警戒线】有人穿过 · {stamp}")

    engine.on_crossing = on_crossing

    if backend_name == "udp":
        backend.start()

    runner = Runner(backend, engine, interval=args.interval)

    server = None
    url = f"http://{args.host}:{args.port}"
    if not args.headless:
        server = DashboardServer(engine, host=args.host, port=args.port, runner=runner,
                                 backend_name=backend_name, notifier=notifier)
        server.start()
        print(f"警戒线仪表盘: {url}  (Ctrl+C 退出)")
        if not args.no_browser:
            try:
                webbrowser.open(url)
            except Exception:
                pass
    else:
        print("终端模式（Ctrl+C 退出）")

    print(f"后端: {backend_name} | 节拍 {args.interval}s | 校准 {args.calibrate}s | "
          f"灵敏度 ×{engine.sensitivity:g} | "
          f"微信通知: {'已配置' if notifier.enabled else '未配置（页面右上角「微信推送」可开启）'}")
    if backend_name == "udp":
        print(f"UDP 监听 {args.udp_host}:{args.udp_port}，等待 ESP32-S3 发送 CSI 帧 JSON…"
              f"（收到板子首包后按 {args.probe_hz:g}Hz 往板子 {args.probe_port} 端口发探测包）")
    if backend_name == "simulate":
        print("提示: 当前是模拟 CSI 源；板子到了改用 --backend udp --udp-port 5005。")

    runner.start()

    try:
        last_print = 0.0
        while True:
            time.sleep(0.2)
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
        if backend_name == "udp":
            backend.stop()
        if server:
            server.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
