"""只露出一部分的圖片：掃描、清除，清除後看得到的畫面不變。"""
from __future__ import annotations

import io
import math

import fitz
import pytest
from PIL import Image, ImageChops, ImageDraw

from app.core import pdf_clipped_images as C
from app.core import pdf_hidden_images as H

LEFT = "0 0 50 100 re W n"                                       # 只露出左半（圖畫在 0,0 ～ 100,100）
CIRCLE = ("100 50 m 100 77.6 77.6 100 50 100 c 22.4 100 0 77.6 0 50 c "
          "0 22.4 22.4 0 50 0 c 77.6 0 100 22.4 100 50 c h W n")


def _photo(mode="RGB", secret=(500, 100, 740, 700)) -> Image.Image:
    """800×800：左半漸層，右半（平常看不到）有黑白條紋。"""
    im = Image.merge("RGB", [Image.linear_gradient("L").resize((800, 800)),
                             Image.linear_gradient("L").rotate(90).resize((800, 800)),
                             Image.new("L", (800, 800), 120)])
    d = ImageDraw.Draw(im)
    for y in range(secret[1], secret[3], 40):
        d.rectangle((secret[0], y, secret[2], y + 18), fill=(250, 250, 250))
        d.rectangle((secret[0], y + 20, secret[2], y + 38), fill=(5, 5, 5))
    return im.convert(mode)


def _bytes(im, fmt="PNG", **kw) -> bytes:
    b = io.BytesIO()
    im.save(b, fmt, **kw)
    return b.getvalue()


def _page(doc, stream, clips, *, rotate=0, media=(300, 300), at="1 0 0 1 100 100 cm", name="Im"):
    """把圖放進一頁，每個 `clips` 各畫一次；裁切路徑寫在圖片 100×100 的座標裡。"""
    page = doc.new_page(width=media[0], height=media[1])
    xref = page.insert_image(fitz.Rect(0, 0, 10, 10), stream=stream) if isinstance(stream, bytes) else stream
    if not isinstance(stream, bytes):
        doc.xref_set_key(page.xref, "Resources", f"<</XObject<</{name} {xref} 0 R>>>>")
    else:
        name = next(i[7] for i in page.get_images(full=True) if i[0] == xref)
    c, s = math.cos(math.radians(rotate)), math.sin(math.radians(rotate))
    body = "".join(f"q {at} {c:.5f} {s:.5f} {-s:.5f} {c:.5f} 0 0 cm {clip} 100 0 0 100 0 0 cm /{name} Do Q\n"
                   for clip in clips)
    x = doc.get_new_xref()
    doc.update_object(x, "<<>>")
    doc.update_stream(x, body.encode())
    page.set_contents(x)
    return xref


def _reopen(doc) -> fitz.Document:
    return fitz.open("pdf", doc.tobytes(garbage=4, deflate=True))


def _doc(*clips, im=None, **kw):
    d = fitz.open()
    _page(d, _bytes(im or _photo()), clips or (LEFT,), **kw)
    return _reopen(d)


def _render(doc, zoom=2.0):
    out = []
    for p in doc:
        pix = p.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
        out.append(Image.frombytes("RGB", (pix.width, pix.height), pix.samples))
    return out


def _same(a, b, tol=5):
    for x, y in zip(a, b, strict=True):
        diff = ImageChops.difference(x, y)
        worst = max(hi for _, hi in diff.getextrema())
        assert worst <= tol, f"看得到的畫面變了：{x.size} 最大差 {worst}，{sum(diff.convert('L').histogram()[3:])} 點"


def _clean(doc):
    """清除 → 存檔 → 重開；一併確認看得到的畫面不變、再掃一次是空的。"""
    before = {z: _render(doc, z) for z in (0.7, 2.0, 5.0)}
    n, failed = C.remove(doc)
    out = _reopen(doc)
    for z, pages in before.items():
        _same(pages, _render(out, z))
    assert C.scan(out) == [] and failed == []
    return n, out


