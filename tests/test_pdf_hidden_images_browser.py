"""沒有顯示的圖片：掃描、擷取圖片、浮水印三頁真的操作一次。"""
from __future__ import annotations

from pathlib import Path

import pytest

from tests.test_mcp_admin_browser import live, pytestmark  # noqa: F401
from tests.test_mfp_fetch_page_browser import _Tab, _open
from tests.test_pdf_editor_draft_survives_reload import _uploadable_dir
from tests.test_pdf_hidden_images import _unused


def _go(t, url, width):
    t.send("Emulation.setDeviceMetricsOverride",
           {"width": width, "height": 900, "deviceScaleFactor": 1, "mobile": width < 600})
    t.send("Page.navigate", {"url": url})
    assert t.wait_for(f"location.href === {url!r} && document.readyState === 'complete'"), url


def _pick(t, box, path):
    root = t.send("DOM.getDocument", {"depth": -1})["result"]["root"]["nodeId"]
    node = t.send("DOM.querySelector", {"nodeId": root, "selector": f"#{box}-input"})["result"]["nodeId"]
    t.send("DOM.setFileInputFiles", {"files": [str(path)], "nodeId": node})


def _fits(t, width, what):
    if width < 600:
        w = t.js("document.documentElement.scrollWidth")
        assert w <= width + 1, (what, "橫向捲動", w)


def check(port, cdp, width):
    base = f"http://127.0.0.1:{port}"
    pdf = Path(_uploadable_dir()) / f"hidden-images-{port}.pdf"       # snap 版瀏覽器讀不到 /tmp
    pdf.write_bytes(_unused())
    try:
        _check(base, cdp, width, pdf)
    finally:
        pdf.unlink(missing_ok=True)


def _check(base, cdp, width, pdf):
    with _open(cdp) as ws:
        t = _Tab(ws)
        for m in ("Page.enable", "Runtime.enable", "Log.enable", "DOM.enable"):
            t.send(m)
        t.send("Network.setCookie", {"name": "jtdt_locale", "value": "zh-TW", "url": base})
        # 掃描 → 縮圖 → 清除
        _go(t, base + "/tools/pdf-hidden-scan/", width)
        _pick(t, "hsUp", pdf)
        assert t.wait_for("document.querySelector('.hs-img img') && document.querySelector('.hs-img img').naturalWidth > 0")
        assert "列在頁面資源裡" in t.js("document.querySelector('.hs-img').innerText")
        assert t.js("document.querySelector('.strip-chk[value=hidden_images]').checked") is True
        _fits(t, width, "掃描")
        t.shot(f"hid_scan_{width}", width)
        t.js("document.getElementById('btnClean').click()")
        assert t.wait_for("!document.getElementById('dlPanel').hidden")
        assert "沒有顯示的圖片 1" in t.js("document.getElementById('dlSummary').textContent")
        # 擷取圖片：標示
        _go(t, base + "/tools/pdf-extract-images/", width)
        _pick(t, "upE", pdf)
        assert t.wait_for("document.querySelectorAll('.img-card').length === 2")
        assert t.js("document.querySelectorAll('.img-card.is-hidden .img-hidden-tag').length") == 1
        assert "1" in t.js("document.querySelector('#extract-info .img-hidden-tag').textContent")
        _fits(t, width, "擷取圖片")
        t.shot(f"hid_extract_{width}", width)
        # 浮水印：沒壓平有提醒，壓平沒有
        _go(t, base + "/tools/pdf-watermark/", width)
        t.js("document.querySelector('input[name=source][value=text]').click();"
             "document.getElementById('wm-text').value = 'DRAFT'")
        _pick(t, "wmUpload", pdf)
        assert t.wait_for("pickedFiles.length === 1")
        t.js("document.getElementById('btn-submit').click()")
        assert t.wait_for("!document.getElementById('wm-hidden-warn').hidden", 60)
        assert pdf.name in t.js("document.getElementById('wm-hidden-warn').textContent")
        _fits(t, width, "浮水印")
        t.shot(f"hid_wm_{width}", width)
        t.js("document.getElementById('wm-flatten').checked = true; document.getElementById('btn-submit').click()")
        assert t.wait_for("document.getElementById('wm-hidden-warn').hidden")
        assert t.wait_for("(document.querySelector('#jobProgress').innerText || '').includes('完成')", 60)
        assert t.js("document.getElementById('wm-hidden-warn').hidden") is True
        assert not t.errs, t.errs


@pytest.mark.parametrize("width", [1280, 390])
def test_pages(live, width):  # noqa: F811
    port, cdp = live[:2]
    check(port, cdp, width)
