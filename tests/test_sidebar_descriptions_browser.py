"""左側選單只顯示名稱、「外觀與識別」用舊名稱也搜得到（v1.17.95）—— 真的瀏覽器。"""
from __future__ import annotations

import importlib.util

import pytest

from tests.test_language_and_upload_scan_browser import _go, _tab
from tests.test_mcp_admin_browser import _browser, _open, live  # noqa: F401

pytestmark = pytest.mark.skipif(
    _browser() is None or importlib.util.find_spec("websockets") is None, reason="沒有 chromium / websockets")

ITEMS = "[...document.querySelectorAll('.sidebar .sb-item')].filter((x) => x.offsetParent)"
DESCS = "[...document.querySelectorAll('.sidebar .sb-item-desc')].filter((x) => x.offsetParent).length"
HEIGHT = "document.querySelector('.sidebar-scroll').scrollHeight"


def _click(t, v):
    t.js(f"document.querySelector('[data-sidebar-desc=\"{v}\"]').click(), 1")
    assert t.wait_for(f"document.documentElement.dataset.sbDesc === '{v}'")
    # 訊息只有選項名稱：示意圖裡的字（站台名稱、範例項目）不可以混進來
    name = {"on": "顯示名稱與說明", "off": "只顯示名稱"}[v]
    assert t.wait_for(f"document.getElementById('descStatus').textContent === '已套用：{name}'"), (
        t.js("document.getElementById('descStatus').textContent"))


def test_names_only_hides_every_description_and_saves_space(live):  # noqa: F811
    port, cdp = live
    base = f"http://127.0.0.1:{port}"
    with _open(cdp) as ws:
        t = _tab(ws, base, locale="zh-Hant")
        _go(t, base + "/admin/branding", "!!document.querySelector('[data-sidebar-desc]')")
        assert t.js("document.documentElement.dataset.sbDesc") == "on", "預設要顯示說明"
        n, tall = t.js(ITEMS + ".length"), t.js(HEIGHT)
        assert t.js(DESCS) > 40
        t.shot("sidebar_desc_on", 1280)
        _click(t, "off")
        assert t.js(DESCS) == 0 and t.js(ITEMS + ".length") == n, "只藏說明，項目一個都不可以少"
        assert t.js(HEIGHT) < tall * 0.75, (tall, t.js(HEIGHT))
        vis = t.js("(() => { const a = document.querySelector('.sidebar .sb-item.active').getBoundingClientRect(),"
                   " b = document.querySelector('.sidebar-scroll').getBoundingClientRect();"
                   " return a.top >= b.top - 1 && a.bottom <= b.bottom + 1; })()")
        assert vis, "切換之後目前這一項要看得到"
        t.shot("sidebar_desc_off", 1280)
        _go(t, base + "/", "!!document.querySelector('.sidebar .sb-item[data-tool-id]')")
        assert t.js(DESCS) == 0, "換頁、重新整理之後照舊"
        tip = t.js("(() => { const i = document.querySelector('.sidebar .sb-item[data-tool-id]:not(.is-locked)');"
                   " i.dispatchEvent(new MouseEvent('mouseover', {bubbles: true}));"
                   " return [i.title, i.querySelector('.sb-item-desc').textContent.trim()]; })()")
        assert tip[0] and tip[0] == tip[1], tip
        _go(t, base + "/admin/branding", "!!document.querySelector('[data-sidebar-desc]')")
        _click(t, "on")
        assert t.js(DESCS) > 40
        assert not t.errs, t.errs


@pytest.mark.parametrize("locale,words", [
    ("zh-Hant", ["外觀與識別", "企業 Logo / 識別", "企業 logo", "企業logo", "識別", "favicon", "配色", "主題"]),
    ("en", ["Appearance and branding", "Company logo and identity", "企業 Logo", "theme"]),
    ("ja", ["外観とブランド", "企業ロゴ / ブランド"]),
    ("th", ["รูปลักษณ์และอัตลักษณ์", "โลโก้และอัตลักษณ์บริษัท"]),
])
def test_the_old_name_still_finds_the_page(live, locale, words):  # noqa: F811
    port, cdp = live
    base = f"http://127.0.0.1:{port}"
    with _open(cdp) as ws:
        t = _tab(ws, base, locale=locale)
        _go(t, base + "/admin/branding", "!!document.querySelector('[data-sidebar-desc]')")
        assert t.js("document.querySelector('h1').textContent.trim()") == words[0]
        t.shot(f"appearance_{locale}", 1280)
        for w in words:
            t.js("(() => { const s = document.getElementById('sidebarSearch');"
                 f" s.value = {w!r}; s.dispatchEvent(new Event('input')); return 1; }})()")
            assert t.js("!!document.querySelector('.sidebar .sb-item[href=\"/admin/branding\"]').offsetParent"), w