def _right_half_is_blank(doc, x=None):
    x = x or next(i[0] for p in doc for i in p.get_images(full=True))
    pix = fitz.Pixmap(fitz.csRGB, fitz.Pixmap(doc, x))
    im = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    part = im.crop((int(im.width * 0.55), 0, im.width, im.height))
    return max(hi - lo for lo, hi in part.getextrema()) == 0


# ------------------------------------------------------------------ 掃描

def test_half_hidden_image_is_listed():
    rows = C.scan(_doc())
    assert len(rows) == 1
    assert {k: rows[0][k] for k in ("pages", "width", "height", "visible")} == {
        "pages": [1], "width": 800, "height": 800, "visible": 50}
    assert rows[0]["thumb"].startswith("data:image/png;base64,")
    assert "thumb" not in C.scan(_doc(), with_thumbs=False)[0]


@pytest.mark.parametrize("clip, visible", [
    (CIRCLE, 79), ("0 0 50 100 re W* n", 50), ("0 0 100 100 re 20 20 60 60 re W* n", 64),
    ("0 0 80 100 re W n 0 0 100 50 re W n", 40), ("0 0 m 100 0 l 0 100 l h W n", 50),
    ("q 0 0 10 10 re W n Q 0 0 50 100 re W n", 50), ("0 0 50 100 re W n q 1 0 0 1 0 0 cm Q", 50)])
def test_clip_shapes(clip, visible):
    rows = C.scan(_doc(clip))
    assert len(rows) == 1 and abs(rows[0]["visible"] - visible) <= 1, rows


@pytest.mark.parametrize("clip", [
    "", "0 0 100 100 re W n", "-5 -5 200 200 re W n", "0 0 99 100 re W n",
    "q 0 0 20 20 re W n Q", "0 0 20 20 re n", "0 0 20 20 re f"])
def test_fully_shown_images_are_not_listed(clip):
    assert C.scan(_doc(clip)) == []


def test_hidden_part_with_one_colour_is_not_listed():
    im = _photo()
    im.paste((255, 255, 255), (400, 0, 800, 800))
    assert C.scan(_doc(im=im)) == []
    assert C.scan(_doc(im=Image.open(io.BytesIO(_bytes(im, "JPEG", quality=70))))) == []


def test_small_text_in_the_hidden_part_is_enough():
    im = _photo()
    im.paste((255, 255, 255), (400, 0, 800, 800))
    ImageDraw.Draw(im).text((560, 300), "SECRET 1234", fill=(0, 0, 0), font_size=22)
    assert len(C.scan(_doc(im=im))) == 1


def test_all_placements_count_together():
    right = "50 0 50 100 re W n"
    assert C.scan(_doc(LEFT, right)) == []                       # 分兩塊畫、合起來是整張
    assert C.scan(_doc(LEFT, "")) == []
    d = fitz.open()
    x = _page(d, _bytes(_photo()), [LEFT])
    _page(d, x, ["0 0 30 100 re W n"])
    rows = C.scan(_reopen(d))
    assert [r["pages"] for r in rows] == [[1, 2]] and rows[0]["visible"] == 50
    _page(d, x, [right])
    assert C.scan(_reopen(d)) == []


def test_same_picture_shown_in_full_elsewhere_is_not_listed():
    d = fitz.open()
    x = _page(d, _bytes(_photo()), [LEFT])
    copy = d.get_new_xref()
    d.update_object(copy, d.xref_object(x))
    d.update_stream(copy, d.xref_stream_raw(x), compress=False)
    d.xref_copy(x, copy)
    _page(d, copy, [""])
    assert C.scan(fitz.open("pdf", d.tobytes())) == []


def test_part_beyond_the_paper_is_listed_but_crop_box_is_left_to_the_other_check():
    assert C.scan(_doc("", at="1 0 0 1 250 100 cm"))[0]["visible"] == 50
    d = _doc("")
    d[0].set_cropbox(fitz.Rect(0, 0, 150, 300))
    assert C.scan(_reopen(d)) == []


