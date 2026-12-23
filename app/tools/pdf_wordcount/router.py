"""Endpoints for PDF 字數統計."""
from __future__ import annotations

import asyncio
import csv
import io
import re
import unicodedata
import uuid
from collections import Counter
from pathlib import Path

import fitz
from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response

from ...config import settings
from ...core.http_utils import content_disposition

import logging
_log = logging.getLogger(__name__)


router = APIRouter()

_CJK_RE = re.compile(r"[㐀-䶿一-鿿豈-﫿]")
_EN_WORD_RE = re.compile(r"[A-Za-z][A-Za-z'-]*")
_NUM_RE = re.compile(r"\d+(?:\.\d+)?")
_SENT_SPLIT_RE = re.compile(r"[。！？!?\.]+\s*|[\r\n]{2,}")
_PARA_SPLIT_RE = re.compile(r"\n\s*\n+")

# A small English stopword list — intentionally minimal so we don't pull NLTK.
_EN_STOPWORDS = {
    "the", "a", "an", "and", "or", "but", "if", "then", "of", "to", "in",
    "on", "at", "for", "with", "by", "from", "as", "is", "are", "was",
    "were", "be", "been", "being", "have", "has", "had", "do", "does",
    "did", "will", "would", "could", "should", "may", "might", "shall",
    "can", "this", "that", "these", "those", "it", "its", "i", "you",
    "he", "she", "we", "they", "them", "his", "her", "our", "their",
    "not", "no", "so", "than", "such", "into", "out", "up", "down", "off",
    "over", "under", "about", "above", "below", "between", "through",
    "all", "any", "some", "more", "most", "other", "same", "than", "too",
}


def _classify_chars(text: str) -> dict:
    """Count chars by category: cjk, en_letter, digit, punct, whitespace, other."""
    cjk = en = digit = punct = ws = other = 0
    for ch in text:
        if not ch:
            continue
        if _CJK_RE.match(ch):
            cjk += 1
        elif ch.isspace():
            ws += 1
        elif ch.isdigit():
            digit += 1
        elif ch.isalpha():
            en += 1
        else:
            cat = unicodedata.category(ch)
            if cat.startswith("P") or cat.startswith("S"):
                punct += 1
            else:
                other += 1
    return {
        "cjk": cjk, "en_letter": en, "digit": digit,
        "punct": punct, "whitespace": ws, "other": other,
    }


def _count_text(text: str) -> dict:
    """Word/sentence/paragraph counts for one chunk of text."""
    chars = _classify_chars(text)
    en_words = _EN_WORD_RE.findall(text)
    numbers = _NUM_RE.findall(text)
    paragraphs = [p for p in _PARA_SPLIT_RE.split(text) if p.strip()]
    # rough sentence count — split on CJK end-marks AND ASCII end-marks
    sentences = [s for s in _SENT_SPLIT_RE.split(text) if s.strip()]
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return {
        "chars": chars,
        "char_total": sum(chars.values()),
        "char_no_ws": sum(chars.values()) - chars["whitespace"],
        "cjk_chars": chars["cjk"],
        "en_words": len(en_words),
        "numbers": len(numbers),
        "word_total": chars["cjk"] + len(en_words),
        "paragraphs": len(paragraphs),
        "sentences": len(sentences),
        "lines": len(lines),
    }


def _top_freq(text: str, top: int = 20) -> dict:
    """Top N for: CJK single chars, CJK bigrams, English words (stopwords filtered)."""
    cjk_chars = _CJK_RE.findall(text)
    cjk_counter = Counter(cjk_chars)

    # bigrams: walk through text and keep only consecutive CJK pairs
    bigrams: list[str] = []
    last_was_cjk = False
    last_ch = ""
    for ch in text:
        is_cjk = bool(_CJK_RE.match(ch))
        if is_cjk and last_was_cjk:
            bigrams.append(last_ch + ch)
        last_was_cjk = is_cjk
        last_ch = ch
    bigram_counter = Counter(bigrams)

    en_words = [w.lower() for w in _EN_WORD_RE.findall(text)
                if w.lower() not in _EN_STOPWORDS and len(w) >= 2]
    en_counter = Counter(en_words)

    return {
        "cjk_chars":   [{"term": t, "count": c} for t, c in cjk_counter.most_common(top)],
        "cjk_bigrams": [{"term": t, "count": c} for t, c in bigram_counter.most_common(top)],
        "en_words":    [{"term": t, "count": c} for t, c in en_counter.most_common(top)],
    }


