"""PDF 的 JavaScript、夾帶檔案、多媒體：在哪裡都要找得到，清完重新開檔要真的沒有。"""
from __future__ import annotations

import importlib

import fitz
import pytest

from app.core import pdf_actions as A
from app.tools.pdf_hidden_scan.scan_core import _scan

R = importlib.import_module("app.tools.pdf_hidden_scan.router")


def obj(d, text: str) -> int:
    x = d.get_new_xref()
    d.update_object(x, text)
    return x


def everywhere() -> bytes:
    """每一種放法各一個；另外有不是 JavaScript 的動作、一般欄位、連結，清完都要還在。"""
    d = fitz.open()
    d.new_page()
    d.new_page()
    cat = d.pdf_catalog()
    w = fitz.Widget()
    w.field_type, w.field_name, w.rect = fitz.PDF_WIDGET_TYPE_TEXT, "total", fitz.Rect(10, 10, 90, 30)
    w.script_calc = "AFSimple_Calculate('SUM', 'a')"
    d[0].add_widget(w)
    d[0].insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(10, 50, 90, 70), "uri": "https://example.org/"})
    d[0].insert_text((20, 200), "visible")
    js = obj(d, "<</S/JavaScript/JS(app.alert\\(1\\))>>")
    tree = obj(d, f"<</Kids[{obj(d, f'<</Names[(a){js} 0 R (b)<</S/JavaScript/JS(y)>>]>>')} 0 R]>>")
    d.xref_set_key(cat, "Names", f"{obj(d, f'<</JavaScript {tree} 0 R>>')} 0 R")
    stream = obj(d, "<<>>")
    d.update_stream(stream, b"app.alert('from a stream')")
    loop = d.get_new_xref()                                  # 動作繞成一圈
    d.update_object(loop, f"<</S/GoTo/D[{d.page_xref(0)} 0 R/Fit]/Next[{loop} 0 R <</S/JavaScript/JS {stream} 0 R>>]>>")
    d.xref_set_key(d.page_xref(1), "AA", f"<</O {loop} 0 R/C {js} 0 R>>")
    d.xref_set_key(cat, "OpenAction", "<</S/JavaScript/JS(o)>>")
    d.xref_set_key(cat, "AA", "<</WC<</S/JavaScript/JS(bye)>>>>")
    obj(d, "<</S/Rendition/OP 0/JS(r)>>")
    return d.tobytes()


def clean(tmp_path, data: bytes, *strip: str):
    src, out = tmp_path / "a.pdf", tmp_path / "b.pdf"
    src.write_bytes(data)
    removed, failed = R._clean_sync(src, out, set(strip))
    return removed, failed, fitz.open(out)


def test_scripts_are_found_wherever_they_are():
    d = fitz.open("pdf", everywhere())
    kinds = [e["kind"] for e in A.find_js(d)]
    assert kinds.count("open-action") == 1 and kinds.count("names") >= 2 and "page-js" in kinds
    assert {e["page"] for e in A.find_js(d)} >= {0, 1, 2}
    rows = _scan(d, d.tobytes())["js_events"]
    assert any(r.get("page") == 1 and "第 1 頁" in r["detail"] for r in rows)


def test_scripts_are_gone_after_cleaning_and_the_rest_stays(tmp_path):
    before = len(A.find_js(fitz.open("pdf", everywhere())))
    removed, failed, d = clean(tmp_path, everywhere(), "js")
    assert removed["js"] == before and failed["js"] == [] and not A.find_js(d)
    data = d.tobytes(expand=255)
    assert b"JavaScript" not in data and b"from a stream" not in data and b"/JS" not in data
    assert [w.field_name for w in d[0].widgets()] == ["total"] and "visible" in d[0].get_text()
    assert [k["uri"] for k in d[0].get_links()] == ["https://example.org/"]


def test_what_could_not_be_removed_is_reported(tmp_path, monkeypatch):
    """動手的那一步沒成功：數字不可以說已經清掉（沒有人引用的那一個，重存時本來就會消失）。"""
    monkeypatch.setattr(A, "remove_js", lambda doc: None)
    monkeypatch.setattr(R.pdf_actions, "remove_js", lambda doc: None)
    removed, failed, _d = clean(tmp_path, everywhere(), "js")
    assert removed["js"] <= 1 and set(failed["js"]) >= {0, 1, 2}
    monkeypatch.setattr(R.pdf_actions, "remove_js", lambda doc: 1 / 0)
    assert clean(tmp_path, everywhere(), "js", "uri")[0]["uri"] == 1, "一類清不掉，其他類照樣清"


