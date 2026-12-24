"""WOPI 檔案主機端點（辦公文件編輯器，`app/core/office_editor.py`）。

網頁 Office 伺服器（Collabora Online / OxOOL / NCODS）拿 WOPISrc 回來讀寫工作區的檔案：

* `GET  /wopi/files/{key}`            CheckFileInfo
* `GET  /wopi/files/{key}/contents`   GetFile
* `POST /wopi/files/{key}/contents`   PutFile（`X-WOPI-Override: PUT`）
* `POST /wopi/files/{key}`            LOCK / UNLOCK / REFRESH_LOCK / GET_LOCK；其他（另存新檔、改名、刪除）一律 501

這裡**不走網頁登入**（伺服器沒有 session；`/wopi/` 在公開前綴與 CSRF 豁免裡），
每一支都自己過四道（查詢字串、權杖、簽章、來源 IP，見 `office_editor` 模組說明），
再確認使用者還在、還沒停用，檔案還在、還是那個人的。
經工作區分享開的（多人共編，權杖帶分享編號）：每一次都重新問 `workspace_share.access()`——
分享撤銷、到期、拿掉編輯權、任一方帳號停用、離開群組，下一次讀寫就 401。
失敗一律 401 / 404、不說原因，原因記在稽核 `office_editor_denied`。
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Union

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from ..core import doc_commit, office_editor as oe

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
    download: bool = True      # 經分享開、沒給下載：編輯器關掉匯出與列印（防君子）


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


def _deny(request: Request, key: str, reason: str, status: int = 401, details: Optional[dict] = None) -> Response:
    _audit("office_editor_denied", request, key,
           {"reason": reason, "path": request.scope.get("path", "")[:200], **(details or {})})
    return Response(status_code=status, headers=_NO_STORE)


def _authorize(request: Request, key: str, *, write: bool = False, unlock: bool = False) -> Union[_Ctx, Response]:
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
    # 管理員強制中止過（寬限期過了 / 使用者那頁已回報）：一律拒絕 —— **只有 UNLOCK 放行**。伺服器關閉文件時用這張
    # 權杖解鎖，擋掉的話鎖留著、之後 30 分鐘每個人開都只能唯讀（正式機實際發生）。解鎖碰不到檔案內容，而且鎖的值
    # 要跟目前那把一樣才會放（`file_operation`），拿來亂解別人的鎖也解不開。
    revoked = oe.session_revoked(g.sid)
    if revoked and not unlock:
        return _deny(request, key, "terminated")
    srv = oe.server(g.server_id)
    if srv is None:
        return _deny(request, key, "server")
    # 判斷權限用的來源 IP：轉送標頭只有從受信任的代理來的才算（稽核那一份仍記宣稱的位址）
    from ..core.client_ip import trusted_client_ip
    ip = trusted_client_ip(request, wait=2.0)
    if not oe.ip_allowed(srv, ip):
        return _deny(request, key, "ip", details={"source": ip})
    url = f"{g.base}{request.scope.get('path', '')}?{raw_qs}"
    if not oe.check_proof(srv, token, url, request.headers):
        return _deny(request, key, "proof")
    return _entitled(request, key, g, srv, write=write, unlock=unlock, revoked=revoked)


def _still_entitled(request: Request, key: str, ctx: _Ctx) -> Union[_Ctx, Response]:
    """寫檔前（在 `doc_commit.lock` 裡）重新檢查會變的那些：權杖到期、強制中止、伺服器、分享、帳號、工具權限、檔案。
    簽章與來源 IP 是這一個請求本身的性質，不會變。"""
    if not oe.is_enabled():
        return Response(status_code=404, headers=_NO_STORE)
    g = ctx.grant
    if g.exp < time.time():
        return _deny(request, key, "token")
    if oe.session_revoked(g.sid):
        return _deny(request, key, "terminated")
    srv = oe.server(g.server_id)
    if srv is None:
        return _deny(request, key, "server")
    return _entitled(request, key, g, srv, write=True)


def _entitled(request: Request, key: str, g: oe.Grant, srv: dict, *, write: bool = False, unlock: bool = False,
              revoked: bool = False) -> Union[_Ctx, Response]:
    """這張權杖代表的人，現在還能不能碰這份檔案。

    停用中的伺服器（設定頁關掉、但沒刪）仍放行：停用只是不再開新的，正在編輯的人要能存完；
    要立刻中斷用「強制中止」或刪掉那台。"""
    parts = oe.split_key(key)
    if parts is None:
        return _deny(request, key, "key")
    uid, file_id = parts                             # uid＝檔案擁有者
    download = True
    if g.share:
        # 共編：操作者不是擁有者，權限只能來自這個分享（每次重新檢查，撤銷當下生效）
        from ..core import workspace_share
        a = workspace_share.access(g.user_id, g.share)
        if not a or a["owner_uid"] != uid or a["file_id"] != file_id or not a["edit"]:
            if not unlock:                           # 分享撤銷 / 拿掉編輯權：同上，只有解鎖放行
                return _deny(request, key, "share")
            revoked = True
        else:
            download = bool(a["download"])
    elif uid != g.user_id:
        return _deny(request, key, "key")
    from ..core import user_manager, workspace
    for who in {uid, g.user_id}:
        user = user_manager.get_by_id(who)
        if not user or not user.get("enabled"):
            return _deny(request, key, "user")
    from ..core import permissions
    if not unlock and not permissions.user_can_use_tool(g.user_id, oe.TOOL_ID):
        return _deny(request, key, "permission")      # 收回工具權限立刻生效；鎖照樣放得開
    if write and g.mode != "edit":
        return _deny(request, key, "read-only")
    ukey = f"u{uid}"
    meta = workspace.find_for_key(ukey, file_id) if workspace.is_enabled() else None
    if not meta or meta.get("ext") not in oe.EDIT_EXTS:
        return _deny(request, key, "file", 404)
    path = workspace._root() / ukey / file_id / f"file{meta['ext']}"   # noqa: SLF001 —— find_for_key 已確認在
    oe.touch(key, srv["id"], g.user_id)              # 這份文件綁在這台（同一份再開、別人一起編輯也導到這台）
    oe.touch_session(g.sid)
    return _Ctx(grant=g, server=srv, user_key=ukey, file_id=file_id, meta=meta, path=path, download=download)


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
        # 操作者本人（共編時跟擁有者不同；同一份文件裡每個人要有自己的編號，伺服器才分得出誰是誰）
        "UserId": f"u{g.user_id}",
        "UserFriendlyName": g.label or f"u{g.user_id}",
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
        # OxOOL 的浮水印模組：CheckFileInfo 沒有這個物件時文件開不起來（實測）。
        # avatar：右上角使用者清單的頭像，用 jtdt 的縮寫圓圈（使用者 2026-12-13）
        "UserExtraInfo": {"avatar": oe.avatar_data_uri(g.user_id)},
        "HideSaveOption": False,
        # 經分享開、擁有者沒給下載：關掉列印與匯出（另存 / 下載）。只是編輯器的介面，擋不住截圖（防君子）
        "HidePrintOption": not ctx.download,
        "HideExportOption": not ctx.download,
        "DisablePrint": not ctx.download,
        "DisableExport": not ctx.download,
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
    ctx = _authorize(request, key, write=write, unlock=override == "UNLOCK")
    if isinstance(ctx, Response):
        return ctx
    lock = (request.headers.get("x-wopi-lock") or "").strip()
    old = (request.headers.get("x-wopi-oldlock") or "").strip()
    if len(lock) > 1024 or len(old) > 1024:
        return Response(status_code=400, headers=_NO_STORE)
    if override == "GET_LOCK":
        return Response(status_code=200, headers={**_NO_STORE, "X-WOPI-Lock": oe.get_lock(key)})
    if write:
        if not lock:
            return Response(status_code=400, headers=_NO_STORE) if override == "LOCK" else _conflict(oe.get_lock(key))
        with doc_commit.lock(key):                  # 存檔進行到一半時，鎖不可以換人
            ok, cur = oe.lock_op(key, override, lock, ctx.server["id"], old if override == "LOCK" else "")
        if not ok:
            return _conflict(cur)
        extra = {} if override == "REFRESH_LOCK" else {"X-WOPI-ItemVersion": oe.version(ctx.path)}
        return Response(status_code=200, headers={**_NO_STORE, **extra})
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
    """收完內容之後：重新檢查權限、比對鎖與版本、寫檔，全部在這份文件的鎖裡做完。"""
    with doc_commit.lock(key):
        fresh = _still_entitled(request, key, ctx)
        if isinstance(fresh, Response):
            return fresh
        return _commit(request, key, fresh, data)


def _commit(request: Request, key: str, ctx: _Ctx, data: bytes) -> Response:
    from ..core import workspace
    lock = (request.headers.get("x-wopi-lock") or "").strip()
    cur = oe.get_lock(key)
    if cur and (lock != cur or oe.lock_server(key) != ctx.server["id"]):
        return _conflict(cur)
    # 伺服器以為的檔案時間跟現在的不一樣＝別人（另一個分頁）先存過了：回 1010，編輯器會問使用者要怎麼辦
    ts = _vendor_header(request, "timestamp")
    if not cur and not ts and ctx.path.stat().st_size > 0:
        # 沒拿鎖、也沒說它的內容是從哪一版改來的：分不出會不會蓋掉別人的修改，照 WOPI 的規定拒絕。
        # （拿著鎖而沒帶時間的是使用者在衝突視窗選了「覆寫」，那是有意的，放行）
        if oe.save_on_close(ctx.server):
            # NCODS 關閉後才存、不會告訴使用者失敗；鎖放在記憶體，服務重啟過就沒有了 → 另存一份，不丟內容
            return _conflict_copy(request, key, ctx, data)
        _audit("office_editor_save_failed", request, key,
               {"file": _file_name(ctx.meta), "reason": "no_baseline"}, ctx.grant.label)
        return _conflict("")
    if ts and not oe.same_time(ts, oe.iso_mtime(ctx.path)):
        if oe.save_on_close(ctx.server) and _vendor_header(request, "isexitsave").lower() == "true":
            # NCODS 只在最後一位編輯者離開後才存、對誰都不顯示衝突：回 409 的話這次的修改只留在它那邊的備份，
            # 下一個人打開看到的是那份備份、不是工作區裡較新的版本 → 另存一份「檔名 (編輯衝突)」放在旁邊
            return _conflict_copy(request, key, ctx, data)
        _audit("office_editor_save_failed", request, key,
               {"file": _file_name(ctx.meta), "reason": "newer_version"}, ctx.grant.label)
        return JSONResponse(_CONFLICT, status_code=409, headers=_NO_STORE)
    # 新一輪編輯的第一次存檔前：把舊內容存成一個版本（`file_versions`；出錯不擋存檔）
    from ..core import file_versions
    file_versions.snapshot(ctx.user_key, ctx.file_id, by=ctx.grant.label)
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
    file_versions.note_saved(ctx.user_key, ctx.file_id)
    _audit("office_editor_save", request, key,
           {"file": _file_name(ctx.meta), "size": len(data), "server": ctx.server["name"],
            "autosave": _vendor_header(request, "isautosave").lower() == "true",
            "exit": _vendor_header(request, "isexitsave").lower() == "true",
            **({"share": ctx.grant.share, "owner": ctx.user_key} if ctx.grant.share else {})},
           ctx.grant.label)
    return JSONResponse({"LastModifiedTime": oe.iso_mtime(ctx.path)},
                        headers={**_NO_STORE, "X-WOPI-ItemVersion": oe.version(ctx.path)})
