"""User-facing workspace routes: the 「我的工作區」 page + save/list/serve/
delete/rename endpoints. Mounted from main.py.

All routes 404 when the admin has disabled the feature, so a disabled
workspace is completely invisible (the UI also hides its buttons via the
`workspace_enabled` Jinja global).
"""
from __future__ import annotations

import asyncio
from typing import Optional

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
import base64

from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

from ..core import workspace as ws
from ..core.http_utils import content_disposition
from ..core.safe_paths import is_uuid_hex

router = APIRouter()


def _require_enabled() -> None:
    if not ws.is_enabled():
        raise HTTPException(404, "工作區功能未啟用")


def _audit_file(request: Request, event: str, file_id: str, **details) -> None:
    """工作區檔案的刪除與改名留稽核（分享另外記在 `workspace_share_routes`）。"""
    from ..core import audit_db, client_ip
    user = getattr(request.state, "user", None)
    audit_db.log_event(event, username=(user or {}).get("username") or "",
                       ip=client_ip.real_client_ip(request), target="workspace",
                       details={"file_id": file_id, **details})


def _user_id_of(request: Request):
    user = getattr(getattr(request, "state", None), "user", None)
    if not user:
        return None
    v = user.get("user_id") if isinstance(user, dict) else getattr(user, "user_id", None)
    try:
        return int(v) if v is not None else None
    except Exception:
        return None


def _err_to_http(e: ws.WorkspaceError) -> HTTPException:
    if isinstance(e, ws.WorkspaceDisabled):
        return HTTPException(404, str(e))
    if isinstance(e, ws.QuotaExceeded):
        return HTTPException(413, str(e))
    if isinstance(e, ws.UnsupportedType):
        return HTTPException(400, str(e))
    if isinstance(e, ws.NotFound):
        return HTTPException(404, str(e))
    return HTTPException(400, str(e))


