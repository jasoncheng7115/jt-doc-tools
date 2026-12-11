"""設定 → 辦公文件編輯器設定：啟用、網頁 Office 伺服器、回連網址、來源 IP、權杖時效。

掛在管理員的 router 底下（整個 router 已經要求管理員）。規則見 `app/core/office_editor.py`。
每個動作都有 API（畫面只是呼叫這些 API），每次變更都記稽核 `office_editor_settings`。
"""
from __future__ import annotations

import asyncio

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse

from ..core import office_editor as oe

_NS = {"Cache-Control": "no-store"}


def _err(e: oe.OfficeEditorError) -> JSONResponse:
    return JSONResponse({"ok": False, "code": e.code, "message": oe.message(e.code), "detail": e.detail},
                        status_code=e.status, headers=_NS)


def _state(request: Request) -> dict:
    s = oe.get()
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
        "wopi_base_effective": oe.wopi_base(request),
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
    return {
        "ok": True,
        "product": caps.get("productName") or "",
        "version": caps.get("productVersion") or "",
        "edit": edit,
        "view": view,
        "proof_key": bool(disc.keys),
        # 要加進網頁 Office 伺服器設定的那一行（COOL：coolwsd.xml；OxOOL：oxoolwsd.xml）
        "alias_snippet": f'<group><host desc="jt-doc-tools" allow="true">{host}</host></group>',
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