def test_form_bounding_box_clips_too():
    d = fitz.open()
    x = _page(d, _bytes(_photo()), [""])
    f = d.get_new_xref()
    d.update_object(f, f"<</Type/XObject/Subtype/Form/BBox[0 0 50 100]/Resources<</XObject<</Im {x} 0 R>>>>>>")
    d.update_stream(f, b"q 100 0 0 100 0 0 cm /Im Do Q")
    d.xref_set_key(d[0].xref, "Resources", f"<</XObject<</Fm {f} 0 R>>>>")
    d.update_stream(d[0].get_contents()[0], b"q 1 0 0 1 100 100 cm /Fm Do Q")
    d = _reopen(d)
    assert C.scan(d)[0]["visible"] == 50
    n, out = _clean(d)
    assert n == 1 and _right_half_is_blank(out)


def test_images_that_do_not_show_at_all_belong_to_the_other_check():
    d = _doc("", at="1 0 0 1 5000 5000 cm")
    assert C.scan(d) == [] and H.find(d)[0]["reason"] == "outside-page"


def test_too_complex_clip_is_treated_as_shown(monkeypatch):
    monkeypatch.setattr(H, "MAX_CLIP_OPS", 3)
    assert C.scan(_doc(CIRCLE)) == []


# ------------------------------------------------------------------ 清除

@pytest.mark.parametrize("rotate", [0, 90, 180, 270, 30])
@pytest.mark.parametrize("clip", [LEFT, CIRCLE, "0 0 m 100 0 l 0 100 l h W n"])
def test_visible_part_does_not_change(clip, rotate):
    n, out = _clean(_doc(clip, rotate=rotate))
    assert n == 1
    if clip == LEFT:
        assert _right_half_is_blank(out)


@pytest.mark.parametrize("make", [
    lambda: _bytes(_photo("L")), lambda: _bytes(_photo("P")), lambda: _bytes(_photo(), "JPEG", quality=90),
    lambda: _bytes(_photo("CMYK"), "JPEG", quality=90), lambda: _bytes(_photo("L"), "JPEG", quality=90),
    lambda: _bytes(_photo("1")), lambda: _bytes(_photo(), "JPEG2000")],
    ids=["gray", "indexed", "jpeg", "cmyk-jpeg", "gray-jpeg", "one-bit", "jpeg2000"])
def test_every_image_format_can_be_cleaned(make):
    d = fitz.open()
    _page(d, make(), [LEFT])
    d = _reopen(d)
    x = d[0].get_images(full=True)[0][0]
    space = C._components(d, x)
    n, out = _clean(d)
    assert n == 1 and _right_half_is_blank(out)
    assert not space or C._components(out, out[0].get_images(full=True)[0][0]) == space, "色彩空間不可以變"


@pytest.mark.parametrize("mode", ["RGB", "L", "CMYK"])
def test_jpeg2000_is_written_back_losslessly(mode):
    """真實檔案抓到的：JPEG2000 換成別的編碼後畫素雖然相同，有些檢視器縮放的方式不同，看得到的部分會變。
    存回無損的 JPEG2000，各種縮放比例都要一模一樣。"""
    d = fitz.open()
    _page(d, _bytes(Image.effect_noise((800, 800), 90).convert(mode), "JPEG2000", no_jp2=True), [LEFT])
    x = d[0].get_images(full=True)[0][0]
    d.xref_set_key(x, "ColorSpace", C._DEVICE[len(mode)] if mode != "L" else "/DeviceGray")
    d = _reopen(d)
    zooms = (0.5, 1.0, 1.7, 6.0)
    before = {z: _render(d, z) for z in zooms}
    assert C.remove(d) == (1, [])
    out = _reopen(d)
    assert "JPX" in out.xref_get_key(out[0].get_images(full=True)[0][0], "Filter")[1]
    for z in zooms:
        _same(before[z], _render(out, z), tol=0)
    assert _right_half_is_blank(out)


