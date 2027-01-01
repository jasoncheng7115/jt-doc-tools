"""LDAP / AD authentication backend.

Flow:
1. Connect to the configured LDAP server using the service account
   (validating its cert when use_tls + verify_cert).
2. Search for the user by username (filter from settings).
3. Re-bind as the discovered user DN with the supplied password.
   Successful bind = correct password.
4. Sync into our local `users` / `groups` tables: insert user row if new,
   refresh groups + OU subjects.

For permissions: the user-level subject is the local users.id; group
subjects are local groups.id rows that mirror AD groups; OU subjects
are the OU DNs themselves (subject_key = the DN string).

Security:
- Service password is NEVER logged.
- LDAP filters are escaped via ldap3.utils.conv.escape_filter_chars.
- Default ldaps:// + verify_cert. Plain ldap:// only when admin opts in.
"""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone
from typing import Optional

from . import audit_db, auth_db, auth_settings, db, group_manager, permissions

logger = logging.getLogger(__name__)


class AuthError(Exception):
    pass


def _safe_search_base(dn: str) -> str:
    """Validate + normalise a user-supplied DN before using it as an LDAP
    ``search_base``. ``parse_dn`` rejects malformed / injection-shaped input
    (raises on anything that isn't a well-formed sequence of RDNs) and
    ``safe_dn`` returns the escaped canonical form — so caller-controlled DNs
    (directory-browser node / user selection) can't smuggle extra filter or
    control characters into the search request."""
    from ldap3.utils.dn import parse_dn, safe_dn
    dn = (dn or "").strip()
    if not dn:
        raise AuthError("缺少 DN")
    try:
        parse_dn(dn)  # raises LDAPInvalidDnError on malformed / unsafe input
        return safe_dn(dn)
    except AuthError:
        raise
    except Exception:  # noqa: BLE001 — any parse failure → reject
        raise AuthError("DN 格式不正確")


class UserNotFoundError(AuthError):
    """Raised when the service-account search finds no (or several) matching
    user. Separated so the password path can map it to the generic
    "帳號或密碼錯誤" (no user enumeration) while reverse-proxy SSO can audit it
    as its own proxy_sso_login_fail without leaking it as a bad password."""
    pass


class AccountDisabledError(AuthError):
    """目錄驗證通過，但**管理員在本站停用了這個帳號**（`users.admin_disabled`）。

    v1.16.94 以前目錄登入會把帳號寫回 `enabled=1`，停用等於沒停用（AD 密碼還對就能登入）。
    分出來是為了：稽核寫得出原因、登入鎖定不把它算成猜密碼。"""
    pass


class DirectoryUnavailableError(AuthError):
    """目錄伺服器連不上或服務帳號有問題：不是使用者打錯密碼，不可以算進鎖定次數。"""


#: 連到某台 DC 的 TCP 連線多久沒建起來就換下一台（秒）。
#: 預設值刻意小 —— DC 掛掉時使用者不該枯等 socket 的預設逾時（動輒數十秒），
#: 那個體感就是「系統掛了」。
_CONNECT_TIMEOUT = 6
#: 送出查詢後多久沒回應就放棄（秒）。比連線逾時寬，因為大範圍搜尋本來就慢。
_RECEIVE_TIMEOUT = 30
#: 某台 DC 連不上之後，隔多久再把它放回輪替（秒）。**不可以用 True**（見
#: `_build_server` 的說明：那是永久排除）。
_POOL_EXHAUST_SECONDS = 120
#: 多台 DC 全部連不上時最多試幾輪就放棄。**不可以用 True**：ldap3 的 `active=True` 是「永遠重試」
#: （每輪之間睡 `POOLING_LOOP_TIMEOUT` 秒），DC 全掛時登入與測試永遠不回來（客戶 2026-10-15）。
_POOL_CYCLES = 1
#: 兩輪之間等幾秒（ldap3 預設 10 秒；最後一輪失敗後也會睡這麼久才丟錯）。
_POOL_LOOP_SECONDS = 1


def _split_servers(server_url: str) -> list[str]:
    """把「多台 DC」的設定拆開。換行或逗號分隔，順序即嘗試順序。

    企業 AD 標配至少兩台 DC —— 只填一台的話，那台一維護就全公司登不進來。
    """
    parts = []
    for chunk in (server_url or "").replace(",", "\n").splitlines():
        u = chunk.strip()
        if u and u not in parts:
            parts.append(u)
    return parts


def _make_tls(cfg: dict, first_url: str):
    from ldap3 import Tls
    import ssl as _ssl
    use_tls = bool(cfg.get("use_tls", True))
    verify = bool(cfg.get("verify_cert", True))
    if use_tls or first_url.lower().startswith("ldaps://"):
        return Tls(validate=_ssl.CERT_REQUIRED if verify else _ssl.CERT_NONE,
                   version=_ssl.PROTOCOL_TLS_CLIENT)
    return None


def _build_server(cfg: dict):
    """從 cfg 建 ldap3 Server —— **多台就回 ServerPool**，並套上連線逾時。

    設定失敗 / 缺 ldap3 時丟 AuthError。所有起 Connection 的地方都要走這裡，
    容錯與逾時才會一致（否則某一條路徑漏掉，那條就會在 DC 掛掉時卡死）。
    """
    try:
        from ldap3 import Server, ServerPool, ALL, FIRST
    except ImportError:
        raise AuthError("ldap3 套件未安裝；請聯絡管理員")
    urls = _split_servers(cfg.get("server_url") or "")
    if not urls:
        raise AuthError("伺服器 URL 未設定")
    tls = _make_tls(cfg, urls[0])

    def _one(u: str):
        return Server(u, get_info=ALL, tls=tls,
                      connect_timeout=_CONNECT_TIMEOUT)

    if len(urls) == 1:
        return _one(urls[0])
    # FIRST：永遠先試第一台，掛了才換下一台（不做負載平衡 —— 就近的主要 DC 優先）。
    #
    # `exhaust` **一定要給秒數，不能給 True**：讀 ldap3 的 pooling 原始碼，
    # `exhaust=True` 是「永久排除」——
    #     if (isinstance(exhaust, bool) and exhaust) or (now - last_checked) < exhaust:
    #         continue   # keeps server offline
    # 布林 True 那一支永遠成立，於是 DC 只要閃一次就再也不會被試，直到行程重啟。
    # 給秒數才是「先跳過、過一段時間再試」，DC 修好之後會自己回到輪替裡。
    try:
        from ldap3.utils.config import set_config_parameter
        set_config_parameter("POOLING_LOOP_TIMEOUT", _POOL_LOOP_SECONDS)
    except Exception:  # noqa: BLE001 —— 舊版 ldap3 沒有這個設定就用它的預設
        pass
    return ServerPool([_one(u) for u in urls], pool_strategy=FIRST,
                      active=_POOL_CYCLES, exhaust=_POOL_EXHAUST_SECONDS)


_CERT_TRIED = re.compile(r"doesn't match any name in \[([^\]]*)\]")
_CERT_SAN = re.compile(r"\('(?:DNS|IP Address)', '([^']+)'\)")
_CERT_SUBJECT = re.compile(r"'subject': \((.*?)\), 'issuer'")
_CERT_CN = re.compile(r"\('commonName', '([^']+)'\)")


def explain_ldap_error(exc: Exception) -> str:
    """LDAP 連線錯誤 → 管理員看得懂的一句話（只用在管理頁的測試，一般登入照舊不透露細節）。

    最常見的是 LDAPS **憑證上的名稱跟設定的伺服器位址不符**：ldap3 會把整份憑證字典倒出來
    （客戶 2026-10-15 看到一大串、結尾還被畫面截掉），真正的原因在最後一句。
    其他錯誤維持原本的「類別: 訊息」。"""
    raw = str(exc)
    tried = _CERT_TRIED.search(raw)
    if tried and "certificate" in raw:
        names = _CERT_SAN.findall(raw)
        if not names:
            subj = _CERT_SUBJECT.search(raw)
            names = _CERT_CN.findall(subj.group(1)) if subj else []
        hosts = re.findall(r"'([^']*)'", tried.group(1))
        return ("伺服器憑證上的名稱跟設定的伺服器位址不符：憑證上是「" + "、".join(names or ["（沒有名稱）"])
                + "」，設定的是「" + "、".join(hosts) + "」。請把伺服器 URL 改成憑證上的名稱"
                "（這台主機要查得到這個 DNS 名稱），或請 AD 管理員在憑證加上這個名稱；"
                "暫時取消「驗證憑證」也能連，但不建議長期這樣用。")
    if "no active server available in server pool" in raw.lower():
        return ("所有 LDAP 伺服器都連不上：請確認伺服器 URL、DNS 查得到、防火牆有開 389 / 636。")
    return f"{type(exc).__name__}: {raw}"


def _conn_kwargs() -> dict:
    """所有 Connection 都要帶的共通參數（收訊逾時）。"""
    return {"receive_timeout": _RECEIVE_TIMEOUT}


def test_connection(cfg: dict) -> dict:
    """Try the service-account bind only. Used by the admin UI to verify
    server URL / TLS / service credentials without requiring a real user.

    Returns {"ok": True, "elapsed_ms": int, "info": "..."} on success.
    Raises AuthError with a Chinese message on failure."""
    try:
        from ldap3 import Connection
    except ImportError:
        raise AuthError("ldap3 套件未安裝")
    svc_dn = (cfg.get("service_dn") or "").strip()
    svc_pw = cfg.get("service_password") or ""
    if not svc_dn:
        raise AuthError("Service Account DN 未設定")
    if not svc_pw:
        raise AuthError("Service Account 密碼未提供（首次測試請填入；已儲存的密碼請於表單再輸入一次以測試）")
    server = _build_server(cfg)
    t0 = time.time()
    try:
        with Connection(server, user=svc_dn, password=svc_pw,
                        auto_bind=True, raise_exceptions=True, check_names=False,
                        **_conn_kwargs()) as conn:
            who = ""
            try:
                who = conn.extend.standard.who_am_i() or ""
            except Exception:
                pass
        elapsed = int((time.time() - t0) * 1000)
        info_obj = getattr(server, "info", None)
        vendor = ""
        if info_obj is not None:
            try:
                vendor = (info_obj.vendor_name or [""])[0] if info_obj.vendor_name else ""
            except Exception:
                vendor = ""
        return {"ok": True, "elapsed_ms": elapsed, "who": str(who),
                "vendor": str(vendor or "")}
    except Exception as exc:
        raise AuthError(f"連線失敗：{explain_ldap_error(exc)}")


