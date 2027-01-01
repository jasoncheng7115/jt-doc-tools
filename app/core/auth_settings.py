"""Auth backend selection + bootstrap helper.

Lives at ``data/auth_settings.json`` (mode 600). Persists which backend
is active (off / local / ldap / ad), session/lockout policy, and LDAP/AD
config blob. Reading this is cheap; reads are not on the hot path (auth
decisions read user/perm tables instead).

The session-signing secret lives in a separate file ``data/.session_secret``
also mode 600, generated on first init. Putting it in JSON would risk it
ending up in admin export bundles by mistake.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from . import atomic_json
from . import auth_db, audit_db, db, passwords, permissions, roles

logger = logging.getLogger(__name__)


_DEFAULTS: dict[str, Any] = {
    "backend": "off",                 # off | local | ldap | ad
    "session_max_age_days": 7,
    "remember_max_age_days": 30,
    # 帳號 / IP 鎖定機制（本機認證）。預設啟用。模型：
    #   在 lockout_window_minutes 分鐘內，同帳號失敗達 lockout_threshold 次 → 鎖帳號；
    #   同來源 IP 失敗達 lockout_ip_threshold 次 → 鎖 IP；鎖定 lockout_minutes 分鐘。
    "lockout_enabled": True,          # 預設啟用鎖定
    "lockout_window_minutes": 10,     # 計數視窗：超過此時間沒再失敗就重新起算
    "lockout_threshold": 5,           # 帳號：視窗內失敗幾次鎖帳號
    "lockout_ip_threshold": 20,       # IP：視窗內失敗幾次鎖 IP（較寬，避免鎖死整個 NAT 出口）
    "lockout_minutes": 15,            # 鎖多久
    # 本機帳號的密碼最長可以用幾天；0 ＝ 不限（既有站台升級後不變）。到期後登入要先換密碼
    "password_max_age_days": 0,
    # 反向代理的 IP / CIDR（本機與站台網址指到的那台會自動認得，見 client_ip）。
    # 只有從這些位址連進來的，才採信 X-Forwarded-For 來做權限與限流判斷。
    "trusted_proxies": [],
    "ldap": {
        # Filled in by admin; only consulted when backend ∈ {ldap, ad}
        "server_url": "",             # e.g. ldaps://ad.example.com:636
        "use_tls": True,
        "verify_cert": True,
        "service_dn": "",             # bind DN for the search account
        "service_password": "",       # 明文或 `enc:v1:` 密文（secret_storage，選用、預設不加密）
        "user_search_base": "",       # e.g. OU=Users,DC=example,DC=com
        "user_search_filter": "(sAMAccountName={username})",
        "group_attr": "memberOf",
        "username_attr": "sAMAccountName",
        "displayname_attr": "displayName",
        # 作業完成通知的收件信箱來源（AD / LDAP 慣例都是 mail）
        "email_attr": "mail",
    },
    # Reverse-proxy (Kerberos/SPNEGO) SSO — an ADDITIVE login path, NOT a
    # `backend` value. When enabled, a trusted upstream proxy (Nginx doing
    # SPNEGO) asserts the domain user via a header; we look them up in
    # LDAP/AD (the `ldap` block above), sync, and issue a normal session.
    # Never the only login path: /login stays available for local / LDAP / AD
    # / OIDC / SAML and for jtdt-admin break-glass. See app/core/proxy_sso.py
    # and reverse_proxy_sso.md.
    "proxy_sso": {
        "enabled": False,
        "header": "X-Remote-User",        # header the proxy sets to the user
        "fallback_login": True,           # no header → show /login (else 401)
        # Only these DIRECT client IPs (the immediate TCP peer, i.e. the proxy)
        # are trusted to assert the header. X-Forwarded-For is NEVER consulted
        # for this decision (spoofable). Bind the app to 127.0.0.1 so only the
        # local Nginx can reach it.
        "trusted_proxies": ["127.0.0.1", "::1"],
    },
    "updated_at": 0.0,
}


def _path() -> Path:
    from ..config import settings
    return settings.data_dir / "auth_settings.json"


def _secret_path() -> Path:
    from ..config import settings
    return settings.data_dir / ".session_secret"


_LOCK = threading.Lock()
_CACHE: dict[str, Any] | None = None


def _ensure_secret() -> bytes:
    """Return the 32-byte session signing secret, generating it on first call."""
    p = _secret_path()
    if p.exists():
        try:
            data = p.read_bytes()
            if len(data) == 32:
                return data
        except Exception:
            pass
    # Create fresh
    p.parent.mkdir(parents=True, exist_ok=True)
    secret = secrets.token_bytes(32)
    # Write atomically + chmod 600 (owner read/write only).
    tmp = p.with_suffix(".tmp")
    tmp.write_bytes(secret)
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    tmp.replace(p)
    return secret


def _fallback_settings(reason: str) -> dict[str, Any]:
    """讀不到設定時要回什麼 —— **這裡不可以無條件回「認證關閉」**。

    `_DEFAULTS["backend"]` 是 `"off"`（全新安裝本來就不啟用認證），所以第一版
    在檔案毀損 / 遺失時直接退回預設值 = **全站認證無聲關閉**。實測四種情況
    （非法 JSON、內容是 `{}`、0 bytes、檔案被刪）都會讓未登入者拿到
    `/admin/users`、`/admin/audit` 與受限工具的 200，而使用者、角色、權限
    資料表**完全沒動**（v1.14.31 對抗式驗證）。

    這不是假設性的：`save()` 沒有 fsync（斷電後 rename 過的檔可能是 0 bytes）、
    設定匯入是原樣寫入不驗 JSON、備份還原漏檔、組態管理樣板出錯，都到得了。

    **分辨得出來就要分辨**：資料庫裡有沒有使用者。有 → 這個安裝曾經設定過
    認證，設定檔不見了是異常，一律 fail-secure（保持認證開啟，退到本機後端，
    讓內建管理員還能登入做 break-glass）。沒有 → 那才是全新安裝，照舊。

    真的被鎖住時的復原管道仍在：`sudo jtdt auth show / disable / set-local`
    直接改 sqlite，不需要服務跑得起來。
    """
    out = json.loads(json.dumps(_DEFAULTS))
    try:
        has_users = bool(list_existing_users())
    except Exception:  # noqa: BLE001 — 連查都查不到就更不該放行
        has_users = True
    if has_users:
        out["backend"] = "local"
        logger.critical(
            "認證設定讀不到（%s），但資料庫裡已有使用者 —— "
            "為避免全站認證被無聲關閉，暫時以本機認證運作。"
            "請用 `sudo jtdt auth show` 檢查，並還原 auth_settings.json。",
            reason)
    else:
        logger.warning("認證設定讀不到（%s），資料庫也沒有使用者 —— "
                       "視為全新安裝，認證維持關閉。", reason)
    return out


def get() -> dict[str, Any]:
    """Return current settings (deep copy of cache to discourage mutation)."""
    global _CACHE
    with _LOCK:
        if _CACHE is None:
            p = _path()
            if p.exists():
                try:
                    raw = json.loads(p.read_text(encoding="utf-8"))
                    # **合法的 JSON 不代表是合法的設定**。`{}` 解析得過，
                    # 跟預設值合併之後就變成 `backend: "off"` —— 一樣是
                    # 全站認證無聲關閉，而且比毀損更難察覺（檔案「看起來
                    # 正常」）。`save()` 寫出去的一定帶著 `backend`，
                    # 沒有這個鍵就不是這支程式寫的。
                    if not isinstance(raw, dict) or "backend" not in raw:
                        raise ValueError("設定內容缺少 backend")
                    # Merge with defaults so new keys flow in on upgrade
                    merged = json.loads(json.dumps(_DEFAULTS))
                    _deep_merge(merged, raw)
                    # 綁定密碼可能是密文（secret_storage）：快取與回傳的一律是明文
                    from . import secret_storage
                    merged["ldap"]["service_password"] = secret_storage.unwrap(
                        merged["ldap"].get("service_password"), label="LDAP 服務帳號密碼")
                    _CACHE = merged
                except Exception as exc:
                    logger.error("auth_settings parse failed (%s)", exc)
                    _CACHE = _fallback_settings("設定檔解析失敗")
            else:
                _CACHE = _fallback_settings("設定檔不存在")
        return json.loads(json.dumps(_CACHE))


def save(new_settings: dict[str, Any]) -> None:
    """Persist new settings (atomic write + 600). Caller is responsible for
    validation; we just save."""
    global _CACHE
    with _LOCK:
        merged = json.loads(json.dumps(_DEFAULTS))
        _deep_merge(merged, new_settings)
        merged["updated_at"] = time.time()
        # **一定要 fsync 再 rename**。ext4 的延遲配置會讓「rename 已完成、
        # 內容還沒落地」成為可能 —— 斷電或 VM 硬重置之後那個檔就是 **0 bytes**，
        # 而 0 bytes 的認證設定曾經等於「認證關閉」（v1.14.31 對抗式驗證）。
        # 現在讀取端已經 fail-secure，這裡是把根因也堵掉。
        #
        # 這段寫法就是 `atomic_json` 的來源（v1.15.34 收成全站一份）——
        # 含檔案 fsync、權限設在暫存檔上、換過去之後再 fsync 目錄。
        # 綁定密碼依「設定檔裡的密碼加密存放」開關決定寫明文或密文（secret_storage）。
        # 呼叫端給的一律當明文；檔案裡原本是解不開的密文、這次又沒給新密碼時原樣留著
        # （金鑰找回來還能用，不要因為改了別的設定就把它洗掉）。
        from . import secret_storage
        disk = json.loads(json.dumps(merged))
        pw = merged["ldap"].get("service_password") or ""
        if not pw:
            old = _raw_service_password()
            if secret_storage.is_wrapped(old) and not secret_storage.readable(old):
                disk["ldap"]["service_password"] = old
        else:
            disk["ldap"]["service_password"] = secret_storage.wrap(pw)
            merged["ldap"]["service_password"] = secret_storage.unwrap(pw)
        atomic_json.write_json(_path(), disk, mode=0o600)
        _CACHE = merged


def _raw_service_password() -> str:
    """檔案裡綁定密碼的原始值（明文或 `enc:v1:` 密文）。"""
    try:
        raw = json.loads(_path().read_text(encoding="utf-8"))
        return str(((raw or {}).get("ldap") or {}).get("service_password") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def resave_secrets() -> None:
    """照「設定檔裡的密碼加密存放」目前的開關重寫綁定密碼（secret_storage.apply 呼叫）。
    沒有設定檔就不建；解不開的密文不動。"""
    global _CACHE
    from . import secret_storage
    if not _path().exists():
        return
    old = _raw_service_password()
    if not old or (secret_storage.is_wrapped(old) and not secret_storage.readable(old)):
        return
    # 一定要從檔案重讀：設定匯入是直接寫檔、不清快取，拿舊快取存回去會蓋掉剛還原的設定
    with _LOCK:
        _CACHE = None
    save(get())


def _deep_merge(target: dict, src: dict) -> None:
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(target.get(k), dict):
            _deep_merge(target[k], v)
        else:
            target[k] = v


# ---------- accessors used elsewhere ----------

def is_enabled() -> bool:
    return get()["backend"] != "off"


def get_backend() -> str:
    return get()["backend"]


def get_session_secret() -> bytes:
    return _ensure_secret()


# ---------- bootstrap: enable auth + create the seed admin atomically ----------

class BootstrapError(ValueError):
    pass


def list_existing_users() -> list[dict]:
    """Return list of users currently in the auth DB. Used by setup-admin to
    detect the「停用過認證後又想重新啟用」case — sqlite 內還有 users，
    但 backend=off。直接走 enable_local_with_admin 會踩「已存在使用者」。
    每筆 dict: {id, username, display_name, source, enabled, is_admin_seed}.
    Empty list if DB doesn't exist yet or no users."""
    try:
        from . import auth_db
        auth_db.init()
        conn = auth_db.conn()
        rows = conn.execute(
            "SELECT id, username, display_name, source, enabled, is_admin_seed "
            "FROM users ORDER BY is_admin_seed DESC, id ASC"
        ).fetchall()
        return [
            {
                "id": r[0], "username": r[1],
                "display_name": r[2] or r[1], "source": r[3],
                "enabled": bool(r[4]), "is_admin_seed": bool(r[5]),
            }
            for r in rows
        ]
    except Exception:
        return []


