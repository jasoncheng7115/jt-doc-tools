"""送件前檢核 — Endpoints.

主要 endpoint:
  GET  /                          → 上傳頁
  GET  /cases                     → 案件清單頁
  GET  /case/{case_id}            → 案件詳情頁
  POST /upload                    → 建 case 並上傳一批檔
  POST /run/{case_id}             → 觸發新版本檢核（背景跑）
  GET  /status/{job_id}           → SSE 進度
  GET  /result/{case_id}/{ver}    → JSON 結果
  GET  /file/{case_id}/{file_id}  → 取個別檔（預覽用）
"""
from __future__ import annotations

import asyncio as _asyncio
import hashlib
import json
import re
import time
import uuid
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse

from ...config import settings
from ...core import job_manager as _jm
from ...core import upload_owner as _uo
from ...core.safe_paths import is_uuid_hex
from . import case_manager as _cm
from .checks import l1_rules as _l1
from .checks import consistency as _consistency
from .checks import l2_ocr as _l2
from .checks import l3_llm as _l3
from .checks import l4_vision as _l4
from .checks import important as _important
from . import override as _override
from . import chaining as _chaining
from . import self_entities as _self_ents


def _set_layer_status(job, layer: str, status: str, extra: str = "") -> None:
    """更新 job.meta.layers 給前端 LED 燈號用。"""
    layers = (job.meta or {}).setdefault("layers", {
        "L1": "pending", "L2": "pending", "L3": "pending", "L4": "pending",
    })
    layers[layer] = status
    if extra:
        layers[layer + "_extra"] = extra

router = APIRouter()


# ─── Page renders ────────────────────────────────────────────────────────


@router.get("/", response_class=HTMLResponse)
async def page_root(request: Request) -> HTMLResponse:
    """上傳頁 — 拖檔 + ground truth 引導。"""
    templates = request.app.state.templates
    return templates.TemplateResponse(request, "sc_upload.html",
                                       {"request": request, "title": "送件前檢核"})


@router.get("/cases", response_class=HTMLResponse)
async def page_case_list(request: Request, q: str = "", status: str = "") -> HTMLResponse:
    """案件清單頁 — 支援 ?q=主角 / ?status=draft|done|... 篩選。"""
    templates = request.app.state.templates
    user = getattr(request.state, "user", None) if hasattr(request, "state") else None
    owner_uid = (user or {}).get("user_id") if isinstance(user, dict) else None
    is_admin = _is_admin(user)
    is_auditor = _is_auditor(user)
    # 稽核員 / admin 可看包含已刪除的案件
    cases = _cm.list_cases(owner_uid=owner_uid, admin=is_admin, auditor=is_auditor,
                            include_deleted=(is_admin or is_auditor), limit=200)
    # filter
    q = (q or "").strip().lower()
    if q:
        def _matches(c):
            me = c.get("main_entity") or {}
            blob = " ".join(filter(None, [
                c.get("case_id", ""),
                str(me.get("name", "")),
                str(me.get("identifier", "")),
            ])).lower()
            return q in blob
        cases = [c for c in cases if _matches(c)]
    if status:
        cases = [c for c in cases if c.get("status") == status]
    return templates.TemplateResponse(request, "sc_case_list.html",
                                       {"request": request, "title": "案件清單",
                                        "cases": cases, "q": q, "status_filter": status})


@router.get("/self-entities", response_class=HTMLResponse)
async def page_self_entities(request: Request) -> HTMLResponse:
    """我方資料管理頁 — 預先登錄自家公司 / 子公司 / 客戶常用資訊。"""
    templates = request.app.state.templates
    user = getattr(request.state, "user", None) if hasattr(request, "state") else None
    user_key = _self_ents._user_key(user)
    entities = _self_ents.load_entities(user_key)
    return templates.TemplateResponse(request, "sc_self_entities.html",
                                       {"request": request, "title": "我方資料管理",
                                        "entities": entities})


@router.get("/api/self-entities")
async def api_list_self_entities(request: Request):
    user = getattr(request.state, "user", None) if hasattr(request, "state") else None
    user_key = _self_ents._user_key(user)
    return {"entities": _self_ents.load_entities(user_key)}


@router.post("/api/self-entities")
async def api_create_self_entity(request: Request,
                                  name: str = Form(...),
                                  tax_id: str = Form(""),
                                  address: str = Form(""),
                                  aliases: str = Form(""),
                                  type: str = Form("company"),
                                  note: str = Form("")):
    if not name.strip():
        raise HTTPException(400, "name 必填")
    user = getattr(request.state, "user", None) if hasattr(request, "state") else None
    user_key = _self_ents._user_key(user)
    aliases_list = [a.strip() for a in aliases.split(",") if a.strip()] if aliases else []
    try:
        e = _self_ents.add_entity(user_key, {
            "name": name, "tax_id": tax_id, "address": address,
            "aliases": aliases_list, "type": type, "note": note,
        })
    except ValueError as ex:
        raise HTTPException(400, str(ex))
    return {"ok": True, "entity": e}


@router.put("/api/self-entities/{entity_id}")
async def api_update_self_entity(entity_id: str, request: Request,
                                   name: str = Form(...),
                                   tax_id: str = Form(""),
                                   address: str = Form(""),
                                   aliases: str = Form(""),
                                   type: str = Form("company"),
                                   note: str = Form("")):
    user = getattr(request.state, "user", None) if hasattr(request, "state") else None
    user_key = _self_ents._user_key(user)
    aliases_list = [a.strip() for a in aliases.split(",") if a.strip()] if aliases else []
    ok = _self_ents.update_entity(user_key, entity_id, {
        "name": name, "tax_id": tax_id, "address": address,
        "aliases": aliases_list, "type": type, "note": note,
    })
    if not ok:
        raise HTTPException(404, "entity not found")
    return {"ok": True}


