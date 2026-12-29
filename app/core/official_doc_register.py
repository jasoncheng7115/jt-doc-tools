"""收發文登記與期限（`data/official_doc_register.sqlite`）。

記的是**自己經手的公文**：收到哪一份、哪天要辦完；發出哪一份、每個受文機關收到了沒。
這裡不連交換中心，所以「送達」是使用者到交換系統看過之後自己勾的，不是系統查到的。

交換期限依〈經濟部商工電子公文交換服務使用條款〉（115.01.08）第四條：
* 發文後 24～72 小時內要看發送結果，還沒接收的改寄紙本；
* 14 個日曆天沒登入更新狀態，那一份就視為沒有送達；
* 收、發文完成 90 個日曆天之後，交換系統裡的檔案不能再下載。
政府機關之間的交換期限依各機關規定，每一筆都可以關掉交換期限的提醒（`track`）。

* 每個人只看得到自己的；沒有啟用登入時是單機模式，全部看得到。
* 刪除是軟刪除，365 天後才真的移除（`purge_deleted`）；沒刪的不會自動清掉。
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from . import db

logger = logging.getLogger(__name__)

HOUR, DAY = 3600.0, 86400.0
DIRECTIONS = ("in", "out")
STATUSES = ("open", "done")
#: 每一位受文者：等確認、已接收、已改寄紙本
RECIPIENT_STATES = ("waiting", "received", "paper")
MAX_RECIPIENTS = 200
KEEP_DELETED_DAYS = 365
LIST_LIMIT = 1000

#: 期限代碼 → （說明樣板, 從收發時間起算的秒數）。`due` 是使用者自己填的辦理期限，另外算。
OUT_RULES = (("check", 24 * HOUR), ("paper", 72 * HOUR), ("expire", 14 * DAY))
DOWNLOAD_AFTER = 90 * DAY
DOWNLOAD_WARN = 7 * DAY
LABELS = {
    "check": "到交換系統查看發送結果",
    "paper": "還沒接收的改寄紙本",
    "expire": "登入交換系統更新狀態的最後期限",
    "download": "交換系統停止提供檔案下載",
    "due": "辦理期限",
}


class RegisterError(ValueError):
    """填的內容不能用（呼叫端回 400）。"""


def db_path() -> Path:
    from ..config import settings
    return settings.data_dir / "official_doc_register.sqlite"


def _m1(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS entries (
            id          TEXT PRIMARY KEY,
            owner_uid   INTEGER,
            direction   TEXT NOT NULL,
            kind        TEXT NOT NULL DEFAULT '',
            subject     TEXT NOT NULL,
            org         TEXT NOT NULL DEFAULT '',
            doc_no      TEXT NOT NULL DEFAULT '',
            doc_date    TEXT NOT NULL DEFAULT '',
            event_at    REAL NOT NULL,
            due_date    TEXT NOT NULL DEFAULT '',
            status      TEXT NOT NULL DEFAULT 'open',
            track       INTEGER NOT NULL DEFAULT 1,
            recipients  TEXT NOT NULL DEFAULT '[]',
            note        TEXT NOT NULL DEFAULT '',
            case_id     TEXT NOT NULL DEFAULT '',
            notice      TEXT NOT NULL DEFAULT '',
            notified    TEXT NOT NULL DEFAULT '[]',
            created_at  REAL NOT NULL,
            updated_at  REAL NOT NULL,
            deleted_at  REAL
        );
        CREATE INDEX IF NOT EXISTS idx_odr_owner ON entries(owner_uid, deleted_at, event_at);
    """)


_INITED: set[str] = set()
_INIT_LOCK = threading.Lock()


def _conn() -> sqlite3.Connection:
    p = db_path()
    if str(p) not in _INITED or not p.exists():
        with _INIT_LOCK:
            p.parent.mkdir(parents=True, exist_ok=True)
            db.migrate(p, [_m1])
            try:
                p.chmod(0o600)               # 主旨、機關名稱都在裡面
            except OSError:
                pass
            _INITED.add(str(p))
    return db.get_conn(p)


def _text(v: Any, limit: int) -> str:
    return re.sub(r"[\x00-\x1f\x7f]+", " ", v if isinstance(v, str) else "").strip()[:limit]


