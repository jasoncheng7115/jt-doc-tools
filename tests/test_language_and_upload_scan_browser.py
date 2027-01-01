"""單機模式的語言按鈕、站台預設語言、上傳檔案檢查頁 —— 在真的瀏覽器裡操作（v1.17.86）。

語言選單原本只放在帳號功能表裡，沒啟用登入的站台沒有那個表：介面變成英文之後切不回來。
"""
from __future__ import annotations

import pytest

from tests.test_mcp_admin_browser import _Tab, _browser, _open, live  # noqa: F401

pytestmark = pytest.mark.skipif(
    _browser() is None or __import__("importlib").util.find_spec("websockets") is None,
    reason="沒有 chromium / websockets")

LOCALES = ["zh-Hant", "en", "ja", "th"]
READY = "document.readyState === 'complete'"


def _tab(ws, base, width=1280, lang=None, locale=None):
    t = _Tab(ws)
    for d in ("Runtime", "Log", "Page", "Network"):
        t.send(f"{d}.enable")
    t.send("Network.clearBrowserCookies")
    t.send("Network.setExtraHTTPHeaders", {"headers": {"Accept-Language": lang} if lang else {}})
    if locale:
        t.send("Network.setCookie", {"name": "jtdt_locale", "value": locale, "url": base})
    t.send("Emulation.setDeviceMetricsOverride",
           {"width": width, "height": 900, "deviceScaleFactor": 1, "mobile": width < 600})
    return t


def _go(t, url, ready="true"):
    t.js("window.__old = 1")
    t.send("Page.navigate", {"url": url})
    assert t.wait_for(f"!window.__old && {READY} && {ready}"), url


def test_switch_language_without_login(live):
    port, cdp = live
    base = f"http://127.0.0.1:{port}"
    with _open(cdp) as ws:
        t = _tab(ws, base, lang="en-US,en;q=0.9")
        _go(t, base + "/")
        assert t.js("document.documentElement.lang") == "en"
        assert t.js("document.getElementById('sbLangTopBtn').innerText.trim()") == "English"
        t.shot("lang_btn_en", 1280)
        t.js("document.getElementById('sbLangTopBtn').click()")
        box = t.js("(() => { const r = document.getElementById('sbLangTopMenu').getBoundingClientRect();"
                   " const e = document.elementFromPoint(r.left + r.width / 2, r.top + 20);"
                   " return [r.width > 100, r.left >= 0, !!e.closest('#sbLangTopMenu')]; })()")
        assert box == [True, True, True], "選單要看得到、不被側欄蓋住"
        names = t.js("[...document.querySelectorAll('#sbLangTopMenu button')].map(b => b.innerText.trim())")
        assert names == ["繁體中文", "English", "日本語", "ไทย", "Tiếng Việt"]
        t.shot("lang_menu_open", 1280)
        t.js("window.__old = 1; document.querySelector('#sbLangTopMenu button[value=\"zh-Hant\"]').click()")
        assert t.wait_for(f"!window.__old && {READY} && document.documentElement.lang === 'zh-Hant'")
        _go(t, base + "/my-jobs")
        assert t.js("document.documentElement.lang") == "zh-Hant", "選過就要記住"
        for loc in LOCALES:                       # 每種語言那一列都不折行、不超出側欄
            t.send("Network.setCookie", {"name": "jtdt_locale", "value": loc, "url": base})
            _go(t, base + "/")
            # 沒有泰文字型的電腦（CI 就是）每個字變成較寬的方框，「通知」折成兩行；拉開字距重現那個寬度
            for gap in ("0px", "8px"):
                fit = t.js("(() => { const b = document.querySelector('.user-bar-anon');"
                           f" document.querySelector('.sb-anon-label').style.letterSpacing = '{gap}';"
                           " return [b.scrollWidth <= b.clientWidth + 1, Math.round(b.getBoundingClientRect().height)]; })()")
                assert fit[0] and fit[1] < 50, (loc, gap, fit)
        assert not t.errs, t.errs