@router.delete("/api/self-entities/{entity_id}")
async def api_delete_self_entity(entity_id: str, request: Request):
    user = getattr(request.state, "user", None) if hasattr(request, "state") else None
    user_key = _self_ents._user_key(user)
    ok = _self_ents.delete_entity(user_key, entity_id)
    if not ok:
        raise HTTPException(404, "entity not found")
    return {"ok": True}


@router.get("/admin-stats", response_class=HTMLResponse)
async def page_admin_stats(request: Request, days: int = 30) -> HTMLResponse:
    """Admin 儀表板 — 跨案件 stats（admin 限定）。

    **判斷寫成 fail-closed**：原本是 `if not _is_admin(user) and user is not None`
    —— 認不出身分（`request.state.user` 是 None）時檢查會被整個跳過。目前不會發生
    （啟用認證後中介層一定會設好 user 才進得到 `/tools/`），但那是「靠別的地方
    剛好有做」在撐，中介層一改就破。改成直接問「有沒有啟用認證」：啟用了就一定
    要是 admin，沒啟用（單機模式）才放行。
    """
    from app.core import auth_settings as _as
    user = getattr(request.state, "user", None) if hasattr(request, "state") else None
    if _as.is_enabled() and not _is_admin(user):
        raise HTTPException(403, "僅 admin 可看此頁")
    from . import stats as _stats
    s = _stats.gather_stats(days=max(1, min(days, 365)))
    templates = request.app.state.templates
    return templates.TemplateResponse(request, "sc_admin_stats.html",
                                       {"request": request, "title": "送件檢核儀表板",
                                        "stats": s, "days": days})


@router.get("/case/{case_id}", response_class=HTMLResponse)
async def page_case_detail(case_id: str, request: Request) -> HTMLResponse:
    """案件詳情頁。"""
    templates = request.app.state.templates
    if not _cm.CASE_ID_RE.match(case_id):
        raise HTTPException(404, "case 不存在")
    case = _cm.load_case(case_id)
    if not case:
        raise HTTPException(404, "case 不存在")
    _check_case_acl(case, request)

    # 中斷偵測：若 case 標 running 但 job 已不在（service 重啟 / job 丟失）
    # 自動標為 error 讓 user 可以重新檢核而不卡住
    if case.get("status") == "running" and case.get("current_job_id"):
        jid = case["current_job_id"]
        job = _jm.job_manager.get(jid)
        if job is None:
            # job 完全不存在 → 服務重啟導致 in-memory job 丟失
            case["status"] = "error"
            case["current_job_id"] = None
            case["error_reason"] = "背景工作中斷（可能因服務重啟）— 請按「重新檢核」重跑"
            _cm.save_case(case)
        elif job.status == "error":
            case["status"] = "error"
            case["current_job_id"] = None
            case["error_reason"] = job.error or "未知錯誤"
            _cm.save_case(case)
        elif job.status == "done":
            # job 完成但 case status 沒更新（race）→ 同步
            case["status"] = "done"
            case["current_job_id"] = None
            _cm.save_case(case)
        # else status='running' or 'pending' → 繼續顯示進行中
    versions_with_reports = []
    for v in case.get("versions", []):
        rep = _cm.load_version_report(case_id, v)
        versions_with_reports.append({"version": v, "report": rep})
    return templates.TemplateResponse(request, "sc_case_detail.html",
                                       {"request": request,
                                        "title": f"案件 {case_id[:8]}",
                                        "case": case,
                                        "versions_with_reports": versions_with_reports})


# ─── API: upload + run ───────────────────────────────────────────────────


@router.post("/upload")
async def upload_files(
    request: Request,
    files: list[UploadFile] = File(...),
    case_id: Optional[str] = Form(None),
    case_name: Optional[str] = Form(None),
    main_entity_name: Optional[str] = Form(None),
    main_entity_identifier: Optional[str] = Form(None),
    counterparty_name: Optional[str] = Form(None),
    case_number: Optional[str] = Form(None),
    deadline: Optional[str] = Form(None),
):
    """建 case（若 case_id=None）+ 上傳多檔 + 設 ground truth。

    回 {"case_id": "...", "files": [...]}.
    """
    return await _ingest(request, files, case_id=case_id, case_name=case_name,
                         main_entity_name=main_entity_name, main_entity_identifier=main_entity_identifier,
                         counterparty_name=counterparty_name, case_number=case_number, deadline=deadline)