def build_router(templates) -> APIRouter:

    @router.get("/workspace", response_class=HTMLResponse)
    async def workspace_page(request: Request):
        _require_enabled()
        return templates.TemplateResponse(request, 
            "my_workspace.html", {"request": request})

    @router.get("/workspace/api/list")
    async def workspace_list(request: Request, accept: Optional[str] = None):
        """List the current user's files. `accept` filters by extension list
        (e.g. 'pdf' or 'pdf,png') for the upload picker."""
        _require_enabled()
        try:
            files = ws.list_files(request)
            use = ws.usage(request)
        except ws.WorkspaceError as e:
            raise _err_to_http(e)
        if accept:
            wanted = {("." + a.strip().lstrip(".")).lower()
                      for a in accept.split(",") if a.strip()}
            files = [f for f in files if f.get("ext", "").lower() in wanted]
        # Resolve source tool id → 中文工具名稱 for display.
        name_map = {n.get("id"): n.get("name")
                    for n in (templates.env.globals.get("nav_tools") or [])}
        for f in files:
            st = f.get("source_tool") or ""
            f["source_tool_name"] = name_map.get(st, st)
        return {
            "files": files,
            "usage": use,
            "retention_hours": int(ws.get_settings().get("retention_hours", -1)),
        }

    @router.get("/workspace/api/count")
    async def workspace_count(request: Request):
        """Lightweight file count for the sidebar badge."""
        if not ws.is_enabled():
            return {"count": 0}
        try:
            return {"count": ws.count_files(request)}
        except ws.WorkspaceError:
            return {"count": 0}

    @router.post("/workspace/save")
    async def workspace_save(
        request: Request,
        job_id: Optional[str] = Form(None),
        file: Optional[UploadFile] = File(None),
        name: Optional[str] = Form(None),
        source_tool: Optional[str] = Form(None),
    ):
        """Save a tool's output into the user's workspace.

        Two modes:
        - job_id: server-side copy the finished job's result (no re-upload).
        - file:   the browser POSTs the produced PDF/PNG bytes directly.
        """
        _require_enabled()
        disp_name = name or ""
        if job_id:
            if not is_uuid_hex(job_id):
                raise HTTPException(400, "invalid job_id")
            from ..core.job_manager import job_manager
            job = job_manager.get(job_id)
            if not job or not job.result_path or not job.result_path.exists():
                raise HTTPException(404, "找不到工作結果（可能已過期）")
            # ACL：把結果複製進工作區等於一條下載路徑，判斷要與 `/api/jobs/*`
            # **完全一致**，所以直接用同一個函式，不要在這裡另寫一份。
            #
            # 原本這裡是自己一份 `if job.owner_id is not None:` —— 無主作業
            # （認證啟用之前產生的）任何登入者都能存進自己的工作區。`/api/jobs/*`
            # 那邊修好之後這條仍然是開的，因為同一個判斷散在兩個地方。
            #
            # 回 404 而不是 403：403 等於確認「這個 job 存在，只是不是你的」，
            # 與上面「找不到工作結果」的訊息一致才不會變成查詢介面。
            from app.main import _job_access
            if not _job_access(job, request):
                raise HTTPException(404, "找不到工作結果（可能已過期）")
            if not disp_name:
                disp_name = job.result_filename or job.result_path.name
            if not source_tool:
                source_tool = job.tool_id
            # 用路徑存（串流複製），**不 `read_bytes()`**：一份大的結果檔整份讀進記憶體
            # 只為了複製一次。檔案 I/O 丟到執行緒，不卡事件迴圈。
            try:
                meta = await asyncio.to_thread(
                    ws.save_file, request, job.result_path, disp_name, source_tool or "")
            except ws.WorkspaceError as e:
                raise _err_to_http(e)
        elif file is not None:
            if not disp_name:
                disp_name = file.filename or ""
            # **不可以 `await file.read()`**：錄音檔動輒上百 MB，整份讀進記憶體
            # 只為了認格式。上傳的內容已經被 multipart 解析器放在暫存檔裡
            # （`file.file`），格式只看檔頭、內容串流寫進工作區 —— 都是同步的檔案
            # I/O，丟到執行緒去做，不卡事件迴圈。
            try:
                meta = await asyncio.to_thread(
                    ws.save_stream, request, file.file, disp_name, source_tool or "")
            except ws.WorkspaceError as e:
                raise _err_to_http(e)
        else:
            raise HTTPException(400, "需要 job_id 或 file")
        # Non-blocking duplicate hint: another file with the same display name
        # already exists (we still keep this new copy).
        dup = any(f["name"] == meta["name"] and f["file_id"] != meta["file_id"]
                  for f in ws.list_files(request))
        return {"ok": True, "file": meta, "duplicate": dup}

    @router.get("/workspace/file/{file_id}")
    async def workspace_file(request: Request, file_id: str, dl: int = 0):
        _require_enabled()
        try:
            fp, meta = ws.get_file(request, file_id)
        except ws.WorkspaceError as e:
            raise _err_to_http(e)
        disposition = "attachment" if dl else "inline"
        return FileResponse(
            str(fp), media_type=meta.get("mime", "application/octet-stream"),
            headers={"Content-Disposition":
                     content_disposition(meta.get("name", fp.name), disposition)})

    # 1x1 透明 PNG — 縮圖產不出來（檔案毀損 / 已過期 / 不可渲染）時回這個而非
    # 拋 HTTP 錯誤,避免工作區清單出現破圖 icon（get_thumbnail docstring 的原意）。
    _BLANK_PNG = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")

    @router.get("/workspace/thumb/{file_id}")
    def workspace_thumb(request: Request, file_id: str):
        _require_enabled()
        try:
            fp, mime = ws.get_thumbnail(request, file_id)
        except ws.WorkspaceError:
            # 功能未啟用以外的失敗 → 回空白 placeholder（不破圖）
            #
            # **一定要 no-store**：這張空白圖多半代表「背景還在產生」，是暫時的。
            # 沒有這個標頭時瀏覽器會依啟發式規則把它快取起來，之後即使縮圖已經
            # 做好了，前端重試也只會拿到快取裡那張空白圖 —— 使用者看到的就是
            # 「這個檔永遠沒有縮圖」（大檔實際踩到過）。
            return Response(content=_BLANK_PNG, media_type="image/png",
                            headers={"Cache-Control": "no-store"})
        return FileResponse(str(fp), media_type=mime)

    @router.post("/workspace/delete")
    async def workspace_delete(request: Request, file_id: str = Form(...)):
        _require_enabled()
        try:
            old = ws.file_name(request, file_id)
            await asyncio.to_thread(ws.delete_file, request, file_id)
        except ws.WorkspaceError as e:
            raise _err_to_http(e)
        _audit_file(request, "workspace_delete", file_id, filename=old)
        return {"ok": True}

    @router.post("/workspace/rename")
    async def workspace_rename(request: Request, file_id: str = Form(...),
                               name: str = Form(...)):
        _require_enabled()
        if not (name or "").strip():
            raise HTTPException(400, "名稱不可空白")
        try:
            old = ws.file_name(request, file_id)
            meta = ws.rename_file(request, file_id, name)
        except ws.WorkspaceError as e:
            raise _err_to_http(e)
        _audit_file(request, "workspace_rename", file_id, filename=old, new_name=meta.get("name", ""))
        return {"ok": True, "file": meta}

    return router