def test_user_login(cfg: dict, username: str, password: str) -> dict:
    """Run the full bind→search→user-bind cycle with a real account, but
    DO NOT touch the local users table or write audit events. Used by the
    admin UI to verify that an end-user can authenticate.

    Returns {"ok": True, "user_dn": "...", "display_name": "...",
             "groups": [...], "elapsed_ms": int}.
    Raises AuthError with a Chinese message on failure."""
    try:
        from ldap3 import Connection, SUBTREE
        from ldap3.utils.conv import escape_filter_chars
    except ImportError:
        raise AuthError("ldap3 套件未安裝")
    if not username:
        raise AuthError("請輸入測試帳號")
    if not password:
        raise AuthError("請輸入測試密碼")

    svc_dn = (cfg.get("service_dn") or "").strip()
    svc_pw = cfg.get("service_password") or ""
    base = (cfg.get("user_search_base") or "").strip()
    user_filter_tpl = (cfg.get("user_search_filter") or "(sAMAccountName={username})")
    if not svc_dn or not svc_pw or not base:
        raise AuthError("Service Account / 搜尋 base DN / Service 密碼 都需先填妥")
    # Catch the common mistake of putting a filter expression in the base DN
    # field — LDAP returns an opaque "character '(' not allowed in attribute
    # type" otherwise. Flag it with a Chinese hint pointing at the right field.
    if "(" in base or ")" in base:
        raise AuthError(
            "「使用者搜尋 base DN」不能包含 ( 或 )；那是 filter 語法。"
            "base DN 應該是純 DN（例：dc=example,dc=com），"
            "群組限制請寫到下方的「使用者搜尋 filter」"
        )
    server = _build_server(cfg)

    safe_username = escape_filter_chars(username.strip())
    user_filter = user_filter_tpl.replace("{username}", safe_username)

    t0 = time.time()
    # Step 1+2: service bind + search.
    try:
        with Connection(server, user=svc_dn, password=svc_pw,
                        auto_bind=True, raise_exceptions=True, check_names=False,
                        **_conn_kwargs()) as svc_conn:
            attrs = [
                cfg.get("displayname_attr", "displayName"),
                cfg.get("group_attr", "memberOf"),
                cfg.get("username_attr", "sAMAccountName"),
                # 作業完成通知要寄給本人 —— 目錄裡本來就有信箱，登入時一起帶回來，
                # 使用者才不必自己再填一次。屬性名可調（AD 慣例是 mail）。
                cfg.get("email_attr", "mail"),
            ]
            svc_conn.search(search_base=base, search_filter=user_filter,
                            search_scope=SUBTREE, attributes=attrs,
                            size_limit=2)
            entries = list(svc_conn.entries)
    except Exception as exc:
        raise AuthError(f"Service 連線/搜尋失敗：{explain_ldap_error(exc)}")
    if not entries:
        raise AuthError(f"找不到使用者「{username}」（搜尋 base 或 filter 可能不對）")
    if len(entries) > 1:
        raise AuthError("搜尋到多筆同名使用者，請收緊 filter 或 base DN")

    entry = entries[0]
    user_dn = str(entry.entry_dn)
    dn_attr = cfg.get("displayname_attr", "displayName")
    grp_attr = cfg.get("group_attr", "memberOf")
    display_name = (str(entry[dn_attr]) if dn_attr in entry else username)
    groups_raw = entry[grp_attr] if (grp_attr in entry) else []
    group_dns = [str(g) for g in groups_raw] if groups_raw else []
    email = _entry_email(entry, cfg)

    # Step 3: user bind.
    try:
        with Connection(server, user=user_dn, password=password,
                        auto_bind=True, raise_exceptions=True, check_names=False,
                        **_conn_kwargs()):
            pass
    except Exception:
        raise AuthError("帳號或密碼錯誤（service search 找到使用者，但密碼 bind 失敗）")
    elapsed = int((time.time() - t0) * 1000)
    return {"ok": True, "user_dn": user_dn, "display_name": display_name,
            "groups": group_dns, "email": email, "elapsed_ms": elapsed}


def _ad_only_attributes() -> list[str]:
    """AD 專屬屬性 —— **只有 backend 真的是 AD 時才可以要**。

    `objectSid` / `primaryGroupID` / `userAccountControl` /
    `msDS-UserPasswordExpiryTimeComputed` 這幾個是 Active Directory 才有的。
    原本的假設是「OpenLDAP 沒有這些屬性，要不到就是空的，不影響」——
    **那個假設是錯的**：OpenLDAP / UCS 收到不認得的屬性名會直接拒絕**整個
    查詢**（`invalid attribute type in attribute list: objectSid`），
    於是連登入用的使用者查詢都失敗，畫面顯示「目前無法連線到認證伺服器」——
    看起來像網路不通，其實伺服器好好的（2026-08-11 正式機實際踩到）。

    所以改成依 backend 分流。backend 標成 `ldap` 卻其實接 AD 的人會少拿到
    主要群組與帳號狀態，但**不會整個登不進去** —— 那是正確的取捨方向。
    """
    try:
        return (["objectSid", "primaryGroupID", "userAccountControl",
                 "msDS-UserPasswordExpiryTimeComputed"]
                if auth_settings.get().get("backend") == "ad" else [])
    except Exception:  # noqa: BLE001 — 讀不到設定就當作不是 AD（保守）
        return []


def _known_attributes(conn, attrs: list[str]) -> list[str]:
    """把伺服器 schema 裡查不到的屬性名從清單裡拿掉。

    **`check_names=False` 擋不住這一段。** 只要 ldap3 拿得到伺服器 schema
    （我們的 `_build_server` 用 `get_info=ALL`），它就會把**要求的屬性清單**
    逐一比對，其中一個不認得就丟 `LDAPAttributeError`，而且**整個查詢不會送
    出去**。實測三種組合：`get_info=ALL` 時 `check_names` True / False 都炸，
    只有 `get_info=NONE` 不會。

    這件事在登入路徑上的後果是**全員登不進去**，畫面還顯示「目前無法連線到
    認證伺服器」（看起來像網路問題，其實目錄好好的）—— 2026-08-11 正式機踩
    過一次，當時的修法是「只有 backend 是 AD 才要那些屬性」。那修掉了
    OpenLDAP，但**沒修掉「AD 相容但少一個屬性」的目錄**（Samba AD DC、
    Univention、schema 被裁過的 AD）：少任何一個屬性，照樣是整個登入死掉。

    所以改成「問過 schema 再要」：拿不到 schema 就原樣送出（讓伺服器自己
    決定），拿得到就只要它認得的。少拿到的屬性一律走既有的「不知道」三態，
    不會憑空產生結論。
    """
    try:
        schema = getattr(getattr(conn, "server", None), "schema", None)
        types = getattr(schema, "attribute_types", None) if schema else None
        if not types:
            return attrs
        known = {str(k).lower() for k in types.keys()}
        kept = [a for a in attrs if str(a).lower() in known]
        dropped = [a for a in attrs if a not in kept]
        if dropped:
            logger.info("目錄 schema 沒有這些屬性，本次查詢略過：%s",
                        ", ".join(dropped))
        return kept or attrs
    except Exception:  # noqa: BLE001 — 判斷不出來就照原樣送，不可因此擋下登入
        return attrs


def _resolve_backend_and_cfg() -> tuple[str, dict]:
    """Return (backend, ldap_cfg) for directory sync.

    `backend` becomes the synced user's `source` column. Normally it mirrors
    the primary `auth_settings.backend` ('ldap' / 'ad'). Reverse-proxy SSO may
    run layered on a non-directory primary backend (e.g. local + proxy); in
    that case directory users are still AD-sourced, so we default to 'ad'."""
    s = auth_settings.get()
    backend = s.get("backend", "ldap")
    if backend not in ("ldap", "ad"):
        backend = "ad"
    return backend, s.get("ldap", {})


def _entry_email(entry, cfg: dict) -> str:
    """從目錄項目取信箱。取不到回空字串（不是錯誤 —— 很多帳號本來就沒填）。

    多值屬性取第一個（AD 的 `mail` 通常單值，但 `proxyAddresses` 之類是多值，
    管理員若指到那種屬性也不該炸掉）。
    """
    attr = cfg.get("email_attr", "mail")
    try:
        if attr not in entry:
            return ""
        v = entry[attr].value
        if isinstance(v, (list, tuple)):
            v = v[0] if v else ""
        return str(v or "").strip()[:200]
    except Exception:  # noqa: BLE001 — 取不到信箱不該讓登入失敗
        return ""


# --------------------------------------------------------------------------
# AD 主要群組（primaryGroupID）
#
# AD 的「主要群組」**不會出現在 memberOf**。多數帳號的主要群組是 Domain Users
# （RID 513），但企業確實會把它改成別的群組 —— 一旦有人把權限掛在那個群組上，
# 成員一個都拿不到，而且完全看不出原因（memberOf 裡就是沒有）。這是 AD 整合
# 最經典的坑之一。
#
# 主要群組的 SID = 使用者 objectSid 的網域部分 + primaryGroupID 當作 RID。
# 拿到 SID 之後再反查群組 DN。
# --------------------------------------------------------------------------

#: `userAccountControl` 的 ACCOUNTDISABLE 位元。
#: 注意 **這不是** 帳號鎖定（那是 `lockoutTime`），也不是密碼過期。
_UAC_ACCOUNTDISABLE = 0x0002
#: 密碼永久有效。設了這個旗標的人 `msDS-UserPasswordExpiryTimeComputed` 會回
#: 0x7FFFFFFFFFFFFFFF（等同「不會到期」）。
_UAC_DONT_EXPIRE_PASSWD = 0x10000
#: AD FILETIME 的「永不」哨兵值。
_FILETIME_NEVER = 0x7FFFFFFFFFFFFFFF


def uac_disabled(uac) -> bool | None:
    """`userAccountControl` 是否含 ACCOUNTDISABLE。

    取不到就回 `None`（**不知道**）—— OpenLDAP 沒有這個屬性，回 `False` 會被讀成
    「已確認為啟用」，那是無中生有的結論。
    """
    if isinstance(uac, list):
        uac = uac[0] if uac else None
    if uac is None or isinstance(uac, bool):
        return None
    try:
        return bool(int(uac) & _UAC_ACCOUNTDISABLE)
    except (TypeError, ValueError):
        return None