def _reading_minutes(cjk_chars: int, en_words: int) -> float:
    """Estimate reading time in minutes. CJK 300/min, English 200/min."""
    return round(cjk_chars / 300 + en_words / 200, 1)


#: 辦公文件：**先轉成 PDF 再統計**（使用者要求納入）。這樣頁數 / 每頁字數
#: 都是「真的印出來會長那樣」的數字，而且直接沿用既有的 PDF 統計路徑；
#: 直接讀 XML 雖然快，但拿不到頁數，段落與換行也跟排版後不一樣。
_OFFICE_EXTS = (".doc", ".docx", ".odt", ".xls", ".xlsx", ".ods",
                ".ppt", ".pptx", ".odp")
_SUPPORTED_EXTS = (".pdf", ".txt", ".md", ".csv", ".log", ".rtf",
                    ".html", ".htm", ".xml", ".json") + _OFFICE_EXTS


def _is_supported(filename: str) -> bool:
    return (filename or "").lower().endswith(_SUPPORTED_EXTS)


def _office_to_pdf_bytes(data: bytes, filename: str) -> bytes:
    """把辦公文件轉成 PDF 再回位元組。轉不出來就給看得懂的 400。"""
    import tempfile
    from pathlib import Path as _P

    from app.core import office_convert

    suffix = _P(filename).suffix or ".docx"
    with tempfile.TemporaryDirectory() as td:
        src = _P(td) / f"src{suffix}"
        src.write_bytes(data)
        dst = _P(td) / "out.pdf"
        try:
            office_convert.convert_to_pdf(src, dst, timeout=180.0)
        except Exception:      # noqa: BLE001 - 轉檔失敗的原因對使用者沒意義
            raise HTTPException(
                400, "這份辦公文件轉不成 PDF（檔案可能毀損，或伺服器缺 Office 引擎）")
        # **判準是「有沒有拿到可用檔案」不是回傳碼** —— soffice 會一邊印警告
        # 一邊正常轉完，也可能回 0 卻沒產出（這條記過很多次）。
        if not dst.exists() or dst.stat().st_size == 0:
            raise HTTPException(
                400, "這份辦公文件轉不成 PDF（檔案可能毀損，或伺服器缺 Office 引擎）")
        return dst.read_bytes()


def _analyze_doc(data: bytes, filename: str = "document.pdf") -> dict:
    """通用文件分析：PDF 走 PyMuPDF，辦公文件先轉 PDF，純文字直接 decode。
    回統計 dict 跟 _analyze_pdf 同 schema。
    """
    if not data:
        raise HTTPException(400, "檔案是空的")
    name = (filename or "").lower()
    if name.endswith(".pdf"):
        return _analyze_pdf(data, filename)
    if name.endswith(_OFFICE_EXTS):
        return _analyze_pdf(_office_to_pdf_bytes(data, name), filename)
    # 純文字：guess encoding (utf-8 / utf-8-sig / cp950 / big5)
    text = None
    for enc in ("utf-8-sig", "utf-8", "cp950", "big5", "latin-1"):
        try:
            text = data.decode(enc)
            break
        except Exception:
            continue
    if text is None:
        text = data.decode("utf-8", errors="replace")
    pc = _count_text(text)
    freq = _top_freq(text, top=20)
    page = {
        "page": 1,
        "char_total": pc["char_total"],
        "char_no_ws": pc["char_no_ws"],
        "cjk_chars": pc["cjk_chars"],
        "en_words": pc["en_words"],
        "word_total": pc["word_total"],
        "paragraphs": pc["paragraphs"],
        "sentences": pc["sentences"],
        "lines": pc["lines"],
    }
    avg_sent_len = (
        round(pc["char_no_ws"] / pc["sentences"], 1) if pc["sentences"] else 0
    )
    return {
        "filename": filename,
        "page_count": 1,
        "summary": {
            "char_total":   pc["char_total"],
            "char_no_ws":   pc["char_no_ws"],
            "cjk_chars":    pc["cjk_chars"],
            "en_words":     pc["en_words"],
            "numbers":      pc["numbers"],
            "word_total":   pc["word_total"],
            "paragraphs":   pc["paragraphs"],
            "sentences":    pc["sentences"],
            "lines":        pc["lines"],
            "avg_per_page": pc["word_total"],
            "avg_sent_len": avg_sent_len,
            "reading_min":  _reading_minutes(pc["cjk_chars"], pc["en_words"]),
            "has_text":     pc["word_total"] > 0,
        },
        "char_breakdown": pc["chars"],
        "pages": [page],
        "freq": freq,
    }


