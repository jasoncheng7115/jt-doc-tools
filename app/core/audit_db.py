"""Audit database schema + async write queue.

Stored at ``data/audit.sqlite``. Single table ``audit_events``.

**Concurrency model**: every audit write goes through a single background
writer thread that owns the only write connection. Caller does
``log_event(...)`` which puts a record on a queue and returns immediately —
no SQLite contention, no request blocked even under burst load.

Read paths (admin viewer, log forwarder bookmarking) open per-thread read
connections via ``db.get_conn`` — WAL mode lets them read in parallel with
the writer.
"""
from __future__ import annotations

import atexit
import contextvars
import json
import logging
import queue
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Optional

from . import db as _db

logger = logging.getLogger(__name__)


# ---------- schema migrations ----------

def _m1_initial(conn: sqlite3.Connection) -> None:
    conn.executescript("""
    CREATE TABLE audit_events (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        ts              REAL NOT NULL,                  -- epoch seconds
        username        TEXT NOT NULL DEFAULT '',       -- '' for anonymous
        ip              TEXT NOT NULL DEFAULT '',
        event_type      TEXT NOT NULL,                  -- 'login_success' / 'tool_invoke' / ...
        target          TEXT NOT NULL DEFAULT '',       -- e.g. tool_id, user being modified
        details_json    TEXT NOT NULL DEFAULT '{}'      -- arbitrary JSON
    );
    CREATE INDEX idx_audit_ts ON audit_events(ts DESC);
    CREATE INDEX idx_audit_user ON audit_events(username, ts DESC);
    CREATE INDEX idx_audit_event ON audit_events(event_type, ts DESC);

    -- Bookmark for the log forwarder worker (max id already shipped to
    -- external destinations). One row per destination; here we keep a single
    -- row keyed 'forward' for the simple case.
    CREATE TABLE forward_state (
        key             TEXT PRIMARY KEY,
        last_forwarded_id INTEGER NOT NULL DEFAULT 0,
        updated_at      REAL NOT NULL DEFAULT 0
    );
    """)


def _m2_chain(conn: sqlite3.Connection) -> None:
    """v2：每一筆加簽章、前後相連（`audit_chain`）。升級以前的紀錄不補簽。"""
    from . import audit_chain
    audit_chain.schema(conn)


MIGRATIONS = [_m1_initial, _m2_chain]


def audit_db_path() -> Path:
    from ..config import settings
    return settings.data_dir / "audit.sqlite"


def init() -> None:
    path = audit_db_path()
    final = _db.migrate(path, MIGRATIONS)
    logger.info("audit DB ready at %s (schema v%d)", path, final)


def conn():
    return _db.get_conn(audit_db_path())


# ---------- async write queue ----------
# Background thread owns the single write connection. `log_event` is
# fire-and-forget; the queue is unbounded but in practice events are tiny
# (~200 bytes) and the writer can sustain >10k/s on slow disks.

_WRITE_Q: "queue.Queue[Optional[tuple]]" = queue.Queue()
_WRITER_THREAD: Optional[threading.Thread] = None
_WRITER_LOCK = threading.Lock()


def _open_writer(path: Path) -> sqlite3.Connection:
    # Open a private connection (NOT via get_conn) — we want it pinned to
    # this thread alone with no thread-local sharing surprises.
    write_conn = sqlite3.connect(
        str(path), timeout=10.0, isolation_level=None, check_same_thread=True,
    )
    write_conn.execute("PRAGMA journal_mode=WAL")
    write_conn.execute("PRAGMA synchronous=NORMAL")
    write_conn.execute("PRAGMA busy_timeout=10000")
    return write_conn


