"""Markdown 轉辦公文件：圖片只收內嵌的（v1.17.79）。

網址的圖原本由轉檔程式在伺服器上去抓 —— 等於讓上傳 Markdown 的人叫伺服器
連到任何位址（含內網）；相對路徑（`../../…`）會指到伺服器上的檔案。
使用者 2026-12-19 決定：不抓，結果畫面提示。
"""
from __future__ import annotations

import importlib

import pytest

md2 = importlib.import_module("app.tools.markdown_to_doc.router")

PNG = "data:image/png;base64,iVBORw0KGgo="


def _render(text: str) -> tuple[str, int]:
    st: dict = {}
    html = md2._render_md_html(text, "classic", "t", stats=st)
    return html, st["remote_images"]


def test_embedded_image_is_kept():
    html, n = _render(f"![圖]({PNG})")
    assert f'<img src="{PNG}"' in html and n == 0


@pytest.mark.parametrize("src", ["https://example.com/a.png", "http://192.0.2.10/x.png",
                                 "//example.com/a.png", "../../../etc/x.png", "images/a.png",
                                 "file:///etc/passwd"])
def test_other_images_are_not_left_for_the_converter(src):
    html, n = _render(f"前文\n\n![替代文字]({src})\n")
    assert "<img" not in html
    # file: 被 markdown-it 本身擋下（不算圖片）；其他的都要算進略過的張數
    assert n == (0 if src.startswith("file:") else 1)


def test_web_image_becomes_a_link_with_its_alt_text():
    html, _ = _render("![網路圖](https://example.com/a.png)")
    assert '<a href="https://example.com/a.png">[網路圖]</a>' in html


def test_label_is_escaped():
    html, _ = _render('![<b>x</b>](https://example.com/a.png)')
    assert "<b>" not in html


def test_without_stats_argument_still_works():
    assert "<a href" in md2._render_md_html("![a](https://example.com/a.png)", "classic", "t")


def test_api_reports_how_many_were_skipped(client, auth_off, monkeypatch, tmp_path):
    seen = {}

    def fake_pdf(src, dst, timeout=60.0, **kw):
        seen["html"] = src.read_text(encoding="utf-8")
        dst.write_bytes(b"%PDF-1.4\n%%EOF\n")
    monkeypatch.setattr(md2._oc, "convert_to_pdf", fake_pdf)
    r = client.post("/tools/markdown-to-doc/api/markdown-to-doc",
                    data={"text": f"# t\n\n![a](https://example.com/a.png)\n\n![b](x.png)\n\n![c]({PNG})\n",
                          "format": "pdf"})
    assert r.status_code == 200, r.text
    assert r.headers["X-Remote-Images-Skipped"] == "2"
    assert seen["html"].count("<img") == 1


def test_result_page_tells_the_user():
    tpl = (md2.Path(md2.__file__).parent / "templates" / "markdown_to_doc.html").read_text(encoding="utf-8")
    assert 'id="md2ImgNote"' in tpl and "j.remote_images" in tpl