def reenable_local_with_existing(*, actor_ip: str = "") -> int:
    """Re-enable the local backend while keeping existing users intact.
    Used by the「偵測到既有帳號 → 直接恢復」path. Returns count of users
    preserved. Raises BootstrapError if no existing users (caller should
    fall back to enable_local_with_admin to create one)."""
    if get_backend() != "off":
        raise BootstrapError("認證已啟用，無法重新初始化（請先停用後再開啟）")
    auth_db.init()
    audit_db.init()
    roles.seed_builtin_roles()
    conn = auth_db.conn()
    rows = conn.execute("SELECT COUNT(*) FROM users").fetchone()
    n_users = int(rows[0]) if rows else 0
    if n_users == 0:
        raise BootstrapError("DB 內沒有任何既有帳號 — 請改用建立新管理員流程")
    # 關鍵：清掉舊 sessions（避免舊 LDAP / 之前 backend 的 cookie 還能用）
    with db.tx(conn):
        conn.execute("DELETE FROM sessions")
    # Flip backend on
    settings = get()
    settings["backend"] = "local"
    save(settings)
    audit_db.log_event(
        "auth_enabled",
        username="(reuse-existing)",
        ip=actor_ip,
        target="local",
        details={"reused_users": n_users},
    )
    logger.info("Auth re-enabled (backend=local), preserving %d existing users",
                n_users)
    # v1.5.0: ensure built-in audit user exists when auth turns on
    try:
        roles.seed_default_auditor_user()
    except Exception:
        logger.exception("seed_default_auditor_user failed during re-enable")
    return n_users


