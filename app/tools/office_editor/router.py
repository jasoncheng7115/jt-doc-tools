"""辦公文件編輯器：在瀏覽器裡開工作區的辦公文件（網頁 Office 伺服器＋WOPI）。

* `GET  /tools/office-editor/`            工具頁（清單＋整頁編輯）
* `GET  /tools/office-editor/api/files`   可以開的工作區檔案
* `POST /tools/office-editor/api/open`    `{file_id, mode}` → 編輯網址＋權杖（畫面用表單 POST 進 iframe）

權杖只給**檔案擁有者本人**（檔案是從這個人的工作區找的，找不到就是 404）；
伺服器回來讀寫走 `app/web/wopi_routes.py`。規則與資安說明見 `app/core/office_editor.py`。
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from ...core import office_editor as oe

router = APIRouter()

#: 介面語言 → 網頁 Office 的 lang 參數
_LANGS = {"zh-Hant": "zh-TW", "en": "en", "ja": "ja"}


def _err(code: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"ok": False, "code": code, "message": oe.message(code)}, status_code=status,
                        headers={"Cache-Control": "no-store"})


def _user(request: Request) -> dict:
    u = getattr(request.state, "user", None)
    if not u or not u.get("user_id"):
        raise HTTPException(403, "要登入才能使用辦公文件編輯器")
    return u


def _files(request: Request) -> list[dict]:
    from ...core import workspace as ws
    if not ws.is_enabled():
        return []
    out = []
    for m in ws.list_files(request):
        if m.get("ext") in oe.EDIT_EXTS:
            out.append({"file_id": m["file_id"], "name": m.get("name", ""), "ext": m["ext"],
                        "size": m.get("size", 0), "saved_at": m.get("saved_at", 0),
                        "kind": m.get("kind", "")})
    return out


@router.get("/", response_class=HTMLResponse)
async def index(request: Request):
    from ...core import workspace as ws
    request.state.csp_frame_origins = oe.frame_origins()
    s = oe.get()
    if not s["enabled"]:
        reason = "DISABLED"
    elif not oe.is_enabled():
        reason = "AUTH_REQUIRED"
    elif not s["servers"]:
        reason = "NO_SERVER"
    else:
        reason = ""
    templates = request.app.state.templates
    return templates.TemplateResponse(request, "office_editor.html", {
        "request": request,
        "ready": not reason,
        "reason": oe.message(reason) if reason else "",
        "workspace_on": ws.is_enabled(),
        "servers": [{"id": x["id"], "name": x["name"], "kind": oe.KINDS.get(x["kind"], x["kind"]),
                     "origin": x["url"]} for x in s["servers"]],
        "accept": ",".join(oe.EDIT_EXTS),
    })


@router.get("/api/files")
async def api_files(request: Request):
    if not oe.is_ready():
        return _err("DISABLED", 409)
    _user(request)
    return JSONResponse({"ok": True, "files": await asyncio.to_thread(_files, request)},
                        headers={"Cache-Control": "no-store"})


@router.post("/api/open")
async def api_open(request: Request):
    if not oe.is_ready():
        return _err("DISABLED", 409)
    user = _user(request)
    try:
        body = await request.json()
    except Exception:                               # noqa: BLE001
        body = None
    if not isinstance(body, dict):
        raise HTTPException(400, "需要 JSON：{file_id, mode}")
    file_id = str(body.get("file_id") or "")
    mode = str(body.get("mode") or "edit")
    if mode not in ("edit", "view"):
        return _err("BAD_MODE")
    from ...core import workspace as ws
    from ...core.safe_paths import is_uuid_hex
    if not is_uuid_hex(file_id):
        return _err("NOT_FOUND", 404)
    try:
        _path, meta = ws.get_file(request, file_id)   # 只找這個人自己的工作區 —— 別人的檔一律找不到
    except ws.WorkspaceError:
        return _err("NOT_FOUND", 404)
    ext = meta.get("ext", "")
    if ext not in oe.EDIT_EXTS:
        return _err("UNSUPPORTED_EXT")
    base = oe.wopi_base(request)
    if not base:
        return _err("NO_WOPI_BASE", 409)
    uid = int(user["user_id"])
    key = oe.file_key(uid, file_id)
    # 挑伺服器（策略、失效轉移、上限）並綁定：同一份文件正在某一台上編輯就一律用那一台
    try:
        srv, disc = await asyncio.to_thread(oe.choose, key, uid, ext, mode)
    except oe.OfficeEditorError as e:
        return _err(e.code, e.status)
    acts = disc.actions.get(ext) or {}
    urlsrc = acts.get(mode) or (acts.get("edit") if mode == "view" else "")
    if not urlsrc:
        return _err("SERVER_CANNOT")
    if not oe.same_origin(urlsrc, srv["url"]):
        # 權杖用表單送到 urlsrc：伺服器自己報的網址跟設定的不同源（設定錯或被竄改）就不送
        return _err("SERVER_ORIGIN", 502)
    from ...core import sessions, ui_locale
    from ...core.http_utils import browser_origin
    from ...mcp.server import request_base
    origin = browser_origin(request.headers) or request_base(request)
    label = sessions.user_label(user)
    exp_ms = (int(__import__("time").time()) + int(oe.get()["token_hours"]) * 3600) * 1000
    soc = oe.save_on_close(srv, disc)
    sid = oe.new_session(uid, label, key, meta.get("name", ""), srv, mode, exp_ms, save_on_close=soc)
    token, ttl = oe.issue_token(uid, key, mode, srv["id"], base, origin, label=label, sid=sid)
    url = oe.action_url(urlsrc, f"{base}/wopi/files/{key}", _LANGS.get(ui_locale.resolve(request), ""))
    # 本站是淺色版面：編輯器不要跟著作業系統變成深色（COOL 預設跟著系統走；使用者 2026-12-11）
    url += oe.theme_param(srv, disc)
    from ...core import audit_db, client_ip
    audit_db.log_event("office_editor_open", username=label, ip=client_ip.real_client_ip(request),
                       target=meta.get("name", "")[:120],
                       details={"mode": mode, "server": srv["name"], "ext": ext})
    return JSONResponse({"ok": True, "action_url": url, "access_token": token, "access_token_ttl": ttl,
                         "mode": mode, "session": sid, "save_on_close": soc,
                         "server": {"id": srv["id"], "name": srv["name"], "origin": srv["url"]},
                         "file": {"file_id": file_id, "name": meta.get("name", "")}},
                        headers={"Cache-Control": "no-store"})


# --------------------------------------------------------------------------- 編輯工作階段（使用者自己的那一頁）

def _sid(sid: str) -> str:
    if not oe.SID_RE.match(sid or ""):
        raise HTTPException(404, "not found")
    return sid


@router.get("/api/session/{sid}")
async def api_session_state(sid: str, request: Request):
    """編輯畫面開著時每 3 秒問一次：管理員中止了沒（中止了就先存檔、跳紅字、關掉）。只能問自己的。"""
    user = _user(request)
    st = oe.page_poll(_sid(sid), int(user["user_id"]))
    if st is None:
        raise HTTPException(404, "not found")
    return JSONResponse({"ok": True, **st}, headers={"Cache-Control": "no-store"})


@router.post("/api/session/{sid}/ack")
async def api_session_ack(sid: str, request: Request):
    """收到中止通知、存好（或存不了）之後回報；伺服器立刻收回權杖。"""
    user = _user(request)
    try:
        body = await request.json()
    except Exception:                               # noqa: BLE001
        body = {}
    ok = oe.page_ack(_sid(sid), int(user["user_id"]), bool((body or {}).get("saved")))
    if not ok:
        raise HTTPException(404, "not found")
    return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})


@router.post("/api/session/{sid}/close")
async def api_session_close(sid: str, request: Request):
    """使用者自己關掉編輯畫面（從「正在編輯」清單拿掉）。"""
    user = _user(request)
    if not oe.page_close(_sid(sid), int(user["user_id"])):
        raise HTTPException(404, "not found")
    return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})