def filetime_to_unix(value) -> float | None:
    """AD FILETIME（1601 起算的 100 奈秒）→ Unix 秒。

    0 與 0x7FFFFFFFFFFFFFFF 都代表「不會到期」，回 `None`。
    ldap3 有時已經幫忙轉成 `datetime` 了 —— 那就直接用。
    """
    if isinstance(value, list):
        value = value[0] if value else None
    if value is None:
        return None
    if isinstance(value, datetime):
        try:
            v = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
            return v.timestamp()
        except (OverflowError, ValueError):
            return None
    try:
        raw = int(value)
    except (TypeError, ValueError):
        return None
    if raw <= 0 or raw >= _FILETIME_NEVER:
        return None
    # 1601-01-01 → 1970-01-01 相差 11644473600 秒
    ts = raw / 10_000_000.0 - 11644473600.0
    # 超出合理範圍的值（目錄資料異常）當成不知道，不要畫出 1601 年的到期日
    return ts if 0 < ts < 4102444800 else None


def sid_to_string(raw) -> str:
    """把二進位 objectSid 轉成 `S-1-5-21-...` 字串。

    ldap3 依 schema 有時已經幫忙轉成字串了，所以先認字串；只有拿到 bytes
    才自己解。格式（小端序的 sub-authority）：
        byte0  revision
        byte1  sub-authority 數量
        byte2-7 identifier authority（**大端序** 48 bit）
        之後每 4 bytes 一個 sub-authority（**小端序**）
    """
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw if raw.upper().startswith("S-") else ""
    if isinstance(raw, (list, tuple)):
        return sid_to_string(raw[0]) if raw else ""
    if not isinstance(raw, (bytes, bytearray)):
        return ""
    b = bytes(raw)
    if len(b) < 8:
        return ""
    revision = b[0]
    count = b[1]
    if len(b) < 8 + 4 * count:
        return ""
    authority = int.from_bytes(b[2:8], "big")
    parts = [f"S-{revision}-{authority}"]
    for i in range(count):
        off = 8 + 4 * i
        parts.append(str(int.from_bytes(b[off:off + 4], "little")))
    return "-".join(parts)


def primary_group_sid(user_sid: str, primary_group_id) -> str:
    """由使用者 SID + primaryGroupID 組出主要群組的 SID。

    使用者 SID 的最後一段是他自己的 RID —— 換成 primaryGroupID 就是群組的 SID。
    任一個取不到就回空字串（呼叫端據此跳過，不可以讓登入失敗）。
    """
    if not user_sid or primary_group_id in (None, ""):
        return ""
    try:
        rid = int(primary_group_id)
    except (TypeError, ValueError):
        return ""
    head, sep, _ = user_sid.rpartition("-")
    if not sep or not head.upper().startswith("S-"):
        return ""
    return f"{head}-{rid}"


def _sid_to_ldap_filter(sid: str) -> str:
    r"""把 `S-1-5-21-…-513` 轉成 filter 用的跳脫二進位字串。

    AD 的 objectSid 是二進位屬性 —— filter 裡要寫成 `\XX\XX…`，直接塞字串
    SID 在多數環境查不到東西。
    """
    if not sid.upper().startswith("S-"):
        return ""
    bits = sid.split("-")
    try:
        revision = int(bits[1])
        authority = int(bits[2])
        subs = [int(x) for x in bits[3:]]
    except (IndexError, ValueError):
        return ""
    out = bytes([revision, len(subs)]) + authority.to_bytes(6, "big")
    for sub in subs:
        out += sub.to_bytes(4, "little")
    return "".join(f"\\{byte:02x}" for byte in out)


def _lookup_primary_group_dn(conn, entry, cfg: dict) -> str:
    """查出這位使用者「主要群組」的 DN。查不到一律回空字串。

    **絕不丟例外** —— 主要群組只是補強，不該讓一次正常的登入失敗。
    OpenLDAP 沒有 objectSid / primaryGroupID，這裡會自然地回空字串。
    """
    try:
        def _val(name):
            try:
                return entry[name].value if name in entry else None
            except Exception:  # noqa: BLE001
                return None

        user_sid = sid_to_string(_val("objectSid"))
        gid = _val("primaryGroupID")
        sid = primary_group_sid(user_sid, gid)
        if not sid:
            return ""
        flt = _sid_to_ldap_filter(sid)
        if not flt:
            return ""
        from ldap3 import BASE, SUBTREE
        # ① 直接用 SID 當搜尋起點（AD 的 `<SID=…>` 語法，只查那一筆）。
        #   原本只在「群組搜尋起點」底下找 —— 客戶把它設成放群組的 OU，而 Domain Users 在內建的 CN=Users，
        #   永遠找不到，登入時就不會掛上 Domain Users；共用事務機成員設 Domain Users 的那幾台一直不出現
        #   （2026-10-21），而且只記 debug，完全看不出原因。
        try:
            conn.search(search_base=f"<SID={sid}>", search_filter="(objectClass=*)",
                        search_scope=BASE, attributes=["cn"], size_limit=1)
            ents = list(conn.entries)
            if ents:
                return str(ents[0].entry_dn)
        except Exception as exc:  # noqa: BLE001 —— 不支援這種語法的目錄，往下用一般搜尋
            logger.debug("以 SID 查主要群組不成功，改用一般搜尋：%s", exc)
        # ② 設定的搜尋起點，③ 使用者所在網域的根（從使用者 DN 的 DC= 取）
        bases = [(cfg.get("group_search_base") or "").strip(), (cfg.get("user_search_base") or "").strip(),
                 _domain_root(str(getattr(entry, "entry_dn", "") or ""))]
        tried = set()
        for base in bases:
            if not base or base.lower() in tried:
                continue
            tried.add(base.lower())
            conn.search(search_base=base, search_filter=f"(objectSid={flt})",
                        search_scope=SUBTREE, attributes=["cn"], size_limit=1)
            ents = list(conn.entries)
            if ents:
                return str(ents[0].entry_dn)
        logger.warning("找不到 AD 主要群組（SID %s）：登入時不會掛上這個群組（通常是 Domain Users）", sid)
        return ""
    except Exception as exc:  # noqa: BLE001
        logger.warning("主要群組查詢失敗（略過）：%s", exc)
        return ""


def _domain_root(dn: str) -> str:
    """`CN=王小明,OU=IT,DC=corp,DC=example` → `DC=corp,DC=example`（取不到回空字串）。"""
    parts = [p.strip() for p in (dn or "").split(",")]
    dcs = [p for p in parts if p[:3].lower() == "dc="]
    return ",".join(dcs)


def _search_ldap_user(username: str, cfg: dict) -> dict:
    """Service-bind + search for a single user. Returns
    {user_dn, display_name, group_dns}. Does NOT bind as the user (no password
    check) and does NOT write audit — that's the caller's job.

    Shared by the password `authenticate()` path and the reverse-proxy
    `sync_user_by_username()` path (the client asked us not to duplicate the
    LDAP search/sync logic). Raises:
      - UserNotFoundError  when 0 (or >1) users match
      - AuthError          on connection / config problems
    """
    try:
        from ldap3 import Server, Connection, ALL, SUBTREE, Tls
        from ldap3.utils.conv import escape_filter_chars
        import ssl as _ssl
    except ImportError:
        raise AuthError("ldap3 套件未安裝；請聯絡管理員")

    server_url = cfg.get("server_url", "")
    if not server_url:
        raise AuthError("LDAP 伺服器尚未設定")
    svc_dn = cfg.get("service_dn", "")
    svc_pw = cfg.get("service_password", "")
    base = cfg.get("user_search_base", "")
    if not svc_dn or not svc_pw or not base:
        raise AuthError("LDAP service account / search base 尚未設定")

    server = _build_server(cfg)

    user_filter_tpl = cfg.get("user_search_filter", "(sAMAccountName={username})")
    safe_username = escape_filter_chars((username or "").strip())
    user_filter = user_filter_tpl.replace("{username}", safe_username)

    try:
        with Connection(server, user=svc_dn, password=svc_pw,
                        auto_bind=True, raise_exceptions=True, check_names=False,
                        **_conn_kwargs()) as svc_conn:
            svc_conn.search(
                search_base=base,
                search_filter=user_filter,
                search_scope=SUBTREE,
                # AD 的主要群組不在 memberOf 裡（見 primary_group_sid 的說明）。
                # **只在 backend 是 AD 時才要** —— 見 `_ad_only_attributes`；
                # 再經 `_known_attributes` 濾掉這台目錄不認得的，否則少一個
                # 屬性就是整個登入查詢被拒（見該函式的說明）。
                attributes=_known_attributes(svc_conn, [
                    cfg.get("displayname_attr", "displayName"),
                    cfg.get("group_attr", "memberOf"),
                    cfg.get("username_attr", "sAMAccountName"),
                    cfg.get("email_attr", "mail"),
                    *_ad_only_attributes(),
                ]),
                size_limit=2,
            )
            entries = list(svc_conn.entries)
            search_dc = _dc_label(svc_conn)      # 哪一台 DC 查的（找不到人時寫進稽核）
            primary_dn = ""
            if entries:
                primary_dn = _lookup_primary_group_dn(
                    svc_conn, entries[0], cfg)
    except Exception as exc:
        logger.warning("LDAP service bind/search failed: %s", exc)
        # Surface the real error class + message so admins can diagnose
        # (wrong port, bad service password, TLS issue, …). Service password
        # is never in the exception text itself, so this doesn't leak secrets.
        raise AuthError(f"無法連線/查詢 LDAP：{explain_ldap_error(exc)}")

    if not entries:
        nf = UserNotFoundError("找不到使用者")
        nf.dc_info = search_dc          # type: ignore[attr-defined]
        raise nf
    if len(entries) > 1:
        from .log_safe import safe_log
        logger.warning("LDAP returned multiple users for %s — refusing", safe_log(username))
        # NOT UserNotFoundError: this is a config error the admin should see
        # verbatim (the password path maps UserNotFoundError to a generic
        # "帳號或密碼錯誤" for no-enumeration; that would hide this misconfig).
        raise AuthError("LDAP 設定錯誤：搜尋到多筆同名使用者")

    entry = entries[0]
    user_dn = str(entry.entry_dn)
    dn_attr = cfg.get("displayname_attr", "displayName")
    grp_attr = cfg.get("group_attr", "memberOf")
    display_name = (str(entry[dn_attr]) if dn_attr in entry else username)
    groups_raw = entry[grp_attr] if (grp_attr in entry) else []
    group_dns = [str(g) for g in groups_raw] if groups_raw else []
    # 主要群組補進來（AD 專屬；查不到就跳過，絕不影響登入）
    if primary_dn and primary_dn not in group_dns:
        group_dns.append(primary_dn)
    return {"user_dn": user_dn, "display_name": display_name,
            "group_dns": group_dns, "email": _entry_email(entry, cfg),
            "primary_group": primary_dn}


