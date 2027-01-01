"""收文匣：單位共用的收文（`data/doc_inbox.sqlite`，原始公文包在 `data/doc_inbox/<編號>/original.zip`）。

狀態：`new` 待分文 → `open` 辦理中 → `done` 已辦畢；`returned` 退文。

* 這裡**不連公文電子交換系統**：確認收文與退文要到交換系統辦理，這裡記的是單位內部怎麼處理。
* 每次變更都帶 `rev`（樂觀鎖）：兩個人同時分文只有一個成功，另一個收到 409。
* 去重：來文機關＋發文字號＋檔案內容都相同的不收第二次；同字號但內容不同（修正重發）照收並互相標示。
* 收文號每個單位、每一年從 1 編起，刪掉的號碼不重用。
* 看不到的一律回「找不到」，不透露有沒有這一件。
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import io
import json
import logging
import re
import shutil
import sqlite3
import threading
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any, Optional

from . import db, doc_inbox_policy as policy
from . import official_doc_incoming as inc
from . import integrity, zip_guard
from .approval import people
from .approval.errors import FlowError

logger = logging.getLogger(__name__)

STATES = ("new", "open", "done", "returned")
STATE_LABELS = {"new": "待分文", "open": "辦理中", "done": "已辦畢", "returned": "退文"}
ACTION_LABELS = {"received": "收文", "assigned": "分文", "due": "改辦理期限", "done": "辦畢", "sent_back": "退回分文",
                 "returned": "退文", "reopened": "重新辦理", "note": "備註", "deleted": "刪除"}
KEEP_DELETED_DAYS = 365
DAY = 86400.0
MAX_COMMENT = 1000
PAGE_MAX = 200
EXPORT_MAX = 20000

MESSAGES = {
    "LOGIN_REQUIRED": "要先登入",
    "NOT_ENABLED": "收文匣尚未啟用",
    "NOT_FOUND": "找不到這份公文",
    "UNIT_NOT_FOUND": "找不到這個單位",
    "UNIT_NOT_EMPTY": "這個單位還有公文，不能刪除，可以改成停用",
    "NOT_ALLOWED": "你在這個單位的角色不能做這個動作",
    "CONFLICT": "這份公文剛被別人更新過，請重新整理後再試一次",
    "BAD_STATE": "這份公文目前的狀態不能做這個動作",
    "BAD_ASSIGNEE": "這個人不在單位的名單裡，不能分文給對方",
    "BAD_DATE": "辦理期限的日期不正確",
    "COMMENT_REQUIRED": "請填寫原因",
    "BAD_SETTING": "設定的格式不正確",
    "BAD_SUBJECT": "人員或群組的格式不正確",
    "BAD_NAME": "請填寫單位名稱（60 個字以內）",
    "DUPLICATE_NAME": "已經有同名的單位",
    "TOO_MANY": "數量超過上限",
    "BAD_RETENTION": "保留期限要是 0（不自動刪除）到 36500 天之間的整數",
    "AUTH_REQUIRED": "要先啟用帳號登入，才能啟用收文匣（多人共用要分得出是誰）",
    "UNREADABLE": "收文匣的設定檔讀不出來，請檢查資料目錄裡的 doc_inbox.json",
    "FILE_GONE": "原始檔案不在伺服器上，請洽管理員",
    "CONTENT_CHANGED": "這份公文的內容跟收文時的紀錄不同，可能被動過，已經停止使用。請洽管理員",
    "REAUTH_REQUIRED": "這個動作要先確認是你本人",
    "SEAL_UNKNOWN": "沒有辦法確認這份公文有沒有被動過（完整性金鑰不同或讀不到），請洽管理員",
}


def message(code: str) -> str:
    return MESSAGES.get(code, code)


# ------------------------------------------------------------------ 資料庫

def db_path() -> Path:
    from ..config import settings
    return settings.data_dir / "doc_inbox.sqlite"


def files_dir() -> Path:
    from ..config import settings
    return settings.data_dir / "doc_inbox"


def _m1(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS items (
            id TEXT PRIMARY KEY, unit_id TEXT NOT NULL, number TEXT NOT NULL,
            org TEXT NOT NULL DEFAULT '', doc_no TEXT NOT NULL DEFAULT '', subject TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL DEFAULT '', speed TEXT NOT NULL DEFAULT '', secrecy TEXT NOT NULL DEFAULT '',
            meta TEXT NOT NULL, dedupe TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'new', assignee_id INTEGER, assignee_label TEXT NOT NULL DEFAULT '',
            due_date TEXT NOT NULL DEFAULT '', reminded TEXT NOT NULL DEFAULT '[]',
            created_by INTEGER NOT NULL, created_label TEXT NOT NULL, created_at REAL NOT NULL,
            updated_at REAL NOT NULL, closed_at REAL, deleted_at REAL, rev INTEGER NOT NULL DEFAULT 1
        );
        CREATE UNIQUE INDEX IF NOT EXISTS ux_inbox_dedupe ON items(unit_id, dedupe) WHERE deleted_at IS NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS ux_inbox_number ON items(unit_id, number);
        CREATE INDEX IF NOT EXISTS ix_inbox_list ON items(unit_id, deleted_at, created_at);
        CREATE INDEX IF NOT EXISTS ix_inbox_assignee ON items(assignee_id, state);
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, item_id TEXT NOT NULL, ts REAL NOT NULL,
            actor_id INTEGER, actor_label TEXT NOT NULL, action TEXT NOT NULL,
            comment TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS ix_inbox_events ON events(item_id, id);
        CREATE TABLE IF NOT EXISTS counters (unit_id TEXT, year INTEGER, n INTEGER NOT NULL,
            PRIMARY KEY (unit_id, year));
    """)


