"""Endpoints for PDF 隱藏內容掃描."""
from __future__ import annotations

import uuid
from pathlib import Path

import fitz
from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse

from ...config import settings
from ...core import pdf_actions
from ...logging_setup import get_logger
from .scan_core import MEDIA, hidden_spans, media_annots, scan_path


router = APIRouter()
logger = get_logger(__name__)



@router.get("/", response_class=HTMLResponse)
async def index(request: Request):
    templates = request.app.state.templates
    return templates.TemplateResponse(request, "pdf_hidden_scan.html", {"request": request})


@router.post("/scan")
async def scan(request: Request, file: UploadFile = File(...)):
    if not (file.filename or "").lower().endswith(".pdf"):
        raise HTTPException(400, "只支援 PDF")
    data = await file.read()
    if not data:
        raise HTTPException(400, "空的檔案")
    # 副檔名只是**名字**，不代表內容。少了這行，內容不是 PDF 時 PyMuPDF 會在
    # 底下丟例外 → 500 Internal Server Error，使用者看到一句看不懂的英文。
    # 同一支工具的 `/api/*` 入口本來就有這個檢查，網頁介面漏了（v1.14.6 補齊）。
    if data[:4] != b"%PDF":
        raise HTTPException(400, "不是有效的 PDF（缺少 %PDF 標頭）")
    uid = uuid.uuid4().hex
    from ...core import upload_owner as _uo
    _uo.record(uid, request)
    src = settings.temp_dir / f"hid_{uid}_in.pdf"
    src.write_bytes(data)
    try:
        (settings.temp_dir / f"hid_{uid}_name.txt").write_text(
            file.filename or "document.pdf", encoding="utf-8")
    except Exception:
        pass
    import asyncio as _asyncio
    findings = await _asyncio.to_thread(_scan_isolated_or_inline, src)
    totals = {k: len(v) for k, v in findings.items()}
    return {"upload_id": uid, "filename": file.filename,
            "findings": findings, "totals": totals}


def _scan_isolated_or_inline(src) -> dict:
    """優先在**獨立行程**裡掃，跑不起來就退回同一個行程。

    這支工具的用途就是「這份檔案可能有問題，幫我看一下」——**輸入最不可信**。
    MuPDF 在 C 層 segfault 會把**整個 uvicorn 行程**帶走（所有進行中的作業與
    網頁一起沒了）；隔離之後只有這一次請求失敗。

    **隔離是防護不是功能** —— 子行程起不來時要能照舊做完，不可以因為它壞掉
    就整支工具不能用。
    """
    from ...core import pdf_isolate
    if not pdf_isolate.available():
        return scan_path(str(src))
    try:
        return pdf_isolate.run_isolated("hidden_scan", {"src": str(src)},
                                        timeout=120.0)
    except pdf_isolate.IsolatedError:
        raise
    except Exception:                       # 隔離機制本身出問題 → 照舊做
        import logging as _lg
        _lg.getLogger(__name__).warning("隔離掃描起不來，退回同一個行程",
                                        exc_info=True)
        return scan_path(str(src))


def _left(doc, strip: set) -> dict[str, list[int]]:
    """這幾類目前還有哪些，一項一個頁碼（0＝不屬於哪一頁）。清除前後各數一次。"""
    out: dict[str, list[int]] = {}
    if "js" in strip:
        out["js"] = [e["page"] for e in pdf_actions.find_js(doc)]
    if "embeds" in strip:
        out["embeds"] = [0] * max(len(pdf_actions.find_files(doc)), len(doc.embfile_names()))
    per_page = {
        "uri": lambda p: sum(k.get("kind") == fitz.LINK_URI for k in p.get_links()),
        "launch": lambda p: sum(k.get("kind") == fitz.LINK_LAUNCH for k in p.get_links()),
        "annots": lambda p: len(list(p.annots() or [])),
        "3d": lambda p: len(media_annots(p)),
        "hidden_text": lambda p: len(hidden_spans(p)),
    }
    for key in strip & set(per_page):
        out[key] = []
        for pno in range(doc.page_count):
            try:
                out[key] += [pno + 1] * per_page[key](doc[pno])
            except Exception:  # noqa: BLE001
                out[key].append(pno + 1)                # 看不出來的當成還有，不可以說已經清乾淨
    return out


def _clean_sync(src, out, strip):
    """Heavy hidden-content cleanup (PyMuPDF), called via asyncio.to_thread.

    回 (清掉幾個, 沒清乾淨的頁)。**數字來自存檔後重新開檔再找一次**，不是動手時自己加的。"""
    doc = fitz.open(str(src))
    removed = {"js": 0, "embeds": 0, "uri": 0, "launch": 0,
               "hidden_text": 0, "annots": 0, "3d": 0, "hidden_images": 0,
               "clipped_images": 0, "cropped_content": 0}
    failed: dict[str, list[int]] = {"clipped_images": [], "cropped_content": []}    # 沒清乾淨的頁；0＝不屬於哪一頁
    checked = strip & {"js", "embeds", "uri", "launch", "hidden_text", "annots", "3d"}
    try:
        before = _left(doc, checked)
        if "hidden_images" in strip:
            # 舊版本裡的圖片由最後的完整重存去掉，這裡只計數
            from ...core import pdf_hidden_images as _hi
            removed["hidden_images"] = (len(_hi.find_old_versions(doc, Path(src).read_bytes()))
                                        + _hi.remove(doc))
        if "clipped_images" in strip:
            from ...core import pdf_clipped_images as _ci
            removed["clipped_images"], failed["clipped_images"] = _ci.remove(doc)
        if "cropped_content" in strip:
            from ...core import pdf_cropped_content as _cc
            removed["cropped_content"], failed["cropped_content"] = _cc.remove(doc)
        for key, act in (("js", pdf_actions.remove_js), ("embeds", pdf_actions.remove_files)):
            if key in strip:
                _try(key, act, doc)
        for pno in range(doc.page_count) if checked - {"js", "embeds"} else []:
            _try(f"page {pno + 1}", _clean_page, doc[pno], strip)
            if "hidden_text" in strip:
                _try(f"text on page {pno + 1}", _clean_text, doc, pno)
        # 原檔有壓縮物件的就照樣壓縮，不然檔案會變大好幾倍
        packed = b"/ObjStm" in src.read_bytes()
        doc.save(str(out), garbage=4, deflate=True, clean=True, use_objstms=int(packed))
    finally:
        doc.close()
    with fitz.open(str(out)) as done:
        after = _left(done, checked)
    for key in checked:
        removed[key] = max(0, len(before[key]) - len(after[key]))
        failed[key] = sorted(set(after[key]))
    return removed, failed


