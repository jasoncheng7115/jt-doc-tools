"""工作區檔案分享的路由（`app/core/workspace_share.py`；第一期：檢視、下載）。

擁有者（要有「分享工作區檔案」權限）：
- `GET    /workspace/api/share/{file_id}`        這個檔案目前的分享
- `PUT    /workspace/api/share/{file_id}`        設定分享（JSON `{targets:[{type,key,download,edit}], expires_at}`；targets 空＝撤銷）
- `DELETE /workspace/api/share/{file_id}`        撤銷
- `GET    /workspace/api/share-counts`           我哪些檔案正在分享、分享給幾個對象
- `GET    /workspace/api/share-subjects?q=`      挑對象：使用者、群組、組織單位（一定要帶關鍵字，最多 20 筆）

被分享的人：
- `GET /workspace/api/shared-with-me`            與我共用
- `GET /workspace/shared/{share_id}`             分享連結（要登入、要在對象裡）
- `GET /workspace/shared/{share_id}/info`        檔名、擁有者、權限、能怎麼預覽、頁數
- `GET /workspace/shared/{share_id}/page/{n}`    第 n 頁畫成 PNG（PDF / Office；不交出原檔）
- `GET /workspace/shared/{share_id}/image`       圖片重新畫成 PNG
- `GET /workspace/shared/{share_id}/text`        純文字內容
- `GET /workspace/shared/{share_id}/download`    下載原檔（要有下載權限）

每一個被分享者端點都重新呼叫 `workspace_share.access()`（撤銷、到期、帳號停用、群組異動當下生效）；
不通過一律 404、不說原因。所有變更與下載都記稽核。
"""
from __future__ import annotations

import asyncio
import logging
import threading

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

from ..core import workspace_share as wsh
from ..core.http_utils import content_disposition

log = logging.getLogger(__name__)

router = APIRouter()
_NS = {"Cache-Control": "no-store"}


def _uid(request: Request) -> int:
    u = getattr(request.state, "user", None)
    if not u or not u.get("user_id"):
        raise HTTPException(401, "要登入")
    return int(u["user_id"])


def _label(request: Request) -> str:
    from ..core.sessions import user_label
    return user_label(getattr(request.state, "user", None)) or ""


def _err(e: wsh.ShareError) -> JSONResponse:
    return JSONResponse({"ok": False, "code": e.code, "message": e.message}, status_code=e.status, headers=_NS)


def _audit(request: Request, event: str, target: str, details: dict) -> None:
    try:
        from ..core import audit_db, client_ip
        audit_db.log_event(event, username=_label(request), ip=client_ip.real_client_ip(request),
                           target=target[:120], details=details)
    except Exception:                               # noqa: BLE001
        log.warning("分享稽核寫入失敗", exc_info=True)


def _base_url(request: Request) -> str:
    """通知裡的連結：通知設定的站台網址優先，沒填就用這個人連進來的網址。"""
    try:
        from ..core import notify_settings
        base = (notify_settings.get().get("site_url") or "").strip()
    except Exception:                               # noqa: BLE001
        base = ""
    if base:
        return base
    from ..core.http_utils import browser_origin
    from ..mcp.server import request_base
    return browser_origin(request.headers) or request_base(request) or ""


def _require_enabled() -> None:
    if not wsh.is_enabled():
        raise HTTPException(404, "not found")


def _owner_file(request: Request, file_id: str) -> tuple[int, dict]:
    """擁有者本人的檔案（只在自己的工作區找；別人的檔一律找不到）。"""
    uid = _uid(request)
    if not wsh.FILE_ID_RE.match(file_id or ""):
        raise HTTPException(404, "not found")
    meta = wsh._file_meta(uid, file_id)            # noqa: SLF001 —— 只看自己的目錄
    if not meta:
        raise HTTPException(404, "not found")
    return uid, meta


def _describe(share: dict | None) -> dict | None:
    """畫面要的：對象加上顯示名稱。"""
    if not share:
        return None
    from ..core import group_manager, permissions, user_manager
    users = {str(u["id"]): u for u in user_manager.list_users()}
    groups = {str(g["id"]): g for g in group_manager.list_groups()}
    ous = {o.get("key"): o for o in (permissions.known_ous() or [])}
    out = dict(share)
    targets = []
    for t in share.get("targets", []):
        d = dict(t)
        if t["type"] == "user":
            u = users.get(t["key"]) or {}
            d["name"] = u.get("display_name") or u.get("username") or t["key"]
            d["detail"] = f"{u.get('username', '')}@{u.get('source', '')}" if u else ""
        elif t["type"] == "group":
            g = groups.get(t["key"]) or {}
            d["name"] = g.get("name") or t["key"]
            d["detail"] = g.get("source") or ""
        else:
            o = ous.get(t["key"]) or {}
            d["name"] = o.get("name") or t["key"]
            d["detail"] = t["key"]
        targets.append(d)
    out["targets"] = targets
    return out