_SEALED = ("id", "unit_id", "number", "org", "doc_no", "subject", "kind", "speed", "secrecy", "created_label",
           "created_at")


def _sealed(row: Any, meta: dict) -> list:
    """收進來就不會再變的部分（分文、期限、狀態會變，不在裡面）。"""
    return [*(row[k] for k in _SEALED), meta]


def _m2(conn: sqlite3.Connection) -> None:
    """每一件加簽章；已經收進來的在這時候補簽。"""
    if "seal" not in {r[1] for r in conn.execute("PRAGMA table_info(items)")}:
        conn.execute("ALTER TABLE items ADD COLUMN seal TEXT NOT NULL DEFAULT ''")
    signer = integrity.Signer()                         # 金鑰只讀一次：既有公文可能有幾萬件
    with db.tx(conn):
        for (i,) in conn.execute("SELECT id FROM items WHERE seal=''").fetchall():
            r = conn.execute("SELECT * FROM items WHERE id=?", (i,)).fetchone()
            try:
                meta = json.loads(r["meta"])
            except ValueError:                          # 一件壞掉不可以讓整個收文匣打不開；檢查時會列出來
                logger.error("收文 %s 的內容讀不出來，沒有補簽", i)
                continue
            conn.execute("UPDATE items SET seal=? WHERE id=?", (signer.sign("inbox-item", _sealed(r, meta)), i))


_INITED: set[str] = set()
_INIT_LOCK = threading.Lock()


def _conn() -> sqlite3.Connection:
    p = db_path()
    if str(p) not in _INITED or not p.exists():
        with _INIT_LOCK:
            p.parent.mkdir(parents=True, exist_ok=True)
            db.migrate(p, [_m1, _m2])
            try:
                p.chmod(0o600)
            except OSError:
                pass
            _INITED.add(str(p))
    return db.get_conn(p)


def _event(conn, item_id: str, user: dict, action: str, comment: str = "", detail: str = "") -> None:
    conn.execute("INSERT INTO events(item_id, ts, actor_id, actor_label, action, comment, detail)"
                 " VALUES(?,?,?,?,?,?,?)", (item_id, time.time(), user["id"], user["label"], action, comment, detail))


def count_in_unit(unit_id: str) -> int:
    if not db_path().exists():
        return 0
    return _conn().execute("SELECT COUNT(*) FROM items WHERE unit_id=? AND deleted_at IS NULL", (unit_id,)).fetchone()[0]


# ------------------------------------------------------------------ 誰能做什麼

def my_units(uid: int) -> list[dict]:
    """這個人所在的單位：`[{id, name, roles:[…]}]`。"""
    if not policy.is_enabled() or not people.user_enabled(uid):
        return []
    mine = people.subjects_of(uid)
    out = []
    for u in policy.units():
        roles = [r for r in policy.ROLES if mine & people.norm(u[r])]
        if roles:
            out.append({"id": u["id"], "name": u["name"], "roles": roles})
    return out