def test_files_in_comments_and_objects_are_removed_too(tmp_path):
    d = fitz.open()
    p = d.new_page()
    d.embfile_add("報表.xlsx", b"SECRET-ONE")
    p.add_file_annot((50, 50), b"SECRET-TWO", "附件.txt")
    spec = obj(d, f"<</Type/Filespec/F(c.bin)/EF<</F {obj(d, '<<>>')} 0 R>>>>")
    d.xref_set_key(d.pdf_catalog(), "AF", f"[{spec} 0 R]")
    data = d.tobytes()
    names = {e["name"] for e in _scan(fitz.open("pdf", data), data)["embeds"]}
    assert {"報表.xlsx", "附件.txt"} <= names and len(names) == 3
    removed, failed, out = clean(tmp_path, data, "embeds")
    assert removed["embeds"] == 3 and failed["embeds"] == []
    left = out.tobytes(expand=255)
    assert b"SECRET" not in left and not out.embfile_names()


def test_media_comments_are_removed_and_ordinary_ones_stay(tmp_path):
    d = fitz.open()
    p = d.new_page()
    p.add_text_annot((20, 20), "note")
    x = obj(d, "<</Type/Annot/Subtype/RichMedia/Rect[10 10 90 90]>>")
    old = d.xref_get_key(p.xref, "Annots")[1]
    d.xref_set_key(p.xref, "Annots", old.rstrip("]") + f" {x} 0 R]")
    data = d.tobytes()
    assert _scan(fitz.open("pdf", data), data)["threed_multi"] == [{"page": 1}]
    removed, failed, out = clean(tmp_path, data, "3d")
    assert removed["3d"] == 1 and failed["3d"] == []
    assert [a.type[1] for a in out[0].annots()] == ["Text"]


def test_hidden_text_is_checked_after_cleaning(tmp_path):
    d = fitz.open()
    p = d.new_page()
    p.insert_text((50, 50), "white words", color=(1, 1, 1))
    p.insert_text((50, 90), "normal words")
    removed, failed, out = clean(tmp_path, d.tobytes(), "hidden_text")
    assert removed["hidden_text"] == 1 and failed["hidden_text"] == []
    assert "white" not in out[0].get_text() and "normal" in out[0].get_text()


@pytest.mark.parametrize("fields", [True, False])
def test_xfa_scripts(tmp_path, fields):
    """有一般欄位可以取代時拿掉 XFA；沒有的話拿掉就是一張空白頁，改成列出來。"""
    d = fitz.open()
    p = d.new_page()
    if fields:
        w = fitz.Widget()
        w.field_type, w.field_name, w.rect, w.field_value = fitz.PDF_WIDGET_TYPE_TEXT, "a", fitz.Rect(10, 10, 90, 30), "kept"
        p.add_widget(w)
    else:
        d.xref_set_key(d.pdf_catalog(), "AcroForm", "<</Fields[]>>")
    s = obj(d, "<<>>")
    d.update_stream(s, b"<template><script>x</script></template>")
    kind, ref = d.xref_get_key(d.pdf_catalog(), "AcroForm")
    if kind == "xref":
        d.xref_set_key(int(ref.split()[0]), "XFA", f"[(template) {s} 0 R]")
    else:
        d.xref_set_key(d.pdf_catalog(), "AcroForm/XFA", f"[(template) {s} 0 R]")
    removed, failed, out = clean(tmp_path, d.tobytes(), "js")
    assert (removed["js"], failed["js"]) == ((1, []) if fields else (0, [0]))
    if fields:
        assert [w.field_value for w in out[0].widgets()] == ["kept"]


@pytest.mark.parametrize("text", ["<</A 1", "<<1 2>>", ">>", "<<" * 90, ""])
def test_odd_objects_are_not_a_crash(text):
    try:
        A.parse(text)
    except ValueError:
        pass


def test_round_trip_keeps_strings():
    d = fitz.open()
    d.new_page()
    x = obj(d, "<</A(1\\)2\\\\)/B<FEFF58F1>/C[1 -2.5 true null/x#20y 1 0 R]/D<</E()>>>>")
    was = d.xref_object(x, compressed=True, ascii=True)
    d.update_object(x, A.dump(A.parse(was)))
    assert d.xref_object(x, compressed=True, ascii=True) == was
    assert A._text("<FEFF58F1>") == "\u58f1" and A._text("(a\\)b\\101)") == "a)bA"


# ------------------------------------------------------------------ 看不見的文字：底色與旋轉

def _page(draw, rotate=0):
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    draw(page)
    page.set_rotation(rotate)
    return fitz.open("pdf", doc.tobytes())


@pytest.mark.parametrize("rotate", [0, 90, 180, 270])
@pytest.mark.parametrize("fill,hidden", [((0.1, 0.2, 0.6), False), ((0, 0, 0), False), ((1, 1, 1), True), (None, True)])
def test_white_text_is_hidden_only_on_a_white_background(fill, hidden, rotate):
    from app.tools.pdf_hidden_scan import scan_core

    def draw(p):
        if fill:
            p.draw_rect(fitz.Rect(60, 90, 300, 120), color=fill, fill=fill)
        p.insert_text((72, 110), "Original", fontsize=12, color=(1, 1, 1))
        p.insert_text((72, 110), "Original", fontsize=12, color=(1, 1, 1))
    got = [s for s in scan_core.hidden_spans(_page(draw, rotate)[0]) if s[0] == "white"]
    assert bool(got) is hidden


