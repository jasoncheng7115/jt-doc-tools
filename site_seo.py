"""介紹站每一頁的語言對照（hreflang）、正式網址（canonical）與 sitemap.xml。

外部檢視 2026-12-14：搜尋找不到日文版的介紹站。原因是每一頁都沒有告訴搜尋引擎
「這一頁還有哪些語言版本」，日文頁看起來只是一份跟中文首頁無關的頁面。

產生介紹站頁面的四支程式（`build-i18n-page.py`、`build-api-page.py`、
`build-compliance-page.py`、`build-mfp-guide-page.py`）最後都經過 `apply()`，
所以同一頁每一種語言的 `<head>` 都列出全部語言的網址。區塊用註解包起來，
重跑會整段換掉（有些頁的 `<head>` 是從別頁複製來的，不換掉會帶著別頁的網址）。

語言清單只認 `app.core.ui_locale.DOC_LOCALES`。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

BASE = "https://jasoncheng7115.github.io/jt-doc-tools/"
START, END = "<!-- hreflang:start -->", "<!-- hreflang:end -->"
_BLOCK = re.compile(re.escape(START) + r".*?" + re.escape(END) + r"\n?", re.S)


def _langs() -> tuple[str, list[str]]:
    here = Path(__file__).resolve().parent
    for p in (here, here.parent):                      # 公開樹：app/ 在同一層；開發樹：在上一層
        if (p / "app" / "core" / "ui_locale.py").exists() and str(p) not in sys.path:
            sys.path.insert(0, str(p))
    from app.core.ui_locale import DEFAULT_LOCALE, DOC_LOCALES
    return DEFAULT_LOCALE, list(DOC_LOCALES)


def url(page: str, lang: str) -> str:
    default, _ = _langs()
    if lang == default:
        return BASE if page == "index" else f"{BASE}{page}.html"
    return f"{BASE}{page}-{lang}.html"


def block(page: str, lang: str) -> str:
    default, langs = _langs()
    out = [START, f'<link rel="canonical" href="{url(page, lang)}">']
    for code in langs:
        out.append(f'<link rel="alternate" hreflang="{code}" href="{url(page, code)}">')
    out.append(f'<link rel="alternate" hreflang="x-default" href="{url(page, default)}">')
    out.append(END)
    return "\n".join(out) + "\n"


def apply(html: str, page: str, lang: str) -> str:
    """把這一頁的語言對照放進 `<head>`（已有就整段換掉）。"""
    html = _BLOCK.sub("", html)
    i = html.find("</head>")
    if i < 0:
        return html
    return html[:i] + block(page, lang) + html[i:]


def sitemap(pages) -> str:
    """列出每一頁每一種語言，並註明彼此是同一頁的不同語言版本。"""
    default, langs = _langs()
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"'
           ' xmlns:xhtml="http://www.w3.org/1999/xhtml">']
    for page in pages:
        for lang in langs:
            out.append("  <url>")
            out.append(f"    <loc>{url(page, lang)}</loc>")
            for code in langs:
                out.append(f'    <xhtml:link rel="alternate" hreflang="{code}" href="{url(page, code)}"/>')
            out.append(f'    <xhtml:link rel="alternate" hreflang="x-default" href="{url(page, default)}"/>')
            out.append("  </url>")
    out.append("</urlset>")
    return "\n".join(out) + "\n"