def roles_in(uid: int, unit_id: str) -> set[str]:
    return next((set(u["roles"]) for u in my_units(uid) if u["id"] == unit_id), set())


def _can_see(uid: int, roles: set[str], item: dict) -> bool:
    if roles & {"clerks", "managers"}:
        return True
    return bool(roles) and item["assignee_id"] == uid


def allowed_actions(uid: int, roles: set[str], item: dict) -> list[str]:
    """這個人現在能對這一件做什麼（畫面的按鈕與端點都看這裡）。"""
    if not _can_see(uid, roles, item):
        return []
    desk, mine, st = bool(roles & {"clerks", "managers"}), item["assignee_id"] == uid, item["state"]
    out = ["note"]
    if desk and st in ("new", "open"):
        out += ["assign", "due", "return"]
    if (desk and st in ("new", "open")) or (mine and st == "open"):
        out.append("done")
    if mine and st == "open":
        out.append("send_back")
    if desk and st in ("done", "returned"):
        out.append("reopen")
    if "clerks" in roles:
        out.append("delete")
    return out


def candidates(unit_id: str) -> list[dict]:
    """可以分給誰：單位名單裡所有啟用中的人。"""
    from . import user_manager
    u = policy.unit(unit_id)
    if u is None:
        return []
    ids = set(people.eligible_users([s for r in policy.ROLES for s in u[r]]))
    rows = [{"id": int(x["id"]), "name": x.get("display_name") or x["username"], "label": people.uid_label(int(x["id"]))}
            for x in user_manager.list_users() if int(x["id"]) in ids]
    return sorted(rows, key=lambda r: r["name"])


# ------------------------------------------------------------------ 收進來

def _sign(value: list) -> str:
    try:
        return integrity.sign("inbox-item", value)
    except integrity.IntegrityKeyError:
        raise FlowError("SEAL_UNKNOWN", 503) from None


def _digest(files: list[tuple[str, bytes]]) -> str:
    """整包的內容（檔名＋內容）。交換表單不算：同一份公文重新下載時它可能不同。"""
    h = hashlib.sha256()
    for name, data in sorted((n, d) for n, d in files if not n.lower().endswith(".sw")):
        h.update(name.encode("utf-8") + b"\0" + hashlib.sha256(data).digest())
    return h.hexdigest()


def split_packages(uploads: list[tuple[str, bytes]]) -> list[tuple[str, list[tuple[str, bytes]]]]:
    """一次選了很多檔案：每個 zip 是一份公文，其他零散的檔案合起來是一份。"""
    zips = [(n, [(n, d)]) for n, d in uploads if n.lower().endswith(".zip")]
    loose = [(n, d) for n, d in uploads if not n.lower().endswith(".zip")]
    if loose and any(n.lower().endswith((".di", ".sw", ".xml", ".so")) for n, _d in loose):
        # 零散選取而且附件裡有 zip：跟本文一起算同一份，不拆開
        by_reader = [z for z in zips if not _looks_like_package(z[1][0][1])]
        zips = [z for z in zips if z not in by_reader]
        loose += [f for z in by_reader for f in z[1]]
    return ([(loose[0][0], loose)] if loose else []) + zips


def _looks_like_package(data: bytes) -> bool:
    try:
        with zip_guard.open_zip(data) as z:             # 過大的也自己算一份，由讀取那一步拒收
            return any(n.lower().endswith((".di", ".sw", ".so")) for n in z.namelist())
    except (zipfile.BadZipFile, ValueError, OSError, RuntimeError, NotImplementedError):
        return True                                     # 壞掉的 zip 自己算一份，錯誤才講得清楚是哪一個