def _sync_directory_user(username: str, info: dict, backend: str) -> dict:
    """Sync a searched user into local users/groups/OU. Shared tail of both
    the password and reverse-proxy paths."""
    user_row = _sync_user(username, info["display_name"], info["user_dn"],
                          backend=backend, email=info.get("email", ""))
    _sync_groups(user_row["user_id"], info["group_dns"], backend=backend)
    _sync_ous(user_row["user_id"], info["user_dn"])
    return user_row


#: AD 在 bind 失敗時會把真正的原因塞在 diagnostic message 的 `data <code>` 裡。
#: 這些是最常見的幾個 —— 有了它管理員才分得出「密碼打錯」與「帳號被鎖」。
_AD_SUB_STATUS = {
    "525": "帳號不存在",
    "52e": "密碼錯誤",
    "530": "不在允許登入的時段",
    "531": "不允許從這台工作站登入",
    "532": "密碼已過期",
    "533": "帳號已停用",
    "701": "帳號已到期",
    "773": "必須先變更密碼",
    "775": "帳號已被鎖定",
}


def _bind_failure_detail(exc: Exception) -> dict:
    """從 ldap3 的例外抽出可診斷的欄位（給稽核記錄用，不給登入畫面）。"""
    out: dict = {"error_class": type(exc).__name__}
    txt = str(exc)[:400]
    if txt:
        out["detail"] = txt
    import re as _re
    m = _re.search(r"data ([0-9a-fA-F]{3})", txt)
    if m:
        code = m.group(1).lower()
        out["ad_sub_status"] = code
        if code in _AD_SUB_STATUS:
            out["ad_reason"] = _AD_SUB_STATUS[code]
    for attr in ("result", "description"):
        v = getattr(exc, attr, None)
        if v is not None:
            out[f"ldap_{attr}"] = str(v)[:120]
    return out


def authenticate(username: str, password: str, *, ip: str = "", verify_only: bool = False) -> dict:
    """Verify creds against AD/LDAP, sync the user, return user dict.

    `verify_only`：已經登入的人再確認一次密碼用的。只驗密碼、回 `{"dn"}`，
    不同步帳號、不改上次登入時間、不記一筆登入成功。"""
    try:
        from ldap3 import Server, Connection, ALL, Tls
        import ssl as _ssl
    except ImportError:
        raise AuthError("ldap3 套件未安裝；請聯絡管理員")

    # 空密碼防護（CRITICAL）：帶合法 DN + 零長度密碼的 LDAP simple bind 在
    # OpenLDAP / Univention 等後端會被當成「unauthenticated / 匿名 bind」回成功
    # （RFC 4513 §5.1.2），造成認證繞過。務必在進 bind 前擋掉，與 test_user_login
    # 的防護一致。帳號空一併擋（回同一訊息，不做使用者列舉）。
    if not username or not password:
        audit_db.log_event("login_fail", username=username or "", ip=ip,
                           details={"reason": "empty_credentials"})
        raise AuthError("帳號或密碼錯誤")

    backend, cfg = _resolve_backend_and_cfg()
    t0 = time.time()

    def _ms() -> int:
        return int((time.time() - t0) * 1000)

    # Step 1+2: service bind + search (shared helper).
    try:
        info = _search_ldap_user(username, cfg)
    except UserNotFoundError as nf:
        # Same error as wrong password (no user enumeration). 稽核記下搜尋條件：
        # 找不到使用者最常見的原因是搜尋 base / filter 設錯，管理員要看得到
        audit_db.log_event("login_fail", username=username, ip=ip,
                           details={"reason": "ldap_user_not_found", "source": backend,
                                    "search_base": str(cfg.get("user_search_base") or "")[:200],
                                    "search_filter": str(cfg.get("user_search_filter")
                                                         or "(sAMAccountName={username})")[:200],
                                    "elapsed_ms": _ms(), **getattr(nf, "dc_info", {})})
        raise AuthError("帳號或密碼錯誤")
    except AuthError as exc:
        # **目錄本身連不上 / service account 有問題**（密碼過期、DC 掛掉、TLS 錯…）。
        #
        # 原本這個例外一路往上傳到登入畫面，把 `ldap3.core.exceptions.LDAPSocket…`
        # 這種原始訊息直接顯示給**一般使用者**，而稽核記錄裡卻**一筆都沒有** ——
        # service account 密碼一過期就是全公司登不進來，管理員事後查不到任何線索，
        # 只能等使用者打電話進來。
        #
        # 改成：細節進稽核（管理員看得到），畫面只給通用訊息。
        audit_db.log_event("login_fail", username=username, ip=ip,
                           details={"reason": ("ldap_multiple_users" if "多筆" in str(exc)
                                               else "ldap_unavailable"),
                                    "source": backend, "detail": str(exc)[:400],
                                    "elapsed_ms": _ms()})
        raise (AuthError if "多筆" in str(exc) else DirectoryUnavailableError)("目前無法連線到認證伺服器，請稍後再試或聯絡管理員")
    user_dn = info["user_dn"]

    # Step 3: try to bind as the discovered user → password check.
    # 連線（open）與驗證（bind）分兩步寫 —— 跟 `auto_bind=True` 做的事完全一樣（ldap3 的 AUTO_BIND_NO_TLS），
    # 差別是失敗時拿得到 `conn`：**是哪一台 DC、哪個 IP 回的**要記進稽核（客戶 2026-10-15：存檔後馬上登入
    # AD 回 52e、兩分鐘後就好 —— 要分得出是不是問到不同台 DC）。
    server = _build_server(cfg)
    conn = None
    try:
        conn = Connection(server, user=user_dn, password=password,
                          auto_bind=False, raise_exceptions=True, check_names=False,
                          **_conn_kwargs())
        conn.open(read_server_info=False)
        conn.bind(read_server_info=True)
        if not conn.bound:
            from ldap3.core.exceptions import LDAPBindError
            raise LDAPBindError("automatic bind not successful")
        bind_dc = _dc_label(conn)
    except Exception as exc:
        # 使用者 bind 失敗的原因不只「密碼錯」—— 也可能是帳號在 AD 被鎖、
        # 密碼過期、帳號停用。原本只記 `ldap_bind_failed`，管理員完全分不出來，
        # 只能請使用者自己去猜。這裡把 LDAP 回的 result code 與 diagnostic
        # 記進**稽核**（給管理員），畫面上仍然只說「帳號或密碼錯誤」
        # （不做使用者列舉、也不洩漏目錄狀態）。
        audit_db.log_event("login_fail", username=username, ip=ip,
                           details={"reason": "ldap_bind_failed", "source": backend,
                                    "elapsed_ms": _ms(), **_dc_label(conn), **_bind_failure_detail(exc)})
        from ldap3.core.exceptions import LDAPCommunicationError
        if isinstance(exc, LDAPCommunicationError):     # 查得到人、驗密碼時連線斷掉：密碼根本沒有驗到
            raise DirectoryUnavailableError("目前無法連線到認證伺服器，請稍後再試或聯絡管理員")
        raise AuthError("帳號或密碼錯誤")
    finally:
        if conn is not None:
            try:
                conn.unbind()
            except Exception:  # noqa: BLE001 —— 收連線失敗不影響結果
                pass

    if verify_only:
        return {"dn": user_dn}

    # Step 4: sync into local users / groups tables.
    try:
        user_row = _sync_directory_user(username, info, backend)
    except AccountDisabledError:
        audit_db.log_event("login_fail", username=username, ip=ip,
                           details={"reason": "disabled_in_jtdt", "source": backend, "dn": user_dn})
        raise

    # 主要群組（AD 的 Domain Users 之類）有沒有掛上：查不到時共用事務機、權限掛在那個群組上的都不會生效，
    # 原本完全看不出來（2026-10-21）
    extra = {"primary_group": info.get("primary_group") or ""} if backend == "ad" else {}
    audit_db.log_event("login_success", username=username, ip=ip,
                       details={"source": backend, "dn": user_dn, **bind_dc, **extra})
    return user_row


def _dc_label(conn) -> dict:
    """這次連線實際連上的 DC：設定裡的名稱＋連接埠、實際的 IP（同一個名稱可能輪流解析到不同台）。

    多台 DC 時 ldap3 會把 `conn.server` 換成真的選中的那一台。**socket 沒連上就不記**：
    連線池在連上之前 `conn.server` 已經有值，全部連不上時記它等於寫一台沒回話的 DC。
    拿不到就回空 dict（不影響登入）。"""
    try:
        sock = getattr(conn, "socket", None)
        peer = sock.getpeername() if sock is not None else None
        if not peer:
            return {}
        out = {"dc_ip": str(peer[0])}
        srv = getattr(conn, "server", None)
        host, port = getattr(srv, "host", None), getattr(srv, "port", None)
        if host:
            out["dc"] = f"{'ldaps' if getattr(srv, 'ssl', False) else 'ldap'}://{host}:{port}"
        return out
    except Exception:  # noqa: BLE001
        return {}


def sync_user_by_username(username: str, *, ip: str = "") -> dict:
    """Look up `username` in AD/LDAP via the service account and sync into the
    local users/groups/OU tables WITHOUT any password bind.

    Used by reverse-proxy SSO (`app/core/proxy_sso.py`): the identity has
    already been asserted upstream by Nginx + Kerberos/SPNEGO, so we trust the
    username and only need to resolve the DN + groups + OU. Returns the user
    row (with an extra 'dn' key). Raises UserNotFoundError / AuthError.

    NOTE: this performs NO credential check itself — callers MUST only invoke
    it for a username they have already authenticated by other means.
    """
    backend, cfg = _resolve_backend_and_cfg()
    info = _search_ldap_user(username, cfg)   # UserNotFoundError bubbles up
    user_row = _sync_directory_user(username, info, backend)
    return {**user_row, "dn": info["user_dn"]}