def test_jpeg2000_without_codec_still_cleans(monkeypatch):
    from PIL import features
    d = fitz.open()
    _page(d, _bytes(_photo(), "JPEG2000"), [LEFT])
    d = _reopen(d)
    monkeypatch.setattr(features, "check", lambda name: False)
    assert C.remove(d) == (1, [])
    assert _right_half_is_blank(_reopen(d))


def test_transparency_inside_jpeg2000_is_reported_not_broken():
    """透明度跟圖片存在同一份資料裡的，改寫會弄丟透明度：不動它，列在「沒有清乾淨」。"""
    d = fitz.open()
    x = _page(d, _bytes(_photo(), "JPEG2000"), [LEFT])
    d.xref_set_key(x, "SMaskInData", "1")
    before = _render(d)
    assert C.remove(d) == (0, [1])
    _same(before, _render(_reopen(d)), tol=0)


def _raw_image(d, extra, data):
    x = d.get_new_xref()
    d.update_object(x, f"<</Type/XObject/Subtype/Image/Width 800/Height 800{extra}>>")
    d.update_stream(x, data)
    return x


@pytest.mark.parametrize("decode", ["", "/Decode[1 0]"])
def test_stencil_image(decode):
    d = fitz.open()
    x = _raw_image(d, f"/ImageMask true/BitsPerComponent 1{decode}", _photo("1").tobytes())
    _page(d, x, [LEFT])
    d.update_stream(d[0].get_contents()[0], b"0.8 0.1 0.1 rg " + d[0].read_contents())
    n, out = _clean(_reopen(d))
    assert n == 1


@pytest.mark.parametrize("space", ["/DeviceGray", "[/Indexed/DeviceRGB 1<C01010F0F0E0>]"])
@pytest.mark.parametrize("decode", ["", "/Decode[1 0]"])
def test_one_bit_fax_image(space, decode, monkeypatch):
    from PIL import TiffImagePlugin
    monkeypatch.setattr(TiffImagePlugin, "STRIP_SIZE", 1 << 24)      # 整張放在同一段
    b = io.BytesIO()
    im = _photo("1")
    im.save(b, "TIFF", compression="group4")
    with Image.open(b) as t:
        off, size = t.tag_v2[273][0], t.tag_v2[279][0]
        black_is_1 = "false" if t.tag_v2[262] == 0 else "true"
        assert len(t.tag_v2[273]) == 1
    d = fitz.open()
    x = d.get_new_xref()
    d.update_object(x, f"<</Type/XObject/Subtype/Image/Width 800/Height 800/ColorSpace{space}/BitsPerComponent 1{decode}"
                       ">>")
    d.update_stream(x, b.getvalue()[off:off + size], compress=False, new=False)
    d.xref_set_key(x, "Filter", "/CCITTFaxDecode")               # update_stream 會拿掉，要在後面設
    d.xref_set_key(x, "DecodeParms", f"<</K -1/Columns 800/Rows 800/BlackIs1 {black_is_1}>>")
    _page(d, x, [LEFT])
    n, out = _clean(_reopen(d))
    assert n == 1 and _right_half_is_blank(out)


@pytest.mark.parametrize("decode", ["", "/Decode[1 0 1 0 1 0]"])
def test_decode_array(decode):
    d = fitz.open()
    _page(d, _raw_image(d, f"/ColorSpace/DeviceRGB/BitsPerComponent 8{decode}", _photo().tobytes()), [LEFT])
    n, out = _clean(_reopen(d))
    assert n == 1 and _right_half_is_blank(out)


def test_spot_colour_image():
    d = fitz.open()
    fn = "<</FunctionType 2/Domain[0 1]/C0[0 0 0 0]/C1[0 0.8 0.9 0.1]/N 1>>"
    _page(d, _raw_image(d, f"/ColorSpace[/Separation/Spot/DeviceCMYK {fn}]/BitsPerComponent 8",
                        _photo("L").tobytes()), [LEFT])
    n, out = _clean(_reopen(d))
    assert n == 1 and _right_half_is_blank(out)