def test_white_text_covered_by_a_dark_box_is_still_hidden():
    from app.tools.pdf_hidden_scan import scan_core

    def draw(p):
        p.insert_text((72, 110), "secret", fontsize=12, color=(1, 1, 1))
        p.draw_rect(fitz.Rect(60, 90, 300, 120), color=(0, 0, 0), fill=(0, 0, 0))
    assert [s[0] for s in scan_core.hidden_spans(_page(draw)[0])] == ["white"]


@pytest.mark.parametrize("rotate", [0, 90, 180, 270])
def test_footer_of_a_rotated_page_is_kept(tmp_path, rotate):
    import importlib
    R = importlib.import_module("app.tools.pdf_hidden_scan.router")

    def draw(p):
        p.insert_text((72, 800), "FOOTER", fontsize=12)
        p.insert_text((500, 60), "CORNER", fontsize=12)
        p.insert_text((72, 1000), "BELOW", fontsize=12)
    src = tmp_path / "a.pdf"
    src.write_bytes(_page(draw, rotate).tobytes())
    from app.tools.pdf_hidden_scan import scan_core
    assert [s[1] for s in scan_core.hidden_spans(fitz.open(str(src))[0]) if s[0] == "outside-page"] in (["BELOW"], [])
    R._clean_sync(src, tmp_path / "b.pdf", {"hidden_text"})
    text = fitz.open(str(tmp_path / "b.pdf"))[0].get_text()
    assert "FOOTER" in text and "CORNER" in text


def test_attachments_are_listed_once_each_whatever_the_order():
    from app.tools.pdf_hidden_scan import scan_core
    doc = fitz.open()
    page = doc.new_page()
    page.add_file_annot((50, 50), b"note", "note.txt")
    doc.embfile_add("report", b"report", filename="report.pdf", ufilename="report.pdf")
    doc = fitz.open("pdf", doc.tobytes())
    names = sorted(e["name"] for e in scan_core._scan(doc)["embeds"])
    assert names == ["note.txt", "report.pdf"]


def test_every_script_is_counted():
    from app.tools.pdf_hidden_scan import scan_core
    doc = fitz.open()
    page = doc.new_page()
    for i in range(250):
        w = fitz.Widget()
        w.field_name, w.field_type = f"f{i}", fitz.PDF_WIDGET_TYPE_TEXT
        w.rect = fitz.Rect(10, 10 + i, 60, 11 + i)
        w.script_calc = f"event.value = {i};"
        page.add_widget(w)
    doc = fitz.open("pdf", doc.tobytes())
    assert len(scan_core._scan(doc)["js_events"]) >= 250


def test_bold_white_text_on_a_narrow_band_is_kept():
    """底框只有字那麼高、字又粗：框外的白色不可以讓它被當成看不見。"""
    from app.tools.pdf_hidden_scan import scan_core

    def draw(p):
        p.draw_rect(fitz.Rect(70, 99, 200, 112), color=(0.1, 0.2, 0.6), fill=(0.1, 0.2, 0.6))
        p.insert_text((72, 110), "MMWWMM", fontsize=14, fontname="hebo", color=(1, 1, 1))
    assert not scan_core.hidden_spans(_page(draw)[0])


def test_text_that_cannot_be_judged_is_listed_but_not_removed(monkeypatch):
    from app.tools.pdf_hidden_scan import scan_core
    page = _page(lambda p: p.insert_text((72, 110), "white", color=(1, 1, 1)))[0]
    monkeypatch.setattr(scan_core, "_on_white", lambda page, spans: [None] * len(spans))
    assert len(scan_core.hidden_spans(page)) == 1 and not scan_core.hidden_spans(page, sure=True)


def test_pending_redaction_marks_are_not_applied(tmp_path):
    """檔案裡原本就有、還沒套用的密文標記：清隱藏文字時不可以一起套用，標記也要留著。"""
    import importlib
    R = importlib.import_module("app.tools.pdf_hidden_scan.router")

    def draw(p):
        p.insert_text((72, 110), "HIDDEN", color=(1, 1, 1))
        p.insert_text((72, 300), "KEEPME")
        p.add_redact_annot(fitz.Rect(60, 280, 300, 310))
    src = tmp_path / "a.pdf"
    src.write_bytes(_page(draw).tobytes())
    _removed, failed = R._clean_sync(src, tmp_path / "b.pdf", {"hidden_text"})
    page = fitz.open(str(tmp_path / "b.pdf"))[0]
    assert "KEEPME" in page.get_text() and "HIDDEN" not in page.get_text()
    assert [a.type[1] for a in page.annots()] == ["Redact"] and not any(failed.values())
