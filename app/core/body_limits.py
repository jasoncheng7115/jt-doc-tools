"""請求內容的大小與時間上限：**照實際收到的位元組算**，不是只看 `Content-Length`。

`Content-Length` 是送的人自己說的；分塊傳輸（`Transfer-Encoding: chunked`）根本沒有這個標頭。
所以最外層的中介層（`app.main._UploadSizeLimitMiddleware`）把 `receive` 包起來一邊收一邊數，
超過就不再往下讀，回 413。

上限有兩種：

* 全站的單次上傳上限（管理員設定，`upload_settings`）；
* **小表單**：登入、2FA、SSO 回呼這幾個沒登入也連得到的入口，用不到大的內容。

端點自己知道該更小的話（MCP、傳檔票證），呼叫 `lower(request, n)` 往下調；只能調小、不能調大。
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

SCOPE_KEY = "jtdt.body_limit"

#: 小表單的上限。SAML 的回應（含簽章與群組清單）通常幾十 KB，1 MB 很寬。
SMALL = 1024 * 1024
#: 兩段內容之間最多等多久。只算「等對方送」的時間，慢慢上傳大檔不受影響。
IDLE_TIMEOUT = 120.0

_SMALL_EXACT = {"/login", "/logout", "/2fa-verify", "/ui-locale", "/change-password", "/me/reauth"}
_SMALL_PREFIXES = ("/setup-admin", "/auth/saml/", "/auth/oidc/")


@dataclass
class BodyLimit:
    limit: int = 0             # 0＝不限
    site_limit: int = 0        # 管理員設的那個（分得出是撞到哪一個）
    received: int = 0
    exceeded: bool = False
    timed_out: bool = False


def small_form(scope) -> bool:
    path = scope.get("path") or ""
    if path in _SMALL_EXACT or path.startswith(_SMALL_PREFIXES):
        return True
    # 網址編碼的表單會整份放進記憶體；檔案一律走 multipart
    for k, v in scope.get("headers") or []:
        if k == b"content-type":
            return v.lower().startswith(b"application/x-www-form-urlencoded")
    return False


def start(scope, site_limit: int) -> BodyLimit:
    limit = site_limit
    if small_form(scope):
        limit = min(limit, SMALL) if limit > 0 else SMALL
    st = BodyLimit(limit=limit, site_limit=site_limit)
    scope[SCOPE_KEY] = st
    return st


def lower(request, limit: int) -> None:
    """把這個請求的上限調小（端點還沒讀內容之前呼叫）。"""
    st = request.scope.get(SCOPE_KEY)
    if st is not None and limit > 0 and (st.limit <= 0 or limit < st.limit):
        st.limit = limit


def counting_receive(receive, st: BodyLimit):
    """數位元組的 `receive`。超過上限或太久沒動靜時回「斷線」：正在讀內容的那一段會照
    用戶端斷線處理（停止、清掉暫存檔），回應由最外層換成 413 / 408。"""
    done = False

    async def _receive():
        nonlocal done
        if st.exceeded or st.timed_out:
            return {"type": "http.disconnect"}
        if done:                                    # 內容收完了；之後只是在等斷線，不計時
            return await receive()
        try:
            msg = await asyncio.wait_for(receive(), IDLE_TIMEOUT)
        except asyncio.TimeoutError:
            st.timed_out = True
            return {"type": "http.disconnect"}
        if msg.get("type") != "http.request":
            done = True
            return msg
        st.received += len(msg.get("body") or b"")
        if st.limit > 0 and st.received > st.limit:
            st.exceeded = True
            return {"type": "http.disconnect"}
        if not msg.get("more_body", False):
            done = True
        return msg

    return _receive
