"""發文匣的頁面與 API（`/doc-outbox`）。規則在 `app/core/doc_outbox.py`。

* 電子公文交換沒啟用（或沒啟用帳號登入）：頁面說明「尚未啟用」，API 一律 404。
* 每個端點都經過 `doc_outbox.for_user`；看不到的一律 404，不透露有沒有那一件。
* 送核、決行、取號、下載、登記已送出都寫稽核。
"""
from __future__ import annotations

import asyncio
import functools

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response

from ..core import doc_outbox as O
from ..core import doc_outbox_policy as policy
from ..core import integrity
from ..core.approval import people
from ..core.approval.errors import FlowError
from ..core.doc_exchange import precheck, transports
from ..core.http_utils import content_disposition
from ..core import time_sync
from ..core.safe_paths import is_uuid_hex
from ..logging_setup import get_logger

logger = get_logger(__name__)

_NO_STORE = {"Cache-Control": "no-store"}


def _err(e: FlowError) -> JSONResponse:
    return JSONResponse({"ok": False, "code": e.code, "message": O.message(e.code), "detail": e.detail},
                        status_code=e.status, headers=_NO_STORE)


def _ok(data: dict) -> JSONResponse:
    return JSONResponse({"ok": True, **data}, headers=_NO_STORE)


def _me(request: Request) -> dict:
    if not policy.is_enabled():
        raise FlowError("NOT_ENABLED", 404)
    return people.me(request)


def _id(v: str) -> str:
    if not is_uuid_hex(v):
        raise FlowError("NOT_FOUND", 404)
    return v