def _sync_user(username: str, display_name: str, dn: str, backend: str,
               email: str = "") -> dict:
    conn = auth_db.conn()
    # Already-synced LDAP user → just refresh display_name + last_login.
    row = conn.execute(
        "SELECT id, username, admin_disabled FROM users WHERE source IN ('ldap','ad') "
        "AND external_dn=?", (dn,)
    ).fetchone()
    now = time.time()
    if row and row["admin_disabled"]:
        # 管理員在本站停用：不可以因為目錄驗證通過就自己復活（下面的 UPDATE 會寫回 enabled=1）
        raise AccountDisabledError("帳號已停用，請聯絡管理員")
    if row:
        with db.tx(conn):
            # 信箱以目錄為準；目錄沒填就保留原本的值（不要用空字串覆蓋掉
            # 管理員手動補上的信箱）。使用者自己在通知設定填的 email_to 是
            # 另一個欄位，永遠不受這裡影響。
            # 人剛剛成功用目錄帳號登入 —— 那他顯然還在目錄裡。順手更新
            # directory_seen_at，否則「上次完整同步之後才回來的人」會被誤標成
            # 「目錄裡已找不到」，直到下一次同步才恢復。
            if email:
                conn.execute(
                    "UPDATE users SET display_name=?, email=?, last_login_at=?, "
                    "enabled=1, directory_seen_at=? WHERE id=?",
                    (display_name, email, now, now, row["id"]),
                )
            else:
                conn.execute(
                    "UPDATE users SET display_name=?, last_login_at=?, enabled=1, "
                    "directory_seen_at=? WHERE id=?",
                    (display_name, now, now, row["id"]),
                )
        # Activation on real login: a mirrored-only user (pre-synced by
        # directory sync with enabled=0 and NO role) gets the configured
        # new-user default role on their first actual login. Users who already
        # have any role keep exactly what they have (admin assignments intact).
        if not permissions.list_roles_for_subject("user", str(row["id"])):
            from . import roles as _roles
            permissions.set_subject_roles(
                "user", str(row["id"]), [_roles.get_default_role_id()])
        return {"user_id": row["id"], "username": username,
                "display_name": display_name, "source": backend}

    # 這個 DN 沒見過，但同 backend 可能已有同名帳號 —— 那是**同一個人搬了
    # OU**（DN 是位置不是身分）。AD 的 sAMAccountName 全網域唯一；OpenLDAP
    # 若真有兩筆同 uid，`_search_ldap_user` 在搜尋階段就拒絕登入了 —— 走到
    # 這裡代表目錄裡這個帳號名**只有一筆**、而且本人剛用新 DN 通過 bind。
    #
    # 舊版把這種情況當「同名衝突」直接擋（issue #47）：使用者搬個 OU 就
    # 登不進來，唯一解法是刪掉舊帳號 —— 角色與歷史全部陪葬。正確處理是
    # **把既有帳號的 DN 換成新的**（id / 角色 / 歷史全部保留），並寫稽核。
    clash = conn.execute(
        "SELECT id, external_dn, admin_disabled FROM users WHERE username=? AND source=?",
        (username, backend),
    ).fetchone()
    if clash and clash["admin_disabled"]:
        raise AccountDisabledError("帳號已停用，請聯絡管理員")
    if clash:
        old_dn = clash["external_dn"] or ""
        with db.tx(conn):
            if email:
                conn.execute(
                    "UPDATE users SET external_dn=?, display_name=?, email=?, "
                    "last_login_at=?, enabled=1, directory_seen_at=? WHERE id=?",
                    (dn, display_name, email, now, now, clash["id"]))
            else:
                conn.execute(
                    "UPDATE users SET external_dn=?, display_name=?, "
                    "last_login_at=?, enabled=1, directory_seen_at=? WHERE id=?",
                    (dn, display_name, now, now, clash["id"]))
        from .log_safe import safe_log
        logger.info("目錄帳號 %s 的 DN 已更新（OU 異動）：%s → %s",
                    safe_log(username), safe_log(old_dn, max_len=200),
                    safe_log(dn, max_len=200))
        from . import audit_db as _audit
        _audit.log_event(
            "user_dn_rebind", username=username, ip="",
            target=str(clash["id"]),
            details={"old_dn": old_dn, "new_dn": dn, "backend": backend})
        if not permissions.list_roles_for_subject("user", str(clash["id"])):
            from . import roles as _roles
            permissions.set_subject_roles(
                "user", str(clash["id"]), [_roles.get_default_role_id()])
        return {"user_id": clash["id"], "username": username,
                "display_name": display_name, "source": backend}

    with db.tx(conn):
        cur = conn.execute(
            "INSERT INTO users(username, display_name, source, external_dn, "
            "enabled, is_admin_seed, created_at, last_login_at, email, "
            "directory_seen_at) "
            "VALUES (?, ?, ?, ?, 1, 0, ?, ?, ?, ?)",
            (username, display_name, backend, dn, now, now, email, now),
        )
        uid = cur.lastrowid
    # New users get the admin-configured new-user default role (default-user
    # unless admin picked another). See roles.get_default_role_id().
    from . import roles as _roles
    permissions.set_subject_roles("user", str(uid), [_roles.get_default_role_id()])
    return {"user_id": uid, "username": username,
            "display_name": display_name, "source": backend}


def _parent_ou_name(dn: str) -> str:
    """`CN=Sales,OU=Taipei,OU=TW,DC=x` → `Taipei`（群組所在的第一層 OU；沒有就空字串）。"""
    for part in [p.strip() for p in (dn or "").split(",")][1:]:
        if part.upper().startswith("OU="):
            return part[3:]
    return ""


def _group_id_for_dn(conn, backend: str, dn: str, name: str, current_dns: set[str],
                     parent_dn: Optional[str] = None) -> int:
    """找出（或建立）這個目錄群組在本地 `groups` 的那一列，回傳 id。

    1. 先用 DN 找（不分大小寫）。
    2. DN 沒見過、但同來源已有**同名**群組：
       - 那一列的舊 DN **這次沒有出現在目錄給的清單裡** → 是**同一個群組改了 OU 名稱或搬了 OU**
         （DN 是位置不是身分）。把它的 DN 換成新的：id、角色、權限、成員全部保留，並寫稽核。
       - 舊 DN **這次也在** → 是兩個不同的群組剛好同名（AD 允許不同 OU 有同名群組），
         另建一列，名稱加上所在 OU，不合併。
    3. 都沒有才新建。

    原本只有第 1 步：OU 改名之後新 DN 找不到 → 用同一個名稱新增 → 撞 `UNIQUE(source, name)`
    → 整個登入失敗，那個 OU 底下的人全部登不進來（客戶 2026-10-28 回報）；
    管理頁的目錄同步也因為同一個原因整批失敗。使用者帳號搬 OU 早就這樣處理（issue #47）。
    """
    row = conn.execute(
        "SELECT id FROM groups WHERE source=? AND external_dn=? COLLATE NOCASE ORDER BY id LIMIT 1",
        (backend, dn)).fetchone()
    if row:
        return row["id"]
    same = conn.execute(
        "SELECT id, external_dn FROM groups WHERE source=? AND name=?", (backend, name)).fetchone()
    if same and (same["external_dn"] or "").lower() not in current_dns:
        conn.execute("UPDATE groups SET external_dn=? WHERE id=?", (dn, same["id"]))
        if parent_dn is not None:
            conn.execute("UPDATE groups SET parent_dn=? WHERE id=?", (parent_dn, same["id"]))
        logger.warning("directory group %r moved: %s -> %s (kept id %s)",
                       name, same["external_dn"], dn, same["id"])
        try:
            audit_db.log_event("ldap_group_moved", target=name,
                               details={"group_id": same["id"], "old_dn": same["external_dn"],
                                        "new_dn": dn, "source": backend})
        except Exception:
            pass
        return same["id"]
    final = name
    if same:
        ou = _parent_ou_name(dn)
        final = f"{name} ({ou})" if ou else f"{name} ({dn})"
        n = 2
        while conn.execute("SELECT 1 FROM groups WHERE source=? AND name=?",
                           (backend, final)).fetchone():
            final = f"{name} ({ou or dn}) #{n}"
            n += 1
    if parent_dn is None:
        cur = conn.execute(
            "INSERT INTO groups(name, source, external_dn, created_at) VALUES (?, ?, ?, ?)",
            (final, backend, dn, time.time()))
    else:
        cur = conn.execute(
            "INSERT INTO groups(name, source, external_dn, created_at, parent_dn) VALUES (?,?,?,?,?)",
            (final, backend, dn, time.time(), parent_dn))
    return cur.lastrowid


def _sync_groups(user_id: int, group_dns: list[str], backend: str) -> None:
    """Make sure each AD group has a row in our `groups` table, then set
    the user's local membership accordingly. We treat the AD group's DN
    as the unique key; group `name` is the CN portion for display."""
    conn = auth_db.conn()
    group_ids: list[int] = []
    with db.tx(conn):
        # Clean existing memberships for this user (we'll rebuild).
        conn.execute("DELETE FROM group_members WHERE user_id=?", (user_id,))
        current = {d.lower() for d in group_dns}
        for dn in group_dns:
            cn = _cn_from_dn(dn) or dn
            # DN 不分大小寫（AD / LDAP 的屬性型別與值都是）：同一個群組只能對到一列。
            # 原本逐字比對 —— 群組匯入與登入時拿到的 DN 大小寫不同，就變成兩個「Domain Users」，
            # 管理員挑的那一個永遠沒有成員（共用事務機、權限都不生效）。OU 改名 / 搬家見 `_group_id_for_dn`。
            gid = _group_id_for_dn(conn, backend, dn, cn, current)
            conn.execute(
                "INSERT OR IGNORE INTO group_members(group_id, user_id) "
                "VALUES (?,?)", (gid, user_id),
            )
            group_ids.append(gid)
    # Cache invalidation handled by permissions.set_subject_roles indirectly;
    # explicit invalidate here to be safe.
    permissions.invalidate_cache()


# Per-user OU subjects are derived per-request from the user's DN at login;
# we don't persist them in a table for now (would need a per-user OU mapping
# table). Instead, the permission resolver in permissions.py will (in v1.1.x)
# look them up on demand. For now we just record the user's DN; resolver
# treats the DN's parent OUs as additional subjects.
def _sync_ous(user_id: int, dn: str) -> None:
    # No-op for v1.1.0; OU resolution is per-request based on users.external_dn.
    # Hook left here to make future enhancement obvious.
    return