def _writer_loop() -> None:
    """Drain `_WRITE_Q`, write to a dedicated connection. Sentinel = None.

    資料庫路徑**每一筆都再確認一次**：原本在執行緒啟動時就固定，資料目錄之後換了
    （測試切換暫存資料目錄）就一直寫到舊的那一個 —— 讀的那邊永遠讀不到
    （v1.17.0：`test_notify.py` 先啟動了寫入執行緒，之後的登入稽核測試全部讀不到）。
    正式環境資料目錄不會變，這裡只是一次路徑比較。"""
    path = audit_db_path()
    if not path.exists():
        init()                          # 命令列先於服務執行時，資料表還沒建
    from . import audit_chain
    write_conn = _open_writer(path)
    while True:
        item = _WRITE_Q.get()
        if item is None:  # shutdown sentinel
            audit_chain.write_head(write_conn, force=True)
            break
        now_path = audit_db_path()
        if now_path != path:
            try:
                write_conn.close()
            except Exception:
                pass
            init()                      # 新目錄的資料表可能還沒建
            path, write_conn = now_path, _open_writer(now_path)
        event_type, target = item[3], item[4]
        try:
            try:
                audit_chain.write(write_conn, item)
            except sqlite3.Error:
                # 資料庫檔在執行中被換掉（還原備份）：舊連線不能用了，重開再寫一次
                write_conn.close()
                init()
                write_conn = _open_writer(path)
                audit_chain.write(write_conn, item)
        except Exception as exc:
            # Last resort: log to stderr; we don't have anywhere safer to put
            # an audit-write failure note.
            logger.error("audit write failed: %s — event=%s/%s",
                         exc, event_type, target)
    try:
        write_conn.close()
    except Exception:
        pass


def _ensure_writer() -> None:
    global _WRITER_THREAD
    with _WRITER_LOCK:
        if _WRITER_THREAD is None or not _WRITER_THREAD.is_alive():
            _WRITER_THREAD = threading.Thread(
                target=_writer_loop, name="audit-writer", daemon=True
            )
            _WRITER_THREAD.start()
            _flush_at_exit()


#: 這個網頁請求處理期間寫了哪些事件。放可變的 list 而不是值：處理函式跑在另一個
#: 工作或執行緒（複製過的 context），只有同一個物件兩邊才都看得到。
_REQUEST_EVENTS: contextvars.ContextVar[Optional[list]] = contextvars.ContextVar(
    "audit_request_events", default=None)


def watch_request() -> list:
    """從這裡開始收集這個請求寫的事件名稱（`access_audit` 用來判斷有沒有漏記）。"""
    seen: list = []
    _REQUEST_EVENTS.set(seen)
    return seen


_EXIT_HOOKED = False


def _flush_at_exit() -> None:
    """行程結束前把佇列寫完。寫入執行緒是 daemon，主程式一結束就跟著消失 ——
    命令列工具（`jtdt auth disable`、`jtdt reset-password`…）記完就結束，
    那一筆因此從來沒有寫進去（v1.17.88 實測 6 次遺失 6 次）。服務停止時也一樣。"""
    global _EXIT_HOOKED
    if not _EXIT_HOOKED:
        _EXIT_HOOKED = True
        atexit.register(shutdown)


def log_event(
    event_type: str,
    *,
    username: str = "",
    ip: str = "",
    target: str = "",
    details: Optional[dict[str, Any]] = None,
) -> None:
    """Enqueue an audit event. Returns immediately — actual DB write is async.

    `event_type` is a short snake_case identifier (see CLAUDE.md spec for
    the canonical list). `target` is the natural object of the action
    (tool_id, modified user's username, etc). `details` may carry anything
    JSON-serialisable; sensitive fields (password, full bearer token) MUST
    be omitted by the caller — we don't scrub here.
    """
    seen = _REQUEST_EVENTS.get()
    if seen is not None:
        seen.append(event_type)
    _ensure_writer()
    _WRITE_Q.put((
        time.time(),
        username or "",
        ip or "",
        event_type,
        target or "",
        json.dumps(details or {}, ensure_ascii=False),
    ))


#: 停止時等寫入執行緒多久。要比等資料庫的鎖（10 秒）長，又要比系統強制結束服務（15 秒）短。
STOP_WAIT = 13.0


def shutdown() -> None:
    """Stop the writer thread gracefully (drains remaining queue first)."""
    if _WRITER_THREAD is None or not _WRITER_THREAD.is_alive():
        return                          # 沒有人在收：放了結束記號，下一個寫入執行緒一啟動就會結束
    _WRITE_Q.put(None)
    _WRITER_THREAD.join(timeout=STOP_WAIT)
    if _WRITER_THREAD.is_alive():
        logger.error("audit writer did not finish within %ss: %d event(s) not written", STOP_WAIT, _WRITE_Q.qsize())
