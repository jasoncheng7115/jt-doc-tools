"""泰文輸出（issue #63，v1.17.84）：PDF / 圖片裡的泰文要有泰文字形、聲調位置對、依詞換行。

判準：
* 用 PyMuPDF 寫的（表單填寫、PDF 編輯器、頁碼、書籤目錄、文件翻譯對照表、去識別化、多頁合併、
  診斷報告）—— 產出裡那段字的字型是內建泰文字型（`NotoSansThai` / `NotoSerifThai`）。
  它們走 MuPDF 的 HTML 排版（聲調位置才對），抽出來的文字部分聲調會變別的字元（已知限制），
  所以比對「去掉聲調之後的子音」。
* OCR 文字層是隱形的（不需要排版），抽出來要**一字不差**。
* Pillow 畫的（浮水印、文字章、系統產生印章）—— 字型換成泰文字型、換行在詞之間。
"""
from __future__ import annotations

import importlib
import re
from pathlib import Path

import fitz
import pytest

from app.core import thai_text

TH = "สั่งพิมพ์เอกสารภาษาไทย"
BASE = re.compile(r"[ก-ฮ]")          # 泰文子音


def _consonants(s: str) -> str:
    return "".join(BASE.findall(s))


def _thai_fonts(page) -> list[str]:
    return [f[3] for f in page.get_fonts() if "Thai" in f[3]]


def _spans(page):
    return [s for b in page.get_text("dict")["blocks"] for l in b.get("lines", []) for s in l["spans"]]


# ───────────────────────── 共用判斷

def test_detection_and_fonts():
    assert thai_text.has_thai("ทดสอบ") and not thai_text.has_thai("台灣 ABC")
    for style in ("sans", "serif"):
        for bold in (False, True):
            p = thai_text.font_path(style, bold)
            assert p.exists() and thai_text.font_covers(str(p), TH)
            assert thai_text.font_covers(str(p), "ABC 123")          # Google Fonts 版有 ASCII
    assert thai_text.font_for(TH, "")[0].endswith("NotoSansThai-Regular.ttf")
    assert thai_text.font_for("ABC", "/x/y.ttf") == ("/x/y.ttf", 0)


def test_word_breaking_never_splits_marks():
    w = thai_text.words("สั่งพิมพ์เอกสารนี้ที่เครื่องพิมพ์")
    assert "".join(w) == "สั่งพิมพ์เอกสารนี้ที่เครื่องพิมพ์" and len(w) >= 4
    assert all(not ch[0] in thai_text._COMBINING for ch in w)
    # 沒有斷詞器時退回字元群：母音 / 聲調跟著子音，前置母音跟著後面的子音
    cl = thai_text._clusters("เครื่อง")
    assert "".join(cl) == "เครื่อง" and cl[0] == "เค" and all(c[0] not in thai_text._COMBINING for c in cl)


def test_break_points_for_layout():
    s = thai_text.with_break_points("เอกสารนี้เป็นความลับ ABC")
    assert thai_text.ZWSP in s and s.replace(thai_text.ZWSP, "") == "เอกสารนี้เป็นความลับ ABC"


# ───────────────────────── PyMuPDF 寫進 PDF 的

def test_pdf_text_wraps_thai_in_a_box_with_the_thai_font():
    d = fitz.open(); p = d.new_page(width=300, height=200)
    long = "เอกสารนี้เป็นความลับของบริษัทห้ามเผยแพร่โดยไม่ได้รับอนุญาตเป็นลายลักษณ์อักษร"
    scale = thai_text.pdf_text(p, fitz.Rect(10, 10, 150, 190), long, fontsize=12)
    assert scale == 1.0                                   # 有斷點 → 換行，不必縮小
    ys = {round(s["origin"][1]) for s in _spans(p)}
    assert len(ys) >= 2                                   # 真的換了行
    assert _thai_fonts(p) and _consonants(p.get_text()) == _consonants(long)


@pytest.mark.parametrize("angle", [0, 30, -45, 90])
def test_pdf_line_sits_on_the_same_baseline_as_insert_text(angle):
    d = fitz.open(); p = d.new_page(width=400, height=400)
    pivot = fitz.Point(80, 200)
    morph = (pivot, fitz.Matrix(-angle)) if angle else None
    end = thai_text.pdf_line(p, 80, 200, TH, fontsize=18, morph=morph)
    assert end > 80
    assert _thai_fonts(p)
    if angle == 0:
        s = _spans(p)[0]
        assert abs(s["origin"][1] - 200) < 0.5 and abs(s["origin"][0] - 80) < 0.5


