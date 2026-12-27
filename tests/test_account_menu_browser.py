"""每一種語言都要放得下：帳號功能表不超出外框、圖示不可被旁邊的長文字擠扁 —— 真的瀏覽器。"""
from __future__ import annotations

import importlib.util
import json

import pytest

from app.core import ui_locale
from tests.test_api_token_owner_browser import live  # noqa: F401
from tests.test_language_and_upload_scan_browser import _go, _tab
from tests.test_mfp_fetch_page_browser import _browser, _open

pytestmark = pytest.mark.skipif(
    _browser() is None or importlib.util.find_spec("websockets") is None, reason="沒有 chromium / websockets")

#: 選單的外框、每一列的圖示寬度，以及每一列的文字有沒有超出外框或被截短
MEASURE = """JSON.stringify((() => {
  const m = document.getElementById('sbMenu'), b = m.getBoundingClientRect();
  const rows = [...m.querySelectorAll('.sb-menu-item')].filter((x) => x.offsetParent);
  return { left: b.left, right: b.right, vw: innerWidth, rows: rows.map((r) => {
    const parts = [...r.children], svg = r.querySelector('svg');
    const range = document.createRange(); range.selectNodeContents(r);
    return { text: r.innerText.trim(), icon: svg ? svg.getBoundingClientRect().width : null,
             want: svg ? +svg.getAttribute('width') : null, right: range.getBoundingClientRect().right,
             cut: parts.some((p) => p.tagName !== 'svg' && p.scrollWidth > p.clientWidth + 1) };
  }) };
})())"""


@pytest.mark.parametrize("width", [1280, 390])
@pytest.mark.parametrize("locale", list(ui_locale.SUPPORTED))
def test_account_menu_fits_in_every_language(live, locale, width):  # noqa: F811
    port, cdp, tok = live
    base = f"http://127.0.0.1:{port}"
    with _open(cdp) as ws:
        t = _tab(ws, base, width=width, locale=locale)
        t.send("Network.setCookie", {"name": "jtdt_session", "value": tok, "url": base})
        _go(t, base + "/", "!!document.getElementById('sbMenuBtn')")
        if width < 600:                                  # 手機的側欄平常收在畫面外，先拉開
            t.js("document.getElementById('sidebarToggle').click(), 1")
            assert t.wait_for("document.getElementById('sbMenuBtn').getBoundingClientRect().left > 0")
            t.js("new Promise((r) => setTimeout(r, 500))")
        t.js("document.getElementById('sbMenuBtn').click(), document.getElementById('sbLangBtn').click(), 1")
        assert t.wait_for("!document.getElementById('sbLangMenu').hidden")
        got = json.loads(t.js(MEASURE))
        t.shot(f"account_menu_{locale}_{width}", width)
        assert got["left"] >= 0 and got["right"] <= width, got
        assert len(got["rows"]) == 3 + len(ui_locale.SUPPORTED), got
        for r in got["rows"]:
            assert r["icon"] is None or r["icon"] >= r["want"] - 0.5, f"圖示被擠掉了：{r}"
            assert r["right"] <= got["right"] - 6 and not r["cut"], f"文字超出選單或被截短：{r}"
        assert sum(r["icon"] is not None for r in got["rows"]) == 4, "三個項目加目前語言的勾"
        assert not t.errs, t.errs


#: 把收起來的面板也打開，找寬度被壓扁的圖示與字超出外框的按鈕
SQUASHED = """JSON.stringify((() => {
  document.querySelectorAll('[hidden]').forEach((e) => { if (!e.closest('#toolIconSprite')) e.hidden = false; });
  const out = [], near = (e) => (e.closest('button,a,label,summary,h2,h3,div') || e).innerText.trim().slice(0, 50);
  let n = 0;
  document.querySelectorAll('svg[width][height]').forEach((s) => {
    if (!s.getClientRects().length || +s.getAttribute('width') > 48) return;
    n += 1;
    const b = s.getBoundingClientRect();
    if (b.width < b.height * 0.8) out.push(`圖示 ${b.width}x${b.height}：${near(s)}`);
  });
  document.querySelectorAll('.btn').forEach((b) => {
    if (b.getClientRects().length && b.scrollWidth > b.clientWidth + 2 && getComputedStyle(b).overflowX === 'visible')
      out.push(`按鈕文字超出 ${b.scrollWidth - b.clientWidth}px：${near(b)}`);
  });
  return { n, out: [...new Set(out)] };
})())"""


@pytest.mark.parametrize("width", [1280, 390])
@pytest.mark.parametrize("path", ["/", "/workspace", "/tools/business-card-reader/", "/tools/einvoice-scan/",
                                  "/tools/office-editor/", "/tools/markdown-to-doc/", "/admin/system-status",
                                  "/admin/workspace-share", "/admin/vat-db", "/admin/sso"])