def test_admin_sets_the_site_language(live):
    port, cdp = live
    base = f"http://127.0.0.1:{port}"
    with _open(cdp) as ws:
        t = _tab(ws, base, lang="en-US")
        _go(t, base + "/admin/branding", "!!document.getElementById('localePanel')")
        assert t.js("document.querySelector('[data-site-locale].is-on').dataset.siteLocale") == "browser"
        t.js("document.querySelector('[data-site-locale=\"zh-Hant\"]').click()")
        assert t.wait_for("document.querySelector('[data-site-locale].is-on').dataset.siteLocale === 'zh-Hant'")
        import time; time.sleep(1.2)
        _go(t, base + "/admin/branding", "!!document.getElementById('localePanel')")
        assert t.js("document.documentElement.lang") == "zh-Hant"
        for loc in LOCALES:
            t.send("Network.setCookie", {"name": "jtdt_locale", "value": loc, "url": base})
            _go(t, base + "/admin/branding")
            t.shot(f"branding_{loc}", 1280)
        t.js("document.querySelector('[data-site-locale=\"browser\"]').click()")
        assert t.wait_for("document.querySelector('[data-site-locale].is-on').dataset.siteLocale === 'browser'")
        assert not t.errs, t.errs


@pytest.mark.parametrize("locale", LOCALES)
def test_upload_scan_page(live, locale):
    port, cdp = live
    base = f"http://127.0.0.1:{port}"
    with _open(cdp) as ws:
        t = _tab(ws, base, locale=locale)
        _go(t, base + "/admin/upload-scan", "document.getElementById('usStEngine').textContent !== '…'")
        # 複製的是指令本身：沒有提示符、沒有標籤文字
        t.js("window.__c = []; navigator.clipboard && (navigator.clipboard.writeText = s => { window.__c.push(s); return Promise.resolve(); });"
             "window.copyText && (window.copyText = s => { window.__c.push(s); return Promise.resolve(true); })")
        t.js("document.querySelectorAll('.us-code button').forEach(b => b.click())")
        got = t.js("window.__c")
        assert got and all(c.replace("sudo ", "", 1).startswith("jtdt ") and "\n" not in c for c in got), got
        assert any("av install" in c for c in got) and any("rules install" in c for c in got)
        t.shot(f"upload_scan_{locale}_1280", 1280)
        t.send("Emulation.setDeviceMetricsOverride", {"width": 390, "height": 900, "deviceScaleFactor": 1, "mobile": True})
        _go(t, base + "/admin/upload-scan", "document.getElementById('usStEngine').textContent !== '…'")
        assert t.js("document.documentElement.scrollWidth") <= 391, "390 寬出現橫向捲動"
        t.shot(f"upload_scan_{locale}_390", 390)
        assert not t.errs, t.errs


def test_saving_other_settings_keeps_rules_that_are_on(live):
    """搬到還沒裝 YARA-X 的主機：改別的設定再儲存，原本啟用的文件規則不可以被關掉，也要能自己關掉。設定檔毀損時要有說明。"""
    port, cdp = live
    base = f"http://127.0.0.1:{port}"
    with _open(cdp) as ws:
        t = _tab(ws, base, locale="zh-Hant")
        t.send("Page.addScriptToEvaluateOnNewDocument", {"source": """(() => {
          const real = window.fetch; window.__put = [];
          window.fetch = async (u, o) => {
            if (String(u).includes('/upload-scan/api/settings')) { window.__put.push(JSON.parse(o.body)); return new Response('{"ok":true}', {status: 200}); }
            const r = await real(u, o);
            if (!String(u).includes('/upload-scan/api/status')) return r;
            const d = await r.json();
            d.rules.installed = false; d.settings.rules.enabled = true; d.settings.broken = true;
            return new Response(JSON.stringify(d), {status: 200, headers: {'Content-Type': 'application/json'}});
          }; })()"""})
        _go(t, base + "/admin/upload-scan", "document.getElementById('usStEngine').textContent !== '…'")
        assert t.js("!document.getElementById('usBroken').hidden && document.getElementById('usBroken').innerText.includes('讀不出來')")
        t.js("document.getElementById('usSave').click()")
        assert t.wait_for("window.__put.length === 1")
        assert t.js("window.__put[0].rules.enabled") is True
        import time
        time.sleep(1.2)                                      # 全站的防連點時間
        t.js("document.getElementById('usRulesEnabled').click(); document.getElementById('usSave').click()")
        assert t.wait_for("window.__put.length === 2")
        assert t.js("window.__put[1].rules.enabled") is False
        t.shot("upload_scan_broken_1280", 1280)
