"""收文匣的頁面與 API（`/doc-inbox`）。規則在 `app/core/doc_inbox.py`。

* 沒啟用（或沒啟用帳號登入）：頁面說明「尚未啟用」，API 一律 404。
* 權限看單位名單，每個端點都經過 `doc_inbox.for_user`；看不到的一律 404，不透露有沒有那一件。
* 每次變更、下載原始檔都寫稽核。
"""
from __future__ import annotations

import asyncio
import csv
import io
import time
import uuid

from fastapi import APIRouter, File, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response

from ..core import doc_inbox as D
from ..core import doc_inbox_policy as policy
from ..core import integrity
from ..core import official_doc_incoming as inc
from ..core.approval import people
from ..core.approval.errors import FlowError
from ..core.http_utils import content_disposition
from ..core.safe_paths import is_uuid_hex
from ..logging_setup import get_logger

logger = get_logger(__name__)

_NO_STORE = {"Cache-Control": "no-store"}
MAX_UPLOAD_FILES = 200
MAX_UPLOAD = 200 * 1024 * 1024
ACCEPT = ".zip,.di,.xml,.sw,.dm,.pdf,.odt,.ods,.odp,.doc,.docx,.xls,.xlsx,.ppt,.pptx,.txt,.csv," \
         ".jpg,.jpeg,.png,.gif,.tif,.tiff"


def _err(e: FlowError) -> JSONResponse:
    return JSONResponse({"ok": False, "code": e.code, "message": D.message(e.code), "detail": e.detail},
                        status_code=e.status, headers=_NO_STORE)


def _ok(data: dict) -> JSONResponse:
    return JSONResponse({"ok": True, **data}, headers=_NO_STORE)


def _me(request: Request) -> dict:
    if not policy.is_enabled():
        raise FlowError("NOT_ENABLED", 404)
    return people.me(request)


def _audit(request: Request, user: dict, event: str, item: dict, **details) -> None:
    from ..core import audit_db, client_ip
    audit_db.log_event(event, username=user["label"], ip=client_ip.real_client_ip(request), target=item["number"],
                       details={"item_id": item["id"], "unit_id": item["unit_id"], **details})


def _integrity_bad(request: Request, item: dict, why: str) -> None:
    from ..core import client_ip, sessions
    integrity.report("收文", item["number"], why, username=sessions.user_label(getattr(request.state, "user", None)),
                     ip=client_ip.real_client_ip(request), item_id=item["id"], unit_id=item["unit_id"])


def _can_draft(user: dict) -> bool:
    from ..core import permissions
    from ..core.llm_settings import llm_settings
    return llm_settings.is_enabled() and permissions.user_can_use_tool(user["id"], "official-doc")


def _summary(item: dict) -> dict:
    return {k: item[k] for k in ("id", "unit_id", "number", "org", "doc_no", "subject", "kind", "speed", "secrecy",
                                 "state", "assignee_label", "due_date", "due_state", "created_at", "created_label",
                                 "closed_at", "rev")}


def _detail(user: dict, item_id: str) -> dict:
    item, roles = D.for_user(user, item_id)
    m = item["meta"]
    f = {k: v for k, v in m["fields"].items() if k not in ("title_line", "attachment_text")}
    return {"item": {
        **_summary(item), "integrity": _status(item), "format": m["format"], "fields": f, "text": m["text"], "sha256": m["sha256"],
        "assignee_id": item["assignee_id"], "mine": item["assignee_id"] == user["id"],
        "assignee_gone": bool(item["assignee_id"]) and not D.roles_in(item["assignee_id"], item["unit_id"]),
        "attachments": [dict(a, index=i) for i, a in enumerate(m["attachments"])],
        "notes": [dict(n, message=inc.NOTES[n["code"]].format(*n["args"])) for n in m["notes"]],
        "events": D.events(item_id), "related": D.related(user, item),
        "actions": D.allowed_actions(user["id"], roles, item), "can_draft": _can_draft(user)}}