async def _body(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _audit(request: Request, user: dict, event: str, case: dict, **details) -> None:
    from ..core import audit_db, client_ip
    audit_db.log_event(event, username=user["label"], ip=client_ip.real_client_ip(request),
                       target=case["doc_no"] or case["number"],
                       details={"case_id": case["id"], "unit_id": case["unit_id"], "version": case["version"], **details})


def _integrity_bad(request: Request, case: dict, why: str) -> None:
    from ..core import client_ip, sessions
    integrity.report("發文", case["doc_no"] or case["number"], why, ip=client_ip.real_client_ip(request),
                     username=sessions.user_label(getattr(request.state, "user", None)), case_id=case["id"],
                     unit_id=case["unit_id"])


def _summary(c: dict) -> dict:
    return {k: c[k] for k in ("id", "unit_id", "number", "subject", "org", "receiver", "speed", "state", "doc_no", "doc_date",
                              "applicant_label", "flow_name", "version", "created_at", "updated_at", "submitted_at",
                              "sent_at", "rev")}


def _detail(user: dict, case_id: str) -> dict:
    case, roles = O.for_user(user, case_id)
    state, issues = O.integrity_of(case), []
    try:
        meta, text = O.content(case), O.text_of(case)
    except FlowError as e:                              # 送出的那一版不見了：照樣打得開，才有辦法退回或作廢
        if e.code != "FILE_GONE" or state == "ok":
            raise
        meta, text = {"org_codes": {}, "attachments": []}, ""
    try:
        if state == "ok":
            issues, _pkg = O.check(case, final=case["state"] in ("numbered", "sent"))
    except FlowError as e:                              # 擬稿中的附件被換掉或不見了：內容照樣看得到，才有辦法移除
        if e.code not in ("CONTENT_CHANGED", "FILE_GONE"):
            raise
        state = "changed" if e.code == "CONTENT_CHANGED" else "missing"
    stage = O.engine.stage_status(case)
    version = O.store.get_version(case["id"], case["version"]) if case["version"] else None
    actions = [a for a in O.allowed_actions(user["id"], roles, case) if state == "ok" or a not in O.NEEDS_INTACT]
    out = {**_summary(case), "text": text, "org_codes": meta["org_codes"],
           "attachments": [{k: a[k] for k in ("id", "name", "size")} for a in meta["attachments"]],
           "issues": O.describe(issues), "blocked": state != "ok" or precheck.blocking(issues), "integrity": state,
           "mine": case["applicant_id"] == user["id"],
           "stages": [{"name": s["name"], "rule": s["rule"], "n": s["n"]} for s in (version or {}).get("stages", [])],
           "stage": None if stage is None else {
               **{k: stage[k] for k in ("index", "name", "rule", "need", "approved", "stuck")},
               "voters": [v["label"] for v in stage["voters"]],
               "waiting": [people.uid_label(u) for u in stage["remaining"][:20]]},
           "events": [{k: e[k] for k in ("ts", "actor_label", "action", "version", "stage_idx", "comment")}
                      for e in O.store.events(case["id"])],
           "actions": actions, "source_case": case["source_case"] if case["applicant_id"] == user["id"] else ""}
    if "submit" in actions:
        out["flows"] = [{"id": f["id"], "name": f["name"], "description": f["description"],
                         "stages": [s["name"] for s in f["stages"]]} for f in O.flows_for(user["id"], case["unit_id"])]
    if "number" in actions:
        rule = policy.rule(case["unit_id"])
        out["numbering"] = {"manual": rule["manual"], "keep": case["doc_no"]}
    return {"item": out}


def build_router(templates) -> APIRouter:
    router = APIRouter()

    def guarded(fn):
        @functools.wraps(fn)
        async def wrap(*a, **kw):
            try:
                return await fn(*a, **kw)
            except FlowError as e:
                if e.code in ("CONTENT_CHANGED", "SEAL_UNKNOWN") and kw.get("case_id"):
                    case = O.store.get_case(kw["case_id"])
                    if case:
                        _integrity_bad(kw["request"], case, e.code.lower())
                return _err(e)
        return wrap

    @router.get("/doc-outbox", response_class=HTMLResponse)
    async def page(request: Request):
        user = getattr(request.state, "user", None)
        ready = policy.is_enabled() and bool(user and user.get("user_id"))
        uid = int(user["user_id"]) if ready else 0
        units = await asyncio.to_thread(O.my_units, uid) if ready else []
        access = ready and await asyncio.to_thread(O.has_access, uid)
        t = transports.get()
        return templates.TemplateResponse(request, "doc_outbox.html", {
            "request": request, "ready": ready, "access": access, "units": units,
            "state_labels": O.STATE_LABELS, "action_labels": O.ACTION_LABELS, "issue_templates": precheck.MESSAGES,
            "messages": O.MESSAGES, "default_flow": O.DEFAULT_FLOW_NAME,
            "accept": ",".join(O.precheck.di.EXCHANGE_ATTACH_EXTS), "max_mb": t.max_bytes / 1048576,
            "max_files": t.max_attachments})

    @router.get("/doc-outbox/api/state")
    @guarded
    async def state(request: Request):
        user = _me(request)
        return _ok({"units": await asyncio.to_thread(O.my_units, user["id"]),
                    "todo": await asyncio.to_thread(O.todo_count, user["id"])})

    @router.get("/doc-outbox/api/items")
    @guarded
    async def items(request: Request, view: str = "all", unit: str = "", state: str = "", q: str = "", limit: int = 50,
                    offset: int = 0):
        user = _me(request)
        rows, total = await asyncio.to_thread(
            O.search, user, view=view if view in O.VIEWS else "all", unit_id=unit, state=state, q=q[:100],
            limit=max(1, min(O.PAGE_MAX, limit)), offset=max(0, min(10 ** 9, offset)))
        return _ok({"items": [_summary(r) for r in rows], "total": total})

    @router.post("/doc-outbox/api/items")
    @guarded
    async def create(request: Request):
        """新的一件。帶 `case_id`＝從公文撰擬的案件送過來（只能是自己看得到的案件）。"""
        user, body = _me(request), await _body(request)
        data = {k: body.get(k) for k in ("title", "text", "org_codes")}
        if body.get("case_id"):
            data.update(await asyncio.to_thread(_from_draft, request, str(body["case_id"])))
        elif body.get("blank") is True:
            data["text"] = _blank()
        case = await asyncio.to_thread(O.create, user, str(body.get("unit_id") or ""), data)
        _audit(request, user, "doc_outbox_create", case, source=case["source_case"])
        return _ok(await asyncio.to_thread(_detail, user, case["id"]))

    def _blank() -> str:
        from ..core import official_doc as od
        return od.assemble_letter({"subject": "", "explanation": []}, relation=od.COMPANY_RELATION)

    def _from_draft(request: Request, case_id: str) -> dict:
        from fastapi import HTTPException
        from ..core import official_doc_cases as cases
        from ..tools.official_doc.router import _read_json, _require_case, _result_path
        try:
            _require_case(case_id, request)
            result = _read_json(_result_path(case_id), "這份草稿")
        except HTTPException:
            raise FlowError("NOT_FOUND", 404) from None
        if result.get("mode") != "letter":
            raise FlowError("NOT_LETTER")
        out = {"source_case": case_id, "org_codes": (result.get("inputs") or {}).get("org_codes") or {}}
        out["text"] = cases.latest_text(case_id)[0] or (result.get("draft") or {}).get("text") or ""
        meta = cases.load_meta(case_id) or {}
        out["title"] = str(meta.get("name") or meta.get("title") or precheck.meta_of(out["text"]).get("主旨") or "公文")[:O.MAX_TITLE]
        return out

    @router.get("/doc-outbox/api/items/{case_id}")
    @guarded
    async def detail(request: Request, case_id: str):
        user = _me(request)
        O.for_user(user, _id(case_id))
        out = await asyncio.to_thread(_detail, user, _id(case_id))
        _audit(request, user, "doc_outbox_view", out["item"], state=out["item"]["state"])
        if out["item"]["integrity"] != "ok":
            _integrity_bad(request, out["item"], out["item"]["integrity"])
        return _ok(out)

    @router.put("/doc-outbox/api/items/{case_id}")
    @guarded
    async def edit(request: Request, case_id: str):
        user = _me(request)
        body = await _body(request)
        case = await asyncio.to_thread(O.edit, user, _id(case_id), body)
        _audit(request, user, "doc_outbox_edit", case, fields=[k for k in ("title", "text", "org_codes") if k in body])
        return _ok(await asyncio.to_thread(_detail, user, case_id))

    @router.post("/doc-outbox/api/items/{case_id}/attachments")
    @guarded
    async def attach(request: Request, case_id: str, rev: int = Form(...), files: list[UploadFile] = File(...)):
        user = _me(request)
        O.for_user(user, _id(case_id))
        if len(files) > O.MAX_ATTACH_FILES:
            raise FlowError("TOO_MANY")
        uploads, left = [], O.MAX_ATTACH_BYTES
        for f in files:
            data = await f.read(left + 1)
            left -= len(data)
            if left < 0:
                raise FlowError("FILE_TOO_BIG", 413)
            uploads.append((f.filename or "", data))
        case = await asyncio.to_thread(O.add_attachments, user, case_id, rev, uploads)
        _audit(request, user, "doc_outbox_attach", case, files=[n[:150] for n, _d in uploads][:20], count=len(uploads))
        return _ok(await asyncio.to_thread(_detail, user, case_id))

    @router.delete("/doc-outbox/api/items/{case_id}/attachments/{att_id}")
    @guarded
    async def detach(request: Request, case_id: str, att_id: str, rev: int):
        user = _me(request)
        case = await asyncio.to_thread(O.remove_attachment, user, _id(case_id), rev, _id(att_id))
        _audit(request, user, "doc_outbox_detach", case, attachment=att_id)
        return _ok(await asyncio.to_thread(_detail, user, case_id))

    def _download(data: bytes, name: str, mime: str = "application/octet-stream") -> Response:
        return Response(data, media_type=mime, headers={"Content-Disposition": content_disposition(name),
                                                        "X-Content-Type-Options": "nosniff", **_NO_STORE})

    @router.get("/doc-outbox/api/items/{case_id}/attachments/{att_id}")
    @guarded
    async def attachment(request: Request, case_id: str, att_id: str):
        user = _me(request)
        case, _roles = O.for_user(user, _id(case_id))
        name, data = await asyncio.to_thread(O.attachment, case, _id(att_id))
        _audit(request, user, "doc_outbox_download", case, what="attachment")
        return _download(data, name)

    def _pdf(case: dict, *, draft: bool) -> bytes:
        from ..core import official_doc_odt as odx
        return odx.export(O.text_of(case), "pdf", title=case["subject"], draft_mark=draft,
                          extras=odx.PageExtras(page_numbers=True))[0]

    async def _render(case: dict, *, draft: bool) -> bytes | JSONResponse:
        """本文做成 PDF；沒有 Office 引擎、逾時或失敗時回錯誤的回應。"""
        from ..core import office_convert

        def fail(status: int, text: str) -> JSONResponse:
            return JSONResponse({"ok": False, "code": "PDF_FAILED", "message": text}, status_code=status, headers=_NO_STORE)
        try:
            return await asyncio.to_thread(_pdf, case, draft=draft)
        except office_convert.OfficeUnavailableError:
            return fail(503, "這台伺服器沒有安裝 Office 引擎，產生不了 PDF。")
        except office_convert.OfficeTimeoutError:
            return fail(504, "產生 PDF 逾時：主機可能正在忙。請稍後再試一次。")
        except (RuntimeError, ValueError) as e:
            logger.warning("發文匣：產生 PDF 失敗（%s）", type(e).__name__)
            return fail(400, "產生 PDF 失敗，請檢查本文內容。")

    @router.get("/doc-outbox/api/items/{case_id}/pdf")
    @guarded
    async def pdf(request: Request, case_id: str):
        user = _me(request)
        case, _roles = O.for_user(user, _id(case_id))
        await asyncio.to_thread(O.verify_frozen, case)
        data = await _render(case, draft=case["state"] not in ("numbered", "sent"))
        if isinstance(data, JSONResponse):
            return data
        _audit(request, user, "doc_outbox_download", case, what="pdf")
        return _download(data, f"{case['subject']}.pdf", "application/pdf")

    @router.post("/doc-outbox/api/items/{case_id}/package")
    @guarded
    async def package(request: Request, case_id: str):
        """產生交換包（zip）。`{"presentation": true}` 時放進本文的 PDF。"""
        user, body = _me(request), await _body(request)
        case, _roles = O.for_user(user, _id(case_id))
        policy.confirm_first(request)
        shown = None
        if body.get("presentation") is True and "package" in O.allowed_actions(user["id"], _roles, case):
            shown = await _render(case, draft=False)
            if isinstance(shown, JSONResponse):
                return shown
        case, pkg = await asyncio.to_thread(functools.partial(O.package, user, case_id, presentation=shown,
                                                                  rev=case["rev"] if shown else None))
        _audit(request, user, "doc_outbox_package", case, bytes=pkg.size,
               recipients=sum(1 for r in pkg.recipients if r["included"]))
        return _download(pkg.data, f"{case['doc_no']}.zip", "application/zip")

    def _action(path: str, action: str) -> None:
        @router.post(f"/doc-outbox/api/items/{{case_id}}/{path}", name=f"doc_outbox_{action}")
        @guarded
        async def run(request: Request, case_id: str):
            user = _me(request)
            O.for_user(user, _id(case_id))              # 看不到的一律先回 404，不先問身分
            extra = {}
            if action in ("approve", "number"):
                policy.confirm_first(request)
                extra["clock"] = await asyncio.to_thread(time_sync.status)      # 主機時間當時有沒有同步
            case = await asyncio.to_thread(O.act, user, _id(case_id), action, await _body(request))
            _audit(request, user, f"doc_outbox_{action}", case, state=case["state"], doc_no=case["doc_no"], **extra)
            out = {"item": None}
            if action != "delete":
                try:
                    out = await asyncio.to_thread(_detail, user, case_id)
                except FlowError:                       # 做完這個動作之後就看不到這一件了
                    pass
            return _ok({**out, "todo": await asyncio.to_thread(O.todo_count, user["id"])})

    for path in ("submit", "approve", "return", "reject", "withdraw", "number", "sent", "unsent", "reopen", "void",
                 "comment", "delete"):
        _action(path, path)

    return router
