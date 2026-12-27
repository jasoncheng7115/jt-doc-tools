"""裁切框外的內容：掃描、清除，清除後看得到的畫面不變。"""
from __future__ import annotations

import io

import fitz
import pytest
from PIL import Image

from app.core import pdf_cropped_content as C


def _png(color="blue", stripes=True, alpha=False):
    im = Image.new("RGBA" if alpha else "RGB", (300, 200), color)
    if stripes:
        for x in range(0, 300, 20):
            im.paste((0, 0, 0), (x, 0, x + 8, 200))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def _doc(*what, rot=0, origin=(0, 0), crop=(100, 100, 500, 700)):
    d = fitz.open()
    p = d.new_page(width=600, height=800)
    p.insert_text((200, 300), "visible")
    if "text" in what:
        p.insert_text((20, 40), "OUTSIDE-WORDS")
    if "straddle" in what:
        p.insert_text((97, 320), "Wide")
    if "image" in what:
        p.insert_image(fitz.Rect(20, 400, 350, 600), stream=_png())
    if "alpha" in what:
        p.insert_image(fitz.Rect(20, 400, 350, 600), stream=_png((200, 0, 0, 120), alpha=True))
    if "blank-image" in what:
        p.insert_image(fitz.Rect(0, 0, 600, 800), stream=_png("white", stripes=False), keep_proportion=False)
        p.insert_text((200, 320), "over")
    if "line" in what:
        p.draw_line((10, 100), (60, 100))
    if "background" in what:
        p.draw_rect(p.rect, color=None, fill=(.9, .9, 1), overlay=False)
        p.draw_line((10, 200), (590, 200))
    x, y = origin
    if origin != (0, 0):
        d.xref_set_key(p.xref, "MediaBox", f"[{x} {y} {x + 600} {y + 800}]")
        p.clean_contents()
        d.update_stream(p.get_contents()[0], f"1 0 0 1 {x} {y} cm\n".encode() + p.read_contents())
    if crop:
        a, b, c, e = crop
        d.xref_set_key(p.xref, "CropBox", f"[{x + a} {y + 800 - e} {x + c} {y + 800 - b}]")
    if rot:
        p.set_rotation(rot)
    return d.tobytes()


def _scan(data, **kw):
    with fitz.open(stream=data) as d:
        return C.scan(d, **kw)


def _clean(data):
    with fitz.open(stream=data) as d:
        n, failed = C.remove(d)
        assert failed == []
        return n, d.tobytes(garbage=4, deflate=True, clean=True)


def _worst(a, b):
    """兩份檔案逐頁畫出來，差最多的畫素差多少。"""
    worst = 0
    with fitz.open(stream=a) as x, fitz.open(stream=b) as y:
        assert len(x) == len(y)
        for p, q in zip(x, y):
            m, n = p.get_pixmap(dpi=100), q.get_pixmap(dpi=100)
            assert (m.width, m.height) == (n.width, n.height)
            worst = max([worst] + [abs(i - j) for i, j in zip(m.samples, n.samples)])
    return worst


@pytest.mark.parametrize("rot", [0, 90, 180, 270])
@pytest.mark.parametrize("origin", [(0, 0), (30, -50)])
@pytest.mark.parametrize("what,want", [("text", (1, 0, 0)), ("image", (0, 1, 0)), ("alpha", (0, 1, 0)), ("line", (0, 0, 1))])
def test_found_and_removed_without_changing_the_page(what, want, origin, rot):
    data = _doc(what, "background", rot=rot, origin=origin)
    rows = _scan(data)
    assert [(r["page"], r["texts"], r["images"], r["drawings"]) for r in rows] == [(1, *want)]
    assert rows[0]["crop"] == [400, 600] and rows[0]["media"] == [600, 800]
    assert rows[0]["thumb"].startswith("data:image/png;base64,")
    n, out = _clean(data)
    assert n == 1 and _scan(out) == []
    assert _worst(data, out) <= 40, "看得到的畫面變了"
    with fitz.open(stream=data) as a, fitz.open(stream=out) as b:
        assert (a[0].cropbox, a[0].mediabox, a[0].rotation) == (b[0].cropbox, b[0].mediabox, b[0].rotation)


def test_text_is_listed_and_really_gone_from_the_file():
    data = _doc("text")
    assert _scan(data)[0]["text"] == "OUTSIDE-WORDS"
    out = _clean(data)[1]
    with fitz.open(stream=out) as d:
        d[0].set_cropbox(d[0].mediabox)
        assert "OUTSIDE" not in d[0].get_text() and "visible" in d[0].get_text()
        assert not any(b"OUTSIDE-WORDS" in (d.xref_stream(x) or b"") for x in range(1, d.xref_length()) if d.xref_is_stream(x))


