"""pdf-to-office FastAPI router — Sprint 1。

端點：
  POST /tools/pdf-to-office/upload    — 上傳 PDF，回 upload_id
  POST /tools/pdf-to-office/submit    — 啟動轉換 job (output_format / postprocess)
  POST /api/pdf-to-office/convert     — 對外 API：單次 upload + return job_id
"""
from __future__ import annotations

import asyncio
import logging
import re
import uuid
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse

from ...config import settings
from ...core import upload_owner as _uo
from ...core.job_manager import job_manager
from ...core.safe_paths import require_uuid_hex, safe_join

logger = logging.getLogger("app.pdf_to_office")
router = APIRouter()

_UPLOAD_PREFIX = "p2o"


def _pick_preview_pages(n_pages: int) -> list[int]:
    """選擇要預覽的 page index (0-based)。
    v1.9.36：永遠取前 6 頁（user：「轉換後的預覽 改為只顯示最多前 6 頁」）"""
    if n_pages <= 0:
        return []
    return list(range(min(n_pages, 6)))


def _generate_preview_pngs(src_pdf: Path, dst_doc: Path, work_dir: Path,
                            dpi: int = 90) -> dict:
    """產出多頁 PNG：preview_orig_N.png / preview_result_N.png。
    回 {orig_pages, result_pages, page_indices, orig_chars, result_chars}
    其中 orig_chars / result_chars 是 dict[str, int] (str page index → 字數)
    給前端 UI 顯示「擷取 N 字」對照（v1.9.79 加，使用者驗證內容完整度）。"""
    import fitz  # PyMuPDF
    info: dict = {"orig_pages": 0, "result_pages": 0, "page_indices": [],
                  "orig_chars": {}, "result_chars": {}}
    # 1) 取得 orig PDF 頁數，挑要 preview 的 page index
    try:
        d = fitz.open(str(src_pdf))
        n_orig = len(d)
        picks = _pick_preview_pages(n_orig)
        info["page_indices"] = picks
        for pi in picks:
            try:
                pg = d.load_page(pi)
                pix = pg.get_pixmap(dpi=dpi)
                pix.save(str(work_dir / f"preview_orig_{pi+1}.png"))
                # 計算字數（剔空白）
                txt = (pg.get_text() or "").strip()
                info["orig_chars"][str(pi)] = len(txt.replace(" ", "").replace("\n", "").replace("\t", ""))
            except Exception as e:
                logger.debug("orig page %d render failed: %s", pi, e)
        info["orig_pages"] = n_orig
        d.close()
    except Exception as e:
        logger.debug("orig PDF render failed: %s", e)
        return info
    # 2) docx/odt → PDF via soffice → PNG
    #
    # **一律走 office_convert**，不要自己組 soffice 指令。這裡原本自己寫
    # `-env:UserInstallation=file://{profile_dir}` —— Linux 的路徑是 `/` 開頭，
    # 剛好湊成合法的 `file:///…`；**Windows 上是 `file://C:\…`，不合法**，
    # soffice 退回系統帳號的預設設定檔、在服務的工作階段裡卡住，180 秒逾時後
    # 預覽變空白，還留下沒被殺掉的 soffice.bin（2026-09-24 Windows 實機測到：
    # 一頁的 PDF 轉 Word 要 3 分鐘）。issue #5（v1.5.1）修的就是這個，
    # 當時只修了 office_convert 裡的那幾支。
    from ...core import office_convert as _oc
    if not _oc.find_soffice():
        logger.debug("soffice not found, skip result preview")
        return info
    try:
        tmp_pdf_dir = work_dir / "_preview"
        tmp_pdf_dir.mkdir(exist_ok=True)
        rendered_pdf = tmp_pdf_dir / (dst_doc.stem + ".pdf")
        _oc.convert_to_pdf(dst_doc, rendered_pdf, timeout=180)
        if rendered_pdf.exists():
            d2 = fitz.open(str(rendered_pdf))
            n_result = len(d2)
            info["result_pages"] = n_result
            # render result 對應 orig picks 的「同 page index」，但 clamp 在
            # n_result 內
            for pi in picks:
                rpi = min(pi, n_result - 1)
                try:
                    pg2 = d2.load_page(rpi)
                    pix2 = pg2.get_pixmap(dpi=dpi)
                    pix2.save(str(work_dir / f"preview_result_{pi+1}.png"))
                    # 計算結果頁字數
                    txt = (pg2.get_text() or "").strip()
                    info["result_chars"][str(pi)] = len(txt.replace(" ", "").replace("\n", "").replace("\t", ""))
                except Exception as e:
                    logger.debug("result page %d render failed: %s", pi, e)
            d2.close()
            try:
                rendered_pdf.unlink()
                tmp_pdf_dir.rmdir()
            except Exception:
                pass
    except Exception as e:
        logger.debug("result render failed: %s", e)
    return info


