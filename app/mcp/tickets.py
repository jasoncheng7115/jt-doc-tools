"""一次性傳輸票證：讓 AI 代理自己用 `curl` 把檔案傳進 / 傳出工作區，**檔案內容不經過模型**。

規則（MCP 規劃 v1 第 11 節）：

* 票證放在標頭 `X-JTDT-Ticket`，**不放網址**（網址會進反代的存取記錄）。
* `secrets.token_urlsafe(32)`；資料庫只存 SHA-256，比對用 `compare_digest`（同 API Token）。
* 綁定：工作區（使用者）、用途（upload / download）、下載綁檔案編號、上傳綁大小上限與（選填）雜湊。
* 15 分鐘有效。上傳**成功存好才算用掉**（斷線可以用同一張重傳）；用掉之後再送回 409 ＋ 原本的檔案編號。
  下載在效期內最多 5 次（續傳）。
* 可選：綁發出時的來源 IP。
* 兌換時重新確認發票證的那張 API Token 還能用、還允許 MCP、還是同一個使用者，帳號沒有停用；
  上傳在存檔前再確認一次。Token 撤銷、改綁或收回 MCP 時，它還沒用的票證直接刪掉。
* 存在 SQLite（`data/mcp.sqlite`），服務重啟後未過期的照樣能用。
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Optional

from ..config import settings as _app_settings

TTL = 15 * 60
DOWNLOAD_MAX_USES = 5
MAX_ACTIVE_PER_KEY = 20

_lock = threading.Lock()
_conn: Optional[sqlite3.Connection] = None
_conn_path: Optional[Path] = None


def _db() -> sqlite3.Connection:
    """資料目錄換了（測試）就重開。"""
    global _conn, _conn_path
    path = _app_settings.data_dir / "mcp.sqlite"
    if _conn is None or _conn_path != path:
        path.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("""CREATE TABLE IF NOT EXISTS tickets (
            hash TEXT PRIMARY KEY, purpose TEXT NOT NULL, ws_key TEXT NOT NULL, user_id INTEGER,
            user_label TEXT NOT NULL DEFAULT '', token_label TEXT NOT NULL DEFAULT '',
            file_id TEXT, filename TEXT, max_bytes INTEGER NOT NULL DEFAULT 0, sha256 TEXT,
            ip TEXT NOT NULL DEFAULT '', created REAL NOT NULL, expires REAL NOT NULL,
            uses INTEGER NOT NULL DEFAULT 0, done_file_id TEXT, token_ref TEXT NOT NULL DEFAULT '')""")
        if "token_ref" not in {r["name"] for r in c.execute("PRAGMA table_info(tickets)")}:
            c.execute("ALTER TABLE tickets ADD COLUMN token_ref TEXT NOT NULL DEFAULT ''")
        _conn, _conn_path = c, path
    return _conn


def _digest(t: str) -> str:
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def _purge(c: sqlite3.Connection, now: float) -> None:
    c.execute("DELETE FROM tickets WHERE expires < ?", (now - 60,))


class TicketError(Exception):
    def __init__(self, code: str, status: int = 403, detail: Optional[dict] = None):
        super().__init__(code)
        self.code, self.status, self.detail = code, status, detail or {}


def issue(purpose: str, *, ws_key: str, user_id: Optional[int], user_label: str, token_label: str,
          token_ref: str, ip: str, file_id: Optional[str] = None, filename: str = "", max_bytes: int = 0,
          sha256: Optional[str] = None) -> str:
    """發一張票證，回原文（只在這一次出現）。同一個工作區同時有效的票證有上限。"""
    if purpose not in ("upload", "download"):
        raise ValueError("purpose")
    now = time.time()
    t = secrets.token_urlsafe(32)
    with _lock:
        c = _db()
        _purge(c, now)
        n = c.execute("SELECT COUNT(*) FROM tickets WHERE ws_key=? AND expires>=? AND done_file_id IS NULL",
                      (ws_key, now)).fetchone()[0]
        if n >= MAX_ACTIVE_PER_KEY:
            raise TicketError("TOO_MANY_TICKETS", 429, {"limit": MAX_ACTIVE_PER_KEY})
        c.execute("INSERT INTO tickets (hash, purpose, ws_key, user_id, user_label, token_label, token_ref, file_id, "
                  "filename, max_bytes, sha256, ip, created, expires) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (_digest(t), purpose, ws_key, user_id, user_label[:120], token_label[:64], token_ref, file_id,
                   filename[:200], int(max_bytes), (sha256 or None), ip[:64], now, now + TTL))
    return t


def take(presented: str, purpose: str, *, ip: str, bind_ip: bool) -> dict:
    """驗票證（不改狀態）。錯的、過期的、用途不對的、IP 不符的一律 403，不說是哪一種（避免被試探）。"""
    if not presented or len(presented) > 200:
        raise TicketError("TICKET_INVALID")
    want = _digest(presented)
    now = time.time()
    with _lock:
        c = _db()
        row = c.execute("SELECT * FROM tickets WHERE hash=?", (want,)).fetchone()
    if row is None or not hmac.compare_digest(row["hash"], want):
        raise TicketError("TICKET_INVALID")
    if row["purpose"] != purpose or row["expires"] < now:
        raise TicketError("TICKET_INVALID")
    ensure_token(dict(row))
    if bind_ip and row["ip"] and row["ip"] != ip:
        raise TicketError("TICKET_INVALID", detail={"reason": "ip"})
    if purpose == "download" and row["uses"] >= DOWNLOAD_MAX_USES:
        raise TicketError("TICKET_INVALID", detail={"reason": "uses"})
    return dict(row)


def ensure_token(row: dict) -> None:
    """發這張票證的 Token 現在還可不可以用。不行就跟無效的票證一樣處理（原因只放在 detail，寫稽核用）。"""
    from ..core import api_tokens as _at, auth_db, auth_settings
    t = _at.api_tokens.by_ref(str(row.get("token_ref") or ""))
    if t is None or not t.get("mcp"):
        raise TicketError("TICKET_INVALID", detail={"reason": "token"})
    if not auth_settings.is_enabled():
        if row.get("user_id"):
            raise TicketError("TICKET_INVALID", detail={"reason": "user"})
        return
    uid = row.get("user_id")
    if not uid or t.get("owner_user_id") != uid:
        raise TicketError("TICKET_INVALID", detail={"reason": "owner"})
    u = auth_db.conn().execute("SELECT enabled FROM users WHERE id=?", (int(uid),)).fetchone()
    if not u or not u["enabled"]:
        raise TicketError("TICKET_INVALID", detail={"reason": "user"})


def drop_for_token(token_ref: str) -> None:
    """那張 Token 還沒用掉的票證全部作廢。沒用過 MCP（沒有資料庫）就不動。"""
    if not token_ref or not (_app_settings.data_dir / "mcp.sqlite").exists():
        return
    with _lock:
        _db().execute("DELETE FROM tickets WHERE token_ref=? AND done_file_id IS NULL", (token_ref,))


def upload_done(row: dict, file_id: str) -> None:
    with _lock:
        _db().execute("UPDATE tickets SET done_file_id=?, uses=uses+1 WHERE hash=? AND done_file_id IS NULL",
                      (file_id, row["hash"]))


def download_used(row: dict) -> None:
    """扣一次下載次數。檢查跟扣抵是同一個 UPDATE：同時來的幾個請求不會都看到「還剩一次」。"""
    with _lock:
        cur = _db().execute("UPDATE tickets SET uses=uses+1 WHERE hash=? AND uses<? AND expires>=?",
                            (row["hash"], DOWNLOAD_MAX_USES, time.time()))
    if cur.rowcount != 1:
        raise TicketError("TICKET_INVALID", detail={"reason": "uses"})


def _reset_for_tests() -> None:
    global _conn, _conn_path
    with _lock:
        if _conn is not None:
            _conn.close()
        _conn, _conn_path = None, None
