"""文字浮水印自動換行的畫面接線（真瀏覽器，v1.17.62）。

指定位置模式：拖曳框用伺服器畫的文字圖，大小照文字圖的實際大小 —— 勾著「自動換行」時長文字
折成多行、框落在紙面裡；取消勾選就變回一整行。
"""
from __future__ import annotations

import os
import tempfile

import pytest

from tests.test_pdf_unlock_e2e import page  # noqa: F401 —— 共用的實例＋瀏覽器 fixture

LONG = ("本文件為機密資料，僅供內部人員參考使用，未經許可不得複製、轉載或對外提供，"
        "違者依法追究責任 CONFIDENTIAL DO NOT DISTRIBUTE")


def _pdf() -> str:
    import fitz
    from tools.browser_probe import uploadable_dir
    d = fitz.open()
    d.new_page(width=595, height=842)
    path = os.path.join(uploadable_dir() or tempfile.gettempdir(), "wm-wrap-test.pdf")
    d.save(path)
    d.close()
    return path


def test_long_text_wraps_in_the_position_editor(page):  # noqa: F811
    goto, ev, wait, set_file = page
    goto("/tools/pdf-watermark/")
    assert ev("document.getElementById('wm-text-wrap').checked") is True, "預設要勾"
    ev("document.querySelector('input[name=source][value=text]').click()")
    set_file("#wmUpload-input", _pdf())
    assert wait("typeof firstFile === 'function' ? !!firstFile() : !!document.querySelector('#wmUpload-input').files.length", 20)
    # 字級設 36（預設 18 時這段只折成三行，框不夠高、量不出換行）
    ev("""(() => { const z = document.getElementById('wm-text-size'); z.value = '36';
        z.dispatchEvent(new Event('input')); })()""")
    ev(f"""(() => {{ const t = document.getElementById('wm-text'); t.value = {LONG!r};
        t.dispatchEvent(new Event('input')); }})()""")
    ev("document.querySelector('input[name=mode][value=single]').click()")
    # 框跟文字圖的實際大小（300 dpi）一致才算量好 —— 起始的 60×60 預設框不算
    box = ("(() => { if (typeof editor === 'undefined' || !editor) return null;"
           " const v = editor.getValue(), i = editor.$assetImg;"
           " if (!i || !i.complete || !i.naturalWidth) return null;"
           " const nw = i.naturalWidth * 25.4 / 300, nh = i.naturalHeight * 25.4 / 300;"
           " if (Math.abs(nw - v.width_mm) > 1 || Math.abs(nh - v.height_mm) > 1) return null;"
           " return {w: v.width_mm, h: v.height_mm}; })()")
    got = wait(box, 40)
    assert got and got["h"] > 30 and got["w"] < 190, ("勾著換行時拖曳框要折成多行、放得進 A4 寬", got)
    # 取消勾選：變回一整行（拖曳框本身會被夾在紙面裡，所以看高度：只剩一行）
    ev("document.getElementById('wm-text-wrap').click()")
    img_h = ("(() => { const i = editor.$assetImg; return i && i.complete && i.naturalWidth"
             " && /wrap=false/.test(i.src) ? i.naturalHeight * 25.4 / 300 : null; })()")
    h2 = wait(f"(() => {{ const h = {img_h}; return h && h < {got['h']} / 3 ? h : null; }})()", 40)
    assert h2, ("不換行時文字圖要變回一整行（對照組）", ev(img_h))


def test_preview_never_shows_a_broken_image(page):  # noqa: F811
    """預覽還沒好時不可以出現破圖（沒有 src 的 <img> 會畫成破圖＋替代文字；2026-12-07 使用者截圖）。"""
    goto, ev, wait, set_file = page
    goto("/tools/pdf-watermark/")
    # 一開始（還沒有預覽）：圖藏著、先顯示「產生預覽中」—— 機器快的話預覽一下就好，
    # 等到產生中才取樣會看不到這個狀態（CI 2026-12-07），所以在送出前就先看
    assert ev("document.getElementById('sim-image').hidden && !document.getElementById('sim-wait').hidden"), \
        "還沒有預覽時要藏起圖、顯示「產生預覽中」"
    ev("document.querySelector('input[name=source][value=text]').click()")
    set_file("#wmUpload-input", _pdf())
    ev("""(() => { const t = document.getElementById('wm-text'); t.value = '機密';
        t.dispatchEvent(new Event('input')); })()""")
    ok = ("(() => { const i = document.getElementById('sim-image');"
          " return i.hidden || (i.complete && i.naturalWidth > 0); })()")
    import time
    for _ in range(40):          # 產生預覽的那段時間，每 0.25 秒看一次
        assert ev(ok), "預覽還沒好時出現破圖"
        if ev("!document.getElementById('sim-image').hidden"):
            break
        time.sleep(0.25)
    assert wait("(() => { const i = document.getElementById('sim-image');"
                " return !i.hidden && i.naturalWidth > 0 && document.getElementById('sim-wait').hidden; })()", 40), \
        "預覽載好之後要顯示圖、收起「產生預覽中」"