def _delivered_ext(result, requested: str) -> tuple[str, str]:
    """回（副檔名, 要附在完成訊息後面的說明）——**用實際交出來的格式命名**。

    引擎可能退回別的格式：jtdt-reform 的 ODT→docx 那一步失敗時改交 ODT。
    照使用者要求的格式命名的話，ODT 的內容配上 `.docx` 的檔名，Word 打開說
    檔案毀損，而畫面上寫的是「完成」（2026-09-24 Windows 實機測到）。
    """
    actual = (getattr(result, "output_format", "") or requested).lower()
    ext = ".odt" if actual == "odt" else ".docx"
    note = ""
    if actual != requested.lower():
        note = "Word 格式轉換沒有成功，改交 ODT 檔（Word 也能開啟）"
    return ext, note


def _src_path(uid: str) -> Path:
    return settings.temp_dir / f"{_UPLOAD_PREFIX}_{uid}_in.pdf"


def _name_path(uid: str) -> Path:
    return settings.temp_dir / f"{_UPLOAD_PREFIX}_{uid}_name.txt"


def _orig_name(uid: str) -> str:
    p = _name_path(uid)
    if p.exists():
        try:
            return p.read_text(encoding="utf-8").strip() or "document.pdf"
        except Exception:
            return "document.pdf"
    return "document.pdf"


@router.get("/", response_class=HTMLResponse)
async def index(request: Request):
    templates = request.app.state.templates
    return templates.TemplateResponse(request, 
        "pdf_to_office.html",
        {"request": request},
    )


@router.get("/preview/{job_id}/{kind}")
@router.get("/preview/{job_id}/{kind}/{page}")
async def preview_png(request: Request, job_id: str, kind: str,
                       page: int | None = None):
    """前後對照 PNG。kind = 'orig' 或 'result'；page = 1-based 頁碼（預設 1）。"""
    if kind not in ("orig", "result"):
        raise HTTPException(400, "kind must be orig or result")
    require_uuid_hex(job_id, "job_id")
    job = job_manager.get(job_id)
    # 只驗 id 格式不夠 —— 預覽圖是原稿與產出的前幾頁渲染，等於別人文件的內容。
    # 與 /api/jobs/* 同一套判斷（非擁有者一律 404，不確認 id 存在）。
    from app.main import _job_access
    if job and not _job_access(job, request):
        job = None
    if not job:
        raise HTTPException(404, "job 不存在")
    if not job.result_path:
        raise HTTPException(404, "結果未就緒")
    work_dir = Path(job.result_path).parent
    # `page` is user-supplied — clamp to a sane positive int and resolve the
    # filename through safe_join so it can never escape work_dir (defence in
    # depth: kind is already allow-listed and p_num is an int).
    p_num = max(1, min(int(page or 1), 100000))
    # 新檔名 preview_{kind}_{N}.png；舊單頁 fallback preview_{kind}.png
    png = safe_join(work_dir, f"preview_{kind}_{p_num}.png")
    if not png.exists():
        legacy = safe_join(work_dir, f"preview_{kind}.png")
        if legacy.exists() and p_num == 1:
            png = legacy
        else:
            raise HTTPException(404, "preview PNG 不存在")
    from fastapi.responses import FileResponse
    return FileResponse(str(png), media_type="image/png")


@router.get("/result/{job_id}")
async def job_result(request: Request, job_id: str):
    """轉換完成後的完整結果（預覽頁碼、引擎與診斷報告）。從「我的作業」按「開啟」回來時用。
    與預覽圖同一套歸屬判斷（非擁有者一律 404，不確認 id 存在）。"""
    import json as _json
    require_uuid_hex(job_id, "job_id")
    job = job_manager.get(job_id)
    from app.main import _job_access
    if job and not _job_access(job, request):
        job = None
    if not job or not job.result_path:
        raise HTTPException(404, "job 不存在")
    p = Path(job.result_path).parent / "result.json"
    if not p.is_file():
        raise HTTPException(404, "結果未就緒")
    return _json.loads(p.read_text(encoding="utf-8"))