def _analyze_pdf(data: bytes, filename: str = "document.pdf") -> dict:
    """Open PDF bytes, extract text per page, compute all stats."""
    if not data:
        raise HTTPException(400, "檔案是空的")
    src = settings.temp_dir / f"wc_{uuid.uuid4().hex}_in.pdf"
    src.write_bytes(data)
    try:
        with fitz.open(str(src)) as doc:
            if doc.needs_pass:
                raise HTTPException(400, "PDF 已加密，請先解密再分析")
            page_count = doc.page_count
            pages: list[dict] = []
            full_text_parts: list[str] = []
            from ...core import glyph_text as _glyph_text
            for i in range(page_count):
                # v1.14.57：整頁的文字對應表壞掉時先用字形反查還原，否則畫面上
                # 明明有字、字數卻算成 0。頁面正常時回 None，走原本的路徑。
                # **這個檔案裡有兩處抽取**（這裡是主要分析，另一處在 API 的
                # 純文字路徑）—— 只改一處會出現「API 對了、網頁還是錯的」。
                _fixed = _glyph_text.page_text_repaired(doc[i], doc=doc)
                ptext = _fixed if _fixed is not None else (doc[i].get_text("text") or "")
                full_text_parts.append(ptext)
                pc = _count_text(ptext)
                pages.append({
                    "page": i + 1,
                    "char_total": pc["char_total"],
                    "char_no_ws": pc["char_no_ws"],
                    "cjk_chars": pc["cjk_chars"],
                    "en_words": pc["en_words"],
                    "word_total": pc["word_total"],
                    "paragraphs": pc["paragraphs"],
                    "sentences": pc["sentences"],
                    "lines": pc["lines"],
                })
            full_text = "\n".join(full_text_parts)
        full = _count_text(full_text)
        freq = _top_freq(full_text, top=20)
        # Aggregate
        avg_per_page = round(full["word_total"] / max(page_count, 1), 1)
        avg_sent_len = (
            round(full["char_no_ws"] / full["sentences"], 1)
            if full["sentences"] else 0
        )
        result = {
            "filename": filename,
            "page_count": page_count,
            "summary": {
                "char_total":   full["char_total"],
                "char_no_ws":   full["char_no_ws"],
                "cjk_chars":    full["cjk_chars"],
                "en_words":     full["en_words"],
                "numbers":      full["numbers"],
                "word_total":   full["word_total"],
                "paragraphs":   full["paragraphs"],
                "sentences":    full["sentences"],
                "lines":        full["lines"],
                "avg_per_page": avg_per_page,
                "avg_sent_len": avg_sent_len,
                "reading_min":  _reading_minutes(full["cjk_chars"], full["en_words"]),
                "has_text":     full["word_total"] > 0,
            },
            "char_breakdown": full["chars"],
            "pages": pages,
            "freq": freq,
        }
        return result
    finally:
        try:
            src.unlink()
        except Exception:
            pass


@router.get("/", response_class=HTMLResponse)
async def index(request: Request):
    templates = request.app.state.templates
    from ...core.llm_settings import llm_settings
    return templates.TemplateResponse(request, "pdf_wordcount.html", {
        "request": request,
        "llm_enabled": llm_settings.is_enabled(),
        "llm_model": llm_settings.get_model_for("pdf-wordcount") if llm_settings.is_enabled() else "",
    })


@router.post("/analyze")
async def analyze(
    file: UploadFile = File(...),
    llm_summarize: str = Form(""),  # "1" → 加 LLM 摘要 + 關鍵字
):
    if not _is_supported(file.filename or ""):
        raise HTTPException(400, "支援的格式：PDF / TXT / MD / CSV / 等純文字")
    data = await file.read()
    result = await asyncio.to_thread(_analyze_doc, data, file.filename or "document.pdf")
    if str(llm_summarize).lower() in ("1", "true", "on", "yes"):
        try:
            llm_extra = await _llm_summarize(data, file.filename or "document.pdf")
            if llm_extra:
                result["llm"] = llm_extra
        except Exception as exc:
            import logging as _lg
            _lg.getLogger(__name__).warning("LLM summarize failed: %s", exc)
            result["llm"] = {"error": "LLM 加值處理失敗（詳見伺服器日誌）"}
    return JSONResponse(result)


