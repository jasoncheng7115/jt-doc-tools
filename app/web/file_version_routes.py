"""工作區檔案的版本歷史（`app/core/file_versions.py`；工作區檔案分享第三期）。

只給檔案擁有者（路徑一律解析到呼叫者自己的工作區，別人的檔案一律 404；分享對象也看不到版本）：

- `GET    /workspace/api/versions/{file_id}`                 版本清單（新的在前）＋保留規則
- `GET    /workspace/api/versions/{file_id}/{vid}`           下載那一版
- `POST   /workspace/api/versions/{file_id}/{vid}/restore`   還原（先把目前內容存成一個版本；編輯中 409）
- `DELETE /workspace/api/versions/{file_id}/{vid}`           刪掉那一版

還原、刪除、下載都記稽核（`workspace_version_restore` / `_delete` / `_download`）。
"""
from __future__ import annotations

import asyncio
import re
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from ..core import file_versions as fv
from ..core import workspace as ws
from ..core.http_utils import content_disposition

_NS = {"Cache-Control": "no-store"}
_FILE_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def _owned(request: Request, file_id: str) -> tuple[str, dict]:
    if not ws.is_enabled():
        raise HTTPException(404, "not found")
    if not _FILE_ID_RE.match(file_id or ""):
        raise HTTPException(404, "not found")
    try:
        key = ws.user_key(request)                   # 呼叫者自己的工作區
    except ws.WorkspaceError:
        raise HTTPException(404, "not found") from None
    meta = ws.find_for_key(key, file_id)
    if not meta:
        raise HTTPException(404, "not found")
    return key, meta


def _label(request: Request) -> str:
    from ..core.sessions import user_label
    return user_label(getattr(request.state, "user", None)) or ""


def _audit(request: Request, event: str, target: str, details: dict) -> None:
    try:
        from ..core import audit_db, client_ip
        audit_db.log_event(event, username=_label(request), ip=client_ip.real_client_ip(request),
                           target=target[:120], details=details)
    except Exception:                               # noqa: BLE001
        pass


def _err(e: fv.VersionError) -> JSONResponse:
    return JSONResponse({"ok": False, "code": e.code, "message": e.message}, status_code=e.status, headers=_NS)


def _version_name(meta: dict, v: dict) -> str:
    name = str(meta.get("name") or "document")
    ext = v.get("ext", "")
    stem = name[: -len(ext)] if ext and name.lower().endswith(ext) else name
    stamp = time.strftime("%Y-%m-%d %H%M", time.localtime(float(v.get("saved_at") or v.get("archived_at") or 0)))
    return f"{stem} (版本 {stamp}){ext}"


def build_router() -> APIRouter:
    router = APIRouter()

    @router.get("/workspace/api/versions/{file_id}")
    async def versions_list(request: Request, file_id: str):
        key, meta = _owned(request, file_id)
        keep, days = fv.limits()
        items = await asyncio.to_thread(fv.list_versions, key, file_id)
        return JSONResponse({"ok": True, "file": {"file_id": file_id, "name": meta.get("name", "")},
                             "versions": items, "keep": keep, "days": days,
                             "editing": await asyncio.to_thread(fv.is_being_edited, key, file_id)}, headers=_NS)

    @router.get("/workspace/api/versions/{file_id}/{vid}")
    async def versions_download(request: Request, file_id: str, vid: str):
        key, meta = _owned(request, file_id)
        found = fv.version_path(key, file_id, vid)
        if not found:
            raise HTTPException(404, "not found")
        path, v = found
        _audit(request, "workspace_version_download", meta.get("name", ""), {"file_id": file_id, "version": vid})
        return FileResponse(str(path), media_type=meta.get("mime", "application/octet-stream"),
                            headers={**_NS, "Content-Disposition": content_disposition(_version_name(meta, v), "attachment")})

    @router.post("/workspace/api/versions/{file_id}/{vid}/restore")
    async def versions_restore(request: Request, file_id: str, vid: str):
        key, meta = _owned(request, file_id)
        try:
            new = await asyncio.to_thread(fv.restore, key, file_id, vid, _label(request))
        except fv.VersionError as e:
            return _err(e)
        _audit(request, "workspace_version_restore", meta.get("name", ""), {"file_id": file_id, "version": vid})
        return JSONResponse({"ok": True, "file": {"file_id": file_id, "size": new.get("size"),
                                                  "saved_at": new.get("saved_at")}}, headers=_NS)

    @router.delete("/workspace/api/versions/{file_id}/{vid}")
    async def versions_delete(request: Request, file_id: str, vid: str):
        key, meta = _owned(request, file_id)
        if not await asyncio.to_thread(fv.delete_version, key, file_id, vid):
            raise HTTPException(404, "not found")
        _audit(request, "workspace_version_delete", meta.get("name", ""), {"file_id": file_id, "version": vid})
        return JSONResponse({"ok": True}, headers=_NS)

    return router
