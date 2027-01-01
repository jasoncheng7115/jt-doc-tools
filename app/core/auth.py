"""Unified authentication entry point.

Picks the right backend (local / ldap / ad) per current auth_settings.
Both backends raise the same `AuthError` so the route layer can show one
"帳號或密碼錯誤" message regardless of which backend rejected.

Local accounts ALWAYS work as a rescue path even when backend=ldap/ad —
the bootstrap admin must remain accessible if the directory goes down.
The login form lets the user pick which realm to authenticate against;
default is the primary backend, but `realm='local'` always tries local.
"""
from __future__ import annotations

from . import auth_settings


class AuthError(Exception):
    pass


def available_realms() -> list[dict]:
    """Return list of realm choices to show on the login form.

    Always includes 'local'. Adds 'ldap' or 'ad' when one is configured
    as the primary backend (since service account credentials are required
    to query the directory and we don't want to expose another realm by
    accident).
    """
    realms = [{"id": "local", "label": "本機帳號"}]
    backend = auth_settings.get_backend()
    if backend == "ldap":
        realms.insert(0, {"id": "ldap", "label": "LDAP"})
    elif backend == "ad":
        realms.insert(0, {"id": "ad", "label": "Active Directory"})
    return realms


def default_realm() -> str:
    """The realm pre-selected on the login form."""
    backend = auth_settings.get_backend()
    if backend in ("ldap", "ad"):
        return backend
    return "local"


def authenticate(username: str, password: str, *,
                 ip: str = "", realm: str = "", ip_keys=None) -> dict:
    """Authenticate against the chosen realm.

    - realm='' or 'auto' → use the primary backend
    - realm='local'      → always try local (rescue path; works even when
                            primary backend is LDAP/AD)
    - realm='ldap'/'ad'  → must match primary backend, else rejected

    `ip` 只寫進稽核；失敗次數記在 `ip_keys`（`client_ip.throttle_keys`）。
    """
    backend = auth_settings.get_backend()
    if backend == "off":
        _audit_fail(username, ip, "auth_off", realm)
        raise AuthError("認證未啟用")

    chosen = (realm or "").lower() or "auto"
    if chosen == "auto":
        chosen = backend

    if chosen == "local":
        from . import auth_local
        try:
            return auth_local.authenticate(username, password, ip=ip, ip_keys=ip_keys)
        except auth_local.AuthError as e:
            raise AuthError(str(e))

    if chosen in ("ldap", "ad"):
        # Refuse to use an LDAP realm when the backend isn't ldap/ad —
        # otherwise an attacker could bypass local-only setups.
        if backend not in ("ldap", "ad"):
            # 有人在只開本機帳號的站台硬試目錄領域 —— 要留紀錄
            _audit_fail(username, ip, "realm_disabled", chosen)
            raise AuthError("此認證領域未啟用")
        from . import auth_ldap, auth_local
        # 暴力破解鎖定：LDAP / AD 路徑重用本機同一套 lockout（per-user + per-IP，
        # 失敗 N 次鎖 15 分）。先前只有 local 路徑有鎖定，目錄帳號可被無限嘗試
        # （憑證填充 / 密碼噴灑）——已補上。
        try:
            auth_local.lockout_precheck(username, ip, ip_keys)
        except auth_local.AuthError as e:
            raise AuthError(str(e))
        try:
            user = auth_ldap.authenticate(username, password, ip=ip)
        except auth_ldap.AccountDisabledError as e:
            # 密碼是對的、只是本站停用了：不算猜密碼（同本機帳號停用的處理）
            raise AuthError(str(e))
        except auth_ldap.DirectoryUnavailableError as e:    # 密碼沒有驗到，不算猜錯
            raise AuthError(str(e))
        except auth_ldap.AuthError as e:
            auth_local.lockout_record_fail(username, ip, ip_keys)
            raise AuthError(str(e))
        auth_local.lockout_clear(username, ip, ip_keys)
        return user

    _audit_fail(username, ip, "realm_invalid", chosen)
    raise AuthError("無效的認證領域")


def _audit_fail(username: str, ip: str, reason: str, realm: str) -> None:
    """登入在分派階段就被擋（認證關閉、領域不對）也要留紀錄；寫不進去不影響登入的結果。"""
    try:
        from . import audit_db
        audit_db.log_event("login_fail", username=username or "", ip=ip,
                           details={"reason": reason, "realm": str(realm or "")[:20]})
    except Exception:  # noqa: BLE001
        pass