def test_letter_on_the_edge_is_kept():
    data = _doc("text", "straddle")
    assert _scan(data)[0]["texts"] == 1
    out = _clean(data)[1]
    assert _worst(data, out) == 0
    with fitz.open(stream=out) as d:
        d[0].set_cropbox(d[0].mediabox)
        assert "Wide" in d[0].get_text()


@pytest.mark.parametrize("case", ["no-crop", "nothing-outside", "blank-image", "same-size"])
def test_pages_with_nothing_outside_are_not_listed(case):
    data = {"no-crop": lambda: _doc("text", "image", crop=None), "nothing-outside": lambda: _doc("background"),
            "blank-image": lambda: _doc("blank-image"),
            "same-size": lambda: _doc("text", crop=(0, 0, 600, 799.5))}[case]()
    assert _scan(data) == []
    n, out = _clean(data)
    assert n == 0 and _worst(data, out) == 0


def test_inherited_crop_box_and_other_pages_untouched():
    d = fitz.open(stream=_doc("text", crop=None))
    d.insert_pdf(fitz.open(stream=_doc("text", "image", crop=None)))
    parent = int(d.xref_get_key(d.page_xref(0), "Parent")[1].split()[0])
    d.xref_set_key(parent, "CropBox", "[100 100 500 700]")
    d.xref_set_key(d.page_xref(1), "CropBox", "[0 0 600 800]")
    data = d.tobytes()
    assert [r["page"] for r in _scan(data)] == [1]
    out = _clean(data)[1]
    assert _scan(out) == [] and _worst(data, out) == 0


def test_image_shared_with_an_uncropped_page_keeps_its_full_picture():
    d = fitz.open(stream=_doc("image"))
    q = d.new_page(width=600, height=800)
    q.insert_image(fitz.Rect(20, 400, 350, 600), xref=d[0].get_images()[0][0])
    data = d.tobytes()
    out = _clean(data)[1]
    assert _scan(out) == [] and _worst(data, out) <= 40


@pytest.mark.parametrize("size", [(1, 1), (1, 64), (64, 1), (12, 16)])
@pytest.mark.parametrize("alpha", [False, True])
def test_coarse_background_image_keeps_its_look(size, alpha):
    """用很小的圖拉成整頁底色或漸層：框外要清掉，框內不變。"""
    im = Image.new("RGBA" if alpha else "RGB", size)
    for x in range(size[0]):
        for y in range(size[1]):
            im.putpixel((x, y), (200, 40 + 3 * x + 2 * y, 90) + ((150,) if alpha else ()))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    d = fitz.open(stream=_doc("text", "image"))
    d[0].insert_image(fitz.Rect(-100, -100, 500, 700), stream=buf.getvalue(), keep_proportion=False, overlay=False)
    data = d.tobytes()
    out = _clean(data)[1]
    assert _scan(out) == [] and _worst(data, out) <= 40