async def _ingest(request: Request, files: list, *, case_id=None, case_name=None, main_entity_name=None,
                  main_entity_identifier=None, counterparty_name=None, case_number=None,
                  deadline=None) -> dict:
    """建 / 取案件、寫檔、設 ground truth —— 網頁的上傳與對外 API 共用。"""
    if not files:
        raise HTTPException(400, "請至少上傳一個檔案")
    if len(files) > 50:
        raise HTTPException(400, "單次上傳上限 50 檔")

    # 建 / 取 case
    user = getattr(request.state, "user", None) if hasattr(request, "state") else None
    owner_uid = (user or {}).get("user_id") if isinstance(user, dict) else None
    if case_id:
        if not _cm.CASE_ID_RE.match(case_id):
            raise HTTPException(400, "invalid case_id")
        case = _cm.load_case(case_id)
        if not case:
            raise HTTPException(404, "case 不存在")
        _check_case_acl(case, request, write=True)
    else:
        case = _cm.create_case(owner_uid=owner_uid)
        # 同時把 case 寫進 upload_owner 為 owner record（讓 /file/ ACL 過得去）
        _uo.record(case["case_id"], request)

    # 案件名稱（top-level）
    if case_name:
        case["name"] = case_name.strip()

    # 設 ground truth (overwrite)
    gt = case.setdefault("ground_truth", {})
    if main_entity_name:
        gt["main_entity"] = {
            "name": main_entity_name.strip(),
            "type": None,           # 後續 L3 LLM 自動推估
            "identifier": (main_entity_identifier or "").strip() or None,
            "aliases": [],
        }
    if counterparty_name:
        gt["counterparty"] = {"name": counterparty_name.strip(), "type": None}
    if case_number:
        gt["case_number"] = case_number.strip()
    if deadline:
        gt["deadline"] = deadline.strip()

    # 寫檔 + 計 hash
    case_files_dir = _cm.case_dir(case["case_id"]) / "files"
    case_files_dir.mkdir(parents=True, exist_ok=True)
    total_size = 0
    saved = []
    for up in files:
        raw = await up.read()
        size = len(raw)
        total_size += size
        if total_size > 200 * 1024 * 1024:
            raise HTTPException(400, "本批次累計超過 200 MB 上限")
        file_id = uuid.uuid4().hex
        sha256 = hashlib.sha256(raw).hexdigest()
        suffix = Path(up.filename or "").suffix.lower()
        accepted = (".pdf", ".docx", ".doc",
                    ".xlsx", ".xls", ".pptx", ".ppt", ".odt", ".ods", ".odp",
                    ".jpg", ".jpeg", ".png", ".tiff", ".tif")
        if suffix not in accepted:
            raise HTTPException(400, f"不支援的檔案類型：{up.filename}")
        store_suffix = suffix
        # .doc (Word 97-2003) 不是 zip → 轉 .docx 才能解析
        if suffix == ".doc":
            tmp = case_files_dir / f"{file_id}.doc"
            tmp.write_bytes(raw)
            target = case_files_dir / f"{file_id}.docx"
            try:
                from app.core import office_convert as _oc
                await _oc.convert_to_docx_async(tmp, target, timeout=90.0)
                tmp.unlink(missing_ok=True)
                store_suffix = ".docx"
            except Exception as e:
                tmp.unlink(missing_ok=True)
                raise HTTPException(400,
                    f"無法處理 .doc 檔（{up.filename}）— {str(e)[:120]}。"
                    "請在 Word 內另存為 .docx 後再上傳。")
        # Excel / PowerPoint / OpenDocument → 一律轉 PDF 處理（簡化 pipeline，
        # 也讓 L3/L4 OCR + L6 vision 能對 Excel/PPT 內容運作）
        elif suffix in (".xlsx", ".xls", ".pptx", ".ppt", ".odt", ".ods", ".odp"):
            tmp = case_files_dir / f"{file_id}{suffix}"
            tmp.write_bytes(raw)
            target = case_files_dir / f"{file_id}.pdf"
            try:
                from app.core import office_convert as _oc
                await _oc.convert_to_pdf_async(tmp, target, timeout=120.0)
                tmp.unlink(missing_ok=True)
                store_suffix = ".pdf"
            except Exception as e:
                tmp.unlink(missing_ok=True)
                raise HTTPException(400,
                    f"無法轉檔 {suffix}（{up.filename}）— {str(e)[:120]}。"
                    "請確認 LibreOffice / OxOffice 已安裝。")
        else:
            save_path = case_files_dir / f"{file_id}{suffix}"
            save_path.write_bytes(raw)
        _cm.add_file_to_case(case, file_id,
                             original_name=up.filename or file_id,
                             size=size, sha256=sha256,
                             mime=up.content_type or "")
        saved.append({"file_id": file_id, "name": up.filename, "size": size,
                      "auto_converted": (store_suffix != suffix)})

    return {"case_id": case["case_id"], "files": saved}


@router.post("/run/{case_id}")
async def run_check(case_id: str, request: Request):
    """觸發新版本檢核 — 背景跑 L1 (Sprint 1 範圍)，將來會疊加 L2/L3。"""
    if not _cm.CASE_ID_RE.match(case_id):
        raise HTTPException(400, "invalid case_id")
    case = _cm.load_case(case_id)
    if not case:
        raise HTTPException(404, "case 不存在")
    _check_case_acl(case, request, write=True)
    if not case.get("files"):
        raise HTTPException(400, "case 內沒有檔案，請先上傳")
    job, version = _start_run(case)
    return {"job_id": job.id, "case_id": case_id, "version": version}


def _start_run(case: dict, *, allow_llm: bool = True):
    """開一個新版本、背景跑檢核；回 (作業, 版本)。`allow_llm=False` 時 L5 / L6 不呼叫 LLM（MCP 一律如此）。"""
    case_id = case["case_id"]
    version = _cm.new_version(case)
    case["status"] = "running"
    _cm.save_case(case)

    def _run(job: "_jm.Job") -> None:
        try:
            report = _build_report_l1(case, version, job, allow_llm=allow_llm)
            _cm.save_version_report(case_id, version, report)
            # update case status
            cur = _cm.load_case(case_id)
            if cur:
                cur["status"] = "done"
                cur["current_job_id"] = None  # 清掉進行中標記
                _cm.save_case(cur)
            job.message = "完成"
            # 保留 layers 給前端顯示終結狀態，並補 summary
            existing = job.meta or {}
            existing.update({"case_id": case_id, "version": version,
                              "summary": report.get("summary")})
            job.meta = existing
        except Exception as e:
            job.error = str(e)
            cur = _cm.load_case(case_id)
            if cur:
                cur["status"] = "error"
                cur["current_job_id"] = None
                _cm.save_case(cur)
            raise

    job = _jm.job_manager.submit("submission-check", _run,
                                  meta={"case_id": case_id, "version": version})
    # 「我的作業」要有路徑回到結果。這支工具的產出不是一個檔案而是**案件底下的
    # 一份報告**，所以沒有 `result_path` —— 少了這一行的話，那一列會顯示「完成」
    # 卻既沒有下載也沒有開啟，使用者得自己想到要回工具裡翻案件。
    #
    # 案件頁本來就按 case_id 定址、自己會輪詢進度、也有 ACL，
    # 所以直接指過去就好，**不需要做 `?job=` 還原**。
    job.meta["view_url"] = f"/tools/submission-check/case/{case_id}"
    # 把 job_id 寫進 case 讓詳情頁能 poll 進度
    case["current_job_id"] = job.id
    case["current_job_started"] = time.time()
    _cm.save_case(case)
    return job, version


