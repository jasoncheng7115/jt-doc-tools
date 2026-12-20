"""頁面標題（瀏覽器分頁上那一行）要經過 `tr()`。

v1.17.84 做泰文介面時發現：18 個頁面的 `{% block title %}` 直接寫中文，
英文 / 日文 / 泰文介面的分頁標題一直是中文（首頁的「工具首頁」就是其中之一）。
畫面內容逐頁掃描看不到這一行，所以要另外檢查樣板。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from tools.source_text import blocks

ROOT = Path(__file__).resolve().parents[1]
CJK = re.compile(r"[㐀-鿿豈-﫿]")
TR_ARG = re.compile(r"""tr\(\s*'([^']*)'\s*\)|tr\(\s*"([^"]*)"\s*\)""")


def _titles():
    for p in sorted((ROOT / "app").rglob("*.html")):
        s = p.read_text(encoding="utf-8")
        for m in re.finditer(r"\{% block title %\}(.*?)\{% endblock %\}", s, re.S):
            yield p, m.group(1)
        for t in blocks(s, "title"):
            yield p, t


def test_no_hard_coded_chinese_in_page_titles():
    bad = []
    for p, t in _titles():
        plain = re.sub(r"\{\{.*?\}\}|\{%.*?%\}", "", t, flags=re.S)
        if CJK.search(plain):
            bad.append(f"{p.relative_to(ROOT)}: {t.strip()[:60]}")
    assert not bad, "頁面標題寫死中文（要包 tr()）：\n" + "\n".join(bad)


def test_title_strings_have_translations():
    cats = {L: json.loads((ROOT / "app" / "i18n" / f"{L}.json").read_text(encoding="utf-8"))
            for L in ("en", "ja", "th")}
    missing = []
    for p, t in _titles():
        for m in TR_ARG.finditer(t):
            key = m.group(1) or m.group(2)
            for L, cat in cats.items():
                if key not in cat:
                    missing.append(f"{L}: {key}（{p.relative_to(ROOT)}）")
    assert not missing, "頁面標題沒有譯文：\n" + "\n".join(missing)


def test_no_nul_bytes_in_templates():
    """樣板裡不可以有字面 NUL —— grep 會把整個檔當二進位檔跳過，搜尋與檢查都看不到它。"""
    bad = [str(p.relative_to(ROOT)) for p in (ROOT / "app").rglob("*.html")
           if b"\x00" in p.read_bytes()]
    assert not bad, bad
