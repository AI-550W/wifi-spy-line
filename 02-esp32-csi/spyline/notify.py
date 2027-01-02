"""微信 / 群机器人通知（Webhook），带冷却防刷屏。

支持四类地址，自动识别，只依赖标准库：
  1. 企业微信群机器人  https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...
  2. Server酱          https://sctapi.ftqq.com/<SENDKEY>.send
  3. PushPlus          https://www.pushplus.plus/send?token=...
  4. 其它通用 JSON      POST {"text": "..."}

Key 只从命令行参数 / 环境变量 / 页面输入读取，不写进代码、不打印、不进仓库。
页面里填的 SendKey 只保存在本机 .notify.json（已 gitignore）。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request

# 页面开关的本地保存位置：02-esp32-csi/.notify.json（已在 .gitignore）
NOTIFY_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".notify.json")

_SERVERCHAN_URL = "https://sctapi.ftqq.com/{key}.send"
_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")


def normalize_webhook(raw: str) -> str | None:
    """把用户输入规范成可用的推送地址；空串 → None（关闭）。

    接受两种输入：
      - Server酱 SendKey（如 SCT 开头的一串字符）→ 拼成 sctapi.ftqq.com/<KEY>.send
      - 完整的 http(s) 地址（Server酱 / PushPlus / 企业微信群机器人 / 通用 Webhook）
    格式不对抛 ValueError（中文提示，直接给页面显示）。
    """
    s = (raw or "").strip()
    if not s:
        return None
    if s.lower().startswith(("http://", "https://")):
        u = urllib.parse.urlparse(s)
        if not u.netloc:
            raise ValueError("链接不完整，请粘贴 Server酱 的 SendKey 或完整地址")
        return s
    if "/" in s or any(ch.isspace() for ch in s) or not _KEY_RE.match(s):
        raise ValueError("SendKey 格式不对：应为 SCT 开头的一串字母数字（或完整推送地址）")
    return _SERVERCHAN_URL.format(key=s)


def load_saved_webhook(path: str = NOTIFY_PATH) -> tuple[bool, str | None]:
    """读取页面保存的推送设置：(是否有保存过, 地址)。没保存过或文件损坏 → (False, None)。"""
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            return False, None
        url = d.get("url") or None
        return True, (str(url) if url else None)
    except (OSError, ValueError):
        return False, None


def save_webhook(url: str | None, path: str = NOTIFY_PATH) -> None:
    """保存页面设置（url=None 表示已在页面关闭）。写临时文件再替换，避免写一半。"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"url": url}, f, ensure_ascii=False)
    os.replace(tmp, path)


class Notifier:
    def __init__(self, url: str | None = None, cooldown: float = 30.0, timeout: float = 5.0):
        self.url = (url or "").strip() or None
        self.cooldown = float(cooldown)
        self.timeout = float(timeout)
        self._last = 0.0
        self._lock = threading.Lock()
        self.last_error: str | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    def _cooldown_ok(self, now: float) -> bool:
        with self._lock:
            if now - self._last < self.cooldown:
                return False
            self._last = now
            return True

    def _payload(self, text: str) -> tuple[str, bytes, str]:
        u = self.url or ""
        if "qyapi.weixin.qq.com" in u:
            body = json.dumps({"msgtype": "text", "text": {"content": text}}, ensure_ascii=False)
            return u, body.encode("utf-8"), "application/json; charset=utf-8"
        if "sctapi.ftqq.com" in u or "serverchan" in u:
            body = urllib.parse.urlencode({"title": "WiFi 激光警戒线", "desp": text})
            return u, body.encode("utf-8"), "application/x-www-form-urlencoded"
        if "pushplus.plus" in u:
            q = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)
            token = (q.get("token") or [""])[0]
            body = json.dumps({"token": token, "title": "WiFi 激光警戒线",
                               "content": text, "template": "txt"}, ensure_ascii=False)
            return u, body.encode("utf-8"), "application/json; charset=utf-8"
        body = json.dumps({"text": text}, ensure_ascii=False)
        return u, body.encode("utf-8"), "application/json; charset=utf-8"

    def send(self, text: str) -> bool:
        """发送一条通知（冷却期内直接跳过）。网络请求放在后台线程，不阻塞采集。"""
        if not self.url:
            return False
        if not self._cooldown_ok(time.time()):
            return False
        threading.Thread(target=self._post, args=(text,), daemon=True).start()
        return True

    def _post(self, text: str) -> None:
        try:
            url, body, ctype = self._payload(text)
            req = urllib.request.Request(url, data=body, headers={"Content-Type": ctype})
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                r.read()
            self.last_error = None
        except Exception as e:  # noqa: BLE001
            self.last_error = str(e)