@router.post("/api/submission-check", include_in_schema=True)
async def api_submission_check(
    request: Request,
    files: list[UploadFile] = File(...),
    case_name: Optional[str] = Form(None),
    main_entity_name: Optional[str] = Form(None),
    main_entity_identifier: Optional[str] = Form(None),
    counterparty_name: Optional[str] = Form(None),
    case_number: Optional[str] = Form(None),
    deadline: Optional[str] = Form(None),
    allow_llm: str = Form("true"),
):
    """對外 API：一次建案件、上傳、開始檢核，回 `job_id`。

    跟網頁同一套流程（案件會出現在工具頁的案件清單）；作業做完後
    `GET /api/jobs/{job_id}` 的 `meta.result_url` 是報告（JSON）。
    `allow_llm=false` 時不跑 LLM 那兩層（L5 文字、L6 視覺），結果裡標成略過。
    """
    info = await _ingest(request, files, case_name=case_name, main_entity_name=main_entity_name,
                         main_entity_identifier=main_entity_identifier, counterparty_name=counterparty_name,
                         case_number=case_number, deadline=deadline)
    case = _cm.load_case(info["case_id"])
    use_llm = str(allow_llm).strip().lower() not in ("0", "false", "off", "no")
    job, version = _start_run(case, allow_llm=use_llm)
    result_url = f"/tools/submission-check/result/{case['case_id']}/{version}"
    job.meta["result_url"] = result_url
    return {"job_id": job.id, "case_id": case["case_id"], "version": version, "result_url": result_url,
            "case_url": f"/tools/submission-check/case/{case['case_id']}"}


@router.get("/result/{case_id}/{version}")
async def get_result(case_id: str, version: str, request: Request):
    if not _cm.CASE_ID_RE.match(case_id):
        raise HTTPException(400, "invalid case_id")
    case = _cm.load_case(case_id)
    if not case:
        raise HTTPException(404, "case 不存在")
    _check_case_acl(case, request)
    rep = _cm.load_version_report(case_id, version)
    if not rep:
        raise HTTPException(404, "報告未產生")
    return rep


@router.delete("/case/{case_id}")
async def delete_case(case_id: str, request: Request):
    """軟刪除案件 — owner 或 admin 可刪。稽核員仍可從清單看到（標已刪除）。"""
    if not _cm.CASE_ID_RE.match(case_id):
        raise HTTPException(400, "invalid case_id")
    case = _cm.load_case(case_id)
    if not case:
        raise HTTPException(404, "case 不存在")
    # 刪除是寫入動作 —— 走共用 ACL（稽核員唯讀、無主案件僅 admin）。
    # 不要在這裡另寫一套：原本的那一套就是因為與共用邏輯分開，而漏掉無主案件。
    _check_case_acl(case, request, write=True)
    user = getattr(request.state, "user", None) if hasattr(request, "state") else None
    by_user = (user or {}).get("username") if isinstance(user, dict) else "anonymous"
    _cm.soft_delete_case(case_id, by_user=by_user)
    return {"ok": True, "case_id": case_id}


@router.post("/override/{case_id}")
async def post_override(case_id: str, request: Request,
                          finding_key: str = Form(...),
                          verdict: str = Form(...),
                          reason: str = Form("")):
    """加 / 更新 override 註解。"""
    if not _cm.CASE_ID_RE.match(case_id):
        raise HTTPException(400, "invalid case_id")
    case = _cm.load_case(case_id)
    if not case:
        raise HTTPException(404, "case 不存在")
    _check_case_acl(case, request, write=True)
    user = getattr(request.state, "user", None) if hasattr(request, "state") else None
    by_user = (user or {}).get("username") if isinstance(user, dict) else None
    try:
        o = _override.add_override(case_id, finding_key, verdict, reason, by_user)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "override": o}


@router.delete("/override/{case_id}/{finding_key}")
async def delete_override(case_id: str, finding_key: str, request: Request):
    if not _cm.CASE_ID_RE.match(case_id):
        raise HTTPException(400, "invalid case_id")
    case = _cm.load_case(case_id)
    if not case:
        raise HTTPException(404, "case 不存在")
    _check_case_acl(case, request, write=True)
    ok = _override.remove_override(case_id, finding_key)
    return {"ok": ok}