def _date(v: Any, message: str) -> str:
    v = _text(v, 10)
    if v:
        try:
            _dt.date.fromisoformat(v)
        except ValueError:
            raise RegisterError(message) from None
    return v


def _recipients(v: Any) -> list[dict]:
    out = []
    for r in (v if isinstance(v, list) else [])[:MAX_RECIPIENTS]:
        if not isinstance(r, dict) or not _text(r.get("name"), 80):
            continue
        out.append({"name": _text(r.get("name"), 80), "kind": _text(r.get("kind"), 10),
                    "state": r.get("state") if r.get("state") in RECIPIENT_STATES else "waiting"})
    return out


def _clean(raw: dict, *, partial: bool) -> dict:
    """使用者送來的欄位 → 能寫進資料庫的欄位。`partial`：只處理有送來的（修改）。"""
    out: dict[str, Any] = {}
    for key, limit in (("kind", 20), ("subject", 300), ("org", 80), ("doc_no", 60), ("note", 1000)):
        if key in raw or not partial:
            out[key] = _text(raw.get(key), limit)
    for key, message in (("doc_date", "發文日期不正確。"), ("due_date", "辦理期限不正確。")):
        if key in raw or not partial:
            out[key] = _date(raw.get(key), message)
    if "event_at" in raw or not partial:
        at = raw.get("event_at")
        now = time.time()
        if at in (None, ""):
            out["event_at"] = now
        elif isinstance(at, bool) or not isinstance(at, (int, float)) or not 0 < at <= now + DAY:
            raise RegisterError("收發時間不正確。")
        else:
            out["event_at"] = float(at)
    if "recipients" in raw or not partial:
        out["recipients"] = json.dumps(_recipients(raw.get("recipients")), ensure_ascii=False)
    if "track" in raw or not partial:
        out["track"] = 1 if raw.get("track", True) else 0
    if raw.get("status") in STATUSES:
        out["status"] = raw["status"]
    if ("subject" in out) and not out["subject"]:
        raise RegisterError("請填主旨。")
    return out


def add(owner_uid: Optional[int], direction: str, raw: dict, *, case_id: str = "",
        notice: Optional[dict] = None) -> dict:
    if direction not in DIRECTIONS:
        raise RegisterError("收發別不正確。")
    f = _clean(raw, partial=False)
    now = time.time()
    f.update(id=uuid.uuid4().hex, owner_uid=owner_uid, direction=direction, case_id=case_id,
             notice=json.dumps(notice, ensure_ascii=False) if notice else "",
             created_at=now, updated_at=now)
    cols = list(f)
    _conn().execute(f"INSERT INTO entries ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",  # noqa: S608 —— 欄名是這裡自己列的
                    [f[c] for c in cols])
    return get(owner_uid, f["id"])


def _scope(owner_uid: Optional[int], everyone: bool) -> tuple[str, list]:
    if everyone:
        return "1=1", []
    # `IS`：NULL 對 NULL 也成立；登入的人看不到沒有擁有者的（未啟用登入時建立的）
    return "owner_uid IS ?", [owner_uid]


def get(owner_uid: Optional[int], entry_id: str, *, everyone: bool = False) -> Optional[dict]:
    where, args = _scope(owner_uid, everyone)
    row = _conn().execute(f"SELECT * FROM entries WHERE id=? AND deleted_at IS NULL AND {where}",  # noqa: S608
                          [entry_id, *args]).fetchone()
    return _public(row) if row else None


def listing(owner_uid: Optional[int], *, everyone: bool = False, direction: str = "",
            status: str = "", q: str = "") -> list[dict]:
    where, args = _scope(owner_uid, everyone)
    sql = f"SELECT * FROM entries WHERE deleted_at IS NULL AND {where}"  # noqa: S608
    if direction in DIRECTIONS:
        sql, args = sql + " AND direction=?", [*args, direction]
    if status in STATUSES:
        sql, args = sql + " AND status=?", [*args, status]
    for word in q.split()[:8]:
        like = "%" + re.sub(r"([\\%_])", r"\\\1", word) + "%"
        cols = ("subject", "org", "doc_no", "note", "recipients")
        sql += " AND (" + " OR ".join(f"{c} LIKE ? ESCAPE '\\'" for c in cols) + ")"
        args = [*args, *([like] * len(cols))]
    rows = _conn().execute(sql + " ORDER BY event_at DESC, created_at DESC LIMIT ?",
                           [*args, LIST_LIMIT]).fetchall()
    return [_public(r) for r in rows]