@router.post("/analyze-text")
async def analyze_text(
    text: str = Form(...),
    llm_summarize: str = Form(""),
):
    """直接貼文字統計 — 無檔案上傳。回 JSON 同 /analyze 格式。"""
    if not text or not text.strip():
        raise HTTPException(400, "請提供文字內容")
    # 用 utf-8 編碼後走 _analyze_doc 的純文字路徑
    data = text.encode("utf-8")
    result = await asyncio.to_thread(_analyze_doc, data, "貼上文字.txt")
    if str(llm_summarize).lower() in ("1", "true", "on", "yes"):
        try:
            llm_extra = await _llm_summarize(data, "貼上文字.txt")
            if llm_extra:
                result["llm"] = llm_extra
        except Exception as exc:
            import logging as _lg
            _lg.getLogger(__name__).warning("LLM summarize failed: %s", exc)
            result["llm"] = {"error": "LLM 加值處理失敗（詳見伺服器日誌）"}
    return JSONResponse(result)


@router.post("/analyze-multi")
async def analyze_multi(files: list[UploadFile] = File(...)):
    """多檔字數統計：對每檔回個別 stats + 跨檔聚合 + 排行。"""
    if not files:
        raise HTTPException(400, "請選擇至少一個檔案")
    per_file: list[dict] = []
    skipped: list[str] = []
    for f in files:
        fname = f.filename or "document"
        if not _is_supported(fname):
            skipped.append(fname)
            continue
        try:
            data = await f.read()
            per_file.append(await asyncio.to_thread(_analyze_doc, data, fname))
        except HTTPException as exc:
            # exc.detail is our own user-facing message — safe to surface.
            skipped.append(f"{fname}（{exc.detail}）")
        except Exception:
            # Never echo raw exception text to the client (may leak internal
            # paths / library internals). Log the detail, show a generic note.
            _log.warning("wordcount analyze failed for %s", fname, exc_info=True)
            skipped.append(f"{fname}（無法分析）")
    if not per_file:
        raise HTTPException(400, "沒有可分析的檔案；支援格式：PDF / TXT / MD / CSV / 等純文字")
    # 跨檔聚合
    agg = {
        "char_total": 0, "char_no_ws": 0, "cjk_chars": 0, "en_words": 0,
        "numbers": 0, "word_total": 0, "paragraphs": 0, "sentences": 0,
        "lines": 0, "reading_min": 0.0,
    }
    page_total = 0
    for r in per_file:
        s = r["summary"]
        for k in agg:
            if k == "reading_min":
                agg[k] = round(agg[k] + s.get(k, 0), 1)
            else:
                agg[k] += int(s.get(k, 0))
        page_total += r.get("page_count", 1)
    # 排行（依字數降序）
    ranking = sorted(
        [{"filename": r["filename"], "page_count": r["page_count"],
          "word_total": r["summary"]["word_total"],
          "char_total": r["summary"]["char_total"],
          "char_no_ws": r["summary"]["char_no_ws"],
          "cjk_chars": r["summary"]["cjk_chars"],
          "en_words": r["summary"]["en_words"],
          "reading_min": r["summary"]["reading_min"]}
         for r in per_file],
        key=lambda x: x["word_total"], reverse=True,
    )
    return JSONResponse({
        "file_count": len(per_file),
        "skipped": skipped,
        "aggregate": {
            **agg,
            "page_total": page_total,
            "avg_words_per_file": round(agg["word_total"] / max(len(per_file), 1), 1),
        },
        "ranking": ranking,
        "files": per_file,
    })