@router.get("/page-preview/{case_id}/{file_id}/{page}")
async def get_page_preview(case_id: str, file_id: str, page: int, request: Request):
    """渲染指定 PDF 頁面為 PNG 預覽圖（供 finding 預覽 modal 用）。"""
    def _work():
        # 這裡算的是預覽圖（純 CPU）。直接跑在事件迴圈上會讓**全站**
        # 在這段時間都不回應 —— 頁數多或 DPI 高時特別明顯。包成閉包
        # 丟到執行緒之後，慢的只有按下去的那個人自己。
        if not _cm.CASE_ID_RE.match(case_id):
            raise HTTPException(400, "invalid case_id")
        if not re.match(r"^[a-f0-9]{32}$", file_id):
            raise HTTPException(400, "invalid file_id")
        if page < 1 or page > 5000:
            raise HTTPException(400, "page out of range")
        case = _cm.load_case(case_id)
        if not case:
            raise HTTPException(404, "case 不存在")
        _check_case_acl(case, request)
        fdir = _cm.case_dir(case_id) / "files"
        matches = list(fdir.glob(f"{file_id}.*"))
        if not matches:
            raise HTTPException(404, "檔案不存在")
        path = matches[0]
        suffix = path.suffix.lower()
        try:
            if suffix == ".pdf":
                import fitz
                doc = fitz.open(str(path))
                try:
                    if page > doc.page_count:
                        raise HTTPException(404, f"page {page} 超過 PDF 總頁數 {doc.page_count}")
                    pix = doc[page - 1].get_pixmap(matrix=fitz.Matrix(150 / 72, 150 / 72))
                    png = pix.tobytes("png")
                finally:
                    doc.close()
            elif suffix in (".jpg", ".jpeg", ".png", ".tif", ".tiff"):
                png = path.read_bytes()
            else:
                raise HTTPException(400, "此檔案類型不支援頁面預覽")
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(500, f"渲染失敗：{e}")
        from fastapi.responses import Response
        return Response(content=png, media_type="image/png")

    return await _asyncio.to_thread(_work)


@router.get("/file/{case_id}/{file_id}")
async def get_file(case_id: str, file_id: str, request: Request):
    """取個別檔 — for 前端跳頁預覽。"""
    if not _cm.CASE_ID_RE.match(case_id):
        raise HTTPException(400, "invalid case_id")
    case = _cm.load_case(case_id)
    if not case:
        raise HTTPException(404, "case 不存在")
    _check_case_acl(case, request)
    fdir = _cm.case_dir(case_id) / "files"
    matches = list(fdir.glob(f"{file_id}.*"))
    if not matches:
        raise HTTPException(404, "檔案不存在")
    return FileResponse(matches[0])


# ─── 內部 helpers ──────────────────────────────────────────────────────


def _uid_of(user) -> Optional[int]:
    if not isinstance(user, dict):
        return None
    try:
        v = user.get("user_id")
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _is_admin(user) -> bool:
    """User 是否 admin。

    **不要**改回讀 `user.get("effective_tools")` / `user.get("role")` ——
    `sessions.lookup()` 回的字典兩個鍵都沒有，那樣寫永遠是 False：admin 會被當
    成一般使用者（看不到別人的案件、儀表板也進不去），而且從外面看起來跟「沒
    權限」一模一樣，極難察覺。唯一的事實來源是 `permissions`。
    """
    uid = _uid_of(user)
    if not uid:
        return False
    try:
        from app.core import permissions as _perm
        return _perm.effective_tools(uid) == "ALL"
    except Exception:  # noqa: BLE001 — 判不出來就當不是 admin（fail-closed）
        return False


def _is_auditor(user) -> bool:
    """User 是否稽核員。

    原本 import 的 `app.core.perm` **不存在**（正確的是 `permissions`），例外被
    吃掉之後永遠回 False —— 稽核員完全看不到案件。
    """
    uid = _uid_of(user)
    if not uid:
        return False
    try:
        from app.core import permissions as _perm
        return bool(_perm.is_auditor(uid))
    except Exception:  # noqa: BLE001
        return False


def _audit_privileged_access(case: dict, user, request: Request) -> None:
    """管理員 / 稽核員打開**別人的**案件：寫一筆 `admin_file_override`（v1.16.80）。

    案件裡是證件影本與財力證明，「誰在什麼時候看了誰的案件」要查得到 —— 原本這一套
    自己寫的 ACL 直接放行、不留紀錄，跟上傳檔案與作業結果那條共用路徑不一致。
    走同一個 `admin_override_allowed`：同一人同一案件 5 分鐘內只記一筆。
    """
    me = _uid_of(user)
    owner = case.get("owner_uid")
    if me is None or owner == me:
        return
    from app.core import upload_owner as _uo
    _uo.admin_override_allowed(me, f"submission-check:{case.get('case_id', '')}",
                               owner_id=owner, request=request)


def _check_case_acl(case: dict, request: Request, write: bool = False) -> None:
    """Case 級 ACL。

    | 身分 | 讀 | 寫（上傳 / 執行 / 覆寫 / 刪除） |
    |---|---|---|
    | 未啟用認證 | 可 | 可 |
    | admin | 可 | 可 |
    | 稽核員 | 可（含別人的） | **不可**（唯讀） |
    | 案件建立者 | 可 | 可 |
    | 其他登入者 | 不可 | 不可 |

    **無主案件（`owner_uid` 為 None）只有 admin 能碰。** 原本寫成「有 owner 才
    比對」，於是 owner 是 None 時任何登入者都能讀寫刪。無主案件真的會出現：
    先在未啟用認證時建立、之後才開認證；或舊版建立的案件。清單頁用的是嚴格
    比對所以看不到，但知道 case_id 就能直接開 —— 案件裡放的是證件影本與財力
    證明，這個洞的後果不是小事。
    """
    user = getattr(request.state, "user", None) if hasattr(request, "state") else None
    if not user:
        return  # auth OFF：單人模式
    if _is_admin(user):
        _audit_privileged_access(case, user, request)
        return
    if _is_auditor(user):
        if write:
            raise HTTPException(403, "稽核員為唯讀，無法變更案件")
        _audit_privileged_access(case, user, request)
        return
    # 非擁有者一律回**與「案件不存在」完全相同**的 404。
    #
    # 原本回 403「您沒有權限存取此案件」—— 那與 404「case 不存在」是可區分的兩種
    # 回應，等於提供一個查詢介面：拿任意 case_id 打過來，403 就代表「這個案件存在，
    # 只是不是你的」。案件編號本身就是一種資訊（客戶有沒有在這裡送過件）。
    #
    # 稽核員的唯讀限制不走這裡（見上面）—— 他本來就讀得到，回 403 不會洩漏任何
    # 他還不知道的事。
    owner_uid = case.get("owner_uid")
    if owner_uid is None or owner_uid != _uid_of(user):
        if owner_uid is not None and _uid_of(user) is not None:
            from app.core import access_audit
            access_audit.mark_denied(request, "not_owner",
                                     resource=f"submission-check:{case.get('case_id', '')}",
                                     owner_id=owner_uid)
        raise HTTPException(404, "case 不存在")