def update(owner_uid: Optional[int], entry_id: str, raw: dict, *, everyone: bool = False) -> Optional[dict]:
    old = get(owner_uid, entry_id, everyone=everyone)
    if not old:
        return None
    f = _clean(raw, partial=True)
    if "recipients" in f and "status" not in f and old["direction"] == "out":
        # 每一位都確認過就辦完；又改回等確認的，跟著打開
        rs = json.loads(f["recipients"])
        if rs:
            f["status"] = "done" if all(r["state"] != "waiting" for r in rs) else "open"
    if "due_date" in f and f["due_date"] != old["due_date"] or "event_at" in f and f["event_at"] != old["event_at"]:
        f["notified"] = "[]"                  # 期限改了：重新提醒
    f["updated_at"] = time.time()
    where, args = _scope(owner_uid, everyone)
    _conn().execute(f"UPDATE entries SET {', '.join(c + '=?' for c in f)} WHERE id=? AND {where}",  # noqa: S608
                    [*f.values(), entry_id, *args])
    return get(owner_uid, entry_id, everyone=everyone)


def delete(owner_uid: Optional[int], entry_id: str, *, everyone: bool = False) -> bool:
    where, args = _scope(owner_uid, everyone)
    return _conn().execute(f"UPDATE entries SET deleted_at=? WHERE id=? AND deleted_at IS NULL AND {where}",  # noqa: S608
                           [time.time(), entry_id, *args]).rowcount > 0


def purge_deleted(days: int = KEEP_DELETED_DAYS) -> int:
    if not db_path().exists():
        return 0
    return _conn().execute("DELETE FROM entries WHERE deleted_at IS NOT NULL AND deleted_at < ?",
                           (time.time() - days * DAY,)).rowcount


# ------------------------------------------------------------------ 期限

def _day_end(iso: str) -> float:
    return _dt.datetime.combine(_dt.date.fromisoformat(iso), _dt.time(23, 59, 59)).timestamp()


def deadlines(e: dict, now: Optional[float] = None) -> list[dict]:
    """這一筆還有哪些期限：`[{code, at, state}]`，照時間排。`state`：`over` 過了、`soon` 快到、`later`。

    辦完的不再算辦理與送達的期限；檔案下載期限不管辦完了沒都算（辦完了一樣要記得存檔）。"""
    now = time.time() if now is None else now
    out = []
    if e["due_date"] and e["status"] == "open":
        out.append(("due", _day_end(e["due_date"]), DAY))
    if e["track"]:
        if e["direction"] == "out" and e["status"] == "open":
            out += [(c, e["event_at"] + s, 12 * HOUR if c != "expire" else 2 * DAY) for c, s in OUT_RULES]
        end = e["event_at"] + DOWNLOAD_AFTER
        if now < end:
            out.append(("download", end, DOWNLOAD_WARN))
    rows = [{"code": c, "at": at, "state": "over" if now >= at else ("soon" if at - now <= warn else "later")}
            for c, at, warn in out]
    return sorted(rows, key=lambda r: r["at"])


def _public(row: sqlite3.Row) -> dict:
    e = dict(row)
    e["recipients"] = json.loads(e["recipients"] or "[]")
    e["notified"] = json.loads(e["notified"] or "[]")
    e["notice"] = json.loads(e["notice"]) if e["notice"] else None
    e["track"] = bool(e["track"])
    e["deadlines"] = deadlines(e)
    return e


# ------------------------------------------------------------------ 提醒
#
# 每小時看一次：剛到「快到期」或「過期」的寄一次通知，同一個期限的同一個狀態只寄一次。
# 發文的 24 小時、72 小時是「到了才要做」的事，所以到了才寄；辦理期限前一天就寄。

_NOTIFY_AT = {"due": ("soon", "over"), "check": ("over",), "paper": ("over",), "expire": ("soon",),
              "download": ("soon",)}
_STOP = threading.Event()
_THREAD: Optional[threading.Thread] = None


