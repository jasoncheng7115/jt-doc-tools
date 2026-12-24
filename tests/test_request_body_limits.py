"""請求內容的上限要照實際收到的位元組算（v1.17.90）。

分塊傳輸沒有 `Content-Length`，標頭也可以寫假的；超過上限要在收的途中就停，不是整份收完才量。
這裡直接對整個 ASGI 應用程式送訊息，數它到底往下讀了幾塊。
"""
from __future__ import annotations

import asyncio
import json

import pytest

from app import main as app_main
from app.core import body_limits, csrf

MB = 1024 * 1024


def _drive(path, chunks, *, headers=(), method="POST", chunk=64 * 1024, stall=False, app=None):
    """送 `chunks` 塊內容；回（狀態碼, 標頭, 內容, 應用程式實際讀了幾塊）。"""
    read = 0
    out = {"status": None, "headers": {}, "body": b""}

    async def go():
        nonlocal read

        async def receive():
            nonlocal read
            if stall and read >= 1:
                await asyncio.sleep(3600)
            if read < chunks:
                read += 1
                body = b"a" * chunk
                if read == 1 and any(k == b"content-type" and b"multipart" in v for k, v in headers):
                    head = b'--x\r\nContent-Disposition: form-data; name="file"; filename="a.pdf"\r\n\r\n'
                    body = head + body[len(head):]
                return {"type": "http.request", "body": body, "more_body": read < chunks}
            await asyncio.sleep(3600)

        async def send(m):
            if m["type"] == "http.response.start":
                assert out["status"] is None, "回應只能開始一次"
                out["status"] = m["status"]
                out["headers"] = {k.decode().lower(): v.decode() for k, v in m["headers"]}
            else:
                out["body"] += m.get("body", b"")
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "path": path,
                 "raw_path": path.encode(), "query_string": b"", "scheme": "http", "root_path": "",
                 "headers": [(b"host", b"testserver"), *headers], "client": ("192.0.2.9", 5000),
                 "server": ("192.0.2.1", 80)}
        await asyncio.wait_for((app or app_main.app)(scope, receive, send), 30)
    asyncio.run(go())
    return out["status"], out["headers"], out["body"], read


@pytest.fixture
def site_limit(monkeypatch):
    from app.core import upload_settings
    monkeypatch.setattr(upload_settings, "max_upload_bytes", lambda: 2 * MB)
    return 2 * MB


MULTI = (b"content-type", b"multipart/form-data; boundary=x")


def test_chunked_body_stops_at_the_site_limit(site_limit, auth_off):
    """沒有 Content-Length：收到超過上限就停，不把 64 MB 全部讀進來。"""
    st, h, body, read = _drive("/tools/pdf-merge/submit", 1024, headers=[MULTI, (b"transfer-encoding", b"chunked")])
    assert st == 413, body
    assert h["x-jtdt-limit"] == "site" and h["x-jtdt-limit-mb"] == "2", "畫面靠這兩個標頭說是哪一段擋的"
    assert read <= site_limit // (64 * 1024) + 2, f"已經超過上限還繼續讀（{read} 塊）"


def test_the_limit_is_the_outermost_layer():
    """別層在外面的話會先把內容讀完（v1.17.90 之前「擷取上傳檔名」就在外面）。"""
    assert app_main.app.user_middleware[0].cls is app_main._UploadSizeLimitMiddleware


def test_a_refused_upload_is_audited(site_limit, admin_session, monkeypatch):
    from app.core import access_audit
    seen = []
    monkeypatch.setattr(access_audit, "log_denied", lambda reason, **k: seen.append((reason, k["details"]["status"])))
    _drive("/tools/pdf-merge/submit", 1024, headers=[MULTI, (b"content-length", b"99999999")])
    assert seen == [("upload_too_large", 413)]


def test_a_lying_content_length_does_not_help(site_limit, auth_off):
    st, _h, _b, read = _drive("/tools/pdf-merge/submit", 1024, headers=[MULTI, (b"content-length", b"10")])
    assert st == 413 and read < 40


def test_declared_too_large_is_refused_without_reading(site_limit, auth_off):
    st, h, _b, read = _drive("/tools/pdf-merge/submit", 1024, headers=[MULTI, (b"content-length", b"99999999")])
    assert st == 413 and h["x-jtdt-limit"] == "site" and read == 0


@pytest.mark.parametrize("path", ["/login", "/2fa-verify", "/auth/saml/acs", "/setup-admin", "/ui-locale"])
@pytest.mark.parametrize("ctype", [b"multipart/form-data; boundary=x", b"application/x-www-form-urlencoded", b"text/plain"])
def test_public_forms_take_only_small_bodies(auth_off, monkeypatch, path, ctype):
    """不必登入的入口：就算全站上限是「不限」，也只收 1 MB。"""
    from app.core import upload_settings
    monkeypatch.setattr(upload_settings, "max_upload_bytes", lambda: 0)
    monkeypatch.delenv("JTDT_CSRF_DISABLE", raising=False)
    st, _h, _b, read = _drive(path, 640, headers=[(b"content-type", ctype)])
    assert st is not None and st != 200
    assert read <= body_limits.SMALL // (64 * 1024) + 2, f"{path} 讀了 {read} 塊"


