"""文字浮水印自動換行（v1.17.62；2026-12-07 使用者：字很多會超過頁面外，要換行，預設勾選）。

判準：
* 換行之後，文字圖（含旋轉）的外框落在頁面裡（四邊各留 5%）。
* 短的文字原樣不動；原本的換行保留；中文標點不放在行首；英文以字為單位，不在字中間切（除非一個字比一行還寬）。
* 預設開；網頁、預覽、對外 API、MCP 都收這個選項，關掉就照舊一整行。
* 指定位置的拖曳框用的文字圖跟實際加上去的是同一套換行。
"""
from __future__ import annotations

import fitz
import pytest

from app.tools.pdf_watermark import service as s

LONG = ("本文件為機密資料，僅供內部人員參考使用，未經許可不得複製、轉載或對外提供，"
        "違者依法追究責任 CONFIDENTIAL DO NOT DISTRIBUTE")


def _fits(text, size, rot, pw=210.0, ph=297.0):
    _png, w, h = s._render_text_png(text, "#cc0000", size, "")
    rw, rh = s._rotated_size(w, h, rot)
    return rw <= pw * s._FIT_RATIO + 0.5 and rh <= ph * s._FIT_RATIO + 0.5


@pytest.mark.parametrize("rot", [0, 30, 45, 90])
def test_long_text_is_wrapped_to_fit_the_page(rot):
    out = s.fit_text(LONG, 36, "", bold=False, italic=False, rotation_deg=rot, page_w_mm=210, page_h_mm=297)
    assert "\n" in out, "長文字要折行"
    assert _fits(out, 36, rot), "折完之後（含旋轉）要落在頁面裡"
    assert not _fits(LONG, 36, rot), "前提：不折的話放不下 —— 不然這條測試量不到東西"
    assert out.replace("\n", "").replace(" ", "") == LONG.replace(" ", ""), "不可以丟字"


def test_short_text_is_left_alone():
    assert s.fit_text("機密", 48, "", bold=False, italic=False, rotation_deg=30,
                      page_w_mm=210, page_h_mm=297) == "機密"


def test_punctuation_never_starts_a_line():
    out = s.fit_text(LONG, 36, "", bold=False, italic=False, rotation_deg=30, page_w_mm=210, page_h_mm=297)
    for line in out.split("\n")[1:]:
        assert line[:1] not in "，。、；：！？", ("標點跑到行首", out)


def test_english_words_are_not_split():
    font = s._load_font("", 100, text="CONFIDENTIAL")
    out = s.wrap_text("CONFIDENTIAL DO NOT DISTRIBUTE", font, font.getlength("CONFIDENTIAL DO"))
    assert out.split("\n") == ["CONFIDENTIAL DO", "NOT DISTRIBUTE"], out


def test_a_word_wider_than_a_line_is_broken_by_letters():
    font = s._load_font("", 100, text="SUPERCALIFRAGILISTIC")
    out = s.wrap_text("SUPERCALIFRAGILISTIC", font, font.getlength("SUPERCAL"))
    assert len(out.split("\n")) >= 3 and out.replace("\n", "") == "SUPERCALIFRAGILISTIC"


def test_existing_line_breaks_are_kept():
    font = s._load_font("", 100, text="機密")
    assert s.wrap_text("第一行\n第二行", font, 10_000) == "第一行\n第二行"


def _wm_box(path):
    with fitz.open(str(path)) as d:
        page = d[0]
        infos = page.get_image_info()
        return page.rect, infos[0]["bbox"] if infos else None


def _pdf(tmp_path):
    p = tmp_path / "in.pdf"
    d = fitz.open()
    d.new_page(width=595, height=842)
    d.save(str(p))
    d.close()
    return p


