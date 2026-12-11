"""WOPI 檔案主機端點（辦公文件編輯器，`app/core/office_editor.py`）。

網頁 Office 伺服器（Collabora Online / OxOOL / NCODS）拿 WOPISrc 回來讀寫工作區的檔案：

* `GET  /wopi/files/{key}`            CheckFileInfo
* `GET  /wopi/files/{key}/contents`   GetFile
* `POST /wopi/files/{key}/contents`   PutFile（`X-WOPI-Override: PUT`）
* `POST /wopi/files/{key}`            LOCK / UNLOCK / REFRESH_LOCK / GET_LOCK；其他（另存新檔、改名、刪除）一律 501

這裡**不走網頁登入**（伺服器沒有 session；`/wopi/` 在公開前綴與 CSRF 豁免裡），
每一支都自己過四道（查詢字串、權杖、簽章、來源 IP，見 `office_editor` 模組說明），
再確認使用者還在、還沒停用，檔案還在、還是那個人的。
失敗一律 401 / 404、不說原因，原因記在稽核 `office_editor_denied`。
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Union

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from ..core import office_editor as oe

log = logging.getLogger(__name__)

router = APIRouter()

_NO_STORE = {"Cache-Control": "no-store"}

#: COOL / OxOOL / 舊 LOOL 的自訂標頭前綴（存檔時間戳、是否自動存檔）
_VENDORS = ("COOL", "OXOOL", "LOOL")


@dataclass
class _Ctx:
    grant: oe.Grant
    server: dict
    user_key: str
    file_id: str
    meta: dict
    path: Path


def _vendor_header(request: Request, name: str) -> str:
    for v in _VENDORS:
        val = request.headers.get(f"x-{v.lower()}-wopi-{name}")
        if val is not None:
            return val.strip()
    return ""


def _audit(event: str, request: Request, key: str, details: dict, username: str = "") -> None:
    try:
        from ..core import audit_db, client_ip
        audit_db.log_event(event, username=username, ip=client_ip.real_client_ip(request),
                           target=key[:80], details=details)
    except Exception:                               # noqa: BLE001 —— 稽核寫不進去不可以擋掉存檔
        log.warning("office_editor 稽核寫入失敗", exc_info=True)


def _deny(request: Request, key: str, reason: str, status: int = 401) -> Response:
    _audit("office_editor_denied", request, key, {"reason": reason, "path": request.scope.get("path", "")[:200]})
    return Response(status_code=status, headers=_NO_STORE)


def _authorize(request: Request, key: str, *, write: bool = False) -> Union[_Ctx, Response]:
    """四道檢查＋使用者與檔案。過了回 `_Ctx`，沒過回要送出去的回應。"""
    if not oe.is_enabled():
        return Response(status_code=404, headers=_NO_STORE)
    raw_qs = (request.scope.get("query_string") or b"").decode("latin-1")
    q = oe.parse_query(raw_qs)
    if q is None:
        return _deny(request, key, "query")
    token = q["access_token"]
    g = oe.check_token(token)
    if g is None or g.key != key:
        return _deny(request, key, "token")
    if oe.session_revoked(g.sid):                    # 管理員強制中止過（寬限期過了 / 使用者那頁已回報）
        return _deny(request, key, "terminated")
    srv = oe.server(g.server_id)
    if srv is None:
        return _deny(request, key, "server")
    from ..core.client_ip import real_client_ip
    if not oe.ip_allowed(srv, real_client_ip(request)):
        return _deny(request, key, "ip")
    url = f"{g.base}{request.scope.get('path', '')}?{raw_qs}"
    if not oe.check_proof(srv, token, url, request.headers):
        return _deny(request, key, "proof")
    parts = oe.split_key(key)
    if parts is None or parts[0] != g.user_id:
        return _deny(request, key, "key")
    uid, file_id = parts
    from ..core import user_manager, workspace
    user = user_manager.get_by_id(uid)
    if not user or not user.get("enabled"):
        return _deny(request, key, "user")
    if write and g.mode != "edit":
        return _deny(request, key, "read-only")
    ukey = f"u{uid}"
    meta = workspace.find_for_key(ukey, file_id) if workspace.is_enabled() else None
    if not meta or meta.get("ext") not in oe.EDIT_EXTS:
        return _deny(request, key, "file", 404)
    path = workspace._root() / ukey / file_id / f"file{meta['ext']}"   # noqa: SLF001 —— find_for_key 已確認在
    oe.touch(key, srv["id"], uid)                    # 這份文件綁在這台（同一份再開也導到這台）
    oe.touch_session(g.sid)
    return _Ctx(grant=g, server=srv, user_key=ukey, file_id=file_id, meta=meta, path=path)


def _file_name(meta: dict) -> str:
    name = str(meta.get("name") or "document")
    ext = meta.get("ext", "")
    return name if name.lower().endswith(ext) else f"{name}{ext}"


@router.get("/wopi/files/{key}")
def check_file_info(key: str, request: Request):
    ctx = _authorize(request, key)
    if isinstance(ctx, Response):
        return ctx
    g = ctx.grant
    edit = g.mode == "edit"
    # NCODS（Euro-Office）：UserCanWrite=false 時不管是不是故意用檢視開，都會跳「檔案被鎖住或你沒有權限編輯」。
    # 唯讀開啟改說 UserCanWrite=true＋ReadOnly=true（編輯器照樣唯讀）—— 只是顯示，所有寫入（PutFile、LOCK）
    # 一律照權杖的模式擋（`_authorize(write=True)`）。
    eo = oe.save_on_close(ctx.server)
    info = {
        "BaseFileName": _file_name(ctx.meta),
        "OwnerId": ctx.user_key,
        "UserId": ctx.user_key,
        "UserFriendlyName": g.label or ctx.user_key,
        "Size": ctx.path.stat().st_size,
        "Version": oe.version(ctx.path),
        "LastModifiedTime": oe.iso_mtime(ctx.path),
        "UserCanWrite": edit or eo,
        "ReadOnly": not edit,
        "UserCanNotWriteRelative": True,
        "UserCanRename": False,
        "SupportsLocks": True,
        "SupportsUpdate": True,
        "SupportsRename": False,
        "PostMessageOrigin": g.origin,
        # OxOOL 的浮水印模組：CheckFileInfo 沒有這個物件時文件開不起來（實測）
        "UserExtraInfo": {},
        "HideSaveOption": False,
        "HidePrintOption": False,
        "HideExportOption": False,
        "DisablePrint": False,
        "DisableExport": False,
        "DisableCopy": False,
        "EnableOwnerTermination": False,
        "IsAnonymousUser": False,
    }
    return JSONResponse(info, headers=_NO_STORE)


@router.get("/wopi/files/{key}/contents")
def get_file(key: str, request: Request):
    ctx = _authorize(request, key)
    if isinstance(ctx, Response):
        return ctx
    return FileResponse(ctx.path, media_type="application/octet-stream",
                        headers={**_NO_STORE, "X-WOPI-ItemVersion": oe.version(ctx.path)})


def _conflict(cur: str) -> Response:
    return Response(status_code=409, headers={**_NO_STORE, "X-WOPI-Lock": cur})


@router.post("/wopi/files/{key}")
def file_operation(key: str, request: Request):
    override = (request.headers.get("x-wopi-override") or "").strip().upper()
    write = override in ("LOCK", "UNLOCK", "REFRESH_LOCK")
    ctx = _authorize(request, key, write=write)
    if isinstance(ctx, Response):
        return ctx
    lock = (request.headers.get("x-wopi-lock") or "").strip()
    old = (request.headers.get("x-wopi-oldlock") or "").strip()
    if len(lock) > 1024 or len(old) > 1024:
        return Response(status_code=400, headers=_NO_STORE)
    cur = oe.get_lock(key)
    if override == "GET_LOCK":
        return Response(status_code=200, headers={**_NO_STORE, "X-WOPI-Lock": cur})
    if override == "LOCK":
        if not lock:
            return Response(status_code=400, headers=_NO_STORE)
        if old:                                     # UnlockAndRelock
            if cur != old:
                return _conflict(cur)
        elif cur and cur != lock:
            return _conflict(cur)
        oe.set_lock(key, lock, ctx.server["id"])
        return Response(status_code=200, headers={**_NO_STORE, "X-WOPI-ItemVersion": oe.version(ctx.path)})
    if override == "REFRESH_LOCK":
        if not lock or cur != lock:
            return _conflict(cur)
        oe.set_lock(key, lock, ctx.server["id"])
        return Response(status_code=200, headers=_NO_STORE)
    if override == "UNLOCK":
        if not lock or cur != lock:
            return _conflict(cur)
        oe.clear_lock(key)
        return Response(status_code=200, headers={**_NO_STORE, "X-WOPI-ItemVersion": oe.version(ctx.path)})
    # 另存新檔（PUT_RELATIVE）、改名、刪除、分享 …… 第一版不做（CheckFileInfo 也宣告了不支援）
    return Response(status_code=501, headers=_NO_STORE)


async def _read_body(request: Request, limit: int) -> Optional[bytes]:
    buf = bytearray()
    async for chunk in request.stream():
        buf.extend(chunk)
        if limit and len(buf) > limit:
            return None
    return bytes(buf)


@router.post("/wopi/files/{key}/contents")
async def put_file(key: str, request: Request):
    if (request.headers.get("x-wopi-override") or "").strip().upper() != "PUT":
        return Response(status_code=501, headers=_NO_STORE)
    ctx = await asyncio.to_thread(_authorize, request, key, write=True)
    if isinstance(ctx, Response):
        return ctx
    from ..core import workspace
    limit = workspace.max_bytes_for(ctx.meta["ext"])
    data = await _read_body(request, limit)
    if data is None:
        _audit("office_editor_save_failed", request, key,
               {"file": _file_name(ctx.meta), "reason": "too_large"}, ctx.grant.label)
        return Response(status_code=413, headers=_NO_STORE)
    return await asyncio.to_thread(_put, request, key, ctx, data)


_CONFLICT = {"COOLStatusCode": 1010, "LOOLStatusCode": 1010, "OXOOLStatusCode": 1010}


def _conflict_copy(request: Request, key: str, ctx: _Ctx, data: bytes) -> Response:
    from ..core import workspace
    name = oe.conflict_name(_file_name(ctx.meta), ctx.meta.get("ext", ""))
    try:
        meta = workspace.save_bytes_for_key(ctx.user_key, data, name, source_tool=oe.TOOL_ID,
                                            user_label=ctx.grant.label)
    except workspace.WorkspaceError as exc:
        # 額度滿了、格式不對……修改只剩在伺服器上：記下來讓管理員知道
        _audit("office_editor_save_failed", request, key,
               {"file": _file_name(ctx.meta), "reason": "conflict_copy_failed", "why": type(exc).__name__},
               ctx.grant.label)
        return JSONResponse(_CONFLICT, status_code=409, headers=_NO_STORE)
    _audit("office_editor_save", request, key,
           {"file": _file_name(ctx.meta), "size": len(data), "server": ctx.server["name"],
            "exit": True, "conflict_copy": meta.get("name", name)}, ctx.grant.label)
    return JSONResponse({"LastModifiedTime": oe.iso_mtime(ctx.path)},
                        headers={**_NO_STORE, "X-WOPI-ItemVersion": oe.version(ctx.path)})


def _put(request: Request, key: str, ctx: _Ctx, data: bytes) -> Response:
    from ..core import workspace
    lock = (request.headers.get("x-wopi-lock") or "").strip()
    cur = oe.get_lock(key)
    if cur and lock != cur:
        return _conflict(cur)
    # 伺服器以為的檔案時間跟現在的不一樣＝別人（另一個分頁）先存過了：回 1010，編輯器會問使用者要怎麼辦
    ts = _vendor_header(request, "timestamp")
    if ts and not oe.same_time(ts, oe.iso_mtime(ctx.path)):
        if oe.save_on_close(ctx.server) and _vendor_header(request, "isexitsave").lower() == "true":
            # NCODS 只在最後一位編輯者離開後才存、對誰都不顯示衝突：回 409 的話這次的修改只留在它那邊的備份，
            # 下一個人打開看到的是那份備份、不是工作區裡較新的版本 → 另存一份「檔名 (編輯衝突)」放在旁邊
            return _conflict_copy(request, key, ctx, data)
        _audit("office_editor_save_failed", request, key,
               {"file": _file_name(ctx.meta), "reason": "newer_version"}, ctx.grant.label)
        return JSONResponse(_CONFLICT, status_code=409, headers=_NO_STORE)
    try:
        workspace.replace_content_for_key(ctx.user_key, ctx.file_id, data)
    except workspace.QuotaExceeded:
        _audit("office_editor_save_failed", request, key,
               {"file": _file_name(ctx.meta), "reason": "quota"}, ctx.grant.label)
        return Response(status_code=413, headers=_NO_STORE)
    except workspace.UnsupportedType:
        _audit("office_editor_save_failed", request, key,
               {"file": _file_name(ctx.meta), "reason": "type"}, ctx.grant.label)
        return Response(status_code=400, headers=_NO_STORE)
    except workspace.NotFound:
        return Response(status_code=404, headers=_NO_STORE)
    except workspace.WorkspaceError:
        return Response(status_code=500, headers=_NO_STORE)
    _audit("office_editor_save", request, key,
           {"file": _file_name(ctx.meta), "size": len(data), "server": ctx.server["name"],
            "autosave": _vendor_header(request, "isautosave").lower() == "true",
            "exit": _vendor_header(request, "isexitsave").lower() == "true"},
           ctx.grant.label)
    return JSONResponse({"LastModifiedTime": oe.iso_mtime(ctx.path)},
                        headers={**_NO_STORE, "X-WOPI-ItemVersion": oe.version(ctx.path)})