def _status(item: dict) -> str:
    """原始檔也重算一次雜湊：清單看不出來的改動在這裡就要看得到。"""
    return D.integrity_of(item)


def _id(v: str) -> str:
    if not is_uuid_hex(v):
        raise FlowError("NOT_FOUND", 404)
    return v


def build_router(templates) -> APIRouter:
    router = APIRouter()

    def guarded(fn):
        """把 `FlowError` 轉成統一的 JSON（每個端點都包）。"""
        import functools

        @functools.wraps(fn)
        async def wrap(*a, **kw):
            try:
                return await fn(*a, **kw)
            except FlowError as e:
                if e.code in ("CONTENT_CHANGED", "SEAL_UNKNOWN") and kw.get("item_id"):
                    item = D.get(kw["item_id"])
                    if item:
                        _integrity_bad(kw["request"], item, e.code.lower())
                return _err(e)
        return wrap

    @router.get("/doc-inbox", response_class=HTMLResponse)
    async def page(request: Request):
        user = getattr(request.state, "user", None)
        ready = policy.is_enabled() and bool(user and user.get("user_id"))
        units = await asyncio.to_thread(D.my_units, int(user["user_id"])) if ready else []
        return templates.TemplateResponse(request, "doc_inbox.html", {
            "request": request, "ready": ready, "units": units, "accept": ACCEPT,
            "max_mb": MAX_UPLOAD // 1048576, "note_templates": dict(inc.NOTES), "error_templates": dict(inc.ERRORS)})

    @router.get("/doc-inbox/api/state")
    @guarded
    async def state(request: Request):
        user = _me(request)
        return _ok({"units": await asyncio.to_thread(D.my_units, user["id"]),
                    "todo": await asyncio.to_thread(D.todo_count, user["id"])})

    @router.get("/doc-inbox/api/items")
    @guarded
    async def items(request: Request, unit: str = "", state: str = "", q: str = "", mine: bool = False,
                    overdue: bool = False, limit: int = 50, offset: int = 0):
        user = _me(request)
        rows, total = await asyncio.to_thread(
            D.search, user, unit_id=unit, state=state, q=q[:100], mine=mine, overdue=overdue,
            limit=max(1, min(D.PAGE_MAX, limit)), offset=max(0, min(10**9, offset)))
        return _ok({"items": [_summary(r) for r in rows], "total": total})

    @router.get("/doc-inbox/api/export.csv")
    @guarded
    async def export(request: Request, unit: str = "", state: str = "", q: str = "", mine: bool = False,
                     overdue: bool = False):
        from ..core import csv_safe
        user = _me(request)
        rows, _n = await asyncio.to_thread(D.search, user, unit_id=unit, state=state, q=q[:100], mine=mine,
                                           overdue=overdue, limit=D.EXPORT_MAX)
        names = {u["id"]: u["name"] for u in policy.units(all_units=True)}

        def when(t) -> str:
            return time.strftime("%Y/%m/%d %H:%M", time.localtime(t)) if t else ""

        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["收文號", "收文時間", "單位", "文別", "來文機關", "發文字號", "主旨", "速別", "密等", "承辦人", "辦理期限",
                    "狀態", "結案時間"])
        for r in rows:
            w.writerow(csv_safe.row([
                r["number"], when(r["created_at"]), names.get(r["unit_id"], ""), r["kind"], r["org"], r["doc_no"],
                r["subject"], r["speed"], r["secrecy"], r["assignee_label"], r["due_date"].replace("-", "/"),
                D.STATE_LABELS[r["state"]], when(r["closed_at"])]))
        from ..core import audit_db, client_ip
        audit_db.log_event("doc_inbox_export", username=user["label"], ip=client_ip.real_client_ip(request),
                           target="doc-inbox", details={"rows": len(rows), "unit_id": unit, "state": state, "q": q[:100]})
        name = f"收文匣-{time.strftime('%Y%m%d')}.csv"
        return Response(("﻿" + buf.getvalue()).encode("utf-8"), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": content_disposition(name), **_NO_STORE})

    @router.get("/doc-inbox/api/units/{unit_id}/candidates")
    @guarded
    async def unit_candidates(request: Request, unit_id: str):
        """可以分給誰。只有收發人員與單位主管看得到名單。"""
        user = _me(request)
        if not D.roles_in(user["id"], _id(unit_id)) & {"clerks", "managers"}:
            raise FlowError("UNIT_NOT_FOUND", 404)
        return _ok({"users": await asyncio.to_thread(D.candidates, unit_id)})

    @router.post("/doc-inbox/api/units/{unit_id}/upload")
    @guarded
    async def upload(request: Request, unit_id: str, files: list[UploadFile] = File(...)):
        """一次可以收很多份：每個 zip 是一份公文，零散的檔案合起來算一份。一份有問題不影響其他份。"""
        user = _me(request)
        roles = D.roles_in(user["id"], _id(unit_id))
        if "clerks" not in roles:
            raise FlowError("NOT_ALLOWED", 403) if roles else FlowError("UNIT_NOT_FOUND", 404)

        def bad(code: str, limit: int) -> JSONResponse:
            e = inc.IncomingError(code, limit)
            return JSONResponse({"ok": False, "code": code, "args": e.params, "message": str(e)},
                                status_code=413 if code == "too_big" else 400, headers=_NO_STORE)

        if len(files) > MAX_UPLOAD_FILES:
            return bad("too_many", MAX_UPLOAD_FILES)
        uploads, left = [], MAX_UPLOAD
        for f in files:
            data = await f.read(left + 1)
            left -= len(data)
            if left < 0:
                return bad("too_big", MAX_UPLOAD // 1048576)
            uploads.append((f.filename or "", data))
        out = []
        for name, parts in D.split_packages(uploads):
            try:
                r = await asyncio.to_thread(D.receive, user, unit_id, parts)
            except inc.IncomingError as e:
                out.append({"file": name, "status": "error", "code": e.code, "args": e.params, "message": str(e)})
                continue
            item = r["item"]
            out.append({"file": name, "status": "duplicate" if r["duplicate"] else "received", "id": item["id"],
                        "number": item["number"], "subject": item["subject"], "org": item["org"],
                        "problems": len(item["meta"]["notes"]),
                        "related": len(await asyncio.to_thread(D.related, user, item))})
            if not r["duplicate"]:
                _audit(request, user, "doc_inbox_receive", item, sha256=item["meta"]["sha256"])
        return _ok({"results": out, "todo": await asyncio.to_thread(D.todo_count, user["id"])})

    @router.get("/doc-inbox/api/items/{item_id}")
    @guarded
    async def detail(request: Request, item_id: str):
        user = _me(request)
        out = await asyncio.to_thread(_detail, user, _id(item_id))
        _audit(request, user, "doc_inbox_view", out["item"])
        if out["item"]["integrity"] != "ok":
            _integrity_bad(request, out["item"], out["item"]["integrity"])
        return _ok(out)

    def _action(path: str, action: str, event: str) -> None:
        @router.post(f"/doc-inbox/api/items/{{item_id}}/{path}", name=f"doc_inbox_{action}")
        @guarded
        async def run(request: Request, item_id: str):
            user = _me(request)
            try:
                body = await request.json()
            except ValueError:
                body = None
            item = await asyncio.to_thread(D.act, user, _id(item_id), action, body)
            _audit(request, user, event, item, state=item["state"], assignee=item["assignee_label"],
                   due_date=item["due_date"])
            out = {} if action == "delete" else await asyncio.to_thread(_after, user, item_id)
            return _ok({**out, "todo": await asyncio.to_thread(D.todo_count, user["id"])})

    def _after(user: dict, item_id: str) -> dict:
        try:
            return _detail(user, item_id)
        except FlowError:                  # 退回分文之後，承辦人就看不到這一件了
            return {"item": None}

    for path, action, event in (("assign", "assign", "doc_inbox_assign"), ("due", "due", "doc_inbox_due"),
                                ("done", "done", "doc_inbox_done"), ("send-back", "send_back", "doc_inbox_send_back"),
                                ("return", "return", "doc_inbox_return"), ("reopen", "reopen", "doc_inbox_reopen"),
                                ("note", "note", "doc_inbox_note"), ("delete", "delete", "doc_inbox_delete")):
        _action(path, action, event)

    def _download(data: bytes, name: str, mime: str = "application/octet-stream") -> Response:
        # 一律當成下載：不在站內開啟別人寄來的檔案
        return Response(data, media_type=mime, headers={"Content-Disposition": content_disposition(name),
                                                        "X-Content-Type-Options": "nosniff", **_NO_STORE})

    @router.get("/doc-inbox/api/items/{item_id}/original")
    @guarded
    async def original(request: Request, item_id: str):
        user = _me(request)
        item, _roles = D.for_user(user, _id(item_id))
        data = await asyncio.to_thread(D.original, item)
        _audit(request, user, "doc_inbox_download", item, what="original")
        return _download(data, f"{item['number']}.zip", "application/zip")

    @router.get("/doc-inbox/api/items/{item_id}/attachment/{index}")
    @guarded
    async def attachment(request: Request, item_id: str, index: int):
        user = _me(request)
        item, _roles = D.for_user(user, _id(item_id))
        rows = item["meta"]["attachments"]
        if not 0 <= index < len(rows) or rows[index]["status"] == "missing":
            raise FlowError("NOT_FOUND", 404)
        name = rows[index]["name"]
        data = await asyncio.to_thread(D.file_of, item, name)
        _audit(request, user, "doc_inbox_download", item, what="attachment", index=index)
        return _download(data, name)

    @router.get("/doc-inbox/api/items/{item_id}/pdf")
    @guarded
    async def pdf(request: Request, item_id: str, marks: bool = True):
        from ..core import office_convert
        user = _me(request)
        item, _roles = D.for_user(user, _id(item_id))
        m = item["meta"]

        def build() -> bytes:
            D.original(item)                            # 本文也是從這一包讀出來的：每次列印前都重新比對
            body = D.file_of(item, m["presentation"]) if m["presentation"] else None
            return inc.build_pdf(m, body, marks=marks, received_at=item["created_at"])

        def fail(status: int, text: str) -> JSONResponse:
            return JSONResponse({"ok": False, "code": "PDF_FAILED", "message": text}, status_code=status,
                                headers=_NO_STORE)
        try:
            data = await asyncio.to_thread(build)
        except office_convert.OfficeUnavailableError:
            return fail(503, "這台伺服器沒有安裝 Office 引擎，產生不了 PDF。")
        except office_convert.OfficeTimeoutError:
            return fail(504, "產生 PDF 逾時：主機可能正在忙。請稍後再試一次。")
        except (RuntimeError, ValueError) as e:
            logger.warning("收文匣：產生 PDF 失敗（%s）", type(e).__name__)
            return fail(400, "產生 PDF 失敗，本文呈現檔可能毀損或有密碼。")
        _audit(request, user, "doc_inbox_download", item, what="pdf")
        return _download(data, f"{item['number']}.pdf", "application/pdf")

    @router.post("/doc-inbox/api/items/{item_id}/draft")
    @guarded
    async def draft(request: Request, item_id: str):
        """把這份來文帶進公文撰擬：回可以直接打開的網址（簽辦意見、復函各一）。"""
        from ..core import upload_owner
        from ..tools.official_doc import incoming
        user = _me(request)
        item, _roles = D.for_user(user, _id(item_id))
        if not _can_draft(user):
            raise FlowError("NOT_ALLOWED", 403)
        r = await asyncio.to_thread(lambda: inc.read([("original.zip", D.original(item))]))
        uid = uuid.uuid4().hex
        upload_owner.record(uid, request)
        await asyncio.to_thread(incoming._save, uid, r)
        base = f"/tools/official-doc/?incoming={uid}&as="
        return _ok({"upload_id": uid, "endorse": base + "endorse", "letter": base + "letter"})

    return router
