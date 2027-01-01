"""設定 → 辦公文件編輯器設定：啟用、網頁 Office 伺服器、回連網址、來源 IP、權杖時效。

掛在管理員的 router 底下（整個 router 已經要求管理員）。規則見 `app/core/office_editor.py`。
每個動作都有 API（畫面只是呼叫這些 API），每次變更都記稽核 `office_editor_settings`。
"""
from __future__ import annotations

import asyncio
import json
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse

from ..core import office_editor as oe

_NS = {"Cache-Control": "no-store"}


def _err(e: oe.OfficeEditorError) -> JSONResponse:
    return JSONResponse({"ok": False, "code": e.code, "message": oe.message(e.code), "detail": e.detail},
                        status_code=e.status, headers=_NS)


def _state(request: Request) -> dict:
    s = oe.get()
    base, base_source = oe.wopi_base_source(request)
    return {
        "ok": True,
        "enabled": s["enabled"],
        "auth_enabled": oe._auth_enabled(),        # noqa: SLF001
        "servers": s["servers"],
        "strategy": s["strategy"],
        "strategies": list(oe.STRATEGIES),
        "status": oe.status(),
        "formats": list(oe.EDIT_EXTS),
        "wopi_base": s["wopi_base"],
        "wopi_base_effective": base,
        "wopi_base_source": base_source,
        "token_hours": s["token_hours"],
        "kinds": oe.KINDS,
    }


def _audit(request: Request, details: dict) -> None:
    from ..core import audit_db, client_ip, sessions
    audit_db.log_event("office_editor_settings",
                       username=sessions.user_label(getattr(request.state, "user", None)) or "",
                       ip=client_ip.real_client_ip(request), target="office-editor", details=details)


def _test(srv: dict, base: str) -> dict:
    disc = oe.fetch_discovery(srv, force=True)
    caps = oe.capabilities(srv)
    edit = [e for e in oe.EDIT_EXTS if "edit" in disc.actions.get(e, {})]
    view = [e for e in oe.EDIT_EXTS if disc.actions.get(e)]
    oe.mark_health(srv["id"], True)
    host = base or "https://<本站網址>"
    eo = disc.family == "eo"
    if srv["kind"] == "ncods":
        # NCODS（Euro-Office）的 WOPI 主機允許清單：local-production-linux.json 的 services.CoAuthoring.ipfilter.rules，
        # 先符合的先算，最後要有一條 "*" 不允許；比對的是 WOPI 網址裡的主機名稱（或它解析出來的 IP）
        from urllib.parse import urlsplit
        name = urlsplit(host).hostname or "<本站主機名稱>"
        snippet = json.dumps({"address": name, "allowed": True}, ensure_ascii=False)
    else:
        # 要加進網頁 Office 伺服器設定的那一行（COOL：coolwsd.xml；OxOOL：oxoolwsd.xml）
        snippet = f'<group><host desc="jt-doc-tools" allow="true">{host}</host></group>'
    return {
        "ok": True,
        "product": caps.get("productName") or ("Euro-Office DocumentServer" if eo else ""),
        "version": caps.get("productVersion") or "",
        "edit": edit,
        "view_only": [e for e in view if e not in edit],
        "view": view,
        "proof_key": bool(disc.keys),
        "family": disc.family,
        # 類型選錯：選了 NCODS 但不是 Euro-Office 一族，或反過來 —— 「關閉後才存」等行為會跟實際不符
        "kind_mismatch": (srv["kind"] == "ncods") != eo,
        "alias_snippet": snippet,
        "snippet_kind": "ncods" if srv["kind"] == "ncods" else "wsd",
    }