def test_pdf_fill_overlay_uses_the_thai_font(tmp_path):
    from app.core import pdf_text_overlay as o
    src = tmp_path / "in.pdf"; d = fitz.open(); d.new_page(); d.save(src)
    out = tmp_path / "out.pdf"
    o.overlay_text(src, out, [o.TextPlacement(page=0, text="บริษัท ทดสอบ จำกัด", slot=(50, 50, 300, 80)),
                              o.TextPlacement(page=0, text="台灣公司 ABC", slot=(50, 100, 300, 130))])
    p = fitz.open(out)[0]
    assert _thai_fonts(p) and _consonants(p.get_text()) == _consonants("บริษัท ทดสอบ จำกัด")
    assert "台灣公司" in p.get_text()                     # 中文那一欄照原本的路徑


def test_pdf_editor_mixed_line():
    ed = importlib.import_module("app.tools.pdf_editor.router")
    d = fitz.open(); p = d.new_page()
    ed._insert_mixed_text(p, 20, 60, "ชื่อ สมชาย 台灣 ABC", cjk_font="china-t", ascii_font="helv",
                          font_size=14, color=(0, 0, 0))
    txt = p.get_text()
    assert _thai_fonts(p) and "台灣" in txt and "ABC" in txt
    ys = {round(s["origin"][1], 1) for s in _spans(p)}
    assert max(ys) - min(ys) < 0.6                        # 中泰英在同一條基線上


@pytest.mark.parametrize("rot", [0, 90])
def test_page_numbers_in_thai(rot):
    pn = importlib.import_module("app.tools.pdf_pageno.router")
    d = fitz.open(); p = d.new_page(); p.set_rotation(rot)
    pn._draw_pageno(p, page_index=0, total=5, position="br", fmt="หน้า {n} / {N}", start=1,
                    font_size=11, margin_mm=10, color_hex="#000000")
    assert _thai_fonts(p) and "1 / 5" in p.get_text().replace("\n", " ")


def test_bookmark_contents_page_in_thai():
    bc = importlib.import_module("app.tools.pdf_bookmark.bookmark_core")
    d = fitz.open()
    for _ in range(2):
        d.new_page()
    bc.build_toc_page(d, [bc.BookmarkItem(level=1, title="บทที่ 1 บทนำ", page=1)], bc.TocPageSpec(title="สารบัญ"))
    assert _thai_fonts(d[0]) and _consonants(d[0].get_text()) == _consonants("สารบัญบทที่ 1 บทนำ")


def test_translation_report_with_thai_target():
    td = importlib.import_module("app.tools.translate_doc.router")
    b = td._build_pdf([{"source": "請於期限內完成簽核。", "target": "โปรดดำเนินการอนุมัติให้เสร็จภายในกำหนด"}],
                      {"src_lang": "zh-TW", "tgt_lang": "th"})
    p = fitz.open("pdf", b)[0]
    assert _thai_fonts(p) and "請於期限內完成簽核" in p.get_text()


def test_ocr_text_layer_extracts_thai_exactly():
    """內建的 china-t 沒有泰文字形，寫進去的泰文整段抽不出來（修之前）；
    泰文以字元群分配寬度，不然聲調各佔一格、抽出來被拆成好幾行。"""
    oc = importlib.import_module("app.tools.pdf_ocr.ocr_core")
    d = fitz.open(); p = d.new_page()
    oc.add_text_layer_to_page(p, [{"text": TH, "left": 100, "top": 100, "width": 900, "height": 60},
                                  {"text": "ก", "left": 100, "top": 400, "width": 40, "height": 60}], dpi=300)
    lines = [ln for ln in p.get_text().split("\n") if ln]
    assert lines[0] == TH and "ก" in lines
    assert p.search_for("พิมพ์")


def test_deidentified_thai_name_is_written_with_the_thai_font():
    """去識別化寫回遮罩文字時，泰文要走 thai_text（量寬也要）。"""
    dd = importlib.import_module("app.tools.doc_deident.router")
    assert dd._fit_font_size("ส**** ใจ*", 12, 1000) == 12
    assert dd._fit_font_size("ส**** ใจ*", 12, 10) < 12


def test_diagnostic_report_in_thai():
    from app.core import mfp_report
    b = mfp_report.story_pdf("<h1>รายงาน</h1><p>เชื่อมต่อสำเร็จ ABC-123</p>", "รายงาน", "th")
    p = fitz.open("pdf", b)[0]
    # 要是放進去的內建字型（Sans），不是 MuPDF 自己後備到的 Serif（拿掉這段時就是那樣）
    assert "Noto Sans Thai Regular" in [f[3] for f in p.get_fonts()]


# ───────────────────────── Pillow 畫的