async def _llm_summarize(data: bytes, filename: str = "document.pdf") -> dict:
    """Extract document text + ask LLM for summary + keywords. Returns
    {summary: str, keywords: [str], model: str} or empty dict on failure。
    支援 PDF + 純文字 (TXT/MD/CSV/...)。"""
    from ...core.llm_settings import llm_settings as _llms
    import asyncio as _asyncio
    client = _llms.make_client("pdf-wordcount")
    if client is None:
        return {}
    model = _llms.get_model_for("pdf-wordcount")
    # Extract text
    name = (filename or "").lower()
    full_text = ""
    if name.endswith(".pdf"):
        import fitz
        text_parts = []
        try:
            from ...core.bad_cmap import is_bad_cmap_text, clean_pdf_text
            from ...core import glyph_text as _glyph_text

            def work():
                with fitz.open(stream=data, filetype="pdf") as doc:
                    for page in doc:
                        # v1.14.57：整頁的文字對應表壞掉時先用字形反查還原，
                        # 否則整份文件的字數會算成 0（畫面上明明有字）。
                        # 頁面正常時回 None，走原本的路徑一個位元都不變。
                        _fixed = _glyph_text.page_text_repaired(page, doc=doc)
                        t = _fixed if _fixed is not None else (page.get_text("text") or "")
                        # v1.9.38：跳過 bad-CMap 段落避免字數重複計算
                        cleaned_lines = []
                        for ln in t.split("\n"):
                            if ln and not is_bad_cmap_text(ln):
                                cleaned_lines.append(clean_pdf_text(ln))
                        text_parts.append("\n".join(cleaned_lines))
            await asyncio.to_thread(work)
        except Exception:
            return {}
        full_text = "\n\n".join(text_parts).strip()
    else:
        for enc in ("utf-8-sig", "utf-8", "cp950", "big5", "latin-1"):
            try:
                full_text = data.decode(enc)
                break
            except Exception:
                continue
        if not full_text:
            full_text = data.decode("utf-8", errors="replace")
        full_text = full_text.strip()
    if not full_text:
        return {}
    # Truncate to manageable size for LLM
    max_chars = 12000
    if len(full_text) > max_chars:
        full_text = full_text[:max_chars] + "\n\n…（後續省略）"
    prompt = (
        "你是文件助手。請根據下面文件內容，產出 JSON：\n"
        "  {\"summary\": \"3-5 句重點摘要（不要超過 200 字）\", "
        "\"keywords\": [\"前 10 大重要概念 / 名詞，由重要到次要排序\"]}\n"
        "**只能回 JSON，不要 markdown / 解釋 / 前綴 / 後綴 / ```json``` 包裝。**\n\n"
        f"文件內容：\n{full_text}"
    )
    def _call():
        return client.text_query(prompt=prompt, model=model,
                                  temperature=0.0, think=False)
    try:
        resp = await _asyncio.to_thread(_call)
    except Exception as e:
        return {"error": str(e), "model": model}
    raw = (resp or "").strip()
    import re as _re
    if raw.startswith("```"):
        raw = _re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=_re.MULTILINE)
    try:
        import json as _json
        parsed = _json.loads(raw)
        if not isinstance(parsed, dict):
            return {"error": "LLM 回應非 JSON object", "model": model}
        return {
            "summary": str(parsed.get("summary") or "").strip(),
            "keywords": [str(k) for k in (parsed.get("keywords") or [])][:15],
            "model": model,
        }
    except Exception as e:
        return {"error": f"LLM 回應解析失敗：{e}", "model": model,
                "raw": raw[:300]}


@router.post("/api/pdf-wordcount")
async def api_wordcount(file: UploadFile = File(...)):
    """Public API endpoint returning JSON stats. 支援 PDF / TXT / MD / CSV 等純文字。"""
    if not _is_supported(file.filename or ""):
        raise HTTPException(400, "只支援 PDF 與純文字檔（TXT、MD、CSV 等）")
    data = await file.read()
    return JSONResponse(await asyncio.to_thread(_analyze_doc, data, file.filename or "document.pdf"))


@router.post("/export-csv")
async def export_csv(file: UploadFile = File(...)):
    if not _is_supported(file.filename or ""):
        raise HTTPException(400, "支援的格式：PDF / TXT / MD / CSV / 等純文字")
    data = await file.read()
    result = await asyncio.to_thread(_analyze_doc, data, file.filename or "document.pdf")
    buf = io.StringIO()
    buf.write("﻿")  # UTF-8 BOM for Excel
    writer = csv.writer(buf)
    writer.writerow(["page", "char_total", "char_no_ws", "cjk_chars",
                     "en_words", "word_total", "paragraphs", "sentences", "lines"])
    for p in result["pages"]:
        writer.writerow([p["page"], p["char_total"], p["char_no_ws"],
                         p["cjk_chars"], p["en_words"], p["word_total"],
                         p["paragraphs"], p["sentences"], p["lines"]])
    base = Path(file.filename or "document.pdf").stem
    headers = {"Content-Disposition": content_disposition(f"{base}_wordcount.csv")}
    return Response(buf.getvalue().encode("utf-8"),
                    media_type="text/csv; charset=utf-8", headers=headers)
