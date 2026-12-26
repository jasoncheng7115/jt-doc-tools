"""越南文輸出（v1.17.96）：PDF 內建字型沒有大部分越南文字母（ạ ế ư ơ đ），寫出來是「·」或直接不見。

判準：從產出抽出來的文字要**一字不差** —— 越南文是組合好的字母，不需要字型排版，沒有理由少字。
輸入是拆開的（NFD，macOS 檔名就是）也要正確。
"""
from __future__ import annotations

import importlib
import unicodedata
from io import BytesIO
from pathlib import Path

import fitz
import pytest

from app.core import thai_text, viet_text

VI = "Nguyễn Thị Hồng, đường số 5, đã phê duyệt"
ALL = "àáảãạăằắẳẵặâầấẩẫậèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵđ"
ALL += ALL.upper()


def _text(page) -> str:
    return " ".join(page.get_text().split())


def _no_viet_font(monkeypatch):
    """選到的字型都沒有越南文字母（只裝了標楷體的電腦就是這樣）。"""
    monkeypatch.setattr(viet_text, "covers", lambda path, text, index=0: not viet_text.has_viet(text))


# ───────────────────────── 共用判斷

def test_detection_ignores_western_european_text():
    assert viet_text.has_viet("Việt") and viet_text.has_viet("Đ")
    assert viet_text.has_viet(unicodedata.normalize("NFD", "Việt"))
    for s in ("café naïve", "Straße", "台灣 ABC", "ภาษาไทย", "日本語", "", None):
        assert not viet_text.has_viet(s), s
    assert viet_text.only_viet("Việt Nam 5") and not viet_text.only_viet("Việt 台灣")


@pytest.mark.parametrize("style", ["sans", "serif"])
@pytest.mark.parametrize("bold", [False, True])
def test_bundled_fonts_have_every_vietnamese_letter(style, bold):
    p = viet_text.font_path(style, bold)
    assert p.exists() and viet_text.covers(str(p), ALL)
    f = fitz.Font(fontfile=str(p))
    assert not [c for c in ALL + "ABC xyz 0123456789 –—“”₫" if not f.has_glyph(ord(c))]
    assert (viet_text.FONT_DIR / "OFL.txt").exists()


# ───────────────────────── 寫進 PDF 的

@pytest.mark.parametrize("form", ["NFC", "NFD"])
def test_pdf_line_is_extracted_exactly(form):
    d = fitz.open(); p = d.new_page()
    end = viet_text.pdf_line(p, 20, 60, unicodedata.normalize(form, VI + " 台灣"), fontsize=12)
    assert _text(p) == VI + " 台灣" and end > 100


def test_builtin_fonts_really_lose_vietnamese_letters():
    """這整件事的前提：哪天 PyMuPDF 內建字型有了越南文字形，這裡會紅，就可以簡化。"""
    for name in ("helv", "china-t"):
        d = fitz.open(); p = d.new_page()
        p.insert_text((20, 60), VI, fontname=name)
        assert _text(p) != VI


@pytest.mark.parametrize("rot", [0, 90, 180, 270])
@pytest.mark.parametrize("position", ["tl", "tc", "tr", "bl", "bc", "br"])
def test_page_numbers(rot, position):
    """每個位置、每種旋轉都要跟英文頁碼落在同一個地方。"""
    pn = importlib.import_module("app.tools.pdf_pageno.router")

    def draw(fmt):
        d = fitz.open(); p = d.new_page(width=400, height=600); p.set_rotation(rot)
        pn._draw_pageno(p, page_index=0, total=5, position=position, fmt=fmt, start=1,
                        font_size=11, margin_mm=10, color_hex="#000000")
        s = [s for b in p.get_text("dict")["blocks"] for l in b["lines"] for s in l["spans"]]
        r = fitz.Rect(s[0]["bbox"])
        for x in s[1:]:
            r |= fitz.Rect(x["bbox"])
        return p.get_text().strip(), r * p.rotation_matrix, p.rect

    txt, box, page = draw("Số trang {n} / {N}")
    assert txt == "Số trang 1 / 5"
    _t, ref, _p = draw("So trang {n} / {N}")
    assert page.contains(box)
    if position[1] == "l":
        assert abs(box.x0 - ref.x0) < 3
    elif position[1] == "r":
        assert abs(box.x1 - (page.width - 10 * 72 / 25.4)) < 1       # 靠右對齊邊界
    assert abs((box.y0 + box.y1) / 2 - (ref.y0 + ref.y1) / 2) < 3


def test_nup_page_label():
    src = (Path(__file__).resolve().parents[1] / "app/tools/pdf_nup/router.py").read_text(encoding="utf-8")
    assert "viet_text.pdf_line(page, tp.x, tp.y, txt" in src


def test_bookmark_contents_page():
    bc = importlib.import_module("app.tools.pdf_bookmark.bookmark_core")
    d = fitz.open(); d.new_page(); d.new_page()
    bc.build_toc_page(d, [bc.BookmarkItem(level=1, title="Chương 1: Giới thiệu", page=1)],
                      bc.TocPageSpec(title="Mục lục"))
    t = _text(d[0])
    assert "Mục lục" in t and "Chương 1: Giới thiệu" in t


