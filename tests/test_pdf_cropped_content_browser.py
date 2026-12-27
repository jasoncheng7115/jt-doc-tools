"""裁切框外的內容：掃描頁真的上傳、看縮圖、清除（五種語言、兩種寬度）。"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.core import ui_locale
from tests.test_language_and_upload_scan_browser import _go, _tab
from tests.test_mcp_admin_browser import live, pytestmark  # noqa: F401
from tests.test_mfp_fetch_page_browser import _open
from tests.test_pdf_cropped_content import _doc
from tests.test_pdf_editor_draft_survives_reload import _uploadable_dir
from tests.test_pdf_hidden_images_browser import _pick

CARD = "document.querySelector('.hs-pages .hs-img')"


@pytest.mark.parametrize("width", [1280, 390])
@pytest.mark.parametrize("locale", list(ui_locale.SUPPORTED))
def test_scan_page_lists_and_removes_cropped_content(live, locale, width):  # noqa: F811
    port, cdp = live[0], live[1]
    pdf = Path(_uploadable_dir()) / f"cropped-{port}.pdf"             # snap 版瀏覽器讀不到 /tmp
    pdf.write_bytes(_doc("text", "image", "line", "background"))
    try:
        with _open(cdp) as ws:
            t = _tab(ws, f"http://127.0.0.1:{port}", width=width, locale=locale)
            t.send("DOM.enable")
            _go(t, f"http://127.0.0.1:{port}/tools/pdf-hidden-scan/")
            _pick(t, "hsUp", pdf)
            assert t.wait_for(f"{CARD} && {CARD}.querySelector('img') && {CARD}.querySelector('img').naturalWidth > 100")
            text = t.js(f"{CARD}.innerText")
            assert "OUTSIDE-WORDS" in text and text.count("·") == 2, text
            assert t.js("document.querySelector('.strip-chk[value=cropped_content]').checked") is True
            assert t.js("document.documentElement.scrollWidth") <= width + 1
            t.js(f"{CARD}.scrollIntoView({{block: 'center'}}), 1")
            t.shot(f"cropped_{locale}_{width}", width)
            t.js("document.getElementById('btnClean').click()")
            assert t.wait_for("!document.getElementById('dlPanel').hidden")
            assert t.js("document.getElementById('dlSummary').textContent.includes("
                        "document.querySelector('.strip-chk[value=cropped_content]')"
                        ".closest('.hs-cat').querySelector('.hs-cat-head').firstChild.textContent.trim() + ' 1')")
            assert not t.errs, t.errs
    finally:
        pdf.unlink(missing_ok=True)
