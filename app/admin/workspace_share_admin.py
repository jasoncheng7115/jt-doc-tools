"""設定 → 工作區檔案分享：啟用、到期上限、通知寫不寫檔名、到期前提醒；目前分享中的清單與撤銷。

掛在管理員的 router 底下（整個 router 已經要求管理員）。規則見 `app/core/workspace_share.py`。
管理員看得到誰分享了哪個檔名給幾個對象，看不到檔案內容；撤銷記稽核 `workspace_share_revoke`、設成 / 取消長期分享記 `workspace_share_permanent`，
設定變更記 `workspace_share_settings`。
"""
from __future__ import annotations

import asyncio

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse

from ..core import workspace_share as wsh

_NS = {"Cache-Control": "no-store"}
_KEYS = ("enabled", "max_days", "notify_filename", "remind_days", "coedit")


def _audit(request: Request, event: str, target: str, details: dict) -> None:
    from ..core import audit_db, client_ip, sessions
    audit_db.log_event(event, username=sessions.user_label(getattr(request.state, "user", None)) or "",
                       ip=client_ip.real_client_ip(request), target=target, details=details)


def _state() -> dict:
    from ..core import workspace
    s = wsh.get()
    return {"ok": True, **{k: s[k] for k in _KEYS},
            "auth_enabled": wsh._auth_enabled(),     # noqa: SLF001
            "workspace_enabled": bool(workspace.get_settings().get("enabled", True)),
            "active": wsh.is_enabled(),
            "office_editor_ready": _oe_ready()}


def _oe_ready() -> bool:
    from ..core import office_editor
    return office_editor.is_ready()


def register(router, templates) -> None:

    @router.get("/workspace-share", response_class=HTMLResponse)
    async def workspace_share_page(request: Request):
        return templates.TemplateResponse(request, "admin_workspace_share.html", {"request": request})

    @router.get("/workspace-share/api/settings")
    async def workspace_share_get(request: Request):
        return JSONResponse(await asyncio.to_thread(_state), headers=_NS)

    @router.put("/workspace-share/api/settings")
    async def workspace_share_put(request: Request):
        try:
            body = await request.json()
        except Exception:                           # noqa: BLE001
            body = None
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "message": "需要 JSON"}, status_code=400, headers=_NS)
        before = wsh.get()
        try:
            after = await asyncio.to_thread(wsh.save, {k: body[k] for k in _KEYS if k in body})
        except wsh.ShareError as e:
            return JSONResponse({"ok": False, "code": e.code, "message": e.message},
                                status_code=e.status, headers=_NS)
        changed = {k: after[k] for k in _KEYS if before.get(k) != after.get(k)}
        if changed:
            _audit(request, "workspace_share_settings", "workspace-share", {"changed": changed})
        return JSONResponse(await asyncio.to_thread(_state), headers=_NS)

    @router.get("/workspace-share/api/shares")
    async def workspace_share_list(request: Request):
        return JSONResponse({"ok": True, "shares": await asyncio.to_thread(wsh.list_all)}, headers=_NS)

    @router.put("/workspace-share/api/shares/{share_id}/permanent")
    async def workspace_share_permanent(request: Request, share_id: str):
        """長期分享：管理員把常態共用的檔案設成不到期（檔案不被保留期限清掉），或改回一般分享
        （到期日＝現在起算「分享到期上限」天）。JSON `{permanent: true|false}`。"""
        from ..core.sessions import user_label
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = None
        if not isinstance(body, dict) or not isinstance(body.get("permanent"), bool):
            return JSONResponse({"ok": False, "message": "需要 JSON：{permanent: true|false}"}, status_code=400, headers=_NS)
        if not wsh.SHARE_ID_RE.match(share_id or ""):
            return JSONResponse({"ok": False, "message": "找不到這個分享"}, status_code=404, headers=_NS)
        on = body["permanent"]
        row = await asyncio.to_thread(wsh.set_permanent, share_id, on, user_label(getattr(request.state, "user", None)))
        if not row:
            return JSONResponse({"ok": False, "message": "找不到這個分享（可能已撤銷或到期）"}, status_code=404, headers=_NS)
        meta = await asyncio.to_thread(wsh._file_meta, int(row["owner_uid"]), row["file_id"]) or {}   # noqa: SLF001
        _audit(request, "workspace_share_permanent", meta.get("name", "") or share_id,
               {"share_id": share_id, "owner_uid": row.get("owner_uid"), "permanent": on,
                "was_permanent": bool(row.get("permanent"))})
        return JSONResponse({"ok": True, "permanent": on}, headers=_NS)

    @router.delete("/workspace-share/api/shares/{share_id}")
    async def workspace_share_revoke(request: Request, share_id: str):
        from ..core.sessions import user_label
        if not wsh.SHARE_ID_RE.match(share_id or ""):
            return JSONResponse({"ok": False, "message": "找不到這個分享"}, status_code=404, headers=_NS)
        row = await asyncio.to_thread(wsh.revoke_by_id, share_id, user_label(getattr(request.state, "user", None)))
        if not row:
            return JSONResponse({"ok": False, "message": "找不到這個分享"}, status_code=404, headers=_NS)
        meta = await asyncio.to_thread(wsh._file_meta, int(row["owner_uid"]), row["file_id"]) or {}   # noqa: SLF001
        _audit(request, "workspace_share_revoke", meta.get("name", "") or share_id,
               {"share_id": share_id, "owner_uid": row.get("owner_uid"), "by_admin": True})
        return JSONResponse({"ok": True}, headers=_NS)
