"""重要的動作之前再確認一次是本人：登入後很久、或離開座位沒有鎖螢幕時，不可以直接決行或發文。

* 剛登入（或剛確認過）10 分鐘內不再問。確認的時間記在那一個登入工作階段裡，別台電腦的不算。
* 啟用兩步驟驗證的輸入驗證碼；其他人輸入登入密碼（本機、LDAP / AD）。用企業入口登入、又沒有啟用
  兩步驟驗證的人沒有可以在這裡輸入的東西，要重新登入。
* 答錯跟登入失敗算在一起（同一套鎖定），另外同一個人 10 分鐘內錯 5 次就停 10 分鐘。
* **只認網頁的登入工作階段**：API Token 沒有辦法確認是不是本人在操作。
"""
from __future__ import annotations

import threading
import time
from typing import Any, Optional

from . import audit_db, auth_db, auth_settings, db, sessions
from .approval.errors import FlowError

WINDOW = 600.0
MAX_FAILS = 5
_LOCK = threading.Lock()
_fails: dict[int, list[float]] = {}
_used: dict[int, tuple[str, float]] = {}                # 用過的驗證碼不可以再用一次


class ReauthError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def _session(request: Any) -> Optional[dict]:
    """這個請求的登入工作階段（要跟目前的使用者是同一個人）。"""
    user = getattr(request.state, "user", None) or {}
    token = request.cookies.get(sessions.COOKIE_NAME) or ""
    if not token or getattr(request.state, "api_token_label", None) is not None:
        return None
    row = auth_db.conn().execute("SELECT user_id, created_at, confirmed_at FROM sessions WHERE token_hash=?",
                                 (sessions._hash(token),)).fetchone()
    if row is None or (user and int(user.get("user_id") or 0) != row["user_id"]):
        return None
    return {"token": token, "user_id": row["user_id"], "at": max(row["created_at"], row["confirmed_at"] or 0)}


def method_of(user_id: int) -> str:
    """`totp`、`password`，或 `login`（只能重新登入）。"""
    r = auth_db.conn().execute("SELECT source, password_hash, totp_enabled, totp_secret FROM users WHERE id=?",
                               (int(user_id),)).fetchone()
    if r is None:
        return "login"
    if r["totp_enabled"] and r["totp_secret"]:
        return "totp"
    if r["source"] == "local":
        return "password" if r["password_hash"] else "login"
    return "password" if r["source"] in ("ldap", "ad") and auth_settings.get_backend() in ("ldap", "ad") else "login"


def unlock(user_id: Optional[int] = None) -> None:
    """管理員解除鎖定：清掉這個人（或所有人）答錯的次數。"""
    with _LOCK:
        if user_id is None:
            _fails.clear()
        else:
            _fails.pop(int(user_id), None)


def state(request: Any) -> dict:
    s = _session(request)
    if s is None:
        return {"method": "browser", "left": 0}
    return {"method": method_of(s["user_id"]), "left": max(0, int(s["at"] + WINDOW - time.time()))}


def require(request: Any) -> None:
    """沒有在 10 分鐘內確認過就丟 `REAUTH_REQUIRED`（403）。未啟用登入時沒有帳號可以確認，不擋。"""
    if not auth_settings.is_enabled():
        return
    st = state(request)
    if st["left"] <= 0:
        # 網頁上會接著跳出確認視窗，不算被擋下的存取；拿 API Token 來的才算
        mark = {"reason": "reauth_prompt"} if st["method"] != "browser" else {"reason": "reauth_required"}
        request.state.audit_denied = mark
        raise FlowError("REAUTH_REQUIRED", 403, {"method": st["method"]})


def _forgive(uid: int, at: float) -> None:
    with _LOCK:
        if at in _fails.get(uid, []):
            _fails[uid].remove(at)


def confirm(request: Any, answer: str, *, ip: str = "", ip_keys: Any = None) -> dict:
    """驗證密碼或驗證碼；對了就記在這個工作階段。會等目錄伺服器，不可以在事件迴圈裡直接呼叫。"""
    from . import auth_local, passwords, totp
    s = _session(request)
    if s is None:
        raise ReauthError("unauthorized", "請先登入", 401)
    uid, now = s["user_id"], time.time()
    u = auth_db.conn().execute("SELECT username, source, password_hash, external_dn FROM users WHERE id=?", (uid,)).fetchone()
    how, label = method_of(uid), f"{u['username']}@{u['source']}"
    if how == "login":
        raise ReauthError("login", "請登出後重新登入")
    with _LOCK:
        recent = _fails[uid] = [t for t in _fails.get(uid, []) if now - t < WINDOW]
        if len(recent) >= MAX_FAILS:
            raise ReauthError("locked", "輸入錯誤次數太多，請等 10 分鐘後再試", 429)
        recent.append(now)                              # 先算一次，對了再扣掉：同時送很多個也不會多猜
    try:
        auth_local.lockout_precheck(u["username"], ip, ip_keys)
    except auth_local.AuthError as e:
        _forgive(uid, now)                              # 還沒驗密碼
        raise ReauthError("locked", str(e), 429) from None
    answer = answer if isinstance(answer, str) else ""
    if how == "totp":
        code = "".join(ch for ch in answer if ch.isdigit())
        with _LOCK:
            last = _used.get(uid)
            ok = not (last and last[0] == code and now - last[1] < 120) and totp.verify_code(totp.get_secret(uid) or "", code)
            if ok:
                _used[uid] = (code, now)
    elif u["source"] == "local":
        ok = passwords.verify_password(answer, u["password_hash"])
    else:
        from . import auth, auth_ldap
        try:
            dn = auth_ldap.authenticate(u["username"], answer, ip=ip, verify_only=True)["dn"]
            ok = True
        except auth_ldap.DirectoryUnavailableError as e:    # 密碼沒有驗到：這一次不算
            _forgive(uid, now)
            raise ReauthError("unavailable", str(e), 503) from None
        except (auth_ldap.AuthError, auth.AuthError):
            ok = False
        if ok and str(dn).lower() != str(u["external_dn"] or "").lower():    # 目錄裡的帳號搬過位置或換了人
            _forgive(uid, now)
            raise ReauthError("login", "請登出後重新登入")
    if not ok:
        auth_local.lockout_record_fail(u["username"], ip, ip_keys)
        audit_db.log_event("reauth_fail", username=label, ip=ip, details={"method": how})
        raise ReauthError("wrong", "驗證碼錯誤，請再試一次" if how == "totp" else "密碼錯誤，請再試一次")
    with _LOCK:
        _fails.pop(uid, None)
    conn = auth_db.conn()
    with db.tx(conn):
        conn.execute("UPDATE sessions SET confirmed_at=? WHERE token_hash=?", (now, sessions._hash(s["token"])))
    audit_db.log_event("reauth", username=label, ip=ip, details={"method": how})
    return {"method": how, "left": int(WINDOW)}