@pytest.mark.parametrize("space", ["Separation", "DeviceN"])
def test_spot_color_image_is_cleaned(space):
    """特別色的圖不能直接改畫素，要先轉換；看得到的畫面不變。"""
    d = fitz.open(stream=_doc("image", "text"))
    x, fn = d[0].get_images()[0][0], d.get_new_xref()
    d.update_object(fn, "<</FunctionType 2/Domain[0 1]/C0[0 0 0 0]/C1[0 .8 .6 0]/N 1>>")
    name = "/Spot" if space == "Separation" else "[/Spot]"
    d.update_object(x, "<</Type/XObject/Subtype/Image/Width 300/Height 200/BitsPerComponent 8"
                       f"/ColorSpace[/{space} {name}/DeviceCMYK {fn} 0 R]>>")
    d.update_stream(x, bytes((i // 20 % 2) * 200 for i in range(300)) * 200)
    data = d.tobytes()
    assert _scan(data)[0]["images"] == 1
    out = _clean(data)[1]
    assert _scan(out) == [] and _worst(data, out) <= 40


def test_page_that_cannot_be_cleaned_is_reported(client, monkeypatch):
    """某一頁的圖清不掉：其他頁照清、這一頁列出來，不留下清除用的標記，也不可以整份失敗。"""
    d = fitz.open(stream=_doc("image", "text"))
    d.insert_pdf(fitz.open(stream=_doc("text")))
    data, real = d.tobytes(), C._prepare_images

    def boom(u):
        if u.page.number == 0:
            u.page.add_redact_annot(fitz.Rect(150, 250, 300, 350), fill=False)
            raise RuntimeError("x")
        real(u)
    monkeypatch.setattr(C, "_prepare_images", boom)
    r = client.post("/tools/pdf-hidden-scan/scan", files={"file": ("a.pdf", data, "application/pdf")}).json()
    c = client.post("/tools/pdf-hidden-scan/clean", json={"upload_id": r["upload_id"], "strip": ["cropped_content"]}).json()
    assert c["failed_pages"] == [1] and c["removed"]["cropped_content"] == 1
    out = client.get(c["download_url"]).content
    assert _worst(data, out) == 0
    rows = _scan(out)
    assert [(x["page"], x["texts"], x["images"]) for x in rows] == [(1, 0, 1)]
    with fitz.open(stream=out) as q:
        assert not list(q[0].annots()) and "visible" in q[0].get_text()


def test_stencil_image_outside_is_found_and_removed():
    """單色遮罩圖（用填色畫出來的圖）也算圖片。"""
    d = fitz.open(stream=_doc("image"))
    x = d[0].get_images()[0][0]
    d.update_object(x, "<</Type/XObject/Subtype/Image/Width 80/Height 40/ImageMask true/BitsPerComponent 1>>")
    d.update_stream(x, b"\xf0" * 400)
    data = d.tobytes()
    assert [(r["images"], r["drawings"]) for r in _scan(data)] == [(1, 0)]
    out = _clean(data)[1]
    assert _scan(out) == [] and _worst(data, out) <= 40


def test_page_api_and_clean_endpoint(client):
    """網頁掃描（隔離子行程）→ 清除 → 下載；對外 API 預設不附縮圖。"""
    data = _doc("text", "image", "line")
    f = {"file": ("a.pdf", data, "application/pdf")}
    r = client.post("/tools/pdf-hidden-scan/scan", files=f).json()
    row = r["findings"]["cropped_content"][0]
    assert (row["page"], row["texts"], row["images"], row["drawings"]) == (1, 1, 1, 1) and row["thumb"]
    c = client.post("/tools/pdf-hidden-scan/clean", json={"upload_id": r["upload_id"], "strip": ["cropped_content"]}).json()
    assert c["removed"]["cropped_content"] == 1
    out = client.get(c["download_url"]).content
    assert _scan(out) == [] and _worst(data, out) <= 40
    api = "/tools/pdf-hidden-scan/api/pdf-hidden-scan"
    plain = client.post(api, files=f).json()
    assert plain["totals"]["cropped_content"] == 1 and "thumb" not in plain["findings"]["cropped_content"][0]
    assert client.post(api, files=f, data={"thumbs": "true"}).json()["findings"]["cropped_content"][0]["thumb"]


def test_all_categories_cleaned_together(client):
    data = _doc("text", "image", "line", "alpha")
    r = client.post("/tools/pdf-hidden-scan/scan", files={"file": ("a.pdf", data, "application/pdf")}).json()
    c = client.post("/tools/pdf-hidden-scan/clean", json={"upload_id": r["upload_id"], "strip": [
        "js", "embeds", "uri", "launch", "hidden_text", "annots", "3d", "hidden_images", "cropped_content"]}).json()
    out = client.get(c["download_url"]).content
    assert _scan(out) == [] and _worst(data, out) <= 40


def test_existing_redaction_marks_are_not_applied():
    d = fitz.open(stream=_doc("text"))
    d[0].add_redact_annot(fitz.Rect(90, 180, 180, 210))
    data = d.tobytes()
    out = _clean(data)[1]
    with fitz.open(stream=out) as r:
        assert "visible" in r[0].get_text()
        assert [a.type[0] for a in r[0].annots()] == [fitz.PDF_ANNOT_REDACT]


def test_links_and_annotations_inside_the_box_survive():
    d = fitz.open(stream=_doc("text", "image"))
    d[0].insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(50, 100, 150, 130), "uri": "https://example.com/"})
    d[0].add_highlight_annot(fitz.Rect(100, 185, 150, 205))
    out = _clean(d.tobytes())[1]
    with fitz.open(stream=out) as r:
        assert [x["uri"] for x in r[0].get_links()] == ["https://example.com/"]
        assert len(list(r[0].annots())) == 1


def test_scan_leaves_the_document_as_it_was():
    with fitz.open(stream=_doc("text", "image", rot=90)) as d:
        before = (d[0].cropbox, d[0].rotation, d.xref_object(d[0].xref))
        C.scan(d)
        assert (d[0].cropbox, d[0].rotation, d.xref_object(d[0].xref)) == before


def test_thumbnail_limit(monkeypatch):
    monkeypatch.setattr(C, "MAX_THUMBS", 1)
    d = fitz.open(stream=_doc("text"))
    d.insert_pdf(fitz.open(stream=_doc("text")))
    rows = _scan(d.tobytes())
    assert [("thumb" in r) for r in rows] == [True, False]
    assert all("thumb" not in r for r in _scan(d.tobytes(), with_thumbs=False))
