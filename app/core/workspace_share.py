"""工作區檔案分享（第一期：檢視、下載；v1.17.70 起）。

使用者 2026-12-13 交的規格、討論後的決定在 `docs-share/workspace-share/spec-draft-v0.md`。

## 規則

- **以單一檔案為單位**，沿用工作區：檔案還是在擁有者的 `data/workspace/u<擁有者>/<file_id>/`，不複製到別人那裡。
- **對象**：使用者、群組（含巢狀）、組織單位（OU 鍵走 `permissions.canon_subject_key`）；每個對象各自一組權限
  （`view` / `download` / `edit`；download 與 edit 都隱含 view）。群組與 OU 的成員**每次存取時即時判斷**。
- **誰可以存取**：每次都重新檢查 —— 功能開著、分享沒有撤銷也沒到期、擁有者帳號還啟用、檔案還在、
  存取的人（啟用中）屬於某個對象。擁有者本人走自己的工作區，不經分享。
- **誰可以管理**：只有擁有者能分享、修改、撤銷（還要有「分享工作區檔案」功能權限）；管理員可以撤銷任何分享，
  但看不到檔案內容；被分享的人不能再分享。
- **保留期限**：分享中的檔案不被工作區的保留期限清掉；撤銷或到期後，從那個時間點重新起算（`retention_marks`）。
- **未啟用登入時沒有這個功能**（只有一個共用工作區，分享沒有意義）。

資料：`<資料目錄>/workspace_shares.sqlite`（進每日備份）；設定：`<資料目錄>/workspace_share.json`（進設定備份）。
"""
from __future__ import annotations

import logging
import math
import re
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Optional

from . import atomic_json, db

log = logging.getLogger(__name__)

#: 功能權限 id（角色設定裡跟工具一起勾；見 `roles.FEATURE_PERMISSIONS`）
PERMISSION_ID = "workspace-share"

SUBJECT_TYPES = ("user", "group", "ou")
SHARE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
FILE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
MAX_TARGETS = 200

_DEFAULTS: dict[str, Any] = {
    #: 管理員的總開關（預設關）
    "enabled": False,
    #: 分享到期時間的上限（天）
    "max_days": 30,
    #: 通知裡寫不寫檔名（預設不寫：檔名本身可能就是機敏資訊）
    "notify_filename": False,
    #: 到期前幾天提醒擁有者（0 = 不提醒）
    "remind_days": 3,
    #: 多人共編（第二期）：擁有者可以給「可編輯」、對方用辦公文件編輯器一起編。關掉時既有的編輯權一律不作用
    "coedit": True,
    "updated_at": 0.0,
}

MESSAGES = {
    "DISABLED": "檔案分享沒有啟用。",
    "AUTH_REQUIRED": "要先啟用登入才能使用檔案分享。",
    "NO_PERMISSION": "你沒有分享檔案的權限，請洽管理員。",
    "NOT_FOUND": "檔案不存在。",
    "BAD_TARGET": "分享對象格式不對（使用者、群組或組織單位）。",
    "TOO_MANY_TARGETS": f"分享對象最多 {MAX_TARGETS} 個。",
    "SELF_TARGET": "不用分享給自己。",
    "UNKNOWN_USER": "分享對象裡有不存在的使用者。",
    "BAD_EXPIRES": "到期時間不對（要在現在之後，而且不超過上限天數）。",
    "BAD_SETTINGS": "設定值不對。",
    "NO_ACCESS": "這個分享不存在、已經撤銷或到期，或你不在分享對象裡。",
}


class ShareError(Exception):
    def __init__(self, code: str, status: int = 400):
        super().__init__(code)
        self.code = code
        self.status = status
        self.message = MESSAGES.get(code, code)


# --------------------------------------------------------------------------- 設定

_LOCK = threading.Lock()
_cache: Optional[dict[str, Any]] = None


def _settings_path() -> Path:
    from ..config import settings
    return settings.data_dir / "workspace_share.json"