@router.get("/report/{job_id}")
async def download_report(request: Request, job_id: str):
    """下載某 job 的 Markdown 改善報告。"""
    require_uuid_hex(job_id, "job_id")
    job = job_manager.get(job_id)
    # 與上面的 preview_png 同一套歸屬判斷。**這裡原本沒驗**（v1.14.6 資安稽核抓到）
    # —— 報告裡有來源檔名、頁數、語言、完整字型清單，等於別人文件的資訊；而它就
    # 排在有驗的那個端點下面，只看程式碼很容易以為兩個都有。
    # 非擁有者一律 404，不確認這個 id 是否存在。
    from app.main import _job_access
    if job and not _job_access(job, request):
        job = None
    if not job:
        raise HTTPException(404, "job 不存在")
    summary = (job.meta or {}).get("summary") or {}
    rep = summary.get("report") or {}
    if not rep:
        raise HTTPException(404, "找不到報告（job 還沒完成或非後處理過）")
    from .postprocess.report import render_markdown_report
    src_filename = (job.meta or {}).get("filename", "")
    md = render_markdown_report(rep, src_filename=src_filename)
    headers = {"content-disposition": f'attachment; filename="pdf-to-office-report-{job_id}.md"'}
    return PlainTextResponse(md, media_type="text/markdown; charset=utf-8", headers=headers)


@router.post("/upload")
async def upload(request: Request, file: UploadFile = File(...)):
    """收 PDF，回 upload_id + 基本資訊。"""
    if not (file.filename or "").lower().endswith(".pdf"):
        raise HTTPException(400, "只支援 PDF 輸入")
    data = await file.read()
    def work():
        if not data:
            raise HTTPException(400, "空檔")
        if data[:4] != b"%PDF":
            raise HTTPException(400, "不是有效的 PDF（缺少 %PDF magic）")
        uid = uuid.uuid4().hex
        _uo.record(uid, request)
        src = _src_path(uid)
        src.write_bytes(data)
        try:
            _name_path(uid).write_text(file.filename or "document.pdf", encoding="utf-8")
        except Exception:
            pass

        # 估算頁數 + 是否掃描檔
        try:
            import fitz
            d = fitz.open(str(src))
            pages = d.page_count
            has_text = any(d.load_page(i).get_text("text").strip() for i in range(min(3, pages)))
            d.close()
        except Exception:
            pages = 0
            has_text = True

        return {
            "upload_id": uid,
            "filename": file.filename,
            "size": len(data),
            "pages": pages,
            "is_scanned_likely": (not has_text) and pages > 0,
        }

    return await asyncio.to_thread(work)