def test_pdf_editor_uses_the_bundled_font_only_for_builtin_fonts():
    ed = importlib.import_module("app.tools.pdf_editor.router")
    for ascii_font, fam in (("helv", "Sans"), ("tibo", "Serif"), ("cobi", "Sans")):
        d = fitz.open(); p = d.new_page()
        ed._insert_mixed_text(p, 20, 60, VI + " 台灣 ABC", cjk_font="china-t", ascii_font=ascii_font,
                              font_size=12, color=(0, 0, 0))
        assert _text(p) == VI + " 台灣 ABC", ascii_font
        assert any("Noto" in f[3] and fam in f[3] for f in p.get_fonts()), p.get_fonts()
    d = fitz.open(); p = d.new_page()                       # 沒有越南文：照原本的字型
    ed._insert_mixed_text(p, 20, 60, "Hello café", cjk_font="china-t", ascii_font="helv",
                          font_size=12, color=(0, 0, 0))
    assert not any("Noto" in f[3] for f in p.get_fonts())


def test_deidentified_text_is_written_with_vietnamese_letters():
    dd = importlib.import_module("app.tools.doc_deident.router")
    assert dd._fit_font_size("Nguyễn ***", 12, 1000) == 12
    assert dd._fit_font_size("Nguyễn ***", 12, 10) < 12
    src = Path(dd.__file__).read_text(encoding="utf-8")
    assert src.count("viet_text.pdf_line(") == 2            # 預覽與 API 兩條路


@pytest.mark.parametrize("missing", [False, True])
def test_pdf_fill_overlay(tmp_path, monkeypatch, missing):
    from app.core import pdf_text_overlay as o
    if missing:                                              # 內建中文字型那條路
        monkeypatch.setattr(o, "_resolve_font_file", lambda font_id: (None, "china-t"))
    src = tmp_path / "in.pdf"; d = fitz.open(); d.new_page(); d.save(src)
    out = tmp_path / "out.pdf"
    o.overlay_text(src, out, [o.TextPlacement(page=0, text=VI, slot=(50, 50, 400, 80)),
                              o.TextPlacement(page=0, text="台灣公司 ABC", slot=(50, 100, 300, 130))])
    t = _text(fitz.open(out)[0])
    assert VI in t and "台灣公司" in t


@pytest.mark.parametrize("missing", [False, True])
def test_translation_report(monkeypatch, missing):
    if missing:
        _no_viet_font(monkeypatch)
    td = importlib.import_module("app.tools.translate_doc.router")
    tgt = "Vui lòng hoàn tất việc phê duyệt trong thời hạn quy định, xin cảm ơn quý đơn vị đã phối hợp."
    b = td._build_pdf([{"source": "請於期限內完成簽核。", "target": tgt}], {"src_lang": "zh-TW", "tgt_lang": "vi"})
    t = _text(fitz.open("pdf", b)[0])
    assert tgt in t and "請於期限內完成簽核" in t


def test_ocr_text_layer_is_searchable():
    oc = importlib.import_module("app.tools.pdf_ocr.ocr_core")
    d = fitz.open(); p = d.new_page()
    oc.add_text_layer_to_page(p, [
        {"text": unicodedata.normalize("NFD", "Cộng hòa Việt Nam"), "left": 100, "top": 100, "width": 900, "height": 60},
        {"text": "Số", "left": 100, "top": 400, "width": 90, "height": 60}], dpi=300)
    assert "Cộng hòa Việt Nam" in p.get_text() and "Số" in p.get_text()
    hit = p.search_for("Cộng hòa Việt Nam")
    assert len(hit) == 1 and abs(hit[0].x0 - 24) < 2 and abs(hit[0].x1 - 240) < 2     # 反白範圍＝畫面上那一行


def test_diagnostic_report():
    from app.core import mfp_report
    for body in ("Kết nối thất bại, địa chỉ đã được dùng", "Kết nối 事務機 thất bại"):
        b = mfp_report.story_pdf(f"<h1>Báo cáo</h1><p>{body}</p>", "Báo cáo", "vi")
        assert body in _text(fitz.open("pdf", b)[0])


# ───────────────────────── 用 Pillow 畫的

def test_watermark_replaces_a_font_without_vietnamese_letters(monkeypatch):
    svc = importlib.import_module("app.tools.pdf_watermark.service")
    good = str(viet_text.font_path("serif"))
    assert svc._load_font(good, 40, text="Bản nháp số").path == good      # 選的字型有就照用
    _no_viet_font(monkeypatch)
    assert Path(svc._load_font(good, 40, text="Bản nháp số").path).name == "NotoSansViet-Regular.ttf"
    assert svc._load_font(good, 40, text="Draft").path == good


def test_text_stamp_mixes_fonts(monkeypatch):
    from PIL import Image, ImageDraw
    r = importlib.import_module("app.tools.pdf_stamp.restrict_render")
    _no_viet_font(monkeypatch)
    f = r._load_font("kaiti", 60)
    d = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    runs = thai_text._runs("僅供 tuyển dụng 使用", f)
    assert thai_text.needs_mixing("僅供 tuyển dụng 使用", f)
    assert [x for x, _f in runs] == ["僅供", " tuyển dụng ", "使用"] and runs[0][1] is f
    assert "Viet" in runs[1][1].path
    assert thai_text.mixed_bbox(d, "僅供 tuyển dụng 使用", f)[2] > thai_text.mixed_bbox(d, "僅供  使用", f)[2]


def test_generated_seal_is_horizontal_and_never_splits_a_word(monkeypatch):
    from PIL import Image
    ss = importlib.import_module("app.tools.pdf_seam_stamp.stamp_source")
    lines = []
    real = thai_text.mixed_text
    monkeypatch.setattr(thai_text, "mixed_text", lambda d, xy, t, *a, **k: (lines.append(t), real(d, xy, t, *a, **k)))
    text = "Công ty Cổ phần Đường Việt"
    for shape in ("circle", "square"):
        lines.clear()
        assert Image.open(BytesIO(ss.generate(text, shape=shape))).width > 100
        assert " ".join(lines).split() == text.split() and len(lines) >= 2
