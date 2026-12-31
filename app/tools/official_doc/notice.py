"""開會通知單、會勘通知單：填表單就能產生，不用語言模型。內容判斷在 `app/core/official_doc_notice.py`。

表單不留在伺服器；加進收發文登記時，欄位跟著那一筆存著，之後可以打開來改（`/notice?from=<登記編號>`）。
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, Response

from ...core import official_doc_di as di
from ...core import official_doc_notice as nt
from ...core import upload_owner as _uo
from ...core.http_utils import content_disposition
from ...logging_setup import get_logger

logger = get_logger(__name__)
router = APIRouter()

FORMATS = ("pdf", "docx", "odt", "di")


def _parse(raw: Any) -> dict:
    try:
        return nt.parse(raw)
    except nt.NoticeError as e:
        raise HTTPException(400, {"code": e.code, "args": e.args_, "message": str(e)}) from None


def _codes(raw: Any) -> tuple["di._Codes", Any]:
    """畫面挑過的「名稱 → 代碼」＋地址簿查詢。阻塞呼叫。"""
    chosen = raw.get("org_codes") if isinstance(raw, dict) else None
    chosen = dict(list(chosen.items())[:200]) if isinstance(chosen, dict) else {}
    try:
        from ...core import official_doc_sources as ods
        return di._Codes(chosen, ods.exact_org_code if ods.has_address_book() else None), ods.can_exchange
    except Exception as e:  # noqa: BLE001 —— 地址簿讀不到就是沒有代碼
        logger.warning("official-doc：讀地址簿失敗（%s）", type(e).__name__)
        return di._Codes(chosen, None), (lambda _c: True)


def _name(f: dict) -> str:
    return re.sub(r'[\\/:*?"<>|\s]+', " ", f"{nt.KINDS[f['kind']][0]}-{f['subject'][:20]}").strip()


def _office(f: dict, fmt: str) -> tuple[bytes, str]:
    from ...core import official_doc_odt as odt
    return odt.export(nt.to_text(f), fmt, title=f["subject"][:40], draft_mark=False,
                      extras=odt.PageExtras(title_line=nt.title_line(f), page_numbers=True))


async def _body(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise HTTPException(400, "請求內容不是 JSON 物件。")
    return body


@router.get("/notice", response_class=HTMLResponse)
async def notice_page(request: Request):
    from .router import _orgs_info
    return request.app.state.templates.TemplateResponse(request, "official_doc_notice.html", {
        "request": request, "speeds": nt.SPEEDS, "error_templates": {**nt.ERRORS, **di.EXCHANGE_MESSAGES},
        "reasons": di.RECIPIENT_REASONS, "dm_codes": di.DM_CODES,
        "orgs_info": await asyncio.to_thread(_orgs_info, _uo.current_user_id(request)),
        "exts": ",".join(di.EXCHANGE_ATTACH_EXTS), "max_line": nt.MAX_LINE})


@router.post("/notice/preview")
async def notice_preview(request: Request):
    """→ 公文文字與每個受文者能不能電子交換。不產生檔案，邊填邊看用。"""
    body = await _body(request)
    f = _parse(body)

    def _plan() -> list[dict]:
        codes, can = _codes(body)
        return nt.recipients(f, codes, can)

    return {"text": nt.to_text(f), "recipients": await asyncio.to_thread(_plan)}


@router.post("/notice/export")
async def notice_export(request: Request):
    """`format`：pdf / docx / odt / di。"""
    body = await _body(request)
    fmt = str(body.get("format") or "pdf")
    if fmt not in FORMATS:
        raise HTTPException(400, "不支援的格式")
    f = _parse(body)

    def _build() -> tuple[bytes, str]:
        if fmt == "di":
            return nt.build_di(f, _codes(body)[0](f["org"])), di.MEDIA_TYPE
        return _office(f, fmt)

    data, media = await asyncio.to_thread(_build)
    return Response(data, media_type=media, headers={
        "Content-Disposition": content_disposition(f"{_name(f)}.{fmt}"), "Cache-Control": "no-store"})


@router.post("/notice/package")
async def notice_package(request: Request, inputs: str = Form(...), dm_code: str = Form(""),
                         dm_memo: str = Form(""), presentation: bool = Form(False),
                         add_to_register: bool = Form(False), attachments: list[UploadFile] = File(default=[])):
    """通知單的 ZIP 交換包（DI＋SW＋附件）。`inputs` 是表單的 JSON，其餘參數同公文的交換包。"""
    from .router import _exchange_error, read_attachments, register_sent
    try:
        raw = json.loads(inputs)
    except ValueError:
        raise HTTPException(400, "請求內容不是 JSON 物件。") from None
    f = _parse(raw)
    files = await read_attachments(attachments)

    def _build() -> dict:
        codes, can = _codes(raw)
        code = codes(f["org"])
        return di.pack_exchange(
            lambda names, dm: (nt.build_di(f, code, names, dm), []), f["kind"],
            nt.recipients(f, codes, can), base=di.package_base(f["doc_no"]), attachments=files,
            dm_code=dm_code.strip(), dm_memo=dm_memo,
            presentation=_office(f, "pdf")[0] if presentation else None)

    try:
        res = await asyncio.to_thread(_build)
    except di.ExchangeError as e:
        raise _exchange_error(e)
    if not res["valid"]:
        logger.warning("official-doc：通知單的交換包沒通過 DTD 檢查：%s",
                       "; ".join(res["errors"])[:300].replace("\r", " ").replace("\n", " "))
    included = sum(1 for r in res["recipients"] if r["included"])
    from ...core import audit_db, client_ip, sessions as _sess
    audit_db.log_event("official_doc_exchange_package",
                       username=_sess.user_label(getattr(request.state, "user", None)) or "",
                       ip=client_ip.real_client_ip(request), target=f"official-doc:{f['kind']}",
                       details={"recipients": included, "attachments": len(res["files"]), "bytes": res["size"]})
    if add_to_register:
        keep = {k: raw.get(k) for k in (
            "kind", "org", "receiver", "doc_no", "doc_date", "speed", "attachment", "subject", "date", "start",
            "end", "place", "host", "host_title", "contact", "contact_title", "phone", "attendees", "observers",
            "cc", "notes", "signature", "org_codes")}
        await asyncio.to_thread(register_sent, request, res["recipients"], {
            "kind": nt.KINDS[f["kind"]][0], "subject": f["subject"], "doc_no": f["doc_no"],
            "doc_date": f["doc_date"]}, notice=keep)
    return Response(res["zip"], media_type="application/zip", headers={
        "Content-Disposition": content_disposition(f"{_name(f)}-交換包.zip"),
        "X-Jtdt-Exchange-Recipients": str(included), "X-Jtdt-Di-Valid": "1" if res["valid"] else "0"})
