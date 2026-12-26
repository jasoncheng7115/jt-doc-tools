"""越南文介面（v1.17.96）—— 真的瀏覽器：選得到、記得住、側欄與按鈕沒有被長字撐破。"""
from __future__ import annotations

import importlib.util

import pytest

from tests.test_language_and_upload_scan_browser import _go, _tab
from tests.test_mcp_admin_browser import _browser, _open, live  # noqa: F401

pytestmark = pytest.mark.skipif(
    _browser() is None or importlib.util.find_spec("websockets") is None, reason="沒有 chromium / websockets")

PAGES = ["/", "/tools/pdf-nup/", "/tools/pdf-stamp/", "/tools/pdf-editor/", "/tools/pdf-watermark/", "/tools/pdf-ocr/",
         "/tools/doc-deident/", "/tools/official-doc/", "/tools/pdf-seam-stamp/", "/admin/branding", "/my-jobs"]
#: 看得到、裡面有字、而且字超出按鈕本身的按鈕
SPILL = """[...document.querySelectorAll('button, a.btn, .btn')].filter((b) => b.offsetParent && b.textContent.trim()
  && getComputedStyle(b).overflow === 'visible' && b.clientWidth && b.scrollWidth > b.clientWidth + 2)
  .map((b) => b.textContent.trim().slice(0, 40))"""


@pytest.mark.parametrize("width", [1280, 390])
def test_pages_fit_in_vietnamese(live, width):  # noqa: F811
    port, cdp = live
    base = f"http://127.0.0.1:{port}"
    bad = []
    with _open(cdp) as ws:
        t = _tab(ws, base, width=width, locale="vi")
        for i, path in enumerate(PAGES):
            _go(t, base + path, "document.readyState === 'complete'")
            assert t.js("document.documentElement.lang") == "vi", path
            spill = t.js(SPILL)
            if spill:
                bad.append((path, "按鈕字超出", spill[:5]))
            wide = t.js("""[...document.querySelectorAll('.sidebar summary')]
                .filter((x) => x.offsetParent && x.scrollWidth > x.clientWidth + 1).map((x) => x.innerText)""")
            if wide:
                bad.append((path, "側欄分類標題太長", wide))
            # 改視窗寬度後第一頁要等一下才套用
            if width < 600 and not t.wait_for(f"document.documentElement.scrollWidth <= {width} + 1"):
                bad.append((path, "橫向捲動", t.js("document.documentElement.scrollWidth")))
            t.shot(f"vi_{width}_{i:02d}", width)            # 會還原視窗寬度，放最後
            t.send("Emulation.setDeviceMetricsOverride",
                   {"width": width, "height": 900, "deviceScaleFactor": 1, "mobile": width < 600})
    assert not bad, bad