def _cn_from_dn(dn: str) -> Optional[str]:
    """Extract CN= portion from an LDAP DN. Returns None if not parseable."""
    try:
        for part in dn.split(","):
            part = part.strip()
            if part.upper().startswith("CN="):
                return part[3:]
    except Exception:
        pass
    return None


def get_ou_subjects_for_dn(dn: str) -> list[tuple[str, str]]:
    """Return all OU=… ancestor DNs as ('ou', dn) subjects.

    For dn='CN=Alice,OU=Sales,OU=TW,DC=example,DC=com' returns:
        [('ou', 'OU=Sales,OU=TW,DC=example,DC=com'),
         ('ou', 'OU=TW,DC=example,DC=com')]
    """
    if not dn:
        return []
    parts = [p.strip() for p in dn.split(",")]
    out: list[tuple[str, str]] = []
    for i, p in enumerate(parts):
        if p.upper().startswith("OU="):
            ou_dn = ",".join(parts[i:])
            out.append(("ou", ou_dn))
    return out


def sync_all_groups(name_contains: str = "") -> dict:
    """列舉目錄內群組,鏡射進本地 `groups` 表（不動成員關係）。

    解決「只看得到曾登入使用者所屬群組」的 JIT 限制 —— 讓 admin 在使用者登入前
    就能把權限指派給任何 AD / LDAP 群組。用 paged_search 處理 AD 1000 筆上限。

    避免把不必要的群組（Domain Users、內建系統群組…）全帶進來,有三層過濾:
      ① `name_contains`：只同步「名稱含此字串」的群組（本函式參數,UI 直接輸入,
         轉成 `(cn=*xxx*)` 條件,效率高）。
      ② `group_search_base`（cfg）：把搜尋範圍縮到某個 OU（只放要用的群組那層）。
      ③ `group_search_filter`（cfg）：完全自訂 LDAP filter（進階）。
    回 {synced, updated, total_seen, sample}。
    """
    from ldap3 import Connection, SUBTREE
    from ldap3.utils.conv import escape_filter_chars

    s = auth_settings.get()
    backend = s.get("backend", "ldap")
    cfg = s.get("ldap", {})
    svc_dn = (cfg.get("service_dn") or "").strip()
    svc_pw = cfg.get("service_password") or ""
    # 可獨立設 group_search_base / filter；預設沿用使用者 base + 常見群組 objectClass。
    base = (cfg.get("group_search_base")
            or cfg.get("user_search_base") or "").strip()
    gfilter = (cfg.get("group_search_filter")
               or "(|(objectClass=group)(objectClass=groupOfNames)"
                  "(objectClass=groupOfUniqueNames)(objectClass=posixGroup))")
    name_attr = cfg.get("group_name_attr", "cn")
    # ① 名稱過濾：AND 進 `(cn=*xxx*)`（跳脫特殊字元防注入）。
    nc = (name_contains or "").strip()
    if nc:
        gfilter = f"(&{gfilter}({name_attr}=*{escape_filter_chars(nc)}*))"
    if not svc_dn or not svc_pw or not base:
        raise AuthError("Service Account / 搜尋 base DN / Service 密碼 都需先填妥")
    if "(" in base or ")" in base:
        raise AuthError("「搜尋 base DN」不能包含 ( 或 )；那是 filter 語法。")

    server = _build_server(cfg)
    # (dn, name, [memberOf parent DNs]) — memberOf gives nested-group parents
    # (mainly AD; harmless-empty on directories without the memberOf overlay).
    seen: list[tuple[str, str, list[str]]] = []
    try:
        with Connection(server, user=svc_dn, password=svc_pw,
                        auto_bind=True, raise_exceptions=True, check_names=False,
                        **_conn_kwargs()) as conn:
            entries = conn.extend.standard.paged_search(
                search_base=base, search_filter=gfilter,
                search_scope=SUBTREE, attributes=[name_attr, "memberOf"],
                paged_size=500, generator=False)
            for e in entries:
                dn = e.get("dn") or ""
                if not dn or e.get("type") != "searchResEntry":
                    continue
                attrs = e.get("attributes", {}) or {}
                nm = attrs.get(name_attr)
                if isinstance(nm, list):
                    nm = nm[0] if nm else None
                mo = attrs.get("memberOf") or []
                if isinstance(mo, str):
                    mo = [mo]
                seen.append((dn, str(nm) if nm else (_cn_from_dn(dn) or dn),
                             [str(x) for x in mo]))
    except Exception as exc:
        raise AuthError(f"列舉群組失敗：{type(exc).__name__}: {exc}")

    # Resolve each group's parent to the FIRST memberOf that is itself a synced
    # group (so the tree only nests groups we actually show). Case-insensitive
    # DN compare; groups with no in-set parent are roots.
    dn_set = {dn.lower(): dn for dn, _, _ in seen}
    parent_of: dict[str, str] = {}
    for dn, _, mo in seen:
        for p in mo:
            if p.lower() in dn_set and p.lower() != dn.lower():
                parent_of[dn] = dn_set[p.lower()]
                break

    conn_db = auth_db.conn()
    synced = 0
    updated = 0
    current = {dn.lower() for dn, _nm, _mo in seen}
    with db.tx(conn_db):
        for dn, nm, _mo in seen:
            pdn = parent_of.get(dn, "")
            row = conn_db.execute(
                "SELECT id, name, parent_dn FROM groups WHERE source=? AND external_dn=? COLLATE NOCASE "
                "ORDER BY id LIMIT 1", (backend, dn)).fetchone()
            if not row and nm:
                # OU 改名 / 群組搬了 OU：沿用同名那一列（換成新 DN）；真的是另一個同名群組才新建
                if conn_db.execute("SELECT 1 FROM groups WHERE source=? AND name=?",
                                   (backend, nm)).fetchone():
                    _group_id_for_dn(conn_db, backend, dn, nm, current, parent_dn=pdn)
                    updated += 1
                    continue
            if row:
                if nm and row["name"] != nm:
                    conn_db.execute("UPDATE groups SET name=? WHERE id=?",
                                    (nm, row["id"]))
                    updated += 1
                if (row["parent_dn"] or "") != pdn:
                    conn_db.execute("UPDATE groups SET parent_dn=? WHERE id=?",
                                    (pdn, row["id"]))
            else:
                conn_db.execute(
                    "INSERT INTO groups(name, source, external_dn, created_at, parent_dn) "
                    "VALUES (?,?,?,?,?)", (nm, backend, dn, time.time(), pdn))
                synced += 1
    permissions.invalidate_cache()
    audit_db.log_event("ldap_group_sync",
                       details={"synced": synced, "updated": updated,
                                "total_seen": len(seen)})
    return {"synced": synced, "updated": updated, "total_seen": len(seen),
            "sample": [nm for _, nm, _mo in seen[:12]]}