def receive(user: dict, unit_id: str, uploads: list[tuple[str, bytes]]) -> dict:
    """一份公文收進單位的收文匣。回 `{"item": …, "duplicate": bool}`。讀不懂就丟 `IncomingError`。"""
    if "clerks" not in roles_in(user["id"], unit_id):
        raise FlowError("NOT_ALLOWED" if roles_in(user["id"], unit_id) else "UNIT_NOT_FOUND",
                        403 if roles_in(user["id"], unit_id) else 404)
    r = inc.read(uploads)
    f = r["fields"]
    dedupe = hashlib.sha256("\0".join([f["org_code"] or f["org"], f["doc_no"], _digest(r["files"])])
                            .encode("utf-8")).hexdigest()
    conn = _conn()

    def existing():
        return conn.execute("SELECT id FROM items WHERE unit_id=? AND dedupe=? AND deleted_at IS NULL",
                            (unit_id, dedupe)).fetchone()

    row = existing()
    if row:
        return {"item": get(row["id"]), "duplicate": True}
    if len(uploads) == 1 and uploads[0][0].lower().endswith(".zip"):
        original = uploads[0][1]
    else:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for name, data in r["files"]:
                z.writestr(name, data)
        original = buf.getvalue()
    meta = {k: r[k] for k in ("format", "fields", "text", "attachments", "notes", "presentation", "digest")}
    meta["sha256"] = hashlib.sha256(original).hexdigest()
    item_id, now = uuid.uuid4().hex, time.time()
    folder = files_dir() / item_id
    folder.mkdir(parents=True, mode=0o700)
    try:
        path = folder / "original.zip"
        path.write_bytes(original)
        path.chmod(0o600)
        year = _dt.date.today().year - 1911
        with db.tx(conn):
            n = conn.execute("INSERT INTO counters(unit_id, year, n) VALUES(?,?,1)"
                             " ON CONFLICT(unit_id, year) DO UPDATE SET n=n+1 RETURNING n", (unit_id, year)).fetchone()[0]
            conn.execute(
                "INSERT INTO items(id, unit_id, number, org, doc_no, subject, kind, speed, secrecy, created_label,"
                " created_at, meta, dedupe, created_by, updated_at, seal) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (*(fixed := (item_id, unit_id, f"{year}{n:05d}", f["org"][:200], f["doc_no"][:100], f["subject"][:500],
                             f["kind"], f["speed"][:20], f["secrecy"][:20], user["label"], now)),
                 json.dumps(meta, ensure_ascii=False), dedupe, user["id"], now,
                 _sign([*fixed, json.loads(json.dumps(meta, ensure_ascii=False))])))
            _event(conn, item_id, user, "received")
    except sqlite3.IntegrityError:                      # 兩個人同時上傳同一份：另一個先寫進去了
        shutil.rmtree(folder, ignore_errors=True)
        row = existing()
        if row:
            return {"item": get(row["id"]), "duplicate": True}
        raise
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return {"item": get(item_id), "duplicate": False}


# ------------------------------------------------------------------ 讀

_COLS = ("id, unit_id, number, org, doc_no, subject, kind, speed, secrecy, state, assignee_id, assignee_label,"
         " due_date, created_label, created_at, updated_at, closed_at, rev")


def _day_end(iso: str) -> float:
    return _dt.datetime.combine(_dt.date.fromisoformat(iso), _dt.time(23, 59, 59)).timestamp()


def due_state(item: dict, now: Optional[float] = None) -> str:
    """`over` 過了、`soon` 一天內、`later`；沒有期限或已經結案回空字串。"""
    if not item["due_date"] or item["state"] not in ("new", "open"):
        return ""
    left = _day_end(item["due_date"]) - (time.time() if now is None else now)
    return "over" if left < 0 else ("soon" if left <= DAY else "later")