def test_anonymous_api_upload_is_not_read_in_full(admin_session):
    """啟用登入時，沒登入也沒帶 Token 的人送大檔到 /api/：不可以先整份收下來才說沒權限。"""
    st, _h, _b, read = _drive("/api/convert-to-pdf", 640, headers=[MULTI])
    assert st in (401, 403, 413) and read < 40, (st, read)


@pytest.mark.parametrize("path", ["/mcp"])
def test_mcp_request_is_read_as_a_stream(admin_session, path):
    from app.core import api_tokens as at
    from app.mcp import server, settings as ms
    ms.save({"enabled": True, "tools": None})
    tok = at.api_tokens.create("body-limit")
    try:
        at.api_tokens.set_mcp(tok.token, True)
        from app.core import auth_db
        uid = auth_db.conn().execute("SELECT id FROM users WHERE is_admin_seed=1").fetchone()["id"]
        at.api_tokens.assign_owner(tok.token, uid)
        st, _h, _b, read = _drive(path, 640, headers=[(b"content-type", b"application/json"),
                                                      (b"authorization", f"Bearer {tok.token}".encode())])
        assert st == 413 and read <= server.MAX_BODY // (64 * 1024) + 2, (st, read, _b)
    finally:
        at.api_tokens.revoke(tok.token)
        ms.save({"enabled": False, "tools": None})


def test_a_stalled_upload_is_dropped(auth_off, monkeypatch):
    monkeypatch.setattr(body_limits, "IDLE_TIMEOUT", 0.2)
    st, _h, body, _r = _drive("/tools/pdf-merge/submit", 5, headers=[MULTI], stall=True)
    assert st == 408, body


def test_waiting_for_a_slow_answer_is_not_a_stall(monkeypatch):
    """內容收完之後，處理多久都不算逾時（長時間的轉檔、逐字稿）。"""
    monkeypatch.setattr(body_limits, "IDLE_TIMEOUT", 0.1)

    async def slow(scope, receive, send):
        assert (await receive())["more_body"] is False
        waiter = asyncio.ensure_future(receive())        # 等用戶端斷線的那種寫法
        await asyncio.sleep(0.5)
        assert not waiter.done()
        waiter.cancel()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})
    st, *_ = _drive("/x", 1, app=app_main._UploadSizeLimitMiddleware(slow))
    assert st == 200


def test_limit_can_only_be_lowered():
    class R:
        scope = {"path": "/x", "headers": []}
    s = body_limits.start(R.scope, 100)
    body_limits.lower(R, 1000)
    assert s.limit == 100
    body_limits.lower(R, 10)
    assert s.limit == 10


# ---------------------------------------------------------------- CSRF 的小表單緩衝

def _csrf_app(seen):
    async def inner(scope, receive, send):
        seen.append(await receive())
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})
    return inner


@pytest.fixture
def csrf_mw(monkeypatch):
    monkeypatch.delenv("JTDT_CSRF_DISABLE", raising=False)
    cls = next(v for v in vars(csrf).values() if isinstance(v, type) and "Middleware" in v.__name__)
    seen: list = []
    return cls(_csrf_app(seen)), seen


FORM = (b"content-type", b"application/x-www-form-urlencoded")


def test_csrf_without_the_cookie_never_reads_the_body(csrf_mw):
    mw, seen = csrf_mw
    st, _h, _b, read = _drive("/x", 100, headers=[FORM], app=mw)
    assert st == 403 and read == 0 and not seen


def test_csrf_buffer_is_bounded(csrf_mw, monkeypatch):
    mw, seen = csrf_mw
    ck = (b"cookie", csrf.COOKIE_NAME.encode() + b"=" + b"t" * 43)
    st, _h, _b, read = _drive("/x", 640, headers=[FORM, ck], app=mw)
    assert st == 413 and read <= 18 and not seen
    monkeypatch.setattr(csrf, "_FORM_TIMEOUT", 0.2)
    st, *_ = _drive("/x", 5, headers=[FORM, ck], stall=True, app=mw)
    assert st == 408
    monkeypatch.setattr(csrf, "_FORM_CONCURRENT", 0)
    st, *_ = _drive("/x", 1, headers=[FORM, ck], app=mw)
    assert st == 503
    assert csrf._buffering == 0, "失敗的那幾件也要還名額"


def test_messages_are_json_with_detail(site_limit, auth_off):
    _st, h, body, _r = _drive("/tools/pdf-merge/submit", 1024, headers=[MULTI])
    assert "json" in h["content-type"] and "MB" in json.loads(body)["detail"]
