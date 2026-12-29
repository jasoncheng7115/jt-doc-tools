"""只露出一部分的圖片：掃描頁真的上傳、看縮圖、清除（五種語言、兩種寬度）。"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.core import ui_locale
from tests.test_language_and_upload_scan_browser import _go, _tab
from tests.test_mcp_admin_browser import live, pytestmark  # noqa: F401
from tests.test_mfp_fetch_page_browser import _open
from tests.test_pdf_clipped_images import CIRCLE, LEFT, _doc
from tests.test_pdf_editor_draft_survives_reload import _uploadable_dir
from tests.test_pdf_hidden_images_browser import _pick

CARD = "document.querySelector('.hs-clipped .hs-img')"
TITLE = ("document.querySelector('.strip-chk[value=clipped_images]').closest('.hs-cat')"
         ".querySelector('.hs-cat-head').firstChild.textContent.trim()")


@pytest.mark.parametrize("width", [1280, 390])
@pytest.mark.parametrize("locale", list(ui_locale.SUPPORTED))
def test_scan_page_lists_and_cleans_partly_shown_images(live, locale, width):  # noqa: F811
    port, cdp = live[0], live[1]
    pdf = Path(_uploadable_dir()) / f"clipped-{port}.pdf"             # snap 版瀏覽器讀不到 /tmp
    d = _doc(LEFT)
    d.insert_pdf(_doc(CIRCLE))
    pdf.write_bytes(d.tobytes())
    try:
        with _open(cdp) as ws:
            t = _tab(ws, f"http://127.0.0.1:{port}", width=width, locale=locale)
            t.send("DOM.enable")
            _go(t, f"http://127.0.0.1:{port}/tools/pdf-hidden-scan/")
            _pick(t, "hsUp", pdf)
            assert t.wait_for(f"{CARD} && {CARD}.querySelector('img') && {CARD}.querySelector('img').naturalWidth > 100")
            assert t.js("document.querySelectorAll('.hs-clipped .hs-img').length") == 2
            assert "50%" in t.js(f"{CARD}.innerText")
            assert t.js("document.querySelector('.strip-chk[value=clipped_images]').checked") is True
            assert t.js("document.documentElement.scrollWidth") <= width + 1
            t.js(f"{CARD}.scrollIntoView({{block: 'center'}}), 1")
            t.shot(f"clipped_{locale}_{width}", width)
            t.js("document.getElementById('btnClean').click()")
            assert t.wait_for("!document.getElementById('dlPanel').hidden")
            assert t.js(f"document.getElementById('dlSummary').textContent.includes({TITLE} + ' 2')")
            assert t.js("document.getElementById('dlFailed').hidden") is True
            assert not t.errs, t.errs
    finally:
        pdf.unlink(missing_ok=True)


def test_failed_pages_are_shown_on_separate_lines(live):  # noqa: F811
    """兩類都有沒清乾淨的頁：各一行，不可以擠在一起。"""
    port, cdp = live[0], live[1]
    with _open(cdp) as ws:
        t = _tab(ws, f"http://127.0.0.1:{port}", width=1280, locale="zh-TW")
        _go(t, f"http://127.0.0.1:{port}/tools/pdf-hidden-scan/")
        t.js("document.getElementById('dlPanel').hidden = false; const f = document.getElementById('dlFailed');"
             "f.hidden = false; f.textContent = 'a'; window.one = f.offsetHeight; f.textContent = 'a\\nb'; 1")
        assert t.js("document.getElementById('dlFailed').offsetHeight > window.one * 1.5") is True
