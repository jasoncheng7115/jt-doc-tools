"""存取記錄（uvicorn.access）不寫權杖。

網頁 Office 伺服器回連 `/wopi/files/…?access_token=…`，權杖只能放在網址上（WOPI 的規定）；
uvicorn 的存取記錄照原樣寫整條網址，等於把能讀寫那份文件的權杖寫進 journald / 服務記錄
（v1.17.64～65，2026-12-11 查記錄時發現）。這裡在記錄寫出去之前把它拿掉：

* `/wopi/` 底下：整段查詢字串換成 `?…`（WOPI 的查詢字串只有權杖，沒有要留的東西）；
* 其他網址：參數名稱像權杖、密碼的，值換成 `***`（參數名稱留著，追查時還看得出用了什麼）。
"""
from __future__ import annotations

import logging
import re

#: 值要遮掉的參數名稱（不分大小寫）
_SECRET_KEYS = re.compile(r"(?i)^(access_token|token|ticket|key|secret|password|passwd|code|signature|sig|api_key|apikey)$")


def redact_path(path: str) -> str:
    """把網址（路徑＋查詢字串）裡的權杖拿掉。"""
    if not isinstance(path, str) or "?" not in path:
        return path
    base, _, query = path.partition("?")
    if base.startswith("/wopi/"):
        return base + "?…"
    parts = []
    for part in query.split("&"):
        k, eq, _v = part.partition("=")
        parts.append(f"{k}=***" if eq and _SECRET_KEYS.match(k) else part)
    return base + "?" + "&".join(parts)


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
