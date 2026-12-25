"""收到的電子公文：上傳交換系統下載的那一包 → 看內容、檢查附件、列印、接著擬簽辦意見或復函。

內容的判斷全部在 `app/core/official_doc_incoming.py`；這裡只管上傳、歸屬與下載。
上傳的檔案是暫存檔（照一般上傳的保留期清掉），**不是收文登記**。
"""
from __future__ import annotations

import asyncio
import io
import json
import time
import uuid
import zipfile
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, Response

from ...config import settings
from ...core import atomic_json
from ...core import official_doc as od
from ...core import official_doc_incoming as inc
from ...core import upload_owner as _uo
from ...core import zip_guard
from ...core.llm_settings import llm_settings
from ...core.http_utils import content_disposition
from ...core.safe_paths import require_uuid_hex
from ...logging_setup import get_logger

logger = get_logger(__name__)
router = APIRouter()

ACCEPT = ".zip,.di,.xml,.sw,.dm,.pdf,.odt,.ods,.odp,.doc,.docx,.xls,.xlsx,.ppt,.pptx,.txt,.csv," \
         ".jpg,.jpeg,.png,.gif,.tif,.tiff"


def _meta(uid: str) -> Path:
    return settings.temp_dir / f"odin_{uid}.json"


def _pack(uid: str) -> Path:
    return settings.temp_dir / f"odin_{uid}.zip"


def _public(uid: str, r: dict) -> dict:
    return {"upload_id": uid, "fields": {k: v for k, v in r["fields"].items() if k != "title_line"},
            "text": r["text"], "has_presentation": bool(r["presentation"]),
            "attachments": [dict(a, index=i) for i, a in enumerate(r["attachments"])],
            "notes": [dict(n, message=inc.NOTES[n["code"]].format(*n["args"])) for n in r["notes"]]}


def _save(uid: str, r: dict) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for i, (_name, data) in enumerate(r["files"]):
            z.writestr(str(i), data)                     # 存編號，不拿外來檔名當路徑
    _pack(uid).write_bytes(buf.getvalue())
    atomic_json.write_json(_meta(uid), {
        **{k: r[k] for k in ("fields", "text", "attachments", "notes", "presentation", "digest")},
        "names": [n for n, _d in r["files"]], "at": time.time()})