def _build_report_l1(case: dict, version: str, job: "_jm.Job", allow_llm: bool = True) -> dict:
    """跑 L1 規則檢查 + 文字層身分一致性彙總成 report.

    Sprint 1：L1 only
    Sprint 2：+ 文字層實體抽取 + 跨檔身分一致性
    """
    case_id = case["case_id"]
    fdir = _cm.case_dir(case_id) / "files"
    files = case.get("files", [])
    n = len(files)

    findings_per_file: dict[str, list[dict]] = {}
    per_file_entities: dict[str, dict] = {}
    per_file_text: dict[str, str] = {}     # 抽出的所有文字（給 amount/date/attachment 用）
    per_file_amounts: dict[str, list] = {}
    per_file_dates: dict[str, list] = {}
    ocr_total_elapsed = 0.0
    ocr_files_processed = 0
    vision_calls = 0

    # 初始化 6 層燈號狀態
    job.meta = job.meta or {}
    job.meta["layers"] = {
        "L1": "running",   # 規則
        "L2": "pending",   # 文字抽取
        "L3": "pending",   # 全頁 OCR
        "L4": "pending",   # 嵌入圖 OCR
        "L5": "pending",   # LLM 文字
        "L6": "pending",   # LLM 視覺
    }

    embed_image_total = 0
    for i, f in enumerate(files):
        job.progress = (i + 0.1) / max(n, 1) * 0.45
        job.message = f"檢查中：{f.get('name', '?')} ({i+1}/{n})"
        # 一旦進入第一檔，標 L2/L3/L4 為 running（並行進行同檔三件事）
        if i == 0:
            _set_layer_status(job, "L2", "running")
            _set_layer_status(job, "L3", "running")
            _set_layer_status(job, "L4", "running")
        file_id = f["file_id"]
        matches = list(fdir.glob(f"{file_id}.*"))
        if not matches:
            findings_per_file[file_id] = [{
                "layer": "L1", "severity": "fail",
                "category": "missing-file",
                "title": "檔案不存在於儲存區",
                "detail": "可能已被清掉或路徑錯亂。",
                "page": None, "evidence": {},
            }]
            continue
        path = matches[0]
        # L1 規則
        findings = _l1.scan_file(path, mime_hint=f.get("mime", ""))
        # 文字層實體 + 抽 text（給 important checks 用）
        try:
            suffix = path.suffix.lower()
            if suffix == ".pdf":
                text_layer = _consistency._extract_pdf_text(path)
            elif suffix in (".docx", ".doc"):
                text_layer = _consistency._extract_docx_text(path)
            else:
                text_layer = ""
            if text_layer:
                per_file_text[file_id] = text_layer
                per_file_amounts[file_id] = _important.extract_amounts(text_layer)
                per_file_dates[file_id] = _important.extract_dates(text_layer)
            ents = _consistency.extract_entities_from_text(text_layer) if text_layer else {}
            if ents:
                per_file_entities[file_id] = ents
        except Exception:
            pass
        # L2 OCR — 對掃描 PDF / 圖片補抽
        try:
            ocr_res = _l2.ocr_file(path)
            ocr_total_elapsed += ocr_res.get("elapsed", 0.0)
            if ocr_res.get("ran"):
                ocr_files_processed += 1
                # 把 OCR 文字餵回 entity extraction
                ocr_text = ocr_res.get("text", "")
                if ocr_text:
                    # 把 OCR 文字 merge 進 per_file_text 給 important checks
                    per_file_text[file_id] = (per_file_text.get(file_id, "") + "\n" + ocr_text).strip()
                    # 抽 amount / date 補進
                    extra_amts = _important.extract_amounts(ocr_text)
                    if extra_amts:
                        per_file_amounts.setdefault(file_id, [])
                        for v in extra_amts:
                            if v not in per_file_amounts[file_id]:
                                per_file_amounts[file_id].append(v)
                    extra_dates = _important.extract_dates(ocr_text)
                    if extra_dates:
                        per_file_dates.setdefault(file_id, [])
                        for d in extra_dates:
                            if d not in per_file_dates[file_id]:
                                per_file_dates[file_id].append(d)
                    extra_ents = _consistency.extract_entities_from_text(ocr_text)
                    if extra_ents:
                        # merge 進該檔的 entities (相加)
                        existing = per_file_entities.get(file_id, {})
                        for kind, counter in extra_ents.items():
                            tgt = existing.setdefault(kind, type(counter)())
                            tgt.update(counter)
                        per_file_entities[file_id] = existing
            # L3 (full-page OCR) findings (truncated / skipped 等資訊)
            findings.extend(_l2.make_findings(file_id, ocr_res, file_name=f.get("name", "")))
        except Exception:
            pass

        # L4: 嵌入圖片 OCR — 即使 PDF 有完整文字層，圖片內字 (章/印/截圖證書) 也要抽
        try:
            if path.suffix.lower() == ".pdf" and _l2.is_tesseract_available():
                img_text, n_imgs = _l2.extract_and_ocr_pdf_images(path)
                if n_imgs > 0:
                    embed_image_total += n_imgs
                    if img_text.strip():
                        per_file_text[file_id] = (per_file_text.get(file_id, "") + "\n" + img_text).strip()
                        # entity 補抽
                        extra_ents = _consistency.extract_entities_from_text(img_text)
                        if extra_ents:
                            existing = per_file_entities.get(file_id, {})
                            for kind, counter in extra_ents.items():
                                tgt = existing.setdefault(kind, type(counter)())
                                tgt.update(counter)
                            per_file_entities[file_id] = existing
                        # amount / date 補抽
                        extra_amts = _important.extract_amounts(img_text)
                        if extra_amts:
                            per_file_amounts.setdefault(file_id, [])
                            for v in extra_amts:
                                if v not in per_file_amounts[file_id]:
                                    per_file_amounts[file_id].append(v)
                        extra_dates = _important.extract_dates(img_text)
                        if extra_dates:
                            per_file_dates.setdefault(file_id, [])
                            for d in extra_dates:
                                if d not in per_file_dates[file_id]:
                                    per_file_dates[file_id].append(d)
        except Exception:
            pass

        findings_per_file[file_id] = findings

    # L1 / L2 / L3 / L4 都跑完
    n_l1_findings = sum(len(fds) for fds in findings_per_file.values())
    _set_layer_status(job, "L1", "done", f"{len(files)} 檔結構掃完")
    # L2 文字抽取一定跑（從 PDF / DOCX 文字層）
    text_extracted = sum(1 for v in per_file_text.values() if v)
    _set_layer_status(job, "L2", "done", f"{text_extracted} 檔抽出文字")
    # L3 全頁 OCR（掃描檔）
    if not _l2.is_tesseract_available():
        _set_layer_status(job, "L3", "skipped", "tesseract 未安裝")
        _set_layer_status(job, "L4", "skipped", "tesseract 未安裝")
    else:
        active_langs = _l2.get_active_ocr_langs() or "eng"
        if ocr_files_processed > 0:
            _set_layer_status(job, "L3", "done", f"{ocr_files_processed} 檔全頁 OCR ({active_langs})")
        else:
            _set_layer_status(job, "L3", "skipped", "無掃描檔需要全頁 OCR")
        # L4 嵌入圖 OCR
        if embed_image_total > 0:
            _set_layer_status(job, "L4", "done", f"{embed_image_total} 張圖 OCR ({active_langs})")
        else:
            _set_layer_status(job, "L4", "skipped", "PDF 內無嵌入圖片")

    job.progress = 0.55
    job.message = "跨檔身分一致性分析中..."

    # 跨檔 hash 重複
    cross_findings = _l1.cross_file_duplicate_hash(files)

    # 跨檔實體聚合
    aggregated = _consistency.aggregate_across_files(per_file_entities)

    # L5: LLM 文字 — 變體合併
    l3_used = False
    _llm_model_name = ""
    # 指定的另一台 LLM 伺服器不見了 / 位址不合格時，L5 / L6 要講出是**設定的問題** ——
    # 不可以安靜地顯示「LLM 未設定」，更不可以改送全站那一台（`make_client` 會丟例外）。
    _llm_server_error = None
    try:
        from app.core.llm_settings import llm_settings as _ls
        _llm_model_name = _ls.get_model_for("submission-check")
        if _ls.is_enabled():
            _llm_server_error = _ls.server_problem("submission-check")
    except Exception:
        pass
    use_llm_text = allow_llm and _l3.llm_available()
    if use_llm_text:
        _set_layer_status(job, "L5", "running")
        try:
            job.progress = 0.60
            job.message = f"L5 LLM 文字 ({_llm_model_name})：變體合併中..."
            company_values = [e["value"] for e in aggregated.get("company", [])]
            if len(company_values) >= 2:
                groups = _l3.merge_entity_variants(company_values)
                aggregated = _l3.apply_variant_groups_to_aggregated(aggregated, groups)
                l3_used = True
        except Exception:
            pass

    # 一致性 findings — 帶入 user 的我方資料以排除自家公司誤標
    self_ents_list = []
    try:
        owner_uid = case.get("owner_uid")
        user_key = str(owner_uid) if owner_uid is not None else "anonymous"
        self_ents_list = _self_ents.load_entities(user_key)
    except Exception:
        pass
    consistency_findings = _consistency.detect_consistency_findings(
        aggregated, ground_truth=case.get("ground_truth"), files_meta=files,
        self_entities=self_ents_list,
    )
    cross_findings.extend(consistency_findings)

    # E 類重要檢查項：金額一致 + 日期合理 + 附件清單
    try:
        cross_findings.extend(_important.detect_amount_inconsistency(per_file_amounts, files))
    except Exception:
        pass
    try:
        deadline_str = (case.get("ground_truth") or {}).get("deadline") or ""
        cross_findings.extend(_important.detect_expired_dates(per_file_dates, files, deadline_str))
    except Exception:
        pass
    try:
        cross_findings.extend(_important.detect_attachment_count_mismatch(per_file_text, files))
    except Exception:
        pass

    # L5: LLM 文字 — 修改範本痕跡推論
    l3_residue_count = 0
    if use_llm_text:
        try:
            job.progress = 0.70
            job.message = f"L5 LLM 文字 ({_llm_model_name})：範本痕跡推論中..."
            file_summaries = []
            for f in files:
                # 取該檔的文字（PDF 文字層或 OCR）— 若 per_file_entities 有就找對應；否則重抽前 500 字
                fid = f["file_id"]
                matches = list(fdir.glob(f"{fid}.*"))
                if not matches:
                    continue
                snippet = ""
                try:
                    suffix = matches[0].suffix.lower()
                    if suffix == ".pdf":
                        import fitz
                        doc = fitz.open(str(matches[0]))
                        try:
                            snippet = (doc[0].get_text() if doc.page_count > 0 else "")[:500]
                        finally:
                            doc.close()
                    elif suffix in (".docx",):
                        snippet = _consistency._extract_docx_text(matches[0])[:500]
                except Exception:
                    pass
                if snippet:
                    file_summaries.append({"file_id": fid, "name": f.get("name", "?"),
                                            "snippet": snippet})
            gt_main = ((case.get("ground_truth") or {}).get("main_entity") or {}).get("name") or ""
            l3_findings = _l3.detect_template_residue(file_summaries, ground_truth_main=gt_main)
            # 把 _for_file 的 finding 塞進該檔 findings_per_file
            for fnd in l3_findings:
                tgt = fnd.pop("_for_file", None)
                if tgt and tgt in findings_per_file:
                    findings_per_file[tgt].append(fnd)
                else:
                    cross_findings.append(fnd)
                l3_residue_count += 1
            l3_used = True
        except Exception:
            pass

    if l3_used:
        _set_layer_status(job, "L5", "done", "LLM 文字分析完成")
    elif not allow_llm:
        _set_layer_status(job, "L5", "skipped", "這次不使用 LLM")
    elif _llm_server_error:
        _set_layer_status(job, "L5", "error", _llm_server_error)
    else:
        _set_layer_status(job, "L5", "skipped", "LLM 未設定")

    # L6: LLM 視覺 — 對每檔渲染後送 vision LLM
    l4_used = False
    # 重新處理 findings_per_file 中由 L4 vision 加的 findings 標記為 layer="L6"
    if allow_llm and _l4.vision_available():
        _set_layer_status(job, "L6", "running")
        try:
            gt_main = ((case.get("ground_truth") or {}).get("main_entity") or {}).get("name") or ""
            gt_cp = ((case.get("ground_truth") or {}).get("counterparty") or {}).get("name") or ""
            for i, f in enumerate(files):
                fid = f["file_id"]
                fpaths = list(fdir.glob(f"{fid}.*"))
                if not fpaths:
                    continue
                job.progress = 0.78 + (i + 1) / max(n, 1) * 0.18
                job.message = f"L6 LLM 視覺 ({_llm_model_name})：分析 {f.get('name', '?')} ({i+1}/{n})..."
                try:
                    v_findings = _l4.vision_check_file(fpaths[0], gt_main, gt_cp)
                    # 將 layer 從 L4 改成 L6 (與 6 層架構對齊)
                    for fnd in v_findings:
                        fnd["layer"] = "L6"
                    if v_findings:
                        findings_per_file.setdefault(fid, []).extend(v_findings)
                    vision_calls += 1
                except Exception:
                    pass
            l4_used = True
            _set_layer_status(job, "L6", "done", f"{vision_calls} 檔視覺分析")
        except Exception:
            _set_layer_status(job, "L6", "error", "vision 階段異常")
    elif not allow_llm:
        _set_layer_status(job, "L6", "skipped", "這次不使用 LLM")
    else:
        try:
            from app.core.llm_settings import llm_settings
            if not llm_settings.is_enabled():
                _set_layer_status(job, "L6", "skipped", "LLM 未設定")
            elif _llm_server_error:
                _set_layer_status(job, "L6", "error", _llm_server_error)
            else:
                _set_layer_status(job, "L6", "skipped", "目前 LLM 模型非 vision")
        except Exception:
            _set_layer_status(job, "L6", "skipped", "LLM 未設定")

    # 套 user override 註解 + chaining 提示
    fresh_case = _cm.load_case(case_id) or case

    def _enrich(fds):
        fds = _override.apply_overrides_to_findings(fresh_case, fds)
        for fd in fds:
            fd["chaining"] = _chaining.chaining_for(fd.get("category", ""))
            fd["finding_key"] = _override._make_finding_key(fd)
        return fds

    findings_per_file = {fid: _enrich(fds) for fid, fds in findings_per_file.items()}
    cross_findings = _enrich(cross_findings)
    n_overrides_applied = sum(
        1 for fds in findings_per_file.values()
        for fd in fds if fd.get("_override")
    ) + sum(1 for fd in cross_findings if fd.get("_override"))

    # summary
    n_fail = sum(1 for f in files
                 for fd in findings_per_file.get(f["file_id"], [])
                 if fd["severity"] == "fail")
    n_warn = sum(1 for f in files
                 for fd in findings_per_file.get(f["file_id"], [])
                 if fd["severity"] == "warn")
    n_info = sum(1 for f in files
                 for fd in findings_per_file.get(f["file_id"], [])
                 if fd["severity"] == "info")
    n_fail += sum(1 for fd in cross_findings if fd["severity"] == "fail")
    n_warn += sum(1 for fd in cross_findings if fd["severity"] == "warn")
    n_info += sum(1 for fd in cross_findings if fd["severity"] == "info")

    # 簡易就緒度分 — 0 fail = 100, 每 fail -10, 每 warn -3
    score = max(0, 100 - n_fail * 10 - n_warn * 3)

    return {
        "case_id": case_id,
        "version": version,
        "generated_at": time.time(),
        "summary": {
            "files_count": n,
            "score": score,
            "fail": n_fail, "warn": n_warn, "info": n_info,
            "overrides_applied": n_overrides_applied,
            "layers": (job.meta or {}).get("layers", {}),
        },
        "findings_per_file": findings_per_file,
        "cross_findings": cross_findings,
    }