def _try(what: str, act, *args) -> None:
    """一類清不掉不影響其他類：沒清掉的由最後那一次檢查列出來，這裡只留紀錄。"""
    try:
        act(*args)
    except Exception:  # noqa: BLE001
        logger.warning("hidden-content cleanup failed: %s", what, exc_info=True)


def _clean_page(page, strip: set) -> None:
    for link in page.get_links():
        kind = link.get("kind")
        if ("uri" in strip and kind == fitz.LINK_URI) or ("launch" in strip and kind == fitz.LINK_LAUNCH):
            page.delete_link(link)
    if strip & {"annots", "3d"}:
        for a in list(page.annots() or []):
            if "annots" in strip or a.type[1] in MEDIA:
                page.delete_annot(a)


def _clean_text(doc, pno: int) -> None:
    from ...core import pdf_cropped_content as _cc
    boxes = [box for _why, _text, box in hidden_spans(doc[pno], sure=True)]
    if not boxes:
        return
    with _cc.keep_redact_marks(doc, pno) as page:       # 這時不可以還拿著同一頁（重新載入會失敗）
        for box in boxes:
            page.add_redact_annot(fitz.Rect(*box))
        page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE)


@router.post("/clean")
async def clean(request: Request):
    body = await request.json()
    uid = (body.get("upload_id") or "").strip()
    # 歸屬驗證：沒有這道檢查，B 可以改寫 A 的輸出檔 —— 對去識別化 / 隱藏內容
    # 清除這類工具，「被別人改掉輸出」本身就是要害（A 可能拿著被還原的檔案送出）。
    from ...core import safe_paths as _sp, upload_owner as _uo
    _sp.require_uuid_hex(uid, "upload_id")
    _uo.require(uid, request)
    if not uid:
        raise HTTPException(400, "upload_id required")
    src = settings.temp_dir / f"hid_{uid}_in.pdf"
    if not src.exists():
        raise HTTPException(404, "上傳的檔案已經過期，請重新上傳")
    strip = set(body.get("strip") or [])
    # Supported keys: js, embeds, uri, launch, hidden_text, annots, 3d, hidden_images, clipped_images, cropped_content
    out = settings.temp_dir / f"hid_{uid}_out.pdf"
    import asyncio as _asyncio
    removed, failed = await _asyncio.to_thread(_clean_sync, src, out, strip)
    return {
        "ok": not any(failed.values()), "removed": removed, "failed": failed,
        "failed_pages": failed["cropped_content"],          # 舊欄位
        "download_url": f"/tools/pdf-hidden-scan/download/{uid}",
    }


@router.get("/download/{uid}")
async def download(uid: str, request: Request):
    from app.core.safe_paths import require_uuid_hex
    from ...core import upload_owner
    require_uuid_hex(uid, "uid")
    upload_owner.require(uid, request)
    out = settings.temp_dir / f"hid_{uid}_out.pdf"
    if not out.exists():
        raise HTTPException(404, "未產生或已過期")
    stem = "document"
    try:
        n = (settings.temp_dir / f"hid_{uid}_name.txt").read_text(encoding="utf-8").strip()
        if n: stem = Path(n).stem
    except Exception:
        pass
    return FileResponse(str(out), media_type="application/pdf",
                        filename=f"{stem}_cleaned.pdf")


# ---- 對外 API：單次 upload + JSON 回傳掃描結果 ----
@router.post("/api/pdf-hidden-scan", include_in_schema=True)
async def api_pdf_hidden_scan(request: Request, file: UploadFile = File(...),
                              thumbs: bool = Form(False)):
    """單次上傳 PDF，回 JSON 包含所有偵測到的隱藏 / 風險內容。
    thumbs=true：「沒有顯示的圖片」「只露出一部分的圖片」「裁切框外的內容」每一項附縮圖（PNG data URL）。"""
    if not (file.filename or "").lower().endswith(".pdf"):
        raise HTTPException(400, "只支援 PDF")
    data = await file.read()
    if not data or data[:4] != b"%PDF":
        raise HTTPException(400, "不是有效的 PDF")
    uid = uuid.uuid4().hex
    from ...core import upload_owner as _uo
    _uo.record(uid, request)
    src = settings.temp_dir / f"hid_{uid}_in.pdf"
    src.write_bytes(data)
    import asyncio as _asyncio
    # 對外 API 走同一條隔離路徑 —— **兩個入口要一致**，
    # 不然「網頁安全、API 不安全」這種差別不會有人發現。
    findings = await _asyncio.to_thread(_scan_isolated_or_inline, src)
    if not thumbs:
        for key in ("hidden_images", "clipped_images", "cropped_content"):
            for row in findings.get(key, []):
                row.pop("thumb", None)
    totals = {k: len(v) for k, v in findings.items()}
    return {"filename": file.filename, "findings": findings, "totals": totals}