def get() -> dict[str, Any]:
    global _cache
    with _LOCK:
        if _cache is None:
            out = dict(_DEFAULTS)
            p = _settings_path()
            try:
                if p.exists():
                    import json
                    raw = json.loads(p.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        out.update({k: raw[k] for k in _DEFAULTS if k in raw})
            except Exception:                       # noqa: BLE001 —— 讀不出來就當預設（預設是關的）
                log.warning("workspace_share.json 讀不出來，當作預設", exc_info=True)
            _cache = out
        return dict(_cache)


def save(new: dict[str, Any]) -> dict[str, Any]:
    global _cache
    cur = get()
    out = dict(cur)
    if "enabled" in new:
        out["enabled"] = bool(new["enabled"])
        if out["enabled"] and not _auth_enabled():
            raise ShareError("AUTH_REQUIRED", 409)
    for k, lo, hi in (("max_days", 1, 3650), ("remind_days", 0, 30)):
        if k in new:
            try:
                v = int(new[k])
            except (TypeError, ValueError):
                raise ShareError("BAD_SETTINGS") from None
            if not lo <= v <= hi:
                raise ShareError("BAD_SETTINGS")
            out[k] = v
    if "notify_filename" in new:
        out["notify_filename"] = bool(new["notify_filename"])
    if "coedit" in new:
        out["coedit"] = bool(new["coedit"])
    out["updated_at"] = time.time()
    with _LOCK:
        atomic_json.write_json(_settings_path(), out)
        _cache = dict(out)
    return dict(out)


def _auth_enabled() -> bool:
    try:
        from . import auth_settings
        return auth_settings.is_enabled()
    except Exception:                               # noqa: BLE001
        return False


def is_enabled() -> bool:
    """功能開著、登入開著、工作區開著才算。"""
    if not get()["enabled"] or not _auth_enabled():
        return False
    from . import workspace
    return workspace.is_enabled()


def can_share(user_id: Optional[int]) -> bool:
    """這個帳號可不可以把自己的檔案分享出去（功能權限，角色可勾；管理員一律可以）。"""
    if not user_id or not is_enabled():
        return False
    from . import permissions
    return permissions.user_can_use_tool(int(user_id), PERMISSION_ID)


# --------------------------------------------------------------------------- 資料庫

def db_path() -> Path:
    from ..config import settings
    return settings.data_dir / "workspace_shares.sqlite"


def _m1_initial(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS shares (
            id          TEXT PRIMARY KEY,
            owner_uid   INTEGER NOT NULL,
            file_id     TEXT NOT NULL,
            created_at  REAL NOT NULL,
            updated_at  REAL NOT NULL,
            expires_at  REAL NOT NULL,
            ended_at    REAL,               -- 撤銷的時間；NULL＝沒有撤銷（到期看 expires_at）
            reminded_at REAL,               -- 到期前提醒過擁有者的時間
            created_by  TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS ix_shares_owner_file ON shares(owner_uid, file_id);
        CREATE TABLE IF NOT EXISTS share_targets (
            share_id     TEXT NOT NULL REFERENCES shares(id) ON DELETE CASCADE,
            subject_type TEXT NOT NULL,
            subject_key  TEXT NOT NULL,
            can_view     INTEGER NOT NULL DEFAULT 1,
            can_download INTEGER NOT NULL DEFAULT 0,
            can_edit     INTEGER NOT NULL DEFAULT 0,
            added_at     REAL NOT NULL,
            PRIMARY KEY (share_id, subject_type, subject_key)
        );
        CREATE INDEX IF NOT EXISTS ix_targets_subject ON share_targets(subject_type, subject_key);
    """)


def _m2_permanent(conn: sqlite3.Connection) -> None:
    """長期分享（v1.17.71，客戶：常態共用的檔案由管理員設成不到期，其他分享照樣受上限管）。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(shares)")}
    if "permanent" not in cols:
        conn.execute("ALTER TABLE shares ADD COLUMN permanent INTEGER NOT NULL DEFAULT 0")


_MIGRATIONS = [_m1_initial, _m2_permanent]

#: 長期分享的到期時間（9999-12-31）。用一個很遠的時間而不是 NULL：所有「還沒到期」的判斷
#: （`expires_at > now`）不用改就成立；對外一律回 `expires_at: null`＋`permanent: true`，不露出這個值。
PERMANENT_AT = 253402300799.0
_INITED: set[str] = set()
_INIT_LOCK = threading.Lock()


def conn() -> sqlite3.Connection:
    p = db_path()
    key = str(p)
    if key not in _INITED:
        with _INIT_LOCK:
            if key not in _INITED:
                p.parent.mkdir(parents=True, exist_ok=True)
                db.migrate(p, _MIGRATIONS)
                _INITED.add(key)
    return db.get_conn(p)


def reset_for_tests() -> None:
    global _cache
    with _LOCK:
        _cache = None
    _INITED.clear()


# --------------------------------------------------------------------------- 小工具

def _owner_key(owner_uid: int) -> str:
    return f"u{int(owner_uid)}"


def _file_meta(owner_uid: int, file_id: str) -> Optional[dict]:
    from . import workspace
    if not FILE_ID_RE.match(file_id or ""):
        return None
    return workspace.find_for_key(_owner_key(owner_uid), file_id)


def file_path(owner_uid: int, file_id: str) -> Optional[tuple[Path, dict]]:
    """擁有者那一份的實際路徑（呼叫端一定已經過 `access()` 檢查）。"""
    from . import workspace
    meta = _file_meta(owner_uid, file_id)
    if not meta:
        return None
    p = workspace._root() / _owner_key(owner_uid) / file_id / f"file{meta['ext']}"   # noqa: SLF001
    return (p, meta) if p.is_file() else None


def _user_ok(uid: int) -> bool:
    """帳號存在、啟用中、沒有被管理員停用。"""
    from . import user_manager
    u = user_manager.get_by_id(int(uid))
    if not u or not u.get("enabled"):
        return False
    try:
        from . import auth_db
        r = auth_db.conn().execute("SELECT admin_disabled FROM users WHERE id=?", (int(uid),)).fetchone()
        if r and r[0]:
            return False
    except Exception:                               # noqa: BLE001 —— 舊資料庫沒有這個欄位
        pass
    return True


def _subjects_of(uid: int) -> set[tuple[str, str]]:
    from . import permissions
    return {(str(a), str(b)) for a, b in permissions.subjects_for_user(int(uid))}


def _clean_targets(raw: Any, owner_uid: int) -> list[dict]:
    from . import permissions, user_manager
    if not isinstance(raw, list):
        raise ShareError("BAD_TARGET")
    if len(raw) > MAX_TARGETS:
        raise ShareError("TOO_MANY_TARGETS")
    out: dict[tuple[str, str], dict] = {}
    for t in raw:
        if not isinstance(t, dict):
            raise ShareError("BAD_TARGET")
        st = str(t.get("type") or "")
        sk = str(t.get("key") or "").strip()
        if st not in SUBJECT_TYPES or not sk or len(sk) > 1024:
            raise ShareError("BAD_TARGET")
        sk = permissions.canon_subject_key(st, sk)
        if st == "user":
            if not sk.isdigit():
                raise ShareError("BAD_TARGET")
            if int(sk) == int(owner_uid):
                raise ShareError("SELF_TARGET")
            if not user_manager.get_by_id(int(sk)):
                raise ShareError("UNKNOWN_USER")
        edit = bool(t.get("edit"))
        download = bool(t.get("download"))
        out[(st, sk)] = {"type": st, "key": sk, "view": True, "download": download, "edit": edit}
    return list(out.values())


def _is_permanent(r) -> bool:
    try:
        return bool(r["permanent"])
    except (IndexError, KeyError):
        return False


def _expires_out(r):
    """對外的到期時間：長期分享回 None（畫面寫「長期」，不顯示 9999 年）。"""
    return None if _is_permanent(r) else r["expires_at"]


def _row_to_share(r: sqlite3.Row, targets: list[dict]) -> dict:
    now = time.time()
    active = r["ended_at"] is None and r["expires_at"] > now and bool(targets)
    return {"id": r["id"], "owner_uid": r["owner_uid"], "file_id": r["file_id"],
            "created_at": r["created_at"], "updated_at": r["updated_at"], "expires_at": _expires_out(r),
            "permanent": _is_permanent(r), "ended_at": r["ended_at"], "active": active, "targets": targets}


def _targets(c: sqlite3.Connection, share_id: str) -> list[dict]:
    return [{"type": t["subject_type"], "key": t["subject_key"], "view": bool(t["can_view"]),
             "download": bool(t["can_download"]), "edit": bool(t["can_edit"]), "added_at": t["added_at"]}
            for t in c.execute("SELECT * FROM share_targets WHERE share_id=? ORDER BY added_at, subject_type, subject_key",
                               (share_id,))]


def _current_row(c: sqlite3.Connection, owner_uid: int, file_id: str) -> Optional[sqlite3.Row]:
    """這個檔案現在那一筆分享（沒撤銷的）；沒有回 None。"""
    return c.execute("SELECT * FROM shares WHERE owner_uid=? AND file_id=? AND ended_at IS NULL "
                     "ORDER BY created_at DESC LIMIT 1", (int(owner_uid), file_id)).fetchone()


# --------------------------------------------------------------------------- 擁有者：查 / 設 / 撤銷

def get_share(owner_uid: int, file_id: str) -> Optional[dict]:
    c = conn()
    r = _current_row(c, owner_uid, file_id)
    return _row_to_share(r, _targets(c, r["id"])) if r else None


def set_share(owner_uid: int, file_id: str, targets: Any, expires_at: Any, by: str = "") -> tuple[dict, list[dict]]:
    """建立或整個換掉這個檔案的分享對象與到期時間。回 (分享, 這次新加的對象)。

    targets 空的＝撤銷。只有擁有者能呼叫（路由先確認擁有者與 `can_share`）。
    """
    if not is_enabled():
        raise ShareError("DISABLED", 404)
    if not _file_meta(owner_uid, file_id):
        raise ShareError("NOT_FOUND", 404)
    clean = _clean_targets(targets, owner_uid)
    if not clean:
        revoke(owner_uid, file_id, by=by)
        return {"id": "", "file_id": file_id, "active": False, "targets": []}, []
    now = time.time()
    c = conn()
    cur = _current_row(c, owner_uid, file_id)
    if cur is not None and _is_permanent(cur) and cur["expires_at"] > now:
        exp = PERMANENT_AT                          # 管理員設的長期分享：擁有者改對象不改到期（送來的到期日不管）
    else:
        try:
            exp = float(expires_at)
        except (TypeError, ValueError):
            raise ShareError("BAD_EXPIRES") from None
        if not math.isfinite(exp) or exp <= now + 60 or exp > now + get()["max_days"] * 86400 + 60:
            raise ShareError("BAD_EXPIRES")
    with db.tx(c):
        r = _current_row(c, owner_uid, file_id)
        if r and r["expires_at"] <= now:            # 到期的那筆就當結束，另開新的
            c.execute("UPDATE shares SET ended_at=? WHERE id=?", (r["expires_at"], r["id"]))
            r = None
        if r:
            sid = r["id"]
            before = {(t["subject_type"], t["subject_key"]) for t in
                      c.execute("SELECT subject_type, subject_key FROM share_targets WHERE share_id=?", (sid,))}
            c.execute("UPDATE shares SET expires_at=?, updated_at=?, reminded_at=NULL WHERE id=?", (exp, now, sid))
            c.execute("DELETE FROM share_targets WHERE share_id=?", (sid,))
        else:
            sid = secrets.token_hex(16)
            before = set()
            c.execute("INSERT INTO shares(id, owner_uid, file_id, created_at, updated_at, expires_at, created_by) "
                      "VALUES (?,?,?,?,?,?,?)", (sid, int(owner_uid), file_id, now, now, exp, by[:120]))
        for t in clean:
            c.execute("INSERT INTO share_targets(share_id, subject_type, subject_key, can_view, can_download, can_edit, added_at)"
                      " VALUES (?,?,?,?,?,?,?)", (sid, t["type"], t["key"], 1, int(t["download"]), int(t["edit"]), now))
    _settle(owner_uid, file_id)                      # 換掉的對象可能少了編輯權
    added = [t for t in clean if (t["type"], t["key"]) not in before]
    return get_share(owner_uid, file_id), added


def revoke(owner_uid: int, file_id: str, by: str = "") -> bool:
    """撤銷這個檔案的分享（擁有者或管理員）。回有沒有撤銷到東西。"""
    c = conn()
    now = time.time()
    with db.tx(c):
        cur = c.execute("UPDATE shares SET ended_at=?, updated_at=? WHERE owner_uid=? AND file_id=? AND ended_at IS NULL",
                        (now, now, int(owner_uid), file_id))
    _settle(owner_uid, file_id)
    return cur.rowcount > 0


def _settle(owner_uid: int, file_id: str) -> None:
    """分享改好之後：等正在進行的共編存檔寫完。回去之後就不會再有用舊權限寫進來的內容。"""
    from . import doc_commit
    doc_commit.barrier(f"u{int(owner_uid)}-{file_id}")


def revoke_by_id(share_id: str, by: str = "") -> Optional[dict]:
    """管理員用：照分享編號撤銷。回撤銷前的那筆（看不到檔案內容，只有編號與擁有者）。"""
    if not SHARE_ID_RE.match(share_id or ""):
        return None
    c = conn()
    r = c.execute("SELECT * FROM shares WHERE id=? AND ended_at IS NULL", (share_id,)).fetchone()
    if not r:
        return None
    now = time.time()
    with db.tx(c):
        c.execute("UPDATE shares SET ended_at=?, updated_at=? WHERE id=?", (now, now, share_id))
    _settle(r["owner_uid"], r["file_id"])
    return dict(r)


def share_counts(owner_uid: int) -> dict[str, int]:
    """擁有者的工作區清單用：哪些檔案正在分享、分享給幾個對象。"""
    c = conn()
    now = time.time()
    out: dict[str, int] = {}
    for r in c.execute("SELECT s.file_id, COUNT(t.subject_key) AS n FROM shares s JOIN share_targets t ON t.share_id=s.id "
                       "WHERE s.owner_uid=? AND s.ended_at IS NULL AND s.expires_at>? GROUP BY s.id",
                       (int(owner_uid), now)):
        out[r["file_id"]] = int(r["n"])
    return out


def share_ends(owner_uid: int) -> dict[str, Optional[float]]:
    """擁有者的工作區清單用：正在分享的檔案，分享到什麼時候（同一個檔有好幾筆分享取最晚的）。

    畫面拿它算「預計什麼時候清除」：分享中不清，分享結束後保留期限才從結束時間重新算
    （`retention_marks`）。提早撤銷的話會更早，所以畫面寫「預計」。"""
    c = conn()
    now = time.time()
    out: dict[str, float] = {}
    for r in c.execute("SELECT file_id, MAX(expires_at) AS e FROM shares WHERE owner_uid=? AND ended_at IS NULL "
                       "AND expires_at>? GROUP BY file_id", (int(owner_uid), now)):
        out[r["file_id"]] = None if float(r["e"]) >= PERMANENT_AT else float(r["e"])   # None＝長期分享
    return out


# --------------------------------------------------------------------------- 被分享的人

def access(user_id: Optional[int], share_id: str) -> Optional[dict]:
    """這個人能不能經這個分享存取那個檔案。可以 → {share_id, owner_uid, file_id, view, download, edit, expires_at}；
    不行一律 None（不說原因，避免拿來探測）。每次存取都要呼叫，不可以快取結果。"""
    if not user_id or not is_enabled() or not SHARE_ID_RE.match(share_id or ""):
        return None
    c = conn()
    r = c.execute("SELECT * FROM shares WHERE id=?", (share_id,)).fetchone()
    now = time.time()
    if not r or r["ended_at"] is not None or r["expires_at"] <= now:
        return None
    owner = int(r["owner_uid"])
    if int(user_id) == owner:
        return None                                 # 擁有者走自己的工作區；自己開連結確認走 owner_access()
    if not _user_ok(int(user_id)) or not _user_ok(owner):
        return None
    meta = _file_meta(owner, r["file_id"])
    if not meta:
        return None
    mine = _subjects_of(int(user_id))
    perms = {"view": False, "download": False, "edit": False}
    for t in _targets(c, share_id):
        if (t["type"], t["key"]) in mine:
            for k in perms:
                perms[k] = perms[k] or t[k]
    if not perms["view"]:
        return None
    # 可編輯只對辦公文件有意義，而且要管理員開著多人共編（關掉時既有的編輯權一律不作用）
    if perms["edit"] and not (get().get("coedit") and is_editable_ext(meta.get("ext", ""))):
        perms["edit"] = False
    return {"share_id": share_id, "owner_uid": owner, "file_id": r["file_id"], "expires_at": _expires_out(r),
            "permanent": _is_permanent(r), **perms}


def owner_access(user_id: Optional[int], share_id: str) -> Optional[dict]:
    """擁有者打開自己的分享連結，確認連結與內容（issue #68）。不是擁有者、已撤銷、已到期一律 None。

    跟 `access()` 分開：共編與「與我共用」只認被分享的人，擁有者要編輯是從自己的工作區開。"""
    if not user_id or not is_enabled() or not SHARE_ID_RE.match(share_id or ""):
        return None
    r = conn().execute("SELECT * FROM shares WHERE id=? AND owner_uid=?", (share_id, int(user_id))).fetchone()
    if not r or r["ended_at"] is not None or r["expires_at"] <= time.time():
        return None
    if not _user_ok(int(user_id)) or not _file_meta(int(user_id), r["file_id"]):
        return None
    return {"share_id": share_id, "owner_uid": int(user_id), "file_id": r["file_id"], "expires_at": _expires_out(r),
            "permanent": _is_permanent(r), "view": True, "download": True, "edit": False, "mine": True}


def shared_with_me(user_id: int) -> list[dict]:
    """「與我共用」：別人分享給我、現在還能存取的檔案。"""
    if not user_id or not is_enabled():
        return []
    from . import user_manager
    from .sessions import user_label
    c = conn()
    now = time.time()
    mine = _subjects_of(int(user_id))
    if not mine:
        return []
    cand: dict[str, None] = {}
    for st, sk in mine:
        for r in c.execute("SELECT t.share_id FROM share_targets t JOIN shares s ON s.id=t.share_id "
                           "WHERE t.subject_type=? AND t.subject_key=? AND s.ended_at IS NULL AND s.expires_at>?",
                           (st, sk, now)):
            cand[r["share_id"]] = None
    out = []
    for sid in cand:
        a = access(user_id, sid)
        if not a:
            continue
        meta = _file_meta(a["owner_uid"], a["file_id"]) or {}
        owner = user_manager.get_by_id(a["owner_uid"]) or {}
        out.append({"share_id": sid, "file_id": a["file_id"], "name": meta.get("name", ""), "ext": meta.get("ext", ""),
                    "size": meta.get("size", 0), "saved_at": meta.get("saved_at", 0),
                    "owner": owner.get("display_name") or user_label(owner) or "", "owner_info": person(a["owner_uid"]),
                    "view": a["view"], "download": a["download"], "edit": a["edit"], "expires_at": a["expires_at"],
                    "permanent": a["permanent"]})
    out.sort(key=lambda x: x["saved_at"], reverse=True)
    return out


def users_for_targets(targets: Iterable[dict], exclude: Optional[int] = None) -> list[int]:
    """這組對象現在對應到哪些啟用中的帳號（發通知用；排除擁有者）。"""
    from . import permissions, user_manager
    want = {(t["type"], permissions.canon_subject_key(t["type"], str(t["key"]))) for t in targets}
    if not want:
        return []
    out = []
    for u in user_manager.list_users():
        uid = int(u["id"])
        if exclude is not None and uid == int(exclude):
            continue
        if not u.get("enabled") or not _user_ok(uid):
            continue
        if _subjects_of(uid) & want:
            out.append(uid)
    return out


# --------------------------------------------------------------------------- 保留期限、刪檔、刪帳號

def retention_marks() -> dict[tuple[str, str], float]:
    """工作區清檔用：{(user_key, file_id): 從什麼時候開始算保留期限}。

    正在分享的＝無限大（不清）；分享結束（撤銷或到期）的＝結束的時間（從那時起重新算）。
    """
    c = conn()
    now = time.time()
    out: dict[tuple[str, str], float] = {}
    for r in c.execute("SELECT owner_uid, file_id, expires_at, ended_at FROM shares"):
        k = (_owner_key(r["owner_uid"]), r["file_id"])
        if r["ended_at"] is None and r["expires_at"] > now:
            mark = math.inf
        else:
            mark = r["ended_at"] if r["ended_at"] is not None else r["expires_at"]
        out[k] = max(out.get(k, 0.0), mark)
    return out


def forget_file(owner_uid: int, file_id: str) -> None:
    """檔案被刪掉：分享一併刪除（不留指向不存在檔案的分享）。"""
    c = conn()
    with db.tx(c):
        c.execute("DELETE FROM shares WHERE owner_uid=? AND file_id=?", (int(owner_uid), file_id))


def forget_owner(owner_uid: int) -> int:
    c = conn()
    with db.tx(c):
        cur = c.execute("DELETE FROM shares WHERE owner_uid=?", (int(owner_uid),))
    return cur.rowcount


def forget_user_target(uid: int) -> None:
    """帳號被刪：從所有分享對象裡拿掉（群組 / OU 對象照留，成員即時判斷）。"""
    c = conn()
    with db.tx(c):
        c.execute("DELETE FROM share_targets WHERE subject_type='user' AND subject_key=?", (str(int(uid)),))


# --------------------------------------------------------------------------- 管理員

def list_all(limit: int = 500) -> list[dict]:
    """管理頁：所有正在分享的（只有編號、擁有者、檔名、對象數、到期；看不到內容）。"""
    from . import user_manager
    from .sessions import user_label
    c = conn()
    now = time.time()
    out = []
    for r in c.execute("SELECT * FROM shares WHERE ended_at IS NULL AND expires_at>? ORDER BY created_at DESC LIMIT ?",
                       (now, int(limit))):
        meta = _file_meta(r["owner_uid"], r["file_id"]) or {}
        owner = user_manager.get_by_id(r["owner_uid"]) or {}
        n = c.execute("SELECT COUNT(*) FROM share_targets WHERE share_id=?", (r["id"],)).fetchone()[0]
        out.append({"id": r["id"], "owner": user_label(owner) if owner else str(r["owner_uid"]),
                    "name": meta.get("name", ""), "targets": int(n), "created_at": r["created_at"],
                    "expires_at": _expires_out(r), "permanent": _is_permanent(r)})
    return out


def set_permanent(share_id: str, on: bool, by: str = "") -> Optional[dict]:
    """管理員：把一筆正在進行的分享設成長期（不到期、檔案不被保留期限清掉），或改回一般分享。

    改回一般分享時到期日＝現在起算「分享到期上限」天，到期前照常提醒擁有者。
    回改之前的那筆（給稽核）；找不到（不存在、已撤銷、已到期）回 None。"""
    if not SHARE_ID_RE.match(share_id or ""):
        return None
    c = conn()
    now = time.time()
    r = c.execute("SELECT * FROM shares WHERE id=? AND ended_at IS NULL AND expires_at>?", (share_id, now)).fetchone()
    if not r:
        return None
    with db.tx(c):
        if on:
            c.execute("UPDATE shares SET permanent=1, expires_at=?, reminded_at=NULL, updated_at=? WHERE id=?",
                      (PERMANENT_AT, now, share_id))
        elif _is_permanent(r):
            c.execute("UPDATE shares SET permanent=0, expires_at=?, reminded_at=NULL, updated_at=? WHERE id=?",
                      (now + int(get()["max_days"]) * 86400, now, share_id))
    return dict(r)


def due_reminders(now: Optional[float] = None) -> list[dict]:
    """快到期、還沒提醒過的分享（排程呼叫，提醒擁有者後記 reminded_at）。"""
    days = int(get().get("remind_days") or 0)
    if days <= 0 or not is_enabled():
        return []
    now = time.time() if now is None else now
    c = conn()
    rows = [dict(r) for r in c.execute("SELECT * FROM shares WHERE ended_at IS NULL AND reminded_at IS NULL "
                                       "AND expires_at>? AND expires_at<=?", (now, now + days * 86400))]
    with db.tx(c):
        for r in rows:
            c.execute("UPDATE shares SET reminded_at=? WHERE id=?", (now, r["id"]))
    return rows


# --------------------------------------------------------------------------- 預覽（「只能檢視」不交出原檔）

#: 可以畫成頁面圖片的格式；其餘（錄音、純文字以外的）只能下載
PDF_EXTS = (".pdf",)
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".tif", ".tiff")
OFFICE_EXTS = (".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".odg", ".doc", ".xls", ".ppt")
TEXT_EXTS = (".txt", ".md", ".json")
#: 預覽頁數上限（超過的只看得到前面這些頁，避免一次算幾百頁）
MAX_PREVIEW_PAGES = 200
#: 文字檔預覽最多讀這麼多字元
MAX_TEXT_CHARS = 200_000


def person(uid: int) -> dict:
    """畫面上人名旁的卡片要的資料：顯示名稱、帳號（帳號@來源）、認證來源。同名不同來源靠這個分。"""
    from . import user_manager
    from .sessions import user_label
    u = user_manager.get_by_id(int(uid)) or {}
    return {"name": u.get("display_name") or u.get("username") or "", "account": user_label(u) if u else "",
            "source": str(u.get("source") or "")}


def is_editable_ext(ext: str) -> bool:
    """辦公文件編輯器開得了的格式（共編只限這些；跟 `office_editor.EDIT_EXTS` 同一份）。"""
    from . import office_editor
    return (ext or "").lower() in office_editor.EDIT_EXTS


def can_coedit(user_id: int, share_id: str) -> bool:
    """這個人現在能不能用辦公文件編輯器一起編這份（分享有編輯權、編輯器準備好、本人有編輯器的權限）。"""
    a = access(user_id, share_id)
    if not a or not a["edit"]:
        return False
    from . import office_editor, permissions
    return office_editor.is_ready() and permissions.user_can_use_tool(int(user_id), office_editor.TOOL_ID)


def preview_kind(ext: str) -> str:
    ext = (ext or "").lower()
    if ext in PDF_EXTS or ext in OFFICE_EXTS:
        return "pages"
    if ext in IMAGE_EXTS:
        return "image"
    if ext in TEXT_EXTS:
        return "text"
    return "none"


def _version(p: Path) -> str:
    st = p.stat()
    return f"{st.st_mtime_ns:x}-{st.st_size:x}"


def _preview_dir() -> Path:
    from ..config import settings
    d = settings.temp_dir / "ws_share_preview"
    d.mkdir(parents=True, exist_ok=True)
    return d


_preview_locks: dict[str, threading.Lock] = {}
_preview_guard = threading.Lock()


def preview_pdf(owner_uid: int, file_id: str) -> Optional[Path]:
    """畫頁面用的 PDF：PDF 就是原檔；Office 先轉 PDF，快取在暫存區（照內容版本，內容改了自動換新）。
    暫存區的檔不算擁有者的工作區額度，跟著暫存清理自動刪。會阻塞（轉檔幾秒），路由要丟到執行緒。"""
    fp = file_path(owner_uid, file_id)
    if not fp:
        return None
    src, meta = fp
    ext = meta.get("ext", "").lower()
    if ext in PDF_EXTS:
        return src
    if ext not in OFFICE_EXTS:
        return None
    out = _preview_dir() / f"u{int(owner_uid)}-{file_id}-{_version(src)}.pdf"
    if out.exists():
        return out
    with _preview_guard:
        lk = _preview_locks.setdefault(str(out), threading.Lock())
    with lk:
        if out.exists():
            return out
        from . import office_convert
        tmp = out.with_suffix(".part.pdf")
        office_convert.convert_to_pdf(src, tmp)
        tmp.replace(out)
    return out


def page_count(owner_uid: int, file_id: str) -> int:
    p = preview_pdf(owner_uid, file_id)
    if not p:
        return 0
    import fitz
    with fitz.open(str(p)) as doc:
        return min(doc.page_count, MAX_PREVIEW_PAGES)


def render_page(owner_uid: int, file_id: str, page: int, width: int = 1200) -> Optional[bytes]:
    """第 page 頁（從 0 算）畫成 PNG。寬度夾在 200～2000。"""
    width = max(200, min(int(width), 2000))
    p = preview_pdf(owner_uid, file_id)
    if not p:
        return None
    import fitz
    with fitz.open(str(p)) as doc:
        if not 0 <= page < min(doc.page_count, MAX_PREVIEW_PAGES):
            return None
        pg = doc[page]
        zoom = width / max(1.0, pg.rect.width)
        return pg.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False).tobytes("png")


def render_image(owner_uid: int, file_id: str, width: int = 1600) -> Optional[bytes]:
    """圖片檔重新畫成 PNG（縮到 width 以內）：檢視時不交出原檔（含 EXIF 等中繼資料）。"""
    fp = file_path(owner_uid, file_id)
    if not fp or fp[1].get("ext", "").lower() not in IMAGE_EXTS:
        return None
    import io
    from PIL import Image
    width = max(200, min(int(width), 2400))
    with Image.open(fp[0]) as im:
        im.seek(0)
        im = im.convert("RGB")
        if im.width > width:
            im = im.resize((width, max(1, round(im.height * width / im.width))))
        buf = io.BytesIO()
        im.save(buf, "PNG")
        return buf.getvalue()


def read_text(owner_uid: int, file_id: str) -> Optional[str]:
    fp = file_path(owner_uid, file_id)
    if not fp or fp[1].get("ext", "").lower() not in TEXT_EXTS:
        return None
    with open(fp[0], "r", encoding="utf-8", errors="replace") as f:
        return f.read(MAX_TEXT_CHARS)


# --------------------------------------------------------------------------- 通知

#: 站內通知匣列出最近多少天內分享給我的（跟作業通知一起，從分享紀錄推導，不另開通知表）
INBOX_DAYS = 14


def inbox_items(user_id: int, seen_at: float, limit: int = 20) -> list[dict]:
    """站內通知匣：最近分享給我的（還能存取的）。未讀＝加進對象的時間晚於上次查看。

    站內通知匣在登入後的畫面裡、本人點了就看得到檔名 → 一律帶檔名；「預設不寫檔名」管的是
    Email / Telegram / Zulip 這類送出站外的通知（`notify_added`）。"""
    if not user_id or not is_enabled():
        return []
    from . import user_manager
    from .sessions import user_label
    c = conn()
    now = time.time()
    mine = _subjects_of(int(user_id))
    best: dict[str, float] = {}
    for st, sk in mine:
        for r in c.execute("SELECT t.share_id, t.added_at FROM share_targets t JOIN shares s ON s.id=t.share_id "
                           "WHERE t.subject_type=? AND t.subject_key=? AND s.ended_at IS NULL AND s.expires_at>? "
                           "AND t.added_at>?", (st, sk, now, now - INBOX_DAYS * 86400)):
            best[r["share_id"]] = max(best.get(r["share_id"], 0.0), float(r["added_at"]))
    out = []
    for sid, added in sorted(best.items(), key=lambda x: -x[1])[:limit]:
        a = access(user_id, sid)
        if not a:
            continue
        owner = user_manager.get_by_id(a["owner_uid"]) or {}
        meta = _file_meta(a["owner_uid"], a["file_id"]) or {}
        out.append({"kind": "share", "id": sid, "owner": owner.get("display_name") or user_label(owner),
                    "owner_info": person(a["owner_uid"]),
                    "filename": meta.get("name", ""), "at": added,
                    "unread": added > seen_at, "link": f"/workspace/shared/{sid}"})
    return out


def notify_added(owner_uid: int, share: dict, added: list[dict], base_url: str = "") -> None:
    """新加的對象發通知（Email / Telegram / Zulip…，照每個人的通知設定）。背景執行緒呼叫。
    只寫「誰分享了檔案給你」＋連結；檔名照管理員設定（預設不寫）。"""
    if not added or not share.get("id"):
        return
    from . import notify_channels, notify_settings, user_manager, workspace
    from .sessions import user_label
    owner = user_manager.get_by_id(int(owner_uid)) or {}
    who = owner.get("display_name") or user_label(owner) or "（不明）"
    link = f"{base_url.rstrip('/')}/workspace/shared/{share['id']}" if base_url else f"/workspace/shared/{share['id']}"
    name = ""
    if get().get("notify_filename"):
        name = (_file_meta(owner_uid, share["file_id"]) or {}).get("name", "")
    subject = f"{who} 分享了一個檔案給你"
    text = f"{who} 在文件工具箱分享了一個檔案給你" + (f"：{name}" if name else "") + f"。\n開啟：{link}\n（要登入才看得到）"
    for uid in users_for_targets(added, exclude=owner_uid):
        try:
            channels, merged = notify_settings.resolve_for_user(workspace.key_for_user_id(uid))
            if channels:
                notify_channels.broadcast(merged, channels, subject, text, None, None)
        except Exception:                           # noqa: BLE001 —— 通知失敗不影響分享本身
            log.warning("分享通知失敗（使用者 %s）", uid, exc_info=True)


def site_base_url() -> str:
    """排程發的提醒沒有請求可以看 → 只用通知設定的站台網址（沒填就不放完整網址）。"""
    try:
        from . import notify_settings
        return (notify_settings.get().get("site_url") or "").strip()
    except Exception:                               # noqa: BLE001
        return ""


def remind_owners(base_url: str = "") -> int:
    """快到期的分享提醒擁有者（排程呼叫）。回提醒了幾筆。"""
    from . import notify_channels, notify_settings, workspace
    n = 0
    for r in due_reminders():
        try:
            channels, merged = notify_settings.resolve_for_user(workspace.key_for_user_id(int(r["owner_uid"])))
            if not channels:
                continue
            days = max(1, round((r["expires_at"] - time.time()) / 86400))
            link = f"{base_url.rstrip('/')}/workspace" if base_url else "/workspace"
            notify_channels.broadcast(merged, channels, "你分享的檔案快到期了",
                                      f"你在文件工具箱分享的一個檔案將在 {days} 天內到期，到期後別人就看不到了。\n"
                                      f"要延長請到工作區修改分享。\n前往工作區：{link}", None, None)
            n += 1
        except Exception:                           # noqa: BLE001
            log.warning("分享到期提醒失敗", exc_info=True)
    return n
