"""存取記錄（uvicorn.access）不寫權杖。

網頁 Office 伺服器回連 `/wopi/files/…?access_token=…`，權杖只能放在網址上（WOPI 的規定）；
uvicorn 的存取記錄照原樣寫整條網址，等於把能讀寫那份文件的權杖寫進 journald / 服務記錄
（v1.17.64～65，2026-12-11 查記錄時發現）。這裡在記錄寫出去之前把它拿掉：

* `/wopi/` 底下：整段查詢字串換成 `?…`（WOPI 的查詢字串只有權杖，沒有要留的東西）；
* 其他網址：參數名稱像權杖、密碼的，值換成 `***`（`redact_query`；稽核記錄的查詢字串也用同一支）。
"""
from __future__ import annotations

import logging
import re
from urllib.parse import quote, unquote_plus

#: 值要遮掉的參數名稱（先解開百分比編碼、去掉符號、轉小寫再比）
_SECRET_NAMES = {"token", "ticket", "key", "secret", "password", "passwd", "pwd", "code", "signature", "sig",
                 "apikey", "accesstoken", "refreshtoken", "idtoken", "clientsecret", "sessionid", "authorization",
                 "assertion", "samlresponse", "samlrequest", "relaystate", "state", "nonce"}
_SECRET_TAILS = ("token", "secret", "password", "apikey", "signature")
_BAD_ESCAPE = re.compile(r"%(?![0-9A-Fa-f]{2})")


def _decode(s: str) -> str:
    """解到不能再解（最多三層）：伺服器只解一層，但轉址與代理可能又包過一次。"""
    for _ in range(3):
        d = unquote_plus(s)
        if d == s:
            break
        s = d
    return s


def _is_secret(name: str) -> bool:
    n = re.sub(r"[^a-z0-9]", "", _decode(name).lower())
    return n in _SECRET_NAMES or n.endswith(_SECRET_TAILS)


def redact_query(query: str) -> str:
    """查詢字串（不含 `?`）裡像權杖、密碼的值換成 `***`；參數名稱留著，追查時看得出用了什麼。

    解不開的（壞掉的 `%`、控制字元）一律不記值。值本身又是一個帶查詢字串的網址
    （登入頁的 `next=/…?token=…`）時，裡面那一段也照樣遮。"""
    parts = []
    for part in re.split(r"[&;]", str(query or "")):
        k, eq, v = part.partition("=")
        if not eq:
            # 沒有等號的整段都是「名稱」：太長的不像名稱，可能就是有人把權杖直接接在 ? 後面
            parts.append(k if len(k) <= 24 and not _BAD_ESCAPE.search(k) else "***")
            continue
        plain = _decode(v)
        if (_is_secret(k) or _BAD_ESCAPE.search(k) or _BAD_ESCAPE.search(v) or "\ufffd" in _decode(k)
                or any(ord(c) < 0x20 for c in _decode(k) + plain)):
            parts.append(f"{k[:60]}=***")
        elif "=" in plain:
            head, q, inner = plain.partition("?")
            if not q:
                head, inner = "", plain
            clean = redact_query(inner)
            parts.append(part if clean == inner else f"{k}={quote(head + q + clean, safe='/*')}")
        else:
            parts.append(part)
    return "&".join(parts)


def redact_path(path: str) -> str:
    """把網址（路徑＋查詢字串）裡的權杖拿掉。"""
    if not isinstance(path, str) or "?" not in path:
        return path
    base, _, query = path.partition("?")
    if base.startswith("/wopi/"):
        return base + "?…"
    return base + "?" + redact_query(query)


class AccessLogRedactor(logging.Filter):
    """uvicorn 存取記錄的 args：(用戶端, 方法, 完整路徑, HTTP 版本, 狀態碼)。只改路徑那一格。"""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            record.args = args[:2] + (redact_path(args[2]),) + args[3:]
        return True


def install() -> None:
    """掛到 uvicorn.access（同一個過濾器只掛一次）。"""
    lg = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, AccessLogRedactor) for f in lg.filters):
        lg.addFilter(AccessLogRedactor())
