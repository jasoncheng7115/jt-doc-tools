"""簽核的資格：這個人是誰、一組人 / 群組 / OU 現在對應到哪些可以參與的使用者。

群組與 OU 一律用**即時**的成員判斷，被移出群組、停用的人不算。
"""
from __future__ import annotations

from typing import Any, Optional

from .errors import FlowError

SUBJECT_TYPES = ("user", "group", "ou")
MAX_SUBJECTS = 500


def me(request) -> dict:
    """目前登入者：`{"id": int, "label": "帳號@來源", "admin": bool, "auditor": bool}`。"""
    from .. import permissions, sessions
    u = getattr(getattr(request, "state", None), "user", None)
    if not u or not u.get("user_id"):
        raise FlowError("LOGIN_REQUIRED", 401)
    uid = int(u["user_id"])
    return {"id": uid, "label": sessions.user_label(u) or str(uid),
            "admin": permissions.is_admin(uid), "auditor": permissions.is_auditor(uid)}


def check_subjects(v: Any) -> list[dict]:
    """檢查並正規化一組對象；格式不對丟 `ValueError`（訊息是 `BAD_SUBJECT` 或 `TOO_MANY`）。"""
    from ..permissions import canon_subject_key      # OU 的 DN 走權限系統同一道正規化
    if v is None:
        return []
    if not isinstance(v, list):
        raise ValueError("BAD_SUBJECT")
    out: list[dict] = []
    for s in v:
        if not isinstance(s, dict):
            raise ValueError("BAD_SUBJECT")
        st, sk = s.get("type"), str(s.get("key") or "").strip()
        if st not in SUBJECT_TYPES or not sk or len(sk) > 500:
            raise ValueError("BAD_SUBJECT")
        if st in ("user", "group") and not sk.isdigit():
            raise ValueError("BAD_SUBJECT")
        item = {"type": st, "key": canon_subject_key(st, sk)}
        if item not in out:
            out.append(item)
    if len(out) > MAX_SUBJECTS:
        raise ValueError("TOO_MANY")
    return out


def subjects_of(uid: int) -> set[tuple[str, str]]:
    from .. import permissions
    return {(str(a), str(b)) for a, b in permissions.subjects_for_user(int(uid))}


def norm(subjects: list[dict]) -> set[tuple[str, str]]:
    # 組織單位的鍵跟登入算出來的一樣正規化：設定與案件裡可能存著 v1.17.51 以前原樣存的 `OU=…`
    from ..permissions import canon_subject_key
    return {(s["type"], canon_subject_key(s["type"], str(s["key"]))) for s in subjects or []}


def matches(uid: int, subjects: list[dict]) -> bool:
    want = norm(subjects)
    if not want:
        return False
    if not user_enabled(uid):
        return False
    return bool(subjects_of(uid) & want)


def admin_disabled_ids() -> set[int]:
    """管理員停用的帳號（目錄帳號登入時看這個擋，`list_users` 沒有帶出來）。"""
    from .. import auth_db
    try:
        return {int(r[0]) for r in auth_db.conn().execute("SELECT id FROM users WHERE admin_disabled=1")}
    except Exception:  # noqa: BLE001 — 舊資料庫沒有這個欄位：沒有人被停用
        return set()


def directory_pending(u: Optional[dict], admin_off: Optional[set] = None) -> bool:
    """目錄同步進來、還沒登入過本站的帳號（「未啟用」不是「停用」）：登入一次就會啟用。

    AD 端停用的、管理員停用的、上次完整掃描已經不在目錄裡的都不算。
    """
    if not u or u.get("enabled", True) or u.get("source") not in ("ldap", "ad") or u.get("last_login_at"):
        return False
    if u.get("dir_disabled") or u.get("directory_missing"):
        return False
    off = admin_off if admin_off is not None else admin_disabled_ids()
    return int(u["id"]) not in off


def can_take_part(u: Optional[dict], admin_off: Optional[set] = None) -> bool:
    """可以當申請者、審核者：啟用中，或還沒登入過的目錄帳號（使用者 2026-11-06：要算進去；
    AD 環境很多主管從沒登入過，不算的話送出時一律人數不足）。他們要登入一次才能真的審核，
    登入時就會啟用。"""
    return bool(u) and (bool(u.get("enabled", True)) or directory_pending(u, admin_off))


def user_enabled(uid: int) -> bool:
    from .. import user_manager
    return can_take_part(user_manager.get_by_id(int(uid)))


def eligible_users(subjects: list[dict], exclude: Optional[int] = None) -> list[int]:
    """這組人 / 群組 / OU 現在對應到哪些可以參與的使用者（排除 `exclude`；見 `can_take_part`）。"""
    from .. import user_manager
    want = norm(subjects)
    if not want:
        return []
    off = admin_disabled_ids()
    out = []
    for u in user_manager.list_users():
        uid = int(u["id"])
        if exclude is not None and uid == int(exclude):
            continue
        if can_take_part(u, off) and subjects_of(uid) & want:
            out.append(uid)
    return out


def pending_users(subjects: list[dict], exclude: Optional[int] = None) -> int:
    """這組人 / 群組 / OU 裡，還沒登入過本站的目錄帳號有幾位（排除 `exclude`）——
    已經算進人數，模擬時提醒「他們要登入一次才能審核」。"""
    from .. import user_manager
    want = norm(subjects)
    if not want:
        return 0
    off = admin_disabled_ids()
    return sum(1 for u in user_manager.list_users()
               if (exclude is None or int(u["id"]) != int(exclude))
               and directory_pending(u, off) and subjects_of(int(u["id"])) & want)


def uid_label(uid: int) -> str:
    from .. import user_manager
    u = user_manager.get_by_id(int(uid)) or {}
    name = u.get("username") or str(uid)
    return f"{name}@{u['source']}" if u.get("source") else name
