"""生成 firmware/main/wifi_config.h（烧录前自动调用，也可单独跑一次）。

用法（Windows）：先让电脑连着家里 2.4GHz WiFi，然后在 firmware 目录运行
  python gen_wifi_config.py

脚本自动从 Windows 的当前连接里读 WiFi 名称和密码，写进 main/wifi_config.h。
不需要手动输入、仓库里也不保存任何人的 WiFi 信息；生成文件已在 .gitignore 中，
不会被 git 提交，也不会进日志。
"""
from __future__ import annotations

import os
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "main", "wifi_config.h")


def _run(args: list[str]) -> str:
    r = subprocess.run(args, capture_output=True, timeout=15)
    raw = r.stdout or b""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", "ignore")
    for enc in ("utf-8", "gbk", "mbcs"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "ignore")


def current_wifi() -> tuple[str, str]:
    """从 netsh 读当前连接 WiFi 的名称与密码；读不到抛 SystemExit。"""
    out = _run(["netsh", "wlan", "show", "interfaces"])
    ssid = None
    for line in out.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            if k.strip() == "SSID":
                ssid = v.strip()
                break
    if not ssid:
        raise SystemExit("没读到当前连接的 WiFi：请先把电脑连上家里 2.4GHz WiFi，再运行本脚本")
    prof = _run(["netsh", "wlan", "show", "profile", "name=" + ssid, "key=clear"])
    key = None
    for line in prof.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            if k.strip() in ("Key Content", "关键内容"):
                key = v.strip()
                break
    if key is None:
        raise SystemExit("没读到 WiFi 密码：请确认当前连接的 WiFi 允许读取密码（或稍后重试）")
    return ssid, key


def c_escape(s: str) -> str:
    """转成 C 字符串字面量内容：非 ASCII 字节用三位八进制转义，避免编码歧义。"""
    out = []
    for b in s.encode("utf-8"):
        ch = chr(b)
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif 32 <= b < 127:
            out.append(ch)
        else:
            out.append("\\%03o" % b)
    return "".join(out)


def main() -> int:
    # 只自动读取本机当前连接的 WiFi，不提供手动传参入口：仓库里不需要、也不保存任何人的 WiFi 信息
    ssid, pwd = current_wifi()
    if not ssid or len(ssid.encode("utf-8")) > 32:
        raise SystemExit("SSID 为空或超过 32 字节")
    if len(pwd.encode("utf-8")) > 63:
        raise SystemExit("密码超过 63 字节")
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8", newline="\n") as f:
        f.write("/* 由 gen_wifi_config.py 自动生成（勿提交 git） */\n")
        f.write("#pragma once\n\n")
        f.write('#define WIFI_SSID "%s"\n' % c_escape(ssid))
        f.write('#define WIFI_PASS "%s"\n' % c_escape(pwd))
    non_ascii = "（含非 ASCII 字符，已按 UTF-8 字节转义）" if not ssid.isascii() else ""
    print("已写入 %s" % OUT)
    print("  SSID=%s***  共 %d 字节%s" % (ssid[:2], len(ssid.encode("utf-8")), non_ascii))
    print("  密码长度 %d 位（不显示）" % len(pwd))
    print("注意：ESP32-S3 只支持 2.4GHz；如果路由器 2.4G/5G 是分开的两个名字，请确认这里读到的连着 2.4G。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