def _row(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["due_state"] = due_state(d)
    return d


def get(item_id: str) -> Optional[dict]:
    r = _conn().execute(f"SELECT {_COLS}, meta, seal FROM items WHERE id=? AND deleted_at IS NULL",  # noqa: S608
                        (item_id,)).fetchone()
    if r is None:
        return None
    d = _row(r)
    d["meta"] = json.loads(d["meta"])
    d["integrity"] = integrity.status("inbox-item", _sealed(d, d["meta"]), d.pop("seal"))
    return d


def for_user(user: dict, item_id: str) -> tuple[dict, set[str]]:
    """這個人看得到的那一件與他的角色；看不到一律 404。"""
    item = get(item_id)
    roles = roles_in(user["id"], item["unit_id"]) if item else set()
    if item is None or not _can_see(user["id"], roles, item):
        raise FlowError("NOT_FOUND", 404)
    return item, roles


def events(item_id: str) -> list[dict]:
    return [dict(r) for r in _conn().execute(
        "SELECT ts, actor_label, action, comment, detail FROM events WHERE item_id=? ORDER BY id", (item_id,))]


def related(user: dict, item: dict) -> list[dict]:
    """同一個機關、同一個字號的其他件（修正重發）。只列這個人看得到的。"""
    if not item["doc_no"]:
        return []
    roles = roles_in(user["id"], item["unit_id"])
    rows = _conn().execute(f"SELECT {_COLS} FROM items WHERE unit_id=? AND org=? AND doc_no=? AND id<>?"  # noqa: S608
                           " AND deleted_at IS NULL ORDER BY created_at LIMIT 20",
                           (item["unit_id"], item["org"], item["doc_no"], item["id"])).fetchall()
    return [{"id": r["id"], "number": r["number"], "created_at": r["created_at"]}
            for r in rows if _can_see(user["id"], roles, dict(r))]


def _scope(user: dict, unit_id: str) -> tuple[str, list]:
    """看得到的範圍：收發人員與主管看整個單位，承辦人只看分給自己的。"""
    parts, args = [], []
    for u in my_units(user["id"]):
        if unit_id and u["id"] != unit_id:
            continue
        if {"clerks", "managers"} & set(u["roles"]):
            parts.append("unit_id=?")
            args.append(u["id"])
        else:
            parts.append("(unit_id=? AND assignee_id=?)")
            args += [u["id"], user["id"]]
    return "(" + (" OR ".join(parts) or "0") + ")", args


def search(user: dict, *, unit_id: str = "", state: str = "", q: str = "", mine: bool = False, overdue: bool = False,
           limit: int = 50, offset: int = 0) -> tuple[list[dict], int]:
    where, args = _scope(user, unit_id)
    where += " AND deleted_at IS NULL"
    if state == "active":
        where += " AND state IN ('new','open')"
    elif state in STATES:
        where += " AND state=?"
        args.append(state)
    if mine:
        where += " AND assignee_id=?"
        args.append(user["id"])
    if overdue:
        where += " AND state IN ('new','open') AND due_date<>'' AND due_date<?"
        args.append(_dt.date.today().isoformat())
    for word in q.split()[:10]:
        like = "%" + re.sub(r"([\\%_])", r"\\\1", word) + "%"
        where += " AND (" + " OR ".join(f"{c} LIKE ? ESCAPE '\\'" for c in
                                        ("subject", "org", "doc_no", "number", "assignee_label")) + ")"
        args += [like] * 5
    conn = _conn()
    total = conn.execute(f"SELECT COUNT(*) FROM items WHERE {where}", args).fetchone()[0]  # noqa: S608
    rows = conn.execute(f"SELECT {_COLS} FROM items WHERE {where}"  # noqa: S608
                        " ORDER BY created_at DESC, number DESC LIMIT ? OFFSET ?", [*args, limit, offset]).fetchall()
    return [_row(r) for r in rows], total


def todo_count(uid: int) -> int:
    """側欄的件數：收發人員與主管的待分文＋分給我辦理中的。"""
    us = my_units(uid)
    if not us or not db_path().exists():
        return 0
    desk = [u["id"] for u in us if {"clerks", "managers"} & set(u["roles"])]
    ids = [u["id"] for u in us]
    sql = f"(state='open' AND assignee_id=? AND unit_id IN ({','.join('?' * len(ids))}))"
    args: list = [uid, *ids]
    if desk:
        sql += f" OR (state='new' AND unit_id IN ({','.join('?' * len(desk))}))"
        args += desk
    return _conn().execute(f"SELECT COUNT(*) FROM items WHERE deleted_at IS NULL AND ({sql})", args).fetchone()[0]  # noqa: S608


def require_intact(item: dict) -> None:
    """內容要拿去用（下載、做 PDF、帶進公文撰擬）之前：跟收進來時一樣才放行。"""
    if item["integrity"] != "ok":
        raise FlowError("CONTENT_CHANGED" if item["integrity"] == "changed" else "SEAL_UNKNOWN", 409)


def original(item: dict) -> bytes:
    require_intact(item)
    try:
        data = (files_dir() / item["id"] / "original.zip").read_bytes()
    except OSError:
        raise FlowError("FILE_GONE", 410) from None
    if hashlib.sha256(data).hexdigest() != item["meta"]["sha256"]:
        raise FlowError("CONTENT_CHANGED", 409)
    return data


def integrity_of(item: dict, *, files: bool = True) -> str:
    """`ok`、`changed` 被動過、`missing` 原始檔不在；其他見 `integrity.check`。`files`：原始檔也重算雜湊。"""
    if item["integrity"] != "ok" or not files:
        return item["integrity"]
    try:
        original(item)
    except FlowError as e:
        return "missing" if e.code == "FILE_GONE" else "changed"
    return "ok"


def reseal() -> dict:
    """金鑰換過之後重新簽章（命令列用）：只簽原始檔的雜湊還對得起來的。簽章對不起來的（`changed`）不碰。"""
    conn, out = _conn(), {"resealed": 0, "changed": [], "missing": []}
    for (i,) in conn.execute("SELECT id FROM items WHERE deleted_at IS NULL ORDER BY created_at").fetchall():
        item = get(i)
        if item is None or item["integrity"] == "ok":
            continue
        try:
            original({**item, "integrity": "ok" if item["integrity"] == "other_key" else "changed"})
        except FlowError as e:
            out["missing" if e.code == "FILE_GONE" else "changed"].append(item["number"])
            continue
        conn.execute("UPDATE items SET seal=? WHERE id=?",
                     (integrity.sign("inbox-item", _sealed(item, item["meta"])), i))
        out["resealed"] += 1
    return out


def verify_all(*, files: bool = True) -> dict:
    """每一件都檢查一次。`files`：原始檔也重算雜湊（命令列）；每日檢查只看資料庫，不逐件讀檔。"""
    out = {"checked": 0, "bad": []}
    for i, number in _conn().execute("SELECT id, number FROM items WHERE deleted_at IS NULL ORDER BY created_at").fetchall():
        try:
            item = get(i)
        except ValueError:                              # 內容那一欄讀不出來
            out["checked"] += 1
            out["bad"].append({"id": i, "number": number, "status": "changed"})
            continue
        if item is None:
            continue
        out["checked"] += 1
        why = integrity_of(item, files=files)
        if why != "ok":
            out["bad"].append({"id": i, "number": item["number"], "status": why})
    return out


def file_of(item: dict, name: str) -> bytes:
    """原始包裡的一個檔案。"""
    for n, data in inc.unpack([("original.zip", original(item))]):
        if n == name:
            return data
    raise FlowError("FILE_GONE", 410)


# ------------------------------------------------------------------ 變更

def _comment(v: Any, *, required: bool = False) -> str:
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]+", " ", v if isinstance(v, str) else "").strip()[:MAX_COMMENT]
    if required and not text:
        raise FlowError("COMMENT_REQUIRED")
    return text