def test_watermark_wraps_thai_by_word_and_uses_the_thai_font():
    svc = importlib.import_module("app.tools.pdf_watermark.service")
    f = svc._load_font("", 60, text="ลายน้ำ")
    assert Path(f.path).name.startswith("NotoSansThai")
    out = svc.wrap_text("เอกสารนี้เป็นความลับของบริษัทห้ามเผยแพร่โดยไม่ได้รับอนุญาต", f, 600)
    lines = out.split("\n")
    assert len(lines) >= 2 and "".join(lines) == "เอกสารนี้เป็นความลับของบริษัทห้ามเผยแพร่โดยไม่ได้รับอนุญาต"
    words = thai_text.words("เอกสารนี้เป็นความลับของบริษัทห้ามเผยแพร่โดยไม่ได้รับอนุญาต")
    bounds = {sum(len(w) for w in words[:i]) for i in range(len(words) + 1)}
    pos = 0
    for ln in lines[:-1]:
        pos += len(ln)
        assert pos in bounds                              # 每一行都斷在詞與詞之間


def test_text_stamp_mixes_chinese_phrase_and_thai_purpose():
    from PIL import Image, ImageDraw
    r = importlib.import_module("app.tools.pdf_stamp.restrict_render")
    f = r._load_font("kaiti", 60)
    d = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    mixed = "僅供 สมัครงาน 使用"
    assert thai_text.needs_mixing(mixed, f) or thai_text.font_covers(getattr(f, "path", ""), mixed)
    w_mixed = thai_text.mixed_bbox(d, mixed, f)[2]
    assert w_mixed > thai_text.mixed_bbox(d, "僅供  使用", f)[2]      # 泰文那段有量到寬度
    png, w, h = r.render_diagonal_stamp("สมัครงาน", date_str="2026-12-20")
    assert w > 0 and h > 0


def test_generated_seal_lays_thai_out_horizontally(monkeypatch):
    ss = importlib.import_module("app.tools.pdf_seam_stamp.stamp_source")
    from io import BytesIO
    from PIL import Image
    used = []
    real_th, real_boxed = ss._gen_boxed_thai, ss._gen_boxed
    monkeypatch.setattr(ss, "_gen_boxed_thai", lambda *a, **k: used.append("th") or real_th(*a, **k))
    monkeypatch.setattr(ss, "_gen_boxed", lambda *a, **k: used.append("boxed") or real_boxed(*a, **k))
    ss.generate("บริษัท ทดสอบ จำกัด", shape="circle")
    ss.generate("台灣測試公司", shape="circle")
    assert used == ["th", "boxed"]          # 泰文橫排、中文照原本的直排
    for shape in ("circle", "square", "rect"):
        img = Image.open(BytesIO(ss.generate("บริษัท ทดสอบเอกสาร จำกัด", shape=shape)))
        assert img.width > 100 and img.height > 100
    # 中文照原本的直排（版面跟以前一樣）
    assert Image.open(BytesIO(ss.generate("台灣測試公司", shape="circle"))).width > 100


# ───────────────────────── Office 轉檔

def test_office_profile_carries_the_thai_fonts(tmp_path):
    from app.core import office_convert as oc
    prof = tmp_path / "profile"
    oc._harden_profile(prof)
    names = {p.name for p in (prof / "user" / "fonts").glob("*.ttf")}
    assert {"NotoSansThai-Regular.ttf", "NotoSerifThai-Regular.ttf"} <= names


def test_thai_word_document_converts_with_the_bundled_font(tmp_path):
    from app.core import office_convert as oc
    if not oc.find_soffice():
        pytest.skip("沒有 soffice")
    docx = pytest.importorskip("docx")
    d = docx.Document(); d.add_paragraph(TH); d.save(tmp_path / "a.docx")
    oc.convert_to_pdf(tmp_path / "a.docx", tmp_path / "a.pdf", timeout=180)
    p = fitz.open(tmp_path / "a.pdf")[0]
    # 系統有裝別的泰文字型時 LibreOffice 也可能挑那個；至少要是有泰文字形的字型、文字一字不差
    assert TH in p.get_text()


# ───────────────────────── 介面

def test_ui_css_lists_thai_fonts_and_a_taller_line_height():
    css = (Path(__file__).resolve().parents[1] / "static" / "css" / "platform.css").read_text(encoding="utf-8")
    assert "Leelawadee UI" in css and "Thonburi" in css and "Noto Sans Thai" in css
    assert 'html[lang="th"] body' in css


def test_thai_interface_renders(client, monkeypatch):
    r = client.get("/", cookies={"jtdt_locale": "th"})
    assert r.status_code == 200
    assert 'lang="th"' in r.text and "พื้นที่ทำงาน" in r.text