def test_soft_mask_is_cleaned_with_the_picture():
    im = _photo()
    im.putalpha(_photo("L"))
    d = _doc(im=im)
    x = d[0].get_images(full=True)[0]
    assert x[1]
    n, out = _clean(d)
    x = out[0].get_images(full=True)[0]
    assert n == 1 and _right_half_is_blank(out) and _right_half_is_blank(out, x[1])


def test_shared_soft_mask_is_left_alone():
    im = _photo()
    im.putalpha(_photo("L"))
    d = fitz.open()
    x = _page(d, _bytes(im), [LEFT])
    other = _photo().transpose(Image.Transpose.FLIP_TOP_BOTTOM)
    y = _page(d, _bytes(other), [""])
    d.xref_set_key(y, "SMask", d.xref_get_key(x, "SMask")[1])
    d.xref_set_key(y, "Mask", "null")
    n, _out = _clean(_reopen(d))
    assert n == 1


def test_other_pictures_under_the_hidden_part_stay():
    d = fitz.open()
    x = _page(d, _bytes(_photo().rotate(90)), [""])
    y = _page(d, _bytes(_photo()), [LEFT])
    d.xref_set_key(d[1].xref, "Resources", f"<</XObject<</Under {x} 0 R/Im {y} 0 R>>>>")
    d.update_stream(d[1].get_contents()[0], b"q 100 0 0 100 100 100 cm /Under Do Q "
                    b"q 1 0 0 1 100 100 cm 0 0 50 100 re W n 100 0 0 100 0 0 cm /Im Do Q")
    n, _out = _clean(_reopen(d))
    assert n == 1


def test_old_data_is_gone_from_the_saved_file():
    d = _doc()
    old = d.xref_stream_raw(d[0].get_images(full=True)[0][0])
    _n, out = _clean(d)
    data = out.tobytes()
    assert old not in data and len([1 for x in range(1, out.xref_length()) if out.xref_is_image(x)]) == 1


def test_one_bad_image_does_not_stop_the_others(monkeypatch):
    d = fitz.open()
    a = _page(d, _bytes(_photo()), [LEFT])
    _page(d, _bytes(_photo().rotate(180)), ["50 0 50 100 re W n"])
    real = C._blank
    monkeypatch.setattr(C, "_blank", lambda doc, x, *k: 1 / 0 if x == a else real(doc, x, *k))
    assert C.remove(d) == (1, [1])


# ------------------------------------------------------------------ 整支工具

def test_tool_scans_in_the_child_process_and_cleans(tmp_path):
    from app.core import pdf_isolate
    from importlib import import_module
    router = import_module("app.tools.pdf_hidden_scan.router")
    src, out = tmp_path / "a.pdf", tmp_path / "b.pdf"
    _doc().save(str(src))
    found = pdf_isolate.run_isolated("hidden_scan", {"src": str(src)}, timeout=60) \
        if pdf_isolate.available() else router._scan_isolated_or_inline(src)
    assert [r["visible"] for r in found["clipped_images"]] == [50] and found["hidden_images"] == []
    removed, failed = router._clean_sync(src, out, {"clipped_images"})
    assert removed["clipped_images"] == 1 and failed == {"cropped_content": [], "clipped_images": []}
    assert router._scan_isolated_or_inline(out)["clipped_images"] == []


@pytest.mark.parametrize("packed", [0, 1])
def test_cleaning_keeps_object_compression(tmp_path, packed):
    """原檔有壓縮物件的，清除後也要壓縮（真實檔案曾從 7.7 MB 變 19 MB）；沒有的不改變存法。"""
    from importlib import import_module
    router = import_module("app.tools.pdf_hidden_scan.router")
    src, out = tmp_path / "a.pdf", tmp_path / "b.pdf"
    _doc().save(str(src), use_objstms=packed)
    router._clean_sync(src, out, {"clipped_images"})
    assert (b"/ObjStm" in src.read_bytes(), b"/ObjStm" in out.read_bytes()) == (bool(packed), bool(packed))
    assert router._scan_isolated_or_inline(out)["clipped_images"] == []