def _date(v: Any) -> str:
    if v in (None, ""):
        return ""
    try:
        return _dt.date.fromisoformat(v).isoformat()
    except (TypeError, ValueError):
        raise FlowError("BAD_DATE") from None


def act(user: dict, item_id: str, action: str, body: Any) -> dict:
    """對一件公文做一個動作。`body["rev"]` 要是畫面上看到的那一版，對不上就 409。"""
    body = body if isinstance(body, dict) else {}
    item, roles = for_user(user, item_id)
    allowed = allowed_actions(user["id"], roles, item)
    if action != "note" and body.get("rev") != item["rev"]:
        raise FlowError("CONFLICT", 409)
    if action not in allowed:
        # 角色本來就不能做的說「不能」；做得到只是狀態不對的說「狀態不對」
        ever = {a for st in STATES for a in allowed_actions(user["id"], roles, {**item, "state": st})}
        raise FlowError("BAD_STATE", 409) if action in ever else FlowError("NOT_ALLOWED", 403)
    note = _comment(body.get("comment"), required=action in ("note", "return", "send_back", "delete"))
    now, new, event, detail = time.time(), {}, action, ""
    if action == "assign":
        who = next((c for c in candidates(item["unit_id"]) if c["id"] == body.get("assignee")), None)
        if who is None:
            raise FlowError("BAD_ASSIGNEE")
        new = {"state": "open", "assignee_id": who["id"], "assignee_label": who["name"], "reminded": "[]"}
        if "due_date" in body:
            new["due_date"] = _date(body["due_date"])
        event, detail = "assigned", who["name"]
    elif action == "due":
        new = {"due_date": _date(body.get("due_date")), "reminded": "[]"}
        detail = new["due_date"].replace("-", "/")
    elif action == "done":
        new = {"state": "done", "closed_at": now}
    elif action == "send_back":
        new, event = {"state": "new", "assignee_id": None, "assignee_label": ""}, "sent_back"
    elif action == "return":
        new, event = {"state": "returned", "closed_at": now}, "returned"
    elif action == "reopen":
        new = {"state": "open" if item["assignee_id"] else "new", "closed_at": None, "reminded": "[]"}
        event = "reopened"
    elif action == "delete":
        new, event = {"deleted_at": now}, "deleted"
    conn = _conn()
    with db.tx(conn):
        if new:
            new["updated_at"] = now
            cur = conn.execute(f"UPDATE items SET {', '.join(k + '=?' for k in new)}, rev=rev+1"  # noqa: S608
                               " WHERE id=? AND rev=? AND deleted_at IS NULL", [*new.values(), item_id, item["rev"]])
            if cur.rowcount != 1:
                raise FlowError("CONFLICT", 409)
        _event(conn, item_id, user, event, note, detail)
    after = {**item, **new, "rev": item["rev"] + (1 if new else 0)}
    if event == "assigned" and after["assignee_id"] != user["id"]:
        from . import doc_inbox_notify
        doc_inbox_notify.assigned(after, note)
    elif event == "sent_back":
        from . import doc_inbox_notify
        unit = policy.unit(item["unit_id"]) or {"clerks": []}
        doc_inbox_notify.sent_back(after, people.eligible_users(unit["clerks"], exclude=user["id"]), user["label"], note)
    return after