def _load(upload_id: str) -> dict:
    """**呼叫端先驗過編號與歸屬**（每個端點第一行）。"""
    try:
        return json.loads(_meta(upload_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise HTTPException(410, "這份公文已經過期，請重新上傳。") from None


def _content(uid: str, meta: dict, name: str) -> bytes:
    try:
        with zipfile.ZipFile(_pack(uid)) as z:
            zip_guard.check(z)
            return z.read(str(meta["names"].index(name)))
    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
        raise HTTPException(410, "這份公文已經過期，請重新上傳。") from None


@router.get("/incoming", response_class=HTMLResponse)
async def incoming_page(request: Request):
    return request.app.state.templates.TemplateResponse(request, "official_doc_incoming.html", {
        "request": request, "accept": ACCEPT, "note_templates": dict(inc.NOTES),
        "error_templates": dict(inc.ERRORS), "max_mb": inc.MAX_TOTAL // 1048576,
        "can_draft": llm_settings.is_enabled()})


@router.post("/incoming/read")
async def incoming_read(request: Request, files: list[UploadFile] = File(...)):
    """整包 zip，或 .di 與附件一起選取。回 `{upload_id, fields, text, attachments, notes, has_presentation}`。"""
    if len(files) > inc.MAX_FILES:
        e = inc.IncomingError("too_many", inc.MAX_FILES)
        raise HTTPException(400, {"code": e.code, "args": e.params, "message": str(e)})
    uploads, left = [], inc.MAX_TOTAL
    for f in files:
        data = await f.read(left + 1)
        left -= len(data)
        if left < 0:
            raise HTTPException(413, f"檔案合計超過 {inc.MAX_TOTAL // 1048576} MB。")
        uploads.append((f.filename or "", data))
    uid = uuid.uuid4().hex
    try:
        r = await asyncio.to_thread(inc.read, uploads)
    except inc.IncomingError as e:
        raise HTTPException(400, {"code": e.code, "args": e.params, "message": str(e)})
    _uo.record(uid, request)
    await asyncio.to_thread(_save, uid, r)
    return _public(uid, r)


@router.get("/incoming/{upload_id}/pdf")
async def incoming_pdf(upload_id: str, request: Request, marks: bool = True):
    """可以列印的 PDF。`marks=false` 時不加頁碼、騎縫標識與「電子公文交換戳記」。

    有本文呈現檔（發文機關排好的版面）時用它，沒有才照公文內容重新排版。"""
    from ...core import office_convert
    from ...core import official_doc_odt as odt
    _uo.require(require_uuid_hex(upload_id, "upload_id"), request)
    meta = await asyncio.to_thread(_load, upload_id)
    f = meta["fields"]

    def _build() -> bytes:
        if meta["presentation"]:
            pdf = _content(upload_id, meta, meta["presentation"])
        else:
            pdf, _mt = odt.export(meta["text"], "pdf", title=f["subject"][:40], draft_mark=False,
                                  extras=odt.PageExtras(title_line=f["title_line"]))
        if not marks:
            return pdf
        now = time.strftime("%Y/%m/%d %H:%M")
        return inc.printable(pdf, meta["digest"],
                             stamp_lines=["　".join(x for x in (f["org"], f["doc_no"]) if x),
                                          f"列印時間：{now}"])

    try:
        data = await asyncio.to_thread(_build)
    except office_convert.OfficeUnavailableError:
        raise HTTPException(503, "這台伺服器沒有安裝 Office 引擎，產生不了 PDF。") from None
    except office_convert.OfficeTimeoutError as e:    # 沒有本文呈現檔、照內容重排時才會走引擎
        raise HTTPException(504, "產生 PDF 逾時：主機可能正在忙。請稍後再試一次。") from e
    except (RuntimeError, ValueError) as e:          # 本文呈現檔壞掉、有密碼
        logger.warning("official-doc：來文列印失敗（%s）", type(e).__name__)
        raise HTTPException(400, "產生 PDF 失敗，本文呈現檔可能毀損或有密碼。") from None
    name = (f["doc_no"] or f["subject"][:30] or "來文") + ".pdf"
    return Response(data, media_type="application/pdf", headers={
        "Content-Disposition": content_disposition(name), "Cache-Control": "no-store"})


@router.get("/incoming/{upload_id}/attachment/{index}")
async def incoming_attachment(upload_id: str, index: int, request: Request):
    """一個附件。一律當成下載（不在站內開啟別人寄來的檔案）。"""
    _uo.require(require_uuid_hex(upload_id, "upload_id"), request)
    meta = await asyncio.to_thread(_load, upload_id)
    rows = meta["attachments"]
    if not 0 <= index < len(rows) or rows[index]["status"] == "missing":
        raise HTTPException(404, "找不到這個附件。")
    name = rows[index]["name"]
    data = await asyncio.to_thread(_content, upload_id, meta, name)
    return Response(data, media_type="application/octet-stream", headers={
        "Content-Disposition": content_disposition(name), "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff"})


def prefill(meta: dict, mode: str) -> dict:
    """來文 → 公文撰擬表單的內容。只搬來文寫的東西；要怎麼回覆由承辦人自己寫。"""
    f = meta["fields"]
    if mode == "endorse":
        return {"source": meta["text"][:od.MAX_SOURCE_CHARS], "outline": False, "length": "normal"}
    ref = "".join(x for x in (f["date"], f["doc_no"]) if x)
    line = f"復{f['org']}{ref}{f['kind']}。來文主旨：{f['subject']}"
    out = {"narrative": line[:od.MAX_NARRATIVE_CHARS], "org": f["receiver"], "receiver": f["org"],
           "length": "normal"}
    if f["org"] and f["org_code"]:
        out["org_codes"] = {f["org"]: f["org_code"]}
    if "、" in out["org"] or out["org"].startswith("如"):      # 「如正副本行文單位」不是機關名稱
        out["org"] = ""
    if "公司" in out["org"]:
        out["issuer"] = "company"
    return out


@router.get("/incoming/{upload_id}/prefill")
async def incoming_prefill(upload_id: str, request: Request):
    _uo.require(require_uuid_hex(upload_id, "upload_id"), request)
    meta = await asyncio.to_thread(_load, upload_id)
    mode = "letter" if request.query_params.get("as") == "letter" else "endorse"
    return {"mode": mode, "inputs": prefill(meta, mode)}


@router.post("/incoming/{upload_id}/register")
async def incoming_register(upload_id: str, request: Request):
    """這份來文加進收發文登記（辦理期限選填）。內容取自讀到的公文，不收畫面送來的。"""
    from ...core import official_doc_register as reg
    _uo.require(require_uuid_hex(upload_id, "upload_id"), request)
    try:
        body = await request.json()
    except ValueError:
        body = {}
    body = body if isinstance(body, dict) else {}
    f = (await asyncio.to_thread(_load, upload_id))["fields"]
    try:
        e = await asyncio.to_thread(reg.add, _uo.current_user_id(request), "in", {
            "kind": f["kind"], "subject": f["subject"] or f["kind"], "org": f["org"], "doc_no": f["doc_no"],
            "due_date": body.get("due_date"), "note": body.get("note"),
            "track": body.get("track", True)})
    except reg.RegisterError as err:
        raise HTTPException(400, str(err)) from None
    return {"id": e["id"]}
