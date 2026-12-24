"""下拉選單不管選到什麼字都一樣高：全英數（A4、PDF）跟有中文、日文、泰文的排在同一排要對齊。

行高沒有明定時跟著字型走，備援字型的行高比較大，有中文的會高出幾個像素。"""
from __future__ import annotations

import pytest

from tests.test_mcp_admin_browser import _Tab, _browser, _open, live  # noqa: F401

pytestmark = pytest.mark.skipif(
    _browser() is None or __import__("importlib").util.find_spec("websockets") is None,
    reason="沒有 chromium / websockets")

TEXTS = ["A4", "PDF", "300 dpi", "平台玻璃", "彩色", "カラー", "ไม่หมุนที่นี่"]


@pytest.mark.parametrize("size", [13, 14])
def test_every_option_text_gives_the_same_height(live, size):
    port, cdp = live
    with _open(cdp) as ws:
        t = _Tab(ws)
        for d in ("Runtime", "Page"):
            t.send(f"{d}.enable")
        t.send("Emulation.setDeviceMetricsOverride",
               {"width": 1280, "height": 900, "deviceScaleFactor": 2, "mobile": False})
        t.send("Page.navigate", {"url": f"http://127.0.0.1:{port}/"})
        assert t.wait_for("document.readyState === 'complete' && [...document.styleSheets].some("
                          "s => (s.href || '').includes('platform.css'))")
        rows = t.js("""(() => { const box = document.createElement('div');
          box.style.cssText = 'position:fixed;left:20px;top:20px;z-index:99999;background:#fff;padding:10px';
          document.body.appendChild(box);
          return %s.map(x => { const w = document.createElement('div'); w.className = 'jt-select-wrap';
            const b = document.createElement('button'); b.type = 'button'; b.className = 'jt-select-trigger';
            b.style.fontSize = '%dpx';
            const l = document.createElement('span'); l.className = 'jt-select-label'; l.textContent = x;
            const a = document.createElement('span'); a.className = 'jt-select-arrow';
            b.append(l, a); w.append(b); box.append(w);
            return [x, b.getBoundingClientRect().height]; }); })()""" % (__import__("json").dumps(TEXTS), size))
        t.shot(f"jt_select_heights_{size}", 1280)
        assert len(rows) == len(TEXTS) and all(h > 24 for _x, h in rows)
        assert len({h for _x, h in rows}) == 1, rows