def pending_reminders(now: Optional[float] = None) -> list[tuple[dict, dict, list[str]]]:
    """`[(登記, 要講的那一個期限, 要記成已提醒的代碼)]`。一筆一次最多講一件：最近到的那一個；
    服務停了幾天再起來時，不會把錯過的每一個都補寄一遍。"""
    now = time.time() if now is None else now
    if not db_path().exists():
        return []
    out = []
    for row in _conn().execute("SELECT * FROM entries WHERE deleted_at IS NULL"
                               " AND (status='open' OR (track=1 AND event_at > ?))",
                               (now - DOWNLOAD_AFTER,)).fetchall():
        e = _public(row)
        hit = [d for d in deadlines(e, now) if d["state"] in _NOTIFY_AT[d["code"]]]
        keys = [f"{d['code']}:{d['state']}" for d in hit]
        fresh = [d for d, k in zip(hit, keys) if k not in e["notified"]]
        if fresh:
            out.append((e, fresh[-1], sorted(set(e["notified"]) | set(keys))))
    return out


def run_reminders(now: Optional[float] = None) -> int:
    """寄出該提醒的。**先記成已提醒再寄**：寄信失敗會寫記錄，但不會每小時重寄一次。"""
    n = 0
    for e, d, keys in pending_reminders(now):
        _conn().execute("UPDATE entries SET notified=? WHERE id=?", (json.dumps(keys), e["id"]))
        if e["owner_uid"] is not None:
            _remind(e, d)
            n += 1
    return n


def _remind(e: dict, d: dict) -> None:
    from . import seal_notify
    what = LABELS[d["code"]]
    when = _dt.datetime.fromtimestamp(d["at"]).strftime("%Y/%m/%d" if d["code"] == "due" else "%Y/%m/%d %H:%M")
    over = d["state"] == "over"
    head = f"公文期限{'已到' if over else '快到了'}：{what}"
    subject = f"{head}（{e['subject'][:60]}）"
    link = _link(e["id"])
    fallback = "請登入本站，在「公文撰擬 → 收發文登記」查看。"
    waiting = "、".join(r["name"] for r in e["recipients"] if r["state"] == "waiting")[:300]
    rows = [("收發別", "收文" if e["direction"] == "in" else "發文"), ("主旨", e["subject"][:200]),
            ("發文字號", e["doc_no"]), ("期限", when)]
    if e["direction"] == "out" and waiting and d["code"] in ("check", "paper", "expire"):
        rows.append(("還沒確認的機關", waiting))
    text = "\n".join([subject] + [f"{k}：{v}" for k, v in rows if v]
                     + [f"開啟登記：{link}" if link else fallback])
    html, images = seal_notify.email_card(
        headline=head, badge="已到期" if over else "快到期", badge_kind="error" if over else "pending",
        rows=rows, link=link, action_text="開啟登記", fallback_note=fallback,
        footer="這封信只包含主旨、字號與期限，不含公文內容。")
    seal_notify._send([int(e["owner_uid"])], subject, text, html, images)


def _link(entry_id: str) -> str:
    try:
        from . import notify_settings
        base = (notify_settings.get().get("site_url") or "").strip()
    except Exception:  # noqa: BLE001
        base = ""
    return f"{base.rstrip('/')}/tools/official-doc/register?id={entry_id}" if base else ""


def start_reminders() -> None:
    global _THREAD
    if _THREAD is not None and _THREAD.is_alive():
        return
    _STOP.clear()
    _THREAD = threading.Thread(target=_loop, name="official-doc-reminder", daemon=True)
    _THREAD.start()


def _loop() -> None:
    while not _STOP.wait(120 if not _loop.ran else HOUR):      # type: ignore[attr-defined]
        _loop.ran = True                                       # type: ignore[attr-defined]
        try:
            run_reminders()
        except Exception:  # noqa: BLE001 —— 一次失敗不可以讓之後都不提醒
            logger.exception("公文期限提醒失敗")
        try:
            from . import doc_inbox
            doc_inbox.run_reminders()
        except Exception:  # noqa: BLE001
            logger.exception("收文匣期限提醒失敗")


_loop.ran = False                                              # type: ignore[attr-defined]
