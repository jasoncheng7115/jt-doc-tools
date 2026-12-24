"""Local-mode authentication: username + password against the auth DB.

Lockout strategy (configurable in 認證設定, enabled by default):
- Per-username row in `lockouts` (key='user:<lowercased-username>')
- Per-IP row (key='ip:<addr>')
- A failed attempt increments BOTH counters, but only failures *within*
  `lockout_window_minutes` count (an older last-fail resets the counter).
- The username counter locks at `lockout_threshold`; the IP counter locks at
  the separate, usually higher `lockout_ip_threshold`. Lock lasts
  `lockout_minutes`, then auto-expires.
- Successful login clears BOTH; `lockout_enabled=false` disables the whole
  mechanism.

Per-IP lockout protects against credential stuffing across many users from
one source (hence a higher threshold so a shared NAT egress isn't locked by a
single bad actor). Per-user lockout protects an individual account from being
brute forced from many distributed sources.
"""
from __future__ import annotations

import logging
import time
from typing import Optional, Sequence

from . import audit_db, auth_db, auth_settings, db, passwords

logger = logging.getLogger(__name__)


class AuthError(Exception):
    """Login failure that should be shown to the user verbatim."""


def _check_lockout(conn, key: str, threshold: int) -> Optional[float]:
    row = conn.execute("SELECT failed_count, locked_until FROM lockouts WHERE key=?",
                       (key,)).fetchone()
    if row and row["locked_until"] > time.time():
        return row["locked_until"]
    return None


def _record_fail(conn, key: str, threshold: int, lockout_minutes: int,
                 window_seconds: float) -> bool:
    """Increment the failure counter for `key` within a sliding window.

    If the previous failure was longer than `window_seconds` ago, the counter
    is reset first (only failures *within the window* count towards the
    threshold). Returns True iff THIS call is what crossed the threshold (i.e.
    the lock was just triggered) — the caller uses that to emit a single
    `account_locked` audit event."""
    now = time.time()
    row = conn.execute(
        "SELECT failed_count, locked_until, last_failed_at FROM lockouts WHERE key=?",
        (key,)).fetchone()
    if row:
        base = row["failed_count"]
        # 視窗外的舊失敗不算 → 從 0 重新起算
        if window_seconds > 0 and (now - (row["last_failed_at"] or 0)) > window_seconds:
            base = 0
        new_count = base + 1
        locked_until = row["locked_until"]
        just_locked = False
        if new_count >= threshold:
            locked_until = now + lockout_minutes * 60
            new_count = 0   # reset counter once locked
            just_locked = True
        conn.execute(
            "UPDATE lockouts SET failed_count=?, locked_until=?, last_failed_at=? "
            "WHERE key=?",
            (new_count, locked_until, now, key),
        )
        return just_locked
    else:
        new_count = 1
        just_locked = new_count >= threshold
        locked_until = now + lockout_minutes * 60 if just_locked else 0.0
        conn.execute(
            "INSERT INTO lockouts(key, failed_count, locked_until, last_failed_at) "
            "VALUES (?,?,?,?)",
            (key, 0 if locked_until else new_count, locked_until, now),
        )
        return just_locked


def _clear_lockout(conn, keys: list[str]) -> None:
    for k in keys:
        conn.execute("DELETE FROM lockouts WHERE key=?", (k,))


# ─── 共用暴力破解鎖定 API（給 LDAP / AD 登入路徑重用，與本機同一張 lockouts 表）───

def _lockout_settings():
    s = auth_settings.get()
    return (bool(s.get("lockout_enabled", True)),
            int(s.get("lockout_threshold", 5)),
            int(s.get("lockout_ip_threshold", 20)),
            int(s.get("lockout_minutes", 15)),
            float(int(s.get("lockout_window_minutes", 10))) * 60.0)


#: 連線來源（不認得的代理）的總量門檻是 IP 門檻的幾倍，見 `client_ip.throttle_keys`
PEER_FACTOR = 10


def _keys(username: str, ip: str, ip_keys: Optional[Sequence[str]] = None) -> tuple[str, list[str]]:
    return (f"user:{(username or '').lower().strip()}",
            [f"ip:{k or ''}" for k in (ip_keys or (ip,))])


def _locked_until(conn, uk: str, iks: list[str], uth: int, ith: int) -> Optional[float]:
    found = [_check_lockout(conn, uk, uth)]
    found += [_check_lockout(conn, k, ith * (PEER_FACTOR if i else 1)) for i, k in enumerate(iks)]
    return max(filter(None, found), default=None)


def _fail_all(conn, uk: str, iks: list[str], uth: int, ith: int, lmin: int, win: float) -> tuple[bool, bool]:
    user_locked = _record_fail(conn, uk, uth, lmin, win)
    ip_locked = False
    for i, k in enumerate(iks):
        ip_locked = _record_fail(conn, k, ith * (PEER_FACTOR if i else 1), lmin, win) or ip_locked
    return bool(user_locked), bool(ip_locked)


