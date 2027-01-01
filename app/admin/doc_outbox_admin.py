"""設定 → 電子公文交換（發文匣）：功能開關、保留期限、各單位的文號規則、送核流程、改派審核者。

掛在管理員的 router 底下（整個 router 已經要求管理員）。單位與人員在「設定 → 收文匣」維護，兩邊共用。
審核中的公文在這裡只看得到編號、名稱與關卡，看不到本文與附件。
"""
from __future__ import annotations

import asyncio

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse

from ..core import doc_outbox as O
from ..core import doc_outbox_policy as policy
from ..core.approval import people
from ..core.approval.errors import FlowError
from ..core.safe_paths import is_uuid_hex
from .seal_request_admin import _audit, _describe, _subject_names

_NO_STORE = {"Cache-Control": "no-store"}


def _err(e: FlowError) -> JSONResponse:
    return JSONResponse({"ok": False, "code": e.code, "message": O.message(e.code), "detail": e.detail},
                        status_code=e.status, headers=_NO_STORE)


def _state() -> JSONResponse:
    import datetime as dt

    from ..core import auth_settings
    users, groups = _subject_names()
    year = dt.date.today().year - 1911
    units = []
    for u in policy.units(all_units=True):
        r = policy.rule(u["id"])
        units.append({"id": u["id"], "name": u["name"], "enabled": u["enabled"], "items": O.count_in_unit(u["id"]),
                      "clerks": len(u["clerks"]), "managers": len(u["managers"]), "rule": r,
                      "sample": "" if r["manual"] else policy.format_number(r, year, r["start"])})
    flows = [{**f, "applicants": _describe(f["applicants"], users, groups),
              "stages": [{**s, "candidates": _describe(s["candidates"], users, groups)} for s in f["stages"]]}
             for f in O.store.list_flows()] if O.db_path().exists() else []
    waiting = []
    for c in O.store.list_cases("state='reviewing' AND deleted_at IS NULL", limit=-1) if O.db_path().exists() else []:
        st = O.engine.stage_status(c)
        if st and st["stuck"]:
            waiting.append({k: c[k] for k in ("id", "number", "subject", "applicant_label", "flow_name")}
                           | {"stage": {k: st[k] for k in ("index", "name")}})
    return JSONResponse({"ok": True, "enabled": policy.switched_on(), "readable": policy.readable(),
                         "auth_enabled": auth_settings.is_enabled(), "retention_days": policy.retention_days(),
                         "units": units, "flows": flows, "stuck": waiting, "reauth": policy.reauth_on(),
                         "safety": _safety()}, headers=_NO_STORE)


def _safety() -> dict:
    """設定頁的安全檢查：只讀狀態，不做檢查。"""
    from ..core import audit_chain, audit_forward, auth_settings, time_sync
    last = audit_chain.last_result() or {}
    return {"clock": time_sync.status(), "audit": last.get("status") or "", "audit_at": last.get("at"),
            "forward": any(d.get("enabled") for d in audit_forward.get().get("destinations", [])),
            "password_days": auth_settings.get().get("password_max_age_days") or 0}


async def _body(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _flow_audit(f: dict) -> dict:
    def who(subjects: list[dict]) -> list[str]:
        return [f"{c['type']}:{c['key']}" for c in subjects]
    return {"flow_id": f["id"], "name": f["name"], "description": f["description"], "version": f["version"],
            "enabled": f["enabled"], "units": f["units"], "applicants": who(f["applicants"]),
            "stages": [{"name": s["name"], "rule": s["rule"], "n": s["n"],
                        "who": who(s["candidates"])} for s in f["stages"]]}


def register(router, templates) -> None:
    @router.get("/doc-outbox", response_class=HTMLResponse)
    async def doc_outbox_admin_page(request: Request):
        return templates.TemplateResponse(request, "admin_doc_outbox.html",
                                          {"request": request, "default_flow": O.DEFAULT_FLOW_NAME})

    @router.get("/doc-outbox/api/state")
    async def doc_outbox_admin_state():
        return await asyncio.to_thread(_state)

    @router.put("/doc-outbox/api/settings")
    async def doc_outbox_admin_settings(request: Request):
        """`{"enabled": true|false, "retention_days": 天數, "reauth": true|false}`，只送要改的。"""
        body = await _body(request)
        try:
            policy.confirm_first(request)
            was = policy.save_settings(body)
        except FlowError as e:
            return _err(e)
        if "reauth" in was:
            _audit(request, "doc_outbox_reauth", "doc-outbox", {"enabled": was["reauth"][1]})
        if "retention_days" in was:
            _audit(request, "doc_outbox_retention", "doc-outbox", {"days": was["retention_days"]})
        if "enabled" in was:
            _audit(request, "doc_outbox_toggle", "doc-outbox", {"enabled": was["enabled"][1]})
        return await asyncio.to_thread(_state)

    @router.put("/doc-outbox/api/units/{unit_id}/numbering")
    async def doc_outbox_admin_numbering(request: Request, unit_id: str):
        body = await _body(request)
        before = policy.rule(unit_id)                   # 從這裡到存檔沒有 await：不會夾進別人的修改
        try:
            policy.confirm_first(request)
            rule = policy.set_rule(unit_id, body)
        except FlowError as e:
            return _err(e)
        _audit(request, "doc_outbox_numbering", unit_id, {**rule, "before": before})
        return await asyncio.to_thread(_state)

    async def _save_flow(request: Request, flow_id: int | None):
        body = await _body(request)
        before = O.store.get_flow(flow_id) if flow_id is not None else None
        try:
            policy.confirm_first(request)
            f = O.save_flow(flow_id, body)
        except FlowError as e:
            return _err(e)
        _audit(request, "doc_outbox_flow_save", f["name"],
               {**_flow_audit(f), **({"before": _flow_audit(before)} if before else {})})
        return await asyncio.to_thread(_state)

    @router.post("/doc-outbox/api/flows")
    async def doc_outbox_admin_flow_add(request: Request):
        return await _save_flow(request, None)

    @router.put("/doc-outbox/api/flows/{flow_id}")
    async def doc_outbox_admin_flow_edit(request: Request, flow_id: int):
        return await _save_flow(request, flow_id)

    @router.delete("/doc-outbox/api/flows/{flow_id}")
    async def doc_outbox_admin_flow_delete(request: Request, flow_id: int):
        try:
            policy.confirm_first(request)
        except FlowError as e:
            return _err(e)
        before = O.store.get_flow(flow_id)
        if before is None or not O.store.delete_flow(flow_id):
            return _err(FlowError("FLOW_NOT_FOUND", 404))
        _audit(request, "doc_outbox_flow_delete", before["name"], _flow_audit(before))
        return await asyncio.to_thread(_state)

    @router.post("/doc-outbox/api/items/{case_id}/reassign")
    async def doc_outbox_admin_reassign(request: Request, case_id: str):
        """這一關的審核者都不在了：管理員改派，要寫原因。"""
        body = await _body(request)
        try:
            user = people.me(request)
            policy.confirm_first(request)
            case = O.store.get_case(case_id) if is_uuid_hex(case_id) else None
            if case is None or case["deleted_at"]:
                raise FlowError("NOT_FOUND", 404)
            reason = body.get("reason") if isinstance(body.get("reason"), str) else ""
            case = O.reassign(user, case, body.get("candidates"), reason)
        except FlowError as e:
            return _err(e)
        _audit(request, "doc_outbox_reassign", case["number"],
               {"case_id": case["id"], "stage": case["stage_idx"], "version": case["version"]})
        return await asyncio.to_thread(_state)
