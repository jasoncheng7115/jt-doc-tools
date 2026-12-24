"""CSRF 防護 — double-submit token（defense-in-depth，疊在 SameSite=Lax 之上）。

每個瀏覽器一個隨機 token：放在「JS 可讀」的 cookie（jtdt_csrf），同時以隱藏
欄位（表單）/ X-CSRF-Token 標頭（AJAX）回送。伺服器對不安全方法（POST/PUT/
PATCH/DELETE）比對「提交的 token」與「cookie 的 token」是否一致。跨站攻擊者
讀不到 token（SameSite + 同源）→ 無法偽造請求。

驗證細節（pure-ASGI，避免 BaseHTTPMiddleware 讀 body 破壞下游）：
  - 帶 X-CSRF-Token 標頭（AJAX / fetch）→ 直接比對，不讀 body。
  - 無標頭但 Content-Type 是 application/x-www-form-urlencoded（原生小表單）
    → 緩衝該小 body 解出 csrf_token 欄位後再 replay 給下游。
  - 其餘不安全方法（multipart / JSON 無標頭）→ 拒（這些一律走 AJAX 帶標頭）。

豁免：
  - Authorization: Bearer（API token 客戶端，非 cookie 驗證、無 CSRF 風險）。
  - SSO 跨站回呼（SAML ACS / SLS 由 IdP 以 POST 導回，另有簽章 + replay 防護）。
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import secrets
from http.cookies import SimpleCookie
from urllib.parse import parse_qs

COOKIE_NAME = "jtdt_csrf"
HEADER_NAME = b"x-csrf-token"
FIELD_NAME = "csrf_token"

_log = logging.getLogger("jtdt.csrf")

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
# 跨站回呼（IdP → 我方），本就跨站、改用簽章 / replay 防護 → CSRF 豁免
#: `/wopi/files/`：辦公文件編輯器的 WOPI，呼叫的是網頁 Office 伺服器（不帶 cookie、沒有 session），
#: 認的是網址裡的權杖＋伺服器的簽章（`app/web/wopi_routes.py`），不是瀏覽器。
_EXEMPT_PREFIXES = ("/auth/saml/acs", "/auth/saml/sls", "/wopi/files/")


def new_token() -> str:
    return secrets.token_urlsafe(32)


def _valid(cookie_tok, submitted) -> bool:
    if not cookie_tok or not submitted:
        return False
    return hmac.compare_digest(str(cookie_tok), str(submitted))


def _header(scope, name: bytes) -> bytes:
    for k, v in scope.get("headers", []):
        if k == name:
            return v
    return b""


def _cookie_token(scope) -> str | None:
    raw = _header(scope, b"cookie")
    if not raw:
        return None
    try:
        c = SimpleCookie()
        c.load(raw.decode("latin-1"))
    except Exception:
        return None
    m = c.get(COOKIE_NAME)
    return m.value if m else None


def _has_session_cookie(scope) -> bool:
    raw = _header(scope, b"cookie")
    if not raw:
        return False
    try:
        from .sessions import COOKIE_NAME as _SESSION_COOKIE
    except Exception:  # noqa: BLE001
        _SESSION_COOKIE = "jtdt_session"
    c = SimpleCookie()
    try:
        c.load(raw.decode("latin-1"))
    except Exception:  # noqa: BLE001
        return False
    return _SESSION_COOKIE in c


#: MCP（v1.17.1）：只認 `Authorization: Bearer` 或 `X-JTDT-Ticket` 標頭，不認 cookie ——
#: 跨站的表單送不出自訂標頭，沒有 CSRF 的風險。
_EXEMPT_EXACT = ("/mcp", "/mcp/files/upload", "/mcp/files/download")


def _is_exempt(scope) -> bool:
    path = scope.get("path", "")
    if any(path.startswith(p) for p in _EXEMPT_PREFIXES) or path in _EXEMPT_EXACT:
        return True
    if _header(scope, b"authorization").startswith(b"Bearer "):
        # 只在「不是瀏覽器 session」時才豁免。
        #
        # 這裡**不驗** token 真假（那會讓 CSRF 層依賴 token 層，兩邊互相耦合），
        # 改用一個更穩的判斷：帶著我們的 session cookie 就是瀏覽器發出的請求 ——
        # 真正的 API 客戶端不會有 session cookie。
        #
        # 原本只看標頭：附一個假的 `Authorization: Bearer x` 就跳過 CSRF。今天
        # 還不能直接利用（跨站帶自訂標頭會觸發 CORS 預檢，本站沒有開放 CORS，
        # 瀏覽器不會送出），但哪天加了 CORS 就會變成現成的繞過路徑。
        return not _has_session_cookie(scope)
    return False


def _form_token(body: bytes) -> str | None:
    try:
        q = parse_qs(body.decode("utf-8"), keep_blank_values=True)
    except Exception:
        return None
    v = q.get(FIELD_NAME)
    return v[0] if v else None


#: 沒帶標頭的只有原生小表單（登入、語言切換…）：內容、時間、同時幾件都有上限
_FORM_MAX = 1024 * 1024
_FORM_TIMEOUT = 30.0
_FORM_CONCURRENT = 64
_buffering = 0


class _FormRefused(Exception):
    def __init__(self, status: int):
        super().__init__(status)
        self.status = status


async def _buffer_body(receive):
    """讀完整個 request body（只用於 urlencoded 小表單），回（內容, 要重播的訊息）。
    太大丟 413、太慢 408、同時太多件 503（`_FormRefused`）；讀到一半就停，不留已經收到的。"""
    global _buffering
    if _buffering >= _FORM_CONCURRENT:
        raise _FormRefused(503)
    _buffering += 1
    try:
        body = bytearray()

        async def _read():
            while True:
                msg = await receive()
                if msg["type"] != "http.request":
                    return msg
                body.extend(msg.get("body", b""))
                if len(body) > _FORM_MAX:
                    raise _FormRefused(413)
                if not msg.get("more_body", False):
                    return None
        try:
            last = await asyncio.wait_for(_read(), _FORM_TIMEOUT)
        except asyncio.TimeoutError:
            raise _FormRefused(408) from None
        data = bytes(body)
        return data, [last or {"type": "http.request", "body": data, "more_body": False}]
    finally:
        _buffering -= 1


_REFUSED = {413: "送出的內容太大。", 408: "送出的內容沒有收完，請再試一次。", 503: "系統忙碌中，請稍後再試。"}


async def _refuse_form(send, status: int):
    body = json.dumps({"detail": _REFUSED[status]}, ensure_ascii=False).encode("utf-8")
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json; charset=utf-8"),
                            (b"connection", b"close"),
                            (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


async def _reject(send, scope=None):
    """403 —— 若查得出是「代理宣稱 https、瀏覽器其實是 http」就把原因說出來。

    只回「CSRF token 遺失或不正確」的話，管理員無從查起：頁面看得到、
    登入看起來也正常，只有上傳會壞，而且在伺服器本機怎麼測都是好的。
    """
    detail = "CSRF token 遺失或不正確"
    hint = None
    if scope is not None:
        # 外層的 `_audit_access` 看得到這個請求的 state，由它寫 `access_denied`
        scope.setdefault("state", {})["audit_denied"] = {"reason": "csrf"}
        try:
            from .proxy_scheme import secure_cookie_mismatch
            hint = secure_cookie_mismatch(scope)
        except Exception:  # noqa: BLE001
            hint = None
    if hint and _cookie_token(scope) is None:
        detail = f"{detail} —— {hint}"
        try:
            _log.warning("CSRF 遭拒，疑似反向代理協定設定有誤：%s", hint)
        except Exception:  # noqa: BLE001
            pass
    body = json.dumps({"detail": detail}, ensure_ascii=False).encode("utf-8")
    await send({
        "type": "http.response.start", "status": 403,
        "headers": [(b"content-type", b"application/json; charset=utf-8"),
                    (b"content-length", str(len(body)).encode())],
    })
    await send({"type": "http.response.body", "body": body})


class CSRFMiddleware:
    """Pure-ASGI：驗證不安全方法的 CSRF token、把 token 放進 request.state、
    並於回應補設 jtdt_csrf cookie（若 request 尚未帶）。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        cookie_tok = _cookie_token(scope)
        token = cookie_tok or new_token()
        # 曝露給模板（login / setup-admin 等原生表單以隱藏欄位 render）
        st = scope.setdefault("state", {})
        st["csrf_token"] = token
        # CSP nonce（pure-ASGI 設 scope state → 必傳到 handler / 模板）；
        # 每請求一個，模板 inline <script> 用 {{ request.state.csp_nonce }}，
        # _security_headers 讀同值放進 CSP script-src 'nonce-...'。
        st["csp_nonce"] = secrets.token_urlsafe(16)

        method = scope.get("method", "GET")
        replay_messages = None
        # JTDT_CSRF_DISABLE=1 只在 pytest（conftest 設）跳過驗證；仍設 cookie +
        # request.state.csrf_token 讓模板 / fetch 照常。正式部署永不設此旗標。
        _disabled = os.environ.get("JTDT_CSRF_DISABLE") == "1"
        if not _disabled and method not in _SAFE_METHODS and not _is_exempt(scope):
            hdr = _header(scope, HEADER_NAME).decode("latin-1") or None
            if hdr is not None:
                if not _valid(cookie_tok, hdr):
                    return await _reject(send, scope)
            else:
                ctype = _header(scope, b"content-type").decode("latin-1").lower()
                if ctype.startswith("application/x-www-form-urlencoded"):
                    if not cookie_tok:              # 一定不會過，不必收內容
                        return await _reject(send, scope)
                    try:
                        body, replay_messages = await _buffer_body(receive)
                    except _FormRefused as e:
                        return await _refuse_form(send, e.status)
                    if not _valid(cookie_tok, _form_token(body)):
                        return await _reject(send, scope)
                else:
                    # 不安全方法、非 bearer/SSO、又沒帶標頭（multipart / JSON）→ 拒
                    return await _reject(send, scope)

        set_cookie = cookie_tok is None
        # 反向代理（nginx 終結 TLS）後 scope scheme 是 http；與 app 其他 cookie /
        # HSTS 一致，也認 X-Forwarded-Proto 判斷 https → 在 https 站台帶 Secure。
        xfp = _header(scope, b"x-forwarded-proto").decode("latin-1").split(",")[0].strip().lower()
        is_https = scope.get("scheme") == "https" or xfp == "https"

        async def _send(message):
            if set_cookie and message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                # HttpOnly：cookie 不給 JS 讀（避免 XSS 偷 token + ZAP「No HttpOnly」）。
                # token 另以 <meta name="csrf-token"> 提供給 csrf.js 讀 → 仍是雙提交。
                cookie = (f"{COOKIE_NAME}={token}; Path=/; SameSite=Lax; HttpOnly"
                          + ("; Secure" if is_https else ""))
                headers.append((b"set-cookie", cookie.encode("latin-1")))
                message = {**message, "headers": headers}
            await send(message)

        if replay_messages is not None:
            _it = iter(replay_messages)

            async def _replay():
                try:
                    return next(_it)
                except StopIteration:
                    return await receive()          # 內容已經收完，再來的只會是「斷線」

            return await self.app(scope, _replay, _send)
        return await self.app(scope, receive, _send)