@pytest.mark.parametrize("wrap", [True, False])
def test_single_watermark_stays_on_the_page_only_when_wrapping(tmp_path, wrap):
    src = _pdf(tmp_path)
    out = tmp_path / "out.pdf"
    params = s.WatermarkParams(mode="single", rotation_deg=30, text=LONG, text_size_pt=36,
                               x_mm=20, y_mm=60, width_mm=170, height_mm=40, text_wrap=wrap)
    s.apply_watermark(src, out, None, params)
    rect, box = _wm_box(out)
    w_pt, h_pt = box[2] - box[0], box[3] - box[1]
    if wrap:
        assert w_pt <= rect.width and h_pt <= rect.height, ("換行後浮水印要放得進頁面", box)
    else:
        assert w_pt > rect.width, ("不換行時這段文字本來就超出頁面寬（對照組）", box)


def test_defaults_are_on():
    assert s.WatermarkParams().text_wrap is True
    from app.tools.pdf_watermark.router import _parse_params
    assert _parse_params('{"text": "x"}').text_wrap is True, "沒帶欄位要當作開"
    assert _parse_params('{"text": "x", "text_wrap": false}').text_wrap is False


def test_api_accepts_text_wrap(client):
    from tests.conftest import _make_pdf
    for val, expect_multi in (("true", True), ("false", False)):
        r = client.post("/tools/pdf-watermark/api/pdf-watermark",
                        files={"file": ("a.pdf", _make_pdf(1), "application/pdf")},
                        data={"text": LONG, "mode": "single", "text_size_pt": "36", "text_wrap": val})
        assert r.status_code == 200, r.text
        with fitz.open(stream=r.content, filetype="pdf") as d:
            box = d[0].get_image_info()[0]["bbox"]
            fits = (box[2] - box[0]) <= d[0].rect.width
        assert fits is expect_multi, (val, box)


def test_text_png_wraps_like_the_real_thing(client):
    """拖曳框的文字圖跟實際加上去的是同一套換行：帶了頁面尺寸就折，一樣高。"""
    from io import BytesIO
    from PIL import Image
    base = {"text": LONG, "size": "36", "rotation": "30"}
    one = client.get("/tools/pdf-watermark/text-png", params={**base, "wrap": "false"})
    many = client.get("/tools/pdf-watermark/text-png",
                      params={**base, "wrap": "true", "page_w_mm": "210", "page_h_mm": "297"})
    assert one.status_code == 200 and many.status_code == 200
    h1 = Image.open(BytesIO(one.content)).size[1]
    w2, h2 = Image.open(BytesIO(many.content)).size
    expect = s.fit_text(LONG, 36, "", bold=False, italic=False, rotation_deg=30, page_w_mm=210, page_h_mm=297)
    _png, ew, eh = s._render_text_png(expect, "#cc0000", 36, "")
    assert h2 > h1 * 2, "換行後文字圖要變高（多行）"
    assert abs(w2 * 25.4 / 300 - ew) < 0.5 and abs(h2 * 25.4 / 300 - eh) < 0.5, "要跟實際加浮水印同一套換行"


def test_mcp_exposes_text_wrap():
    from app.mcp import registry
    tool = next(t for t in registry.TOOLS if t.name == "pdf_watermark")
    assert tool.params["text_wrap"]["default"] is True


def test_page_has_the_checkbox_checked_by_default(client):
    html = client.get("/tools/pdf-watermark/").text
    assert 'id="wm-text-wrap" checked' in html


def test_default_font_size_is_18():
    """預設字級 18 pt（2026-12-07 使用者：預設字太大，改 32、再改 18）—— 每一個入口都一樣。"""
    import importlib
    import inspect
    from app.mcp import registry
    router = importlib.import_module("app.tools.pdf_watermark.router")
    assert s.WatermarkParams().text_size_pt == 18.0
    assert router._parse_params('{"text": "x"}').text_size_pt == 18.0
    assert inspect.signature(router.text_png).parameters["size"].default == 18.0
    assert inspect.signature(router.api_pdf_watermark).parameters["text_size_pt"].default.default == 18.0
    tool = next(t for t in registry.TOOLS if t.name == "pdf_watermark")
    assert tool.params["text_size_pt"]["default"] == 18


def test_page_default_font_size_is_18(client):
    html = client.get("/tools/pdf-watermark/").text
    assert 'id="wm-text-size" type="range" min="12" max="200" value="18"' in html
    assert 'id="wm-text-size-num" type="number" min="12" max="200" value="18"' in html