def sync_all_users(name_contains: str = "") -> dict:
    """列舉目錄**所有使用者**,鏡射進本地 `users` 表，讓「使用者管理」預先看到所有
    目錄使用者、可先指派權限，不必等對方登入過。

    這是**目錄鏡射（可見、可指派）**，不是**啟用（可登入使用）**：新建的使用者一律
    `enabled=0`、**不給任何角色**，只當「目錄名冊」讓 admin 看得到、可預先指派。真正
    啟用只透過 ① 本人實際登入（JIT 會設 enabled=1、last_login 並補預設角色），或
    ② admin 明確「啟用」。

    - 不設密碼（仍走 LDAP 驗證），不動 `last_login_at`（未登入者標示「從未登入」）。
    - 同名不同 DN 衝突（同 backend 內）跳過不覆蓋（避免身分接管），計入 skipped_clash。
    回 {synced, updated, total_seen, skipped_clash}。
    """
    from ldap3 import Connection, SUBTREE
    from ldap3.utils.conv import escape_filter_chars

    s = auth_settings.get()
    backend = s.get("backend", "ldap")
    cfg = s.get("ldap", {})
    svc_dn = (cfg.get("service_dn") or "").strip()
    svc_pw = cfg.get("service_password") or ""
    base = (cfg.get("user_search_base") or "").strip()
    ufilter = (cfg.get("directory_user_filter")
               or "(|(objectClass=inetOrgPerson)(objectClass=posixAccount)"
                  "(&(objectClass=user)(!(objectClass=computer))))")
    disp_attr = cfg.get("displayname_attr", "displayName")
    login_attr = cfg.get("username_attr", "sAMAccountName")
    mail_attr = cfg.get("email_attr", "mail")
    nc = (name_contains or "").strip()
    if nc:
        ufilter = f"(&{ufilter}({login_attr}=*{escape_filter_chars(nc)}*))"
    if not svc_dn or not svc_pw or not base:
        raise AuthError("Service Account / 使用者搜尋 base DN / 密碼 都需先填妥")
    if "(" in base or ")" in base:
        raise AuthError("「使用者搜尋 base DN」不能包含 ( 或 )；那是 filter 語法。")

    server = _build_server(cfg)
    # (dn, login, display, email, dir_disabled, pwd_expires_at)
    seen: list[tuple] = []
    try:
        with Connection(server, user=svc_dn, password=svc_pw,
                        auto_bind=True, raise_exceptions=True, check_names=False,
                        **_conn_kwargs()) as conn:
            entries = conn.extend.standard.paged_search(
                search_base=base, search_filter=ufilter,
                search_scope=SUBTREE,
                # userAccountControl / msDS-… 是 AD 才有的。**構造屬性一定要
                # 顯式列出**（`*` 不會回傳），但**只在 backend 是 AD 時才要**
                # —— 見 `_ad_only_attributes`（OpenLDAP 會拒絕整個查詢）。
                attributes=_known_attributes(
                    conn, [disp_attr, login_attr, mail_attr,
                           *_ad_only_attributes()]),
                paged_size=500, generator=False)
            for e in entries:
                dn = e.get("dn") or ""
                if not dn or e.get("type") != "searchResEntry":
                    continue
                a = e.get("attributes", {}) or {}

                def _one(v):
                    return (v[0] if isinstance(v, list) and v else
                            (v if isinstance(v, str) else None))
                login = _one(a.get(login_attr))
                if not login:
                    continue                    # no username → can't key it
                disp = _one(a.get(disp_attr)) or login
                # 信箱：**排程同步時就帶進來**，不必等使用者下次登入。
                # 少了這一段，管理員設好信箱屬性之後還要等每個人各自登入一次
                # 才會有值 —— 而通知正是要寄給那些「還沒回來」的人。
                mail = (_one(a.get(mail_attr)) or "").strip()[:200]
                # 目錄端的帳號狀態。取不到一律 None（不知道）——
                # 回 False 會被讀成「已確認為啟用」，那是無中生有的結論。
                disabled = uac_disabled(a.get("userAccountControl"))
                pwd_exp = filetime_to_unix(
                    a.get("msDS-UserPasswordExpiryTimeComputed"))
                seen.append((dn, str(login), str(disp), mail, disabled, pwd_exp))
    except Exception as exc:  # noqa: BLE001
        raise AuthError(f"列舉使用者失敗：{type(exc).__name__}: {exc}")

    conn_db = auth_db.conn()
    synced = updated = skipped = 0
    now = time.time()
    # 這次同步是不是「看得到整個目錄」。帶了名稱過濾就只看得到一部分，
    # **不可以**拿它去推論「沒看到的人都離職了」—— 那會把整個組織誤標。
    full_scan = not nc
    with db.tx(conn_db):
        for dn, login, disp, mail, disabled, pwd_exp in seen:
            row = conn_db.execute(
                "SELECT id, display_name, email FROM users "
                "WHERE source=? AND external_dn=?",
                (backend, dn)).fetchone()
            if row:
                # 信箱以目錄為準；目錄沒填就**保留原值**（不要用空字串蓋掉管理員
                # 手動補的）。與登入時的同步規則一致。
                if mail and (row["email"] or "") != mail:
                    conn_db.execute("UPDATE users SET email=? WHERE id=?",
                                    (mail, row["id"]))
                    updated += 1
                # 蓋上「這次還看得到」的戳記 —— 之後就能反推誰不見了
                conn_db.execute(
                    "UPDATE users SET directory_seen_at=? WHERE id=?",
                    (now, row["id"]))
                # 目錄端狀態每次同步都覆蓋（含「從有值變回不知道」）——
                # 停用之後又啟用回來的人，狀態要跟著回正常。
                conn_db.execute(
                    "UPDATE users SET dir_disabled=?, pwd_expires_at=? WHERE id=?",
                    (None if disabled is None else int(disabled),
                     pwd_exp, row["id"]))
                if disp and row["display_name"] != disp:
                    # 只更新顯示名稱，**絕不動 enabled**（v1.12.70 不變量：鏡射 ≠
                    # 啟用）。舊版此處會 enabled=1，導致「已去啟用的鏡射帳號」在目錄
                    # 端改名後被靜默重新啟用而可登入——安全回歸，已修正。啟用只透過
                    # 本人登入 JIT 或 admin 明確操作。
                    conn_db.execute(
                        "UPDATE users SET display_name=? WHERE id=?",
                        (disp, row["id"]))
                    updated += 1
                continue
            clash = conn_db.execute(
                "SELECT id, external_dn FROM users WHERE username=? AND source=?",
                (login, backend)).fetchone()
            if clash:
                # 同帳號名、DN 不同 = 這個人搬了 OU（issue #47）。舊版悄悄
                # skip —— 搬家的人永遠停在舊 DN，之後還會被「完整同步沒
                # 看到」誤標成目錄已無此人。改成更新 DN 與戳記；**絕不動
                # enabled**（鏡射 ≠ 啟用，v1.12.70 不變量）。
                conn_db.execute(
                    "UPDATE users SET external_dn=?, directory_seen_at=?, "
                    "dir_disabled=?, pwd_expires_at=? WHERE id=?",
                    (dn, now, None if disabled is None else int(disabled),
                     pwd_exp, clash["id"]))
                if disp:
                    conn_db.execute(
                        "UPDATE users SET display_name=? WHERE id=?",
                        (disp, clash["id"]))
                if mail:
                    conn_db.execute(
                        "UPDATE users SET email=? WHERE id=?",
                        (mail, clash["id"]))
                updated += 1
                continue
            # enabled=0 → 目錄可見但「未啟用」；不給角色。啟用由本人登入(JIT)或
            # admin 明確操作。已驗證 enabled=0 不擋日後 LDAP 登入。
            conn_db.execute(
                "INSERT INTO users(username, display_name, source, external_dn, "
                "enabled, is_admin_seed, created_at, email, directory_seen_at, "
                "dir_disabled, pwd_expires_at) "
                "VALUES (?,?,?,?,0,0,?,?,?,?,?)",
                (login, disp, backend, dn, now, mail, now,
                 None if disabled is None else int(disabled), pwd_exp))
            synced += 1
    missing = 0
    if full_scan:
        # 「上一次完整同步時沒看到」= 目錄裡已經找不到。這裡只**數**不動資料 ——
        # 要不要停用是管理員的決定（有人只是暫時被移出範圍），系統擅自停用會
        # 造成更難查的問題。
        row = conn_db.execute(
            "SELECT COUNT(*) c FROM users WHERE source=? AND external_dn IS NOT NULL "
            "AND external_dn<>'' AND (directory_seen_at IS NULL OR directory_seen_at < ?)",
            (backend, now)).fetchone()
        missing = int(row["c"] if row else 0)
    dir_disabled_count = 0
    if full_scan:
        row = conn_db.execute(
            "SELECT COUNT(*) c FROM users WHERE source=? AND dir_disabled=1",
            (backend,)).fetchone()
        dir_disabled_count = int(row["c"] if row else 0)
    permissions.invalidate_cache()
    audit_db.log_event("ldap_user_sync",
                       details={"synced": synced, "updated": updated,
                                "total_seen": len(seen), "skipped_clash": skipped,
                                "full_scan": full_scan, "missing": missing,
                                "dir_disabled": dir_disabled_count})
    return {"synced": synced, "updated": updated, "total_seen": len(seen),
            "skipped_clash": skipped,
            # 這次是不是完整掃描 + 掃完之後有幾個帳號在目錄裡已經找不到。
            # 呼叫端（directory_sync）要把 full_scan 的時間記下來，判定「消失」
            # 時才有基準；沒有這個時間就不能下任何結論。
            "full_scan": full_scan, "missing": missing, "scanned_at": now,
            "dir_disabled": dir_disabled_count}


def get_group_members(group_dn: str) -> list[dict]:
    """向 AD / LDAP 查某群組的**直接成員**（含尚未登入過本系統的人）。

    用 `(memberOf=<groupDN>)` 在使用者 base 下 paged_search（避開 AD 群組 member
    多值屬性 1500 筆上限的 ranged retrieval）。回 [{name, login, dn}, ...]（依名稱排序）。
    """
    from ldap3 import Connection, SUBTREE
    from ldap3.utils.conv import escape_filter_chars

    group_dn = (group_dn or "").strip()
    if not group_dn:
        raise AuthError("此群組沒有目錄 DN，無法查詢目錄成員。")
    s = auth_settings.get()
    cfg = s.get("ldap", {})
    svc_dn = (cfg.get("service_dn") or "").strip()
    svc_pw = cfg.get("service_password") or ""
    user_base = (cfg.get("user_search_base") or "").strip()
    disp_attr = cfg.get("displayname_attr", "displayName")
    login_attr = cfg.get("username_attr", "sAMAccountName")
    member_filter = (cfg.get("group_member_filter")
                     or "(memberOf={group_dn})")
    if not svc_dn or not svc_pw or not user_base:
        raise AuthError("Service Account / 使用者搜尋 base / Service 密碼 都需先填妥")

    filt = member_filter.replace("{group_dn}", escape_filter_chars(group_dn))
    server = _build_server(cfg)
    out: list[dict] = []
    try:
        with Connection(server, user=svc_dn, password=svc_pw,
                        auto_bind=True, raise_exceptions=True, check_names=False,
                        **_conn_kwargs()) as conn:
            entries = conn.extend.standard.paged_search(
                search_base=user_base, search_filter=filt,
                search_scope=SUBTREE, attributes=[disp_attr, login_attr],
                paged_size=500, generator=False)
            for e in entries:
                dn = e.get("dn") or ""
                if not dn or e.get("type") != "searchResEntry":
                    continue
                a = e.get("attributes", {}) or {}
                def _one(v):
                    return (v[0] if isinstance(v, list) and v else
                            (v if isinstance(v, str) else None))
                name = _one(a.get(disp_attr))
                login = _one(a.get(login_attr))
                out.append({
                    "name": str(name) if name else (_cn_from_dn(dn) or dn),
                    "login": str(login) if login else "",
                    "dn": dn,
                })
    except Exception as exc:  # noqa: BLE001
        raise AuthError(f"查詢目錄成員失敗：{type(exc).__name__}: {exc}")
    out.sort(key=lambda x: (x["name"] or "").lower())
    return out


def _dir_root_base() -> str:
    cfg = auth_settings.get().get("ldap", {})
    return (cfg.get("directory_root_base")
            or cfg.get("user_search_base") or "").strip()


def list_ou_children(parent_dn: str = "") -> list[dict]:
    """列某節點的**直接子 OU / 容器**（給 treeview 逐層展開）。parent_dn 空 = 根
    （directory_root_base 或 user_search_base）。回 [{dn, name, has_children}]。"""
    from ldap3 import Connection, LEVEL
    s = auth_settings.get()
    cfg = s.get("ldap", {})
    svc_dn = (cfg.get("service_dn") or "").strip()
    svc_pw = cfg.get("service_password") or ""
    base = (parent_dn or "").strip() or _dir_root_base()
    if not svc_dn or not svc_pw or not base:
        raise AuthError("Service Account / 目錄 base / 密碼 都需先填妥")
    if "(" in base or ")" in base:
        raise AuthError("節點 DN 不合法。")
    node_filter = (cfg.get("directory_node_filter")
                   or "(|(objectClass=organizationalUnit)(objectClass=container)"
                      "(objectClass=organizationalRole))")
    server = _build_server(cfg)
    out: list[dict] = []
    try:
        with Connection(server, user=svc_dn, password=svc_pw,
                        auto_bind=True, raise_exceptions=True, check_names=False,
                        **_conn_kwargs()) as conn:
            entries = conn.extend.standard.paged_search(
                search_base=base, search_filter=node_filter,
                search_scope=LEVEL, attributes=["ou", "cn", "objectClass"],
                paged_size=500, generator=False)
            for e in entries:
                dn = e.get("dn") or ""
                if not dn or e.get("type") != "searchResEntry":
                    continue
                a = e.get("attributes", {}) or {}
                nm = a.get("ou") or a.get("cn")
                if isinstance(nm, list):
                    nm = nm[0] if nm else None
                # 從 objectClass 判斷節點型別，讓 treeview 用不同 icon 區分
                # OU / 容器(container) / 群組(group) / organizationalRole。
                ocs = a.get("objectClass") or []
                if isinstance(ocs, str):
                    ocs = [ocs]
                ocl = {str(x).lower() for x in ocs}
                if "organizationalunit" in ocl:
                    ntype = "ou"
                elif "group" in ocl or "groupofnames" in ocl or "posixgroup" in ocl:
                    ntype = "group"
                elif "organizationalrole" in ocl:
                    ntype = "role"
                elif "container" in ocl:
                    ntype = "container"
                else:
                    ntype = "node"
                out.append({"dn": dn, "name": str(nm) if nm else (_cn_from_dn(dn) or dn),
                            "type": ntype,
                            "has_children": True})  # 展開時再確認,先給展開箭頭
    except Exception as exc:  # noqa: BLE001
        raise AuthError(f"列目錄節點失敗：{type(exc).__name__}: {exc}")
    out.sort(key=lambda x: (x["name"] or "").lower())
    return out