def test_long_text_never_squashes_an_icon(live, path, width):  # noqa: F811
    """用字最長的越南文量。"""
    port, cdp, tok = live
    base = f"http://127.0.0.1:{port}"
    with _open(cdp) as ws:
        t = _tab(ws, base, width=width, locale="vi")
        t.send("Network.setCookie", {"name": "jtdt_session", "value": tok, "url": base})
        _go(t, base + path)
        got = json.loads(t.js(SQUASHED))
        assert got["n"] > 20, f"只量到 {got['n']} 個圖示"
        assert not got["out"], f"{path}：" + "\n".join(got["out"])


#: 有泰文字型時，加上聲調符號不會變寬；沒有字型時每個符號各佔一個方框
HAS_THAI_FONT = """(() => { const c = document.createElement('canvas').getContext('2d');
  c.font = getComputedStyle(document.querySelector('.sb-group-name')).font;
  return c.measureText('ก็').width < c.measureText('ก').width * 1.5; })()"""


@pytest.mark.parametrize("locale", list(ui_locale.SUPPORTED))
def test_sidebar_group_names_are_not_cut(live, locale):  # noqa: F811
    """左側選單的分類標題要完整顯示、只佔一行，不可以變成「…」。"""
    port, cdp, tok = live
    base = f"http://127.0.0.1:{port}"
    with _open(cdp) as ws:
        t = _tab(ws, base, width=1280, locale=locale)
        t.send("Network.setCookie", {"name": "jtdt_session", "value": tok, "url": base})
        _go(t, base + "/")
        if locale == "th" and not t.js(HAS_THAI_FONT):
            pytest.skip("這台機器沒有泰文字型，量到的是缺字方框的寬度")
        got = json.loads(t.js("""JSON.stringify([...document.querySelectorAll('.sb-group-name')]
          .filter((e) => e.getClientRects().length).map((e) => ({ text: e.innerText, w: e.clientWidth,
            need: e.scrollWidth, h: e.getBoundingClientRect().height, line: parseFloat(getComputedStyle(e).fontSize) })))"""))
        assert len(got) >= 6, got
        for g in got:
            assert g["need"] <= g["w"], f"標題被截短：{g}"
            assert g["h"] < g["line"] * 2, f"標題折成兩行：{g}"


@pytest.mark.parametrize("width", [1280, 390])
@pytest.mark.parametrize("locale", list(ui_locale.SUPPORTED))
def test_sidebar_description_setting_shows_previews(live, locale, width):  # noqa: F811
    """「外觀與識別」的「左側選單的說明文字」跟同一頁其他設定一樣用示意圖卡片，換配色時一起變。"""
    port, cdp, tok = live
    base = f"http://127.0.0.1:{port}"
    bg = "getComputedStyle(document.querySelector('[data-sidebar-desc=\"on\"] .br-mini')).backgroundImage"
    with _open(cdp) as ws:
        t = _tab(ws, base, width=width, locale=locale)
        t.send("Network.setCookie", {"name": "jtdt_session", "value": tok, "url": base})
        _go(t, base + "/admin/branding", "!!document.querySelector('[data-sidebar-desc]')")
        got = json.loads(t.js("""JSON.stringify([...document.querySelectorAll('[data-sidebar-desc]')].map((b) => {
          const q = (s) => b.querySelectorAll('.br-mini ' + s).length, m = b.querySelector('.br-mini').getBoundingClientRect();
          return { v: b.dataset.sidebarDesc, items: q('.br-mini-item'), small: q('small'), w: m.width, h: m.height,
                   on: b.classList.contains('is-on'), tick: !!b.querySelector('.br-opt-tick').offsetParent,
                   cut: [...b.querySelectorAll('.br-theme-name,.br-theme-desc')].some((e) => e.scrollWidth > e.clientWidth + 1) };
        }))"""))
        assert [g["v"] for g in got] == ["on", "off"]
        assert got[0]["small"] == got[0]["items"] == 2 and got[1]["small"] == 0 and got[1]["items"] == 3, got
        assert all(g["w"] > 100 and g["h"] > 60 and g["on"] == g["tick"] and not g["cut"] for g in got), got
        t.js("document.getElementById('sidebarDescPanel').scrollIntoView(), 1")
        t.shot(f"desc_cards_{locale}_{width}", width)
        old = t.js(bg)
        t.js("document.documentElement.setAttribute('data-sb-theme', 'forest'), 1")
        assert t.js(bg) != old, "示意圖要跟著目前的配色"
        assert not t.errs, t.errs
