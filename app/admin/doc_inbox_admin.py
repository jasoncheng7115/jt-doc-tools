"""設定 → 收文匣：功能開關、保留期限、每個單位的收發人員 / 承辦人 / 主管。

掛在管理員的 router 底下（整個 router 已經要求管理員）。管理員在這裡只看得到件數，看不到公文；
要看公文得先把自己加進單位名單，而那個變更會留在稽核記錄。
"""
from __future__ import annotations

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse

from ..core import doc_inbox as D
from ..core import doc_inbox_policy as policy
from ..core.approval.errors import FlowError
from .seal_request_admin import _audit, _describe, _subject_names

_NO_STORE = {"Cache-Control": "no-store"}


def _err(e: FlowError) -> JSONResponse:
    return JSONResponse({"ok": False, "code": e.code, "message": D.message(e.code), "detail": e.detail},
                        status_code=e.status, headers=_NO_STORE)


def _state() -> JSONResponse:
    from ..core import auth_settings
    users, groups = _subject_names()
    units = [{"id": u["id"], "name": u["name"], "enabled": u["enabled"], "items": D.count_in_unit(u["id"]),
              **{r: _describe(u[r], users, groups) for r in policy.ROLES}} for u in policy.units(all_units=True)]
    return JSONResponse({"ok": True, "enabled": policy.switched_on(), "readable": policy.readable(),
                         "auth_enabled": auth_settings.is_enabled(), "retention_days": policy.retention_days(),
                         "units": units}, headers=_NO_STORE)


async def _body(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _names(unit: dict) -> dict:
    return {"name": unit["name"], "enabled": unit["enabled"],
            **{r: [f"{s['type']}:{s['key']}" for s in unit[r]][:50] for r in policy.ROLES}}


def register(router, templates) -> None:
    @router.get("/doc-inbox", response_class=HTMLResponse)
    async def doc_inbox_admin_page(request: Request):
        return templates.TemplateResponse(request, "admin_doc_inbox.html", {"request": request})

    @router.get("/doc-inbox/api/state")
    async def doc_inbox_admin_state():
        return _state()

    @router.put("/doc-inbox/api/settings")
    async def doc_inbox_admin_settings(request: Request):
        """`{"enabled": true|false, "retention_days": 天數}`，只送要改的。"""
        body = await _body(request)
        try:
            if "retention_days" in body:
                before = policy.retention_days()
                policy.set_retention_days(body["retention_days"])
                _audit(request, "doc_inbox_retention", "doc-inbox", {"days": [before, body["retention_days"]]})
            if "enabled" in body:
                policy.set_enabled(body["enabled"])
                _audit(request, "doc_inbox_toggle", "doc-inbox", {"enabled": body["enabled"]})
        except FlowError as e:
            return _err(e)
        return _state()

    @router.post("/doc-inbox/api/units")
    async def doc_inbox_admin_unit_add(request: Request):
        try:
            u = policy.save_unit(None, await _body(request))
        except FlowError as e:
            return _err(e)
        _audit(request, "doc_inbox_unit_add", u["name"], {"unit_id": u["id"], **_names(u)})
        return _state()

    @router.put("/doc-inbox/api/units/{unit_id}")
    async def doc_inbox_admin_unit_edit(request: Request, unit_id: str):
        try:
            u = policy.save_unit(unit_id, await _body(request))
        except FlowError as e:
            return _err(e)
        _audit(request, "doc_inbox_unit_change", u["name"], {"unit_id": u["id"], **_names(u)})
        return _state()

    @router.delete("/doc-inbox/api/units/{unit_id}")
    async def doc_inbox_admin_unit_delete(request: Request, unit_id: str):
        try:
            u = policy.delete_unit(unit_id)
        except FlowError as e:
            return _err(e)
        _audit(request, "doc_inbox_unit_delete", u["name"], {"unit_id": unit_id})
        return _state()