# ------------------------------------------------------------------ 期限提醒與清理

def run_reminders(now: Optional[float] = None) -> int:
    """快到期（一天內）提醒承辦人；過期提醒承辦人與單位主管。同一個期限同一個狀態只寄一次，
    **先記成已提醒再寄**。"""
    if not policy.is_enabled() or not db_path().exists():
        return 0
    from . import doc_inbox_notify
    conn, n = _conn(), 0
    for r in conn.execute(f"SELECT {_COLS}, reminded FROM items WHERE deleted_at IS NULL"  # noqa: S608
                          " AND state IN ('new','open') AND due_date<>''").fetchall():
        item = dict(r)
        st, sent = due_state(item, now), json.loads(item["reminded"] or "[]")
        unit = policy.unit(item["unit_id"])
        if st not in ("soon", "over") or st in sent or unit is None:
            continue
        if conn.execute("UPDATE items SET reminded=? WHERE id=? AND reminded=?",
                        (json.dumps(["soon", st] if st == "over" else [st]), item["id"], item["reminded"])).rowcount != 1:
            continue
        # 還沒分出去的提醒收發人員；承辦人已經不在單位名單裡的不寄給他
        if item["assignee_id"] and roles_in(item["assignee_id"], unit["id"]):
            to = {item["assignee_id"]}
        else:
            to = set(people.eligible_users(unit["clerks"]))
        if st == "over":
            to |= set(people.eligible_users(unit["managers"]))
        doc_inbox_notify.due(item, to, st == "over")
        n += 1
    return n


def purge(now: Optional[float] = None) -> int:
    """整件移除：刪除滿 365 天的，與結案超過保留期限的（0 ＝ 不自動刪除）。順便清沒有對應資料的資料夾。"""
    if not db_path().exists():
        return 0
    now = time.time() if now is None else now
    conn, keep = _conn(), policy.retention_days()
    old = [("deleted_at IS NOT NULL AND deleted_at<?", now - KEEP_DELETED_DAYS * DAY)]
    if keep:
        old.append(("deleted_at IS NULL AND state IN ('done','returned') AND closed_at<?", now - keep * DAY))
    n = 0
    for where, cutoff in old:
        for (i,) in conn.execute(f"SELECT id FROM items WHERE {where}", (cutoff,)).fetchall():  # noqa: S608
            with db.tx(conn):                           # 條件再比一次：這期間又被重新開啟的不刪
                gone = conn.execute(f"DELETE FROM items WHERE id=? AND {where}", (i, cutoff)).rowcount  # noqa: S608
                if gone:
                    conn.execute("DELETE FROM events WHERE item_id=?", (i,))
            if gone:
                shutil.rmtree(files_dir() / i, ignore_errors=True)
                n += 1
    known = {r[0] for r in conn.execute("SELECT id FROM items")}
    if files_dir().is_dir():
        for d in files_dir().iterdir():
            if re.fullmatch(r"[0-9a-f]{32}", d.name) and d.name not in known and now - d.stat().st_mtime > DAY:
                shutil.rmtree(d, ignore_errors=True)
    return n