def _coedit_file(meta: dict) -> bool:
    """這個檔案能不能給「可編輯」：多人共編開著、辦公文件編輯器準備好、是編輯器開得了的格式。"""
    from ..core import office_editor as oe
    return bool(wsh.get().get("coedit")) and oe.is_ready() and wsh.is_editable_ext(meta.get("ext", ""))


def build_router(templates) -> APIRouter:

    # ------------------------------------------------------------------ 擁有者

    @router.get("/workspace/api/share/{file_id}")
    async def api_share_get(request: Request, file_id: str):
        _require_enabled()
        uid, meta = _owner_file(request, file_id)
        share = await asyncio.to_thread(lambda: _describe(wsh.get_share(uid, file_id)))
        return JSONResponse({"ok": True, "share": share, "can_share": wsh.can_share(uid),
                             "max_days": wsh.get()["max_days"], "coedit": _coedit_file(meta),
                             "file": {"file_id": file_id, "name": meta.get("name", "")}},
                            headers=_NS)

    @router.put("/workspace/api/share/{file_id}")
    async def api_share_put(request: Request, file_id: str):
        _require_enabled()
        uid, meta = _owner_file(request, file_id)
        if not wsh.can_share(uid):
            return _err(wsh.ShareError("NO_PERMISSION", 403))
        try:
            body = await request.json()
        except Exception:                           # noqa: BLE001
            body = None
        if not isinstance(body, dict):
            raise HTTPException(400, "需要 JSON：{targets, expires_at}")
        label = _label(request)
        try:
            share, added = await asyncio.to_thread(wsh.set_share, uid, file_id, body.get("targets"),
                                                   body.get("expires_at"), label)
        except wsh.ShareError as e:
            return _err(e)
        _audit(request, "workspace_share_set" if share.get("active") else "workspace_share_revoke", meta.get("name", ""),
               {"file_id": file_id, "share_id": share.get("id", ""), "targets": len(share.get("targets", [])),
                "added": len(added), "expires_at": share.get("expires_at")})
        if added:
            base = _base_url(request)
            threading.Thread(target=wsh.notify_added, args=(uid, share, added, base), daemon=True).start()
        return JSONResponse({"ok": True, "share": await asyncio.to_thread(_describe, share if share.get("id") else None)},
                            headers=_NS)

    @router.delete("/workspace/api/share/{file_id}")
    async def api_share_delete(request: Request, file_id: str):
        _require_enabled()
        uid, meta = _owner_file(request, file_id)
        done = await asyncio.to_thread(wsh.revoke, uid, file_id, _label(request))
        if done:
            _audit(request, "workspace_share_revoke", meta.get("name", ""), {"file_id": file_id})
        return JSONResponse({"ok": True, "revoked": bool(done)}, headers=_NS)

    @router.get("/workspace/api/share-counts")
    async def api_share_counts(request: Request):
        from ..core import office_editor as oe
        # 誰正在用辦公文件編輯器開我的檔（自己也算）：不管分享功能開沒開都給，卡片標「編輯中」
        user = getattr(request.state, "user", None) or {}
        me = int(user.get("user_id") or 0)
        editing = ({fid: [p["user"] for p in who] for fid, who in oe.editing_for_owner(me).items()}
                   if me and oe.is_enabled() else {})
        if not wsh.is_enabled():
            return JSONResponse({"ok": True, "enabled": False, "can_share": False, "counts": {}, "editing": editing},
                                headers=_NS)
        uid = _uid(request)
        return JSONResponse({"ok": True, "enabled": True, "can_share": wsh.can_share(uid),
                             "counts": await asyncio.to_thread(wsh.share_counts, uid), "editing": editing}, headers=_NS)

    @router.get("/workspace/api/share-subjects")
    async def api_share_subjects(request: Request, q: str = ""):
        """挑分享對象。一定要帶關鍵字（不整份列出全公司的帳號），每類最多 20 筆；只回顯示用的名稱。"""
        _require_enabled()
        uid = _uid(request)
        if not wsh.can_share(uid):
            return _err(wsh.ShareError("NO_PERMISSION", 403))
        q = (q or "").strip().lower()
        if not q or len(q) > 100:
            return JSONResponse({"ok": True, "users": [], "groups": [], "ous": []}, headers=_NS)

        def find():
            from ..core import group_manager, permissions, user_manager
            users = []
            for u in user_manager.list_users():
                if int(u["id"]) == uid or not u.get("enabled"):
                    continue
                hay = " ".join(str(u.get(k) or "") for k in ("username", "display_name", "email")).lower()
                if q in hay:
                    users.append({"key": str(u["id"]), "name": u.get("display_name") or u.get("username"),
                                  "detail": f"{u.get('username', '')}@{u.get('source', '')}"})
                    if len(users) >= 20:
                        break
            groups = [{"key": str(g["id"]), "name": g.get("name"), "detail": g.get("source") or ""}
                      for g in group_manager.list_groups() if q in str(g.get("name") or "").lower()][:20]
            ous = [{"key": o.get("key"), "name": o.get("name"), "detail": o.get("key")}
                   for o in (permissions.known_ous() or []) if q in str(o.get("name") or o.get("key") or "").lower()][:20]
            return users, groups, ous
        users, groups, ous = await asyncio.to_thread(find)
        return JSONResponse({"ok": True, "users": users, "groups": groups, "ous": ous}, headers=_NS)

    # ------------------------------------------------------------------ 被分享的人

    @router.get("/workspace/api/shared-with-me")
    async def api_shared_with_me(request: Request):
        if not wsh.is_enabled():
            return JSONResponse({"ok": True, "enabled": False, "files": []}, headers=_NS)
        uid = _uid(request)

        def build():
            from ..core import office_editor as oe
            files = wsh.shared_with_me(uid)
            for f in files:
                f["coedit"] = wsh.can_coedit(uid, f["share_id"])
                a = wsh.access(uid, f["share_id"])
                f["editing"] = [p["user"] for p in oe.participants(oe.file_key(a["owner_uid"], a["file_id"]))] if a else []
            return files
        return JSONResponse({"ok": True, "enabled": True, "files": await asyncio.to_thread(build)}, headers=_NS)

    def _access(request: Request, share_id: str, need: str = "view") -> dict:
        _require_enabled()
        a = wsh.access(_uid(request), share_id)
        if not a or not a.get(need):
            raise HTTPException(404, "not found")
        return a

    @router.get("/workspace/shared/{share_id}", response_class=HTMLResponse)
    async def shared_page(request: Request, share_id: str):
        a = await asyncio.to_thread(_access, request, share_id)
        return templates.TemplateResponse(request, "workspace_shared.html", {"request": request, "share_id": a["share_id"]})

    @router.get("/workspace/shared/{share_id}/info")
    async def shared_info(request: Request, share_id: str):
        a = await asyncio.to_thread(_access, request, share_id)

        def build():
            from ..core import user_manager
            from ..core.sessions import user_label
            meta = wsh._file_meta(a["owner_uid"], a["file_id"]) or {}   # noqa: SLF001
            owner = user_manager.get_by_id(a["owner_uid"]) or {}
            kind = wsh.preview_kind(meta.get("ext", ""))
            pages = 0
            err = ""
            if kind == "pages":
                try:
                    pages = wsh.page_count(a["owner_uid"], a["file_id"])
                except Exception:                   # noqa: BLE001 —— 轉不出預覽：還是可以下載（有權限的話）
                    log.info("分享預覽產生失敗", exc_info=True)
                    err = "preview_failed"
            return {"ok": True, "name": meta.get("name", ""), "ext": meta.get("ext", ""), "size": meta.get("size", 0),
                    "saved_at": meta.get("saved_at", 0), "owner": owner.get("display_name") or user_label(owner),
                    "owner_info": wsh.person(a["owner_uid"]),
                    "view": a["view"], "download": a["download"], "edit": a["edit"], "expires_at": a["expires_at"],
                    "kind": kind, "pages": pages, "error": err, "coedit": wsh.can_coedit(_uid(request), share_id)}
        out = await asyncio.to_thread(build)
        _audit(request, "workspace_share_view", out["name"], {"share_id": share_id})
        return JSONResponse(out, headers=_NS)

    @router.get("/workspace/shared/{share_id}/page/{n}")
    async def shared_page_png(request: Request, share_id: str, n: int, w: int = 1200):
        a = await asyncio.to_thread(_access, request, share_id)
        png = await asyncio.to_thread(wsh.render_page, a["owner_uid"], a["file_id"], int(n), int(w))
        if png is None:
            raise HTTPException(404, "not found")
        return Response(png, media_type="image/png", headers=_NS)

    @router.get("/workspace/shared/{share_id}/image")
    async def shared_image(request: Request, share_id: str, w: int = 1600):
        a = await asyncio.to_thread(_access, request, share_id)
        png = await asyncio.to_thread(wsh.render_image, a["owner_uid"], a["file_id"], int(w))
        if png is None:
            raise HTTPException(404, "not found")
        return Response(png, media_type="image/png", headers=_NS)

    @router.get("/workspace/shared/{share_id}/text")
    async def shared_text(request: Request, share_id: str):
        a = await asyncio.to_thread(_access, request, share_id)
        txt = await asyncio.to_thread(wsh.read_text, a["owner_uid"], a["file_id"])
        if txt is None:
            raise HTTPException(404, "not found")
        return JSONResponse({"ok": True, "text": txt}, headers=_NS)

    @router.get("/workspace/shared/{share_id}/download")
    async def shared_download(request: Request, share_id: str):
        a = await asyncio.to_thread(_access, request, share_id, "download")
        fp = wsh.file_path(a["owner_uid"], a["file_id"])
        if not fp:
            raise HTTPException(404, "not found")
        path, meta = fp
        _audit(request, "workspace_share_download", meta.get("name", ""), {"share_id": share_id})
        return FileResponse(str(path), media_type=meta.get("mime", "application/octet-stream"),
                            headers={**_NS, "Content-Disposition": content_disposition(meta.get("name", path.name), "attachment")})

    return router