def register(router, templates) -> None:

    @router.get("/office-editor", response_class=HTMLResponse)
    async def office_editor_page(request: Request):
        return templates.TemplateResponse(request, "admin_office_editor.html", {"request": request})

    @router.get("/office-editor/api/settings")
    async def office_editor_get(request: Request):
        return JSONResponse(_state(request), headers=_NS)

    @router.put("/office-editor/api/settings")
    async def office_editor_put(request: Request):
        try:
            body = await request.json()
        except Exception:                           # noqa: BLE001
            body = None
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "message": "需要 JSON"}, status_code=400, headers=_NS)
        before = oe.get()
        # 回連網址與站台網址都沒填：先用管理員這時候連的網址（文件伺服器通常也連得到），
        # 不要等使用者開檔時才從請求裡猜。填錯了在同一頁就看得到、改得掉。
        if body.get("enabled") and not str(body.get("wopi_base") or "").strip():
            from ..core import notify_settings
            from ..core.http_utils import browser_origin
            here = browser_origin(request.headers)
            if here and not (notify_settings.get().get("site_url") or "").strip() \
                    and (urlsplit(here).hostname or "") not in ("localhost", "127.0.0.1", "::1"):
                body["wopi_base"] = here
        try:
            after = await asyncio.to_thread(oe.save, {k: body[k] for k in
                                                      ("enabled", "servers", "strategy", "wopi_base",
                                                       "token_hours") if k in body})
        except oe.OfficeEditorError as e:
            return _err(e)
        changed = {k: after[k] for k in ("enabled", "servers", "strategy", "wopi_base", "token_hours")
                   if before.get(k) != after.get(k)}
        if changed:
            _audit(request, {"changed": changed})
        return JSONResponse(_state(request), headers=_NS)

    @router.post("/office-editor/api/check")
    async def office_editor_check():
        """設定頁打開時呼叫：還沒檢查過的伺服器各讀一次 discovery，回每台的狀態。"""
        return JSONResponse({"ok": True, "status": await asyncio.to_thread(oe.check_unknown)}, headers=_NS)

    @router.get("/office-editor/api/sessions")
    async def office_editor_sessions():
        """正在編輯：誰、什麼檔、哪一台（引擎）、模式、開了多久、最後讀寫、頁面還開著嗎、狀態。"""
        return JSONResponse({"ok": True, "now": __import__("time").time(), "sessions": oe.list_sessions()},
                            headers=_NS)

    @router.post("/office-editor/api/sessions/terminate")
    async def office_editor_terminate(request: Request):
        """強制中止：`{sid}` 一筆，或 `{server_id}` 那一台全部。使用者那頁 3 秒內收到、先存檔再關；
        最多 TERMINATE_GRACE 秒後權杖一律失效。"""
        from ..core import sessions as _s
        try:
            body = await request.json()
        except Exception:                           # noqa: BLE001
            body = None
        body = body if isinstance(body, dict) else {}
        by = _s.user_label(getattr(request.state, "user", None)) or "admin"
        if body.get("sid"):
            sid = str(body["sid"])
            if not oe.SID_RE.match(sid):
                return JSONResponse({"ok": False, "message": "not found"}, status_code=404, headers=_NS)
            done = [x for x in [oe.terminate(sid, by)] if x]
        elif body.get("server_id"):
            done = oe.terminate_server(str(body["server_id"]), by)
        else:
            return JSONResponse({"ok": False, "message": "需要 sid 或 server_id"}, status_code=400, headers=_NS)
        for x in done:
            _audit(request, {"terminate": {"user": x["user"], "file": x["file"], "server": x["server"], "mode": x["mode"]}})
        return JSONResponse({"ok": True, "terminated": len(done)}, headers=_NS)

    @router.post("/office-editor/api/test")
    async def office_editor_test(request: Request):
        """連線測試：讀 discovery 與版本。可以測還沒存的設定（body 帶 `{kind, url, name}`）。"""
        try:
            body = await request.json()
        except Exception:                           # noqa: BLE001
            body = None
        body = body if isinstance(body, dict) else {}
        try:
            if body.get("url"):
                srv = oe.clean_server({"name": body.get("name") or "test", "kind": body.get("kind") or "cool",
                                       "url": body.get("url")})
                srv["id"] = "t" + srv["id"]         # 不要跟已存的那台共用快取與健康狀態
            else:
                srv = oe.server(str(body.get("server_id") or "")) or oe.default_server()
                if srv is None:
                    raise oe.OfficeEditorError("NO_SERVER", 409)
            res = await asyncio.to_thread(_test, srv, oe.wopi_base(request))
        except oe.OfficeEditorError as e:
            return _err(e)
        return JSONResponse(res, headers=_NS)