def list_ou_users(ou_dn: str, recursive: bool = False) -> list[dict]:
    """列某 OU 底下的使用者。recursive=False 只列直屬（LEVEL）。
    回 [{name, login, dn}]（未標本地,由端點標）。"""
    from ldap3 import Connection, LEVEL, SUBTREE
    s = auth_settings.get()
    cfg = s.get("ldap", {})
    svc_dn = (cfg.get("service_dn") or "").strip()
    svc_pw = cfg.get("service_password") or ""
    ou_dn = (ou_dn or "").strip()
    if not svc_dn or not svc_pw or not ou_dn:
        raise AuthError("Service Account / OU DN / 密碼 都需先填妥")
    if "(" in ou_dn or ")" in ou_dn:
        raise AuthError("OU DN 不合法。")
    # 跨目錄相容:AD 用 objectClass=user(排除 computer);OpenLDAP / Univention
    # 用 inetOrgPerson / posixAccount。check_names=False 讓未知 class 交給 server,
    # 三值邏輯下各目錄只會匹配它有的那組。
    user_filter = (cfg.get("directory_user_filter")
                   or "(|(objectClass=inetOrgPerson)(objectClass=posixAccount)"
                      "(&(objectClass=user)(!(objectClass=computer))))")
    disp_attr = cfg.get("displayname_attr", "displayName")
    login_attr = cfg.get("username_attr", "sAMAccountName")
    server = _build_server(cfg)
    out: list[dict] = []
    try:
        with Connection(server, user=svc_dn, password=svc_pw,
                        auto_bind=True, raise_exceptions=True, check_names=False,
                        **_conn_kwargs()) as conn:
            entries = conn.extend.standard.paged_search(
                search_base=_safe_search_base(ou_dn), search_filter=user_filter,
                search_scope=(SUBTREE if recursive else LEVEL),
                attributes=[disp_attr, login_attr],
                paged_size=500, generator=False)
            for e in entries:
                dn = e.get("dn") or ""
                if not dn or e.get("type") != "searchResEntry":
                    continue
                a = e.get("attributes", {}) or {}
                def _one(v):
                    return (v[0] if isinstance(v, list) and v else
                            (v if isinstance(v, str) else None))
                name = _one(a.get(disp_attr))
                login = _one(a.get(login_attr))
                out.append({"name": str(name) if name else (_cn_from_dn(dn) or dn),
                            "login": str(login) if login else "", "dn": dn})
    except Exception as exc:  # noqa: BLE001
        raise AuthError(f"列 OU 使用者失敗：{type(exc).__name__}: {exc}")
    out.sort(key=lambda x: (x["name"] or "").lower())
    return out


def search_selected_objects(rules: list[dict], cap: int = 3000) -> dict:
    """目錄瀏覽「已選定」模式：依 filter 規則搜目錄，回符合的 ou / group / user。

    規則清單見 dir_filter；每條規則各自 SUBTREE 搜一次（base 為規則 base_dn 或
    目錄 root），結果以 DN 去重。回 {objects:[{dn,name,type,login}], count, capped}。
    """
    from ldap3 import Connection, SUBTREE
    from . import dir_filter as _df
    s = auth_settings.get()
    cfg = s.get("ldap", {})
    svc_dn = (cfg.get("service_dn") or "").strip()
    svc_pw = cfg.get("service_password") or ""
    if not svc_dn or not svc_pw:
        raise AuthError("Service Account / 密碼 需先填妥")
    root = _dir_root_base()
    disp_attr = cfg.get("displayname_attr", "displayName")
    login_attr = cfg.get("username_attr", "sAMAccountName")
    server = _build_server(cfg)
    seen: dict[str, dict] = {}
    capped = False

    def _one(v):
        return (v[0] if isinstance(v, list) and v else (v if isinstance(v, str) else None))

    try:
        with Connection(server, user=svc_dn, password=svc_pw, auto_bind=True,
                        raise_exceptions=True, check_names=False,
                        **_conn_kwargs()) as conn:
            for rule in (rules or []):
                base = _df.rule_base(rule, root)
                # base 內含括號 = 不合法（防注入）；空 base 跳過
                if not base or "(" in base or ")" in base:
                    continue
                filt = _df.build_rule_filter(rule)
                # generator=True → 逐筆串流，達 cap 即 break，不把整個結果集（可能
                # 數十萬筆）一次拉進記憶體。generator=False 會在回傳前全部載入，讓
                # 下方的 cap 檢查擋不住 LDAP fetch 造成 OOM（單 uvicorn worker）。
                entries = conn.extend.standard.paged_search(
                    search_base=base, search_filter=filt, search_scope=SUBTREE,
                    attributes=["ou", "cn", disp_attr, login_attr, "objectClass"],
                    paged_size=500, generator=True)
                for e in entries:
                    dn = e.get("dn") or ""
                    if not dn or e.get("type") != "searchResEntry":
                        continue
                    key = dn.strip().lower()
                    if key in seen:
                        continue
                    a = e.get("attributes", {}) or {}
                    ocs = a.get("objectClass") or []
                    if isinstance(ocs, str):
                        ocs = [ocs]
                    ocl = {str(x).lower() for x in ocs}
                    if "organizationalunit" in ocl:
                        typ = "ou"
                    elif ocl & {"group", "groupofnames", "groupofuniquenames", "posixgroup"}:
                        typ = "group"
                    elif (ocl & {"inetorgperson", "posixaccount", "user"}
                          and "computer" not in ocl):
                        typ = "user"
                    else:
                        typ = "node"
                    nm = (_one(a.get(disp_attr)) or _one(a.get("ou"))
                          or _one(a.get("cn")) or _cn_from_dn(dn) or dn)
                    seen[key] = {"dn": dn, "name": str(nm), "type": typ,
                                 "login": str(_one(a.get(login_attr)) or "")}
                    if len(seen) >= cap:
                        capped = True
                        break
                if capped:
                    break
    except Exception as exc:  # noqa: BLE001
        raise AuthError(f"搜尋已選定物件失敗：{type(exc).__name__}: {exc}")
    objs = sorted(seen.values(), key=lambda x: (x["type"], (x["name"] or "").lower()))
    return {"objects": objs, "count": len(objs), "capped": capped}


# 群組目錄成員數快取（LDAP 無便宜 COUNT,只能列舉 → 快取避免每次載入頁都重查）。
import time as _time
_member_count_cache: dict[str, tuple[int, float]] = {}
_MEMBER_COUNT_TTL = 300.0  # 秒


def count_group_members(group_dn: str) -> int:
    """回某群組在目錄的直接成員數（快取 5 分鐘）。給群組清單頁的「成員數」用。"""
    dn = (group_dn or "").strip()
    if not dn:
        return 0
    key = dn.lower()
    hit = _member_count_cache.get(key)
    now = _time.time()
    if hit and (now - hit[1]) < _MEMBER_COUNT_TTL:
        return hit[0]
    n = len(get_group_members(dn))
    _member_count_cache[key] = (n, now)
    return n


def get_user_detail(user_dn: str) -> dict:
    """查單一使用者的完整目錄屬性（base scope）。給目錄瀏覽點某人看細節用。
    回 {dn, attrs: {attr: value|[values]}}。多值屬性回 list,單值回 str。"""
    from ldap3 import Connection, BASE
    user_dn = (user_dn or "").strip()
    if not user_dn:
        raise AuthError("缺少使用者 DN")
    cfg = auth_settings.get().get("ldap", {})
    svc_dn = (cfg.get("service_dn") or "").strip()
    svc_pw = cfg.get("service_password") or ""
    if not svc_dn or not svc_pw:
        raise AuthError("Service Account / 密碼 需先填妥")
    server = _build_server(cfg)
    try:
        with Connection(server, user=svc_dn, password=svc_pw,
                        auto_bind=True, raise_exceptions=True, check_names=False,
                        **_conn_kwargs()) as conn:
            conn.search(search_base=_safe_search_base(user_dn),
                        search_filter="(objectClass=*)",
                        search_scope=BASE, attributes=["*"])
            if not conn.response:
                raise AuthError("找不到該使用者")
            entry = None
            for e in conn.response:
                if e.get("type") == "searchResEntry":
                    entry = e; break
            if entry is None:
                raise AuthError("找不到該使用者")
    except AuthError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise AuthError(f"查詢失敗：{type(exc).__name__}: {exc}")

    raw = entry.get("attributes", {}) or {}
    # 過濾掉二進位 / 敏感 / 太吵的屬性,值轉成可顯示字串。
    HIDE = {"userpassword", "unicodepwd", "jpegphoto", "thumbnailphoto",
            "objectsid", "objectguid", "usercertificate", "krb5key",
            "sambantpassword", "sambalmpassword", "userpkcs12",
            # 密碼歷史雜湊 — 屬憑證類敏感資料，即使是雜湊也不在 UI 顯示。
            "pwhistory", "sambapasswordhistory", "krbprincipalkey",
            "supplementalcredentials", "msds-keycredentiallink"}
    attrs: dict = {}
    for k, v in raw.items():
        if k.lower() in HIDE:
            continue
        if isinstance(v, (bytes, bytearray)):
            continue  # 略過二進位
        if isinstance(v, list):
            vv = [str(x) for x in v if not isinstance(x, (bytes, bytearray))]
            if not vv:
                continue
            attrs[k] = vv if len(vv) > 1 else vv[0]
        else:
            attrs[k] = str(v)
    return {"dn": user_dn, "attrs": attrs}