def enable_local_with_admin(
    *,
    admin_username: str,
    admin_display_name: str,
    admin_password: str,
    admin_password_confirm: str,
    actor_ip: str = "",
) -> int:
    """Atomically: create the seed admin user + flip backend to local.

    Returns the new admin user_id. Raises BootstrapError on validation
    failure (caller surfaces error_zh to UI).

    Refuses to run if backend is already not 'off' — re-bootstrapping a live
    install would silently overwrite the existing admin.
    """
    if get_backend() != "off":
        raise BootstrapError("認證已啟用，無法重新初始化（請先停用後再開啟）")

    admin_username = (admin_username or "").strip()
    admin_display_name = (admin_display_name or "").strip()
    if not admin_username:
        raise BootstrapError("管理員帳號名稱不能空白")
    if len(admin_username) > 64:
        raise BootstrapError("管理員帳號名稱不得超過 64 字元")
    # Conservative allowed chars — letters, digits, dot, dash, underscore.
    # (No spaces; matches typical AD sAMAccountName conventions.)
    import re as _re
    if not _re.fullmatch(r"[A-Za-z0-9._\-]+", admin_username):
        raise BootstrapError("帳號只能用英數、點、底線、減號")

    if admin_password != admin_password_confirm:
        raise BootstrapError("兩次輸入的密碼不一致")
    ok, err = passwords.validate_password(admin_password)
    if not ok:
        raise BootstrapError(err)

    # Hash OUTSIDE the DB tx (slow, ~50ms; we don't want the write lock held).
    pw_hash = passwords.hash_password(admin_password)

    # Make sure schemas exist (caller may not have run init yet on first ever
    # request; we do it here defensively).
    auth_db.init()
    audit_db.init()
    roles.seed_builtin_roles()

    conn = auth_db.conn()
    now = time.time()
    with db.tx(conn):
        # Refuse if any user already exists (caller should have noticed via
        # backend != off but race is possible; defensive).
        existing = conn.execute("SELECT 1 FROM users LIMIT 1").fetchone()
        if existing:
            raise BootstrapError("已存在使用者，無法初始化（資料庫狀態異常）")
        cur = conn.execute(
            "INSERT INTO users(username, display_name, password_hash, source, "
            " enabled, is_admin_seed, created_at) "
            "VALUES (?, ?, ?, 'local', 1, 1, ?)",
            (admin_username, admin_display_name or admin_username, pw_hash, now),
        )
        admin_user_id = cur.lastrowid

    # Auto-assign the admin role to the bootstrap user (so they can access
    # admin pages immediately + permission resolver returns ALL).
    permissions.set_subject_roles("user", str(admin_user_id), ["admin"])

    # Switch backend on. Done outside the auth_db tx so a failure here doesn't
    # leave us with a half-applied state — user can retry by submitting form
    # again (we'd see the user already exists and abort cleanly with a fresh
    # error... actually we'd error on uniqueness; need to think).
    #
    # Simpler: do this BEFORE the DB write to keep the window small. Even
    # simpler: keep current order, accept that retries need DB cleanup
    # (rare path; admin can always nuke data/auth.sqlite to start over).
    settings = get()
    settings["backend"] = "local"
    save(settings)

    audit_db.log_event(
        "auth_enabled",
        username=admin_username,
        ip=actor_ip,
        target="local",
        details={"admin_user_id": admin_user_id},
    )
    from .log_safe import safe_log
    logger.info("Auth enabled (backend=local), admin user '%s' (id=%d) created",
                safe_log(admin_username), admin_user_id)
    # v1.5.0: 建立內建稽核員帳號（password 留空，admin 用 reset-password 設定）
    try:
        roles.seed_default_auditor_user()
    except Exception:
        logger.exception("seed_default_auditor_user failed during bootstrap")
    return admin_user_id


def disable_auth(*, actor: str = "", ip: str = "") -> None:
    """Flip backend to off. Existing user/permission rows are KEPT (so user
    can re-enable without losing setup). Sessions are wiped."""
    settings = get()
    if settings["backend"] == "off":
        return
    settings["backend"] = "off"
    save(settings)
    # Wipe sessions so any in-flight cookies stop working immediately.
    conn = auth_db.conn()
    with db.tx(conn):
        conn.execute("DELETE FROM sessions")
    audit_db.log_event("auth_disabled", username=actor, ip=ip)
    logger.warning("Auth disabled (rows kept; sessions wiped)")