@router.post("/submit")
async def submit(request: Request):
    body = await request.json()
    uid = (body.get("upload_id") or "").strip()
    require_uuid_hex(uid, "upload_id")
    _uo.require(uid, request)
    output_format: Literal["docx", "odt"] = (body.get("output_format") or "docx").lower()
    if output_format not in ("docx", "odt"):
        raise HTTPException(400, "output_format 必須是 docx 或 odt")
    enable_postprocess = bool(body.get("enable_postprocess", False))
    # engine 選擇：v1.9.81 起 pdf2docx-refine 為預設（穩定 / 跨平台 / 結構保留好）；
    # jtdt-reform 為實驗引擎。v1.8.72 ~ v1.9.80 jtdt-reform 為預設。
    engine = (body.get("engine") or "pdf2docx-refine").strip()
    # 舊 alias 給 API 相容
    if engine in ("jtdt-native", "jtreform"):
        engine = "jtdt-reform"
    if engine in ("draw", "draw-import", "libreoffice-draw", "layout", "jt-layout"):
        engine = "jtdt-layout"
    if engine not in ("pdf2docx-refine", "jtdt-reform", "jtdt-layout"):
        engine = "pdf2docx-refine"
    # Per-fixer toggle dict（key 例：enable_font_normalize）— 白名單過濾，不接 unknown
    raw_opts = body.get("fixer_opts") or {}
    _ALLOWED_FIXER_KEYS = {
        "enable_font_normalize", "enable_paragraph_merge", "enable_paragraph_split",
        "enable_heading_detect", "enable_list_detect", "enable_header_footer",
        "enable_image_position_fix", "enable_cjk_typography", "enable_cleanup",
        "enable_fake_table_remove", "enable_table_autofit",
        "enable_table_normalize", "enable_table_cell_repair",
        "enable_table_dedup_cells", "enable_title_split",
        "enable_style_apply",
    }
    fixer_opts = {k: bool(v) for k, v in raw_opts.items() if k in _ALLOWED_FIXER_KEYS}

    src = _src_path(uid)
    if not src.exists():
        raise HTTPException(410, "上傳已過期，請重新上傳")
    orig_name = _orig_name(uid)
    stem = Path(orig_name).stem or "document"

    def run(job):
        from .service import convert_pdf_to_office

        if engine == "jtdt-reform":
            engine_label = "jtdt-reform (Beta)"
        elif engine == "jtdt-layout":
            engine_label = "jtdt-layout 版面重現"
        elif enable_postprocess:
            engine_label = "pdf2docx + jtdt-refine 後處理"
        else:
            engine_label = "pdf2docx"
        job.message = f"PDF 轉換中…（{engine_label}）"
        job.progress = 0.1
        work_dir = settings.temp_dir / f"{_UPLOAD_PREFIX}_{uid}_work"
        work_dir.mkdir(exist_ok=True)
        def _progress(msg: str, frac: float) -> None:
            """引擎回報的階段 / 分段進度 → job（UI 每秒輪詢顯示）。"""
            if job.cancelled:
                return
            job.message = "%s（%s）" % (msg, engine_label)
            job.progress = max(0.1, min(0.95, float(frac)))

        result = convert_pdf_to_office(
            src, work_dir, output_format,
            enable_postprocess=enable_postprocess,
            keep_intermediate=False,
            fixer_opts=fixer_opts,
            engine=engine,
            progress_cb=_progress,
        )
        if not result.ok:
            raise RuntimeError(result.error or "轉換失敗")

        # 使用者按了「停止轉換」→ 丟棄結果、不產 preview、不交付
        if job.cancelled:
            return

        # 結果搬到 stable 名稱 —— 副檔名照**實際交出來的**格式（見 _delivered_ext）
        ext, fallback_note = _delivered_ext(result, output_format)
        dst_name = f"{stem}{ext}"
        dst = work_dir / dst_name
        if result.output_path and result.output_path != dst:
            import shutil
            shutil.move(str(result.output_path), str(dst))

        if job.cancelled:
            return
        job.result_path = dst
        job.result_filename = dst_name

        # 產出前後對照 PNG — 給 UI 比對用。v1.9.15：多頁 preview，
        # ≤ 6 頁全部 / > 6 頁前 2 + 中 2 + 後 2
        preview_info = {}
        try:
            preview_info = _generate_preview_pngs(src, dst, work_dir) or {}
        except Exception as e:
            logger.warning("preview png generation failed: %s", e)

        job.progress = 1.0
        report = result.report or {}
        msg_parts = [f"完成：{dst.stat().st_size // 1024} KB"]
        if fallback_note:
            msg_parts.append(fallback_note)
        if report.get("alignment"):
            mr = report["alignment"]["match_rate"]
            msg_parts.append(f"對齊率 {mr*100:.0f}%")
        if report.get("fixers"):
            for f in report["fixers"]:
                if f.get("fixer") == "paragraph_merge" and f.get("merged"):
                    msg_parts.append(f"合併段落 {f['merged']}")
                if f.get("fixer") == "cleanup":
                    if f.get("removed_empty_paragraphs"):
                        msg_parts.append(f"清空段 {f['removed_empty_paragraphs']}")
        job.message = "、".join(msg_parts)
        job.meta = dict(job.meta or {})
        job.meta["preview"] = preview_info  # {orig_pages, result_pages, page_indices}
        job.meta["summary"] = {
            "engine": result.engine_used,
            "output_format": output_format,
            "postprocess_done": result.postprocess_done,
            "report": report,
        }
        # 診斷報告可能很大：存回資料庫時超過上限會被截掉（巢狀的欄位整個不見）→ 另外整份存一個結果檔，
        # 從「我的作業」按「開啟」回來時讀這份（`/result/{job_id}`）
        try:
            import json as _json
            (work_dir / "result.json").write_text(
                _json.dumps({"preview": preview_info, "summary": job.meta["summary"]}, ensure_ascii=False, default=str),
                encoding="utf-8")
        except (OSError, TypeError, ValueError):
            logger.warning("pdf-to-office 結果檔寫不進去（「開啟」回來會只剩資料庫裡的摘要）", exc_info=True)

    job = job_manager.submit("pdf-to-office", run,
                              meta={"filename": orig_name, "output_format": output_format})
    job.meta["view_url"] = f"/tools/pdf-to-office/?job={job.id}"   # 「我的作業」的「開啟」回到這一頁、接回結果
    return {"job_id": job.id}