def lockout_precheck(username: str, ip: str, ip_keys: Optional[Sequence[str]] = None) -> None:
    """鎖定中則 raise AuthError（不消耗一次嘗試）。lockout 關閉時 no-op。"""
    enabled, uth, ith, _lmin, _win = _lockout_settings()
    if not enabled:
        return
    conn = auth_db.conn()
    uk, iks = _keys(username, ip, ip_keys)
    locked_until = _locked_until(conn, uk, iks, uth, ith)
    if locked_until:
        secs = int(locked_until - time.time())
        mins = max(1, (secs + 59) // 60)
        audit_db.log_event("login_locked", username=username, ip=ip, target=username,
                           details={"remaining_seconds": secs})
        raise AuthError(f"嘗試次數過多，請於 {mins} 分鐘後再試")


def lockout_record_fail(username: str, ip: str, ip_keys: Optional[Sequence[str]] = None) -> None:
    """記一次失敗（per-user + per-IP）；剛跨門檻時送 account_locked 稽核事件。"""
    enabled, uth, ith, lmin, win = _lockout_settings()
    if not enabled:
        return
    conn = auth_db.conn()
    uk, iks = _keys(username, ip, ip_keys)
    with db.tx(conn):
        ujl, ijl = _fail_all(conn, uk, iks, uth, ith, lmin, win)
    if ujl or ijl:
        audit_db.log_event("account_locked", username=username, ip=ip, target=username,
                           details={"locked_user": ujl, "locked_ip": ijl,
                                    "lockout_minutes": lmin, "user_threshold": uth,
                                    "ip_threshold": ith})


def lockout_clear(username: str, ip: str, ip_keys: Optional[Sequence[str]] = None) -> None:
    """登入成功後清掉該 user + IP 的失敗計數（連線來源的總量不清：一次成功不可以抵掉一輪亂試）。"""
    conn = auth_db.conn()
    uk, iks = _keys(username, ip, ip_keys)
    with db.tx(conn):
        _clear_lockout(conn, [uk, iks[0]])


def authenticate(username: str, password: str, *, ip: str = "",
                 ip_keys: Optional[Sequence[str]] = None) -> dict:
    """Verify credentials, return user dict on success.

    Raises ``AuthError`` with a user-facing 中文 message on any failure
    (locked out, wrong password, unknown user, disabled account). The error
    message must be the SAME for every failure mode that an attacker could
    distinguish — only "locked out" is allowed to differ (giving the user
    actionable info).
    """
    s = auth_settings.get()
    lockout_enabled = bool(s.get("lockout_enabled", True))
    user_threshold = int(s.get("lockout_threshold", 5))
    ip_threshold = int(s.get("lockout_ip_threshold", 20))
    lockout_minutes = int(s.get("lockout_minutes", 15))
    window_seconds = float(int(s.get("lockout_window_minutes", 10))) * 60.0

    user_key, ip_key_list = _keys(username, ip, ip_keys)

    conn = auth_db.conn()

    # ---- pre-flight lockout check (don't even try the password) ----
    locked_until = None
    if lockout_enabled:
        locked_until = _locked_until(conn, user_key, ip_key_list, user_threshold, ip_threshold)
    if locked_until:
        secs = int(locked_until - time.time())
        mins = max(1, (secs + 59) // 60)
        audit_db.log_event(
            "login_locked",
            username=username, ip=ip, target=username,
            details={"remaining_seconds": secs},
        )
        raise AuthError(f"嘗試次數過多，請於 {mins} 分鐘後再試")

    # ---- look up user (still in time-uniform path) ----
    row = conn.execute(
        "SELECT id, username, display_name, password_hash, source, enabled "
        "FROM users WHERE username = ? AND source='local'",
        ((username or "").strip(),),
    ).fetchone()

    # Verify password — we still call verify_password even if user is None
    # so timing is uniform between "user not found" and "wrong password".
    pw_hash = row["password_hash"] if row else None
    ok = passwords.verify_password(password or "", pw_hash)

    if not ok or row is None:
        user_just_locked = ip_just_locked = False
        if lockout_enabled:
            with db.tx(conn):
                user_just_locked, ip_just_locked = _fail_all(
                    conn, user_key, ip_key_list, user_threshold, ip_threshold,
                    lockout_minutes, window_seconds)
        # 畫面上一律「帳號或密碼錯誤」（不讓人試出哪些帳號存在）；稽核只給管理員看，
        # 要分得出「沒有這個帳號」還是「密碼錯」
        audit_db.log_event(
            "login_fail",
            username=username, ip=ip, target=username,
            details={"reason": "bad_credentials", "source": "local", "user_found": row is not None},
        )
        # 剛好在這次跨過門檻 → 送一筆專屬「帳號 / 來源已鎖定」事件，方便 SIEM
        # 直接對它告警（不必自己累計 login_fail 次數）。
        if user_just_locked or ip_just_locked:
            audit_db.log_event(
                "account_locked",
                username=username, ip=ip, target=username,
                details={"locked_user": bool(user_just_locked),
                         "locked_ip": bool(ip_just_locked),
                         "lockout_minutes": lockout_minutes,
                         "user_threshold": user_threshold,
                         "ip_threshold": ip_threshold},
            )
        raise AuthError("帳號或密碼錯誤")

    if not row["enabled"]:
        # Don't increment lockout — this isn't a brute force attempt; it's
        # a legitimately known username with the right password but
        # admin-disabled. Still log it.
        audit_db.log_event(
            "login_fail",
            username=username, ip=ip, target=username,
            details={"reason": "disabled", "source": "local"},
        )
        raise AuthError("帳號已停用，請聯絡管理員")

    # Success path — clear lockouts + bump last_login_at + audit.
    with db.tx(conn):
        _clear_lockout(conn, [user_key, ip_key_list[0]])
        conn.execute("UPDATE users SET last_login_at=? WHERE id=?",
                     (time.time(), row["id"]))
    audit_db.log_event(
        "login_success",
        username=row["username"], ip=ip, target=row["username"],
        details={"source": row["source"]},
    )
    return {
        "user_id": row["id"],
        "username": row["username"],
        "display_name": row["display_name"] or row["username"],
        "source": row["source"],
    }