# ---- 對外 API：單次 upload + return job_id ----
_API_FORMAT_RE = re.compile(r"^(docx|odt)$", re.IGNORECASE)


@router.post("/convert", include_in_schema=True)
async def api_convert(request: Request,
                      file: UploadFile = File(...),
                      output_format: str = Form("docx"),
                      engine: str = Form("pdf2docx-refine"),
                      enable_postprocess: bool = Form(False)):
    """對外 API：單次上傳 PDF + return job_id。

    engine: "pdf2docx-refine"（預設，穩定）/ "jtdt-reform"（自家版面重組）/
        "jtdt-layout"（版面重現：LibreOffice/OxOffice Draw 匯入 → 頁面錨定文字方塊，
        版面近 1:1 但非流動文字、無真表格）。
    enable_postprocess: 僅 pdf2docx-refine 有效，是否套 jtdt-refine 後處理（25 fixer）。
    """
    if not _API_FORMAT_RE.match(output_format or ""):
        raise HTTPException(400, "output_format 必須是 docx 或 odt")
    # engine 正規化（與 web UI /submit 一致），含舊 alias
    engine = (engine or "pdf2docx-refine").strip()
    if engine in ("jtdt-native", "jtreform"):
        engine = "jtdt-reform"
    if engine in ("draw", "draw-import", "libreoffice-draw", "layout", "jt-layout"):
        engine = "jtdt-layout"
    if engine not in ("pdf2docx-refine", "jtdt-reform", "jtdt-layout"):
        engine = "pdf2docx-refine"
    if not (file.filename or "").lower().endswith(".pdf"):
        raise HTTPException(400, "只支援 PDF 輸入")
    data = await file.read()
    if not data or data[:4] != b"%PDF":
        raise HTTPException(400, "不是有效的 PDF")
    uid = uuid.uuid4().hex
    _uo.record(uid, request)
    src = _src_path(uid)
    src.write_bytes(data)
    _name_path(uid).write_text(file.filename or "document.pdf", encoding="utf-8")
    stem = Path(file.filename or "document.pdf").stem or "document"
    fmt = output_format.lower()

    def run(job):
        from .service import convert_pdf_to_office
        job.message = "轉換中…"
        job.progress = 0.1
        work_dir = settings.temp_dir / f"{_UPLOAD_PREFIX}_{uid}_work"
        work_dir.mkdir(exist_ok=True)
        result = convert_pdf_to_office(
            src, work_dir, fmt,
            enable_postprocess=enable_postprocess,
            engine=engine,
        )
        if not result.ok:
            raise RuntimeError(result.error or "轉換失敗")
        ext, fallback_note = _delivered_ext(result, fmt)
        dst_name = f"{stem}{ext}"
        dst = work_dir / dst_name
        if result.output_path and result.output_path != dst:
            import shutil
            shutil.move(str(result.output_path), str(dst))
        job.result_path = dst
        job.result_filename = dst_name
        # 產出轉換前後對照縮圖（API 也可取用）— 透過
        # GET /tools/pdf-to-office/preview/{job_id}/{orig|result}/{page} 取圖；
        # 頁碼清單放在 job.meta["preview"]["page_indices"]（0-based）。
        try:
            preview_info = _generate_preview_pngs(src, dst, work_dir) or {}
            if job.meta is not None:
                job.meta["preview"] = preview_info
        except Exception as e:
            logger.warning("api preview png generation failed: %s", e)
        job.progress = 1.0
        job.message = fallback_note or "完成"

    job = job_manager.submit("pdf-to-office", run,
                              meta={"filename": file.filename, "output_format": fmt,
                                    "engine": engine})
    return {"job_id": job.id, "download_url": f"/api/jobs/{job.id}/download"}
