"""JS 裡會顯示的中文都要經過 `tr()`（v1.17.88）。

既有的檢查只看「已經寫成 `tr('…')` 的鍵有沒有譯文」；**從頭就沒包的字**沒有任何檢查會紅，
英日泰介面按下按鈕、出錯、做完之後看到的還是中文（這一版一次補了好幾百條）。
這裡反過來：先找出所有帶中文的字串，再扣掉包過的與「是資料不是文字」的。

樣板本身（`<script>` 以外）寫死的中文與全形標點也一起看：夾在兩段譯文中間的「：」「（」
在英文畫面上一樣是全形。
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.core.i18n import catalog
from tools.js_literals import literals
from tools.source_text import block_re

ROOT = Path(__file__).resolve().parents[1]
HAN = re.compile(r"[㐀-鿿]")
HAN_OR_PUNCT = re.compile(r"[㐀-鿿，。：；（）、「」]")

#: 不是顯示文字：已經包了 `tr()`、拿去比對、當選擇器或索引、給開發者看的主控台訊息
_NOT_TEXT = re.compile(
    r"(?:\btr\(\s*|console\.\w+\(\s*|[=!]==?\s*"
    r"|(?:querySelector(?:All)?|getAttribute|includes|startsWith|endsWith|indexOf|split|has|get|replace)\(\s*"
    r"|case\s+)$")
#: `tr(x.message || '發生錯誤')`：字串在 `tr(` 的括號裡，只是前面還有別的運算
_IN_TR = re.compile(r"\btr\((?:[^()]|\([^()]*\))*\|\|\s*$")

#: 這些中文是資料、檔名或固定格式，換語言也不變。多了就代表有新的字沒包 —— 不是把它加進來。
_DATA = {
    "admin_knowledge.html": {"臺"},                                     # 台 / 臺 視為同一個字
    "admin_system_status.html": {"(匿名)", "(未追蹤暫存)"},              # 跟伺服器回的值比對
    "meeting_summary.html": {"事件與影響", "決議", "待辦", "風險", "未決問題"},   # 顯示時再 tr(標題)
    "meeting_transcribe.html": {"-逐字稿.txt", "-逐字稿.json"},          # 下載檔名
    "official_doc.html": {"承辦人", "聯絡人", "第$1$2"},                  # 存進案件的欄位值、法條編號
    "pdf_ocr.html": {"--- 第 \x00 頁 ---\\n"},                           # 寫進文字檔的分頁標記
    "pdf_stamp.html": {"\x00 年 \x00 月 \x00 日", "民國 \x00 年 \x00 月 \x00 日"},   # 日期格式的選項
}
#: 公文撰擬：公文交換檔（DI）的欄位名與公文版面是臺灣公文本身，照檔案內容顯示
_OFFICIAL_DOC = "official_doc.html"
_DI_REGION = ("function names(", "function diTab(")


def _taiwan_only_dirs() -> set[str]:
    """宣告 `TAIWAN_ONLY` 的工具（電子發票、統編查詢…）：其他語言本來就不開。"""
    out = set()
    for p in (ROOT / "app" / "tools").glob("*/*.py"):
        if re.search(r"locales\s*=\s*(?:ui_locale\.)?TAIWAN_ONLY", p.read_text(encoding="utf-8")):
            out.add(p.parent.name)
    return out


def _unwrapped(js: str) -> list[tuple[int, str]]:
    out = []
    for lit in literals(js):
        text = re.sub(r"\{\{.*?\}\}|\{#.*?#\}", "", lit.text, flags=re.S)
        if lit.kind == "tpl":
            text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
        if not HAN.search(text):
            continue
        before = js[max(0, lit.start - 160):lit.start]
        if _NOT_TEXT.search(before[-40:]) or _IN_TR.search(before):
            continue
        out.append((js.count("\n", 0, lit.start) + 1, text))
    return out


def _files() -> list[Path]:
    skip = _taiwan_only_dirs()
    out = []
    for p in sorted(ROOT.glob("app/**/*.html")) + sorted(ROOT.glob("static/js/**/*.js")):
        rel = p.relative_to(ROOT).parts
        if rel[:2] == ("app", "tools") and rel[2] in skip:
            continue
        out.append(p)
    return out


def test_js_text_goes_through_tr():
    bad, seen = [], 0
    for p in _files():
        src = p.read_text(encoding="utf-8")
        spans = ([(0, src)] if p.suffix == ".js"
                 else [(src.count("\n", 0, m.start(1)), m.group(1)) for m in block_re("script").finditer(src)])
        for base, js in spans:
            seen += 1
            di = range(0)
            if p.name == _OFFICIAL_DOC and _DI_REGION[0] in js:
                a, b = (js.index(m) for m in _DI_REGION)
                di = range(js.count("\n", 0, a) + 1, js.count("\n", 0, b) + 1)
            for ln, text in _unwrapped(js):
                if text in _DATA.get(p.name, ()) or ln in di:
                    continue
                bad.append(f"{p.relative_to(ROOT)}:{base + ln}  {re.sub(chr(10), ' ', text)[:60]}")
    assert seen > 100, f"只掃到 {seen} 段程式 —— 掃描範圍不對"
    assert not bad, ("這些中文沒有經過 tr()，英日泰介面會看到中文：\n  " + "\n  ".join(bad))


def test_the_scan_has_teeth():
    src = ("a.textContent = '儲存失敗';\n"
           "b.textContent = tr('儲存失敗');\n"
           "c.innerHTML = `<b>共 ${n} 頁</b>`;\n"
           "d = tr((j && j.message) || '發生錯誤');\n"
           "if (x === '承辦人') y();\n"
           "// '註解裡的字'\n"
           "e = tr('共 {0} 頁', n) + '，' + z.replace(/\"/g, '中');\n")
    assert [(ln, t.replace("\x00", "$")) for ln, t in _unwrapped(src)] == [
        (1, "儲存失敗"), (3, "<b>共 $ 頁</b>"), (7, "中")]


def test_the_data_list_has_not_gone_stale():
    """例外清單裡的每一條都還要真的在那個檔案裡。"""
    for name, texts in _DATA.items():
        p = next(ROOT.glob(f"app/**/{name}"))
        got = {t for m in block_re("script").finditer(p.read_text(encoding="utf-8")) for _, t in _unwrapped(m.group(1))}
        assert texts <= got | {"(匿名)", "(未追蹤暫存)"}, f"{name}：{texts - got}"


@pytest.mark.parametrize("locale", ["en", "ja", "th"])
def test_fallback_text_inside_tr_is_translated(locale):
    """`tr(x || '發生錯誤')` 的後半：鍵是執行期才決定的，一般的鍵檢查收不到。"""
    cat = catalog(locale)
    pat = re.compile(r"\btr\((?:[^()'\"]|\([^()]*\))*\|\|\s*'([^']*[㐀-鿿][^']*)'\s*\)")
    found = {m for p in _files() for m in pat.findall(p.read_text(encoding="utf-8"))}
    assert found, "應該至少有一條"
    assert not [k for k in found if k not in cat]


# ---- 樣板本身（`<script>` 以外） ----

_BLANK = (r"\{#.*?#\}", r"<!--.*?-->", r"<style\b.*?</style\b[^>]*>", r"\{\{.*?\}\}", r"\{%.*?%\}")
#: 照原樣顯示才對的：下載連結的錨點、反向代理設定範例、頁碼格式的選項、送給模型的領域名稱、側欄搜尋用的關鍵字
_TPL_OK = re.compile(r"""href="[^"]*#|data-fmt="|data-domain="|data-name="|data-sbkey="|data-title=""")


def _hard_coded(src: str) -> list[tuple[int, str]]:
    def blank(m):
        return re.sub(r"[^\n]", "", m.group(0))
    src = block_re("script").sub(blank, src)
    for pat in _BLANK:
        src = re.sub(pat, blank, src, flags=re.S | re.I)
    src = re.sub(r'data-i18n="skip"[^\n]*', "", src)
    return [(i, ln.strip()) for i, ln in enumerate(src.split("\n"), 1)
            if HAN_OR_PUNCT.search(ln) and not _TPL_OK.search(ln)]


def test_templates_have_no_hard_coded_chinese_or_fullwidth_punctuation():
    bad, seen = [], 0
    for p in _files():
        if p.suffix != ".html" or p.name in (_OFFICIAL_DOC,) or "paper_backup" in p.name:
            continue
        seen += 1
        for ln, text in _hard_coded(p.read_text(encoding="utf-8")):
            if p.name == "admin_sso.html" and (text.startswith("#") or "  # " in text):
                continue                          # nginx 設定範例的註解
            bad.append(f"{p.relative_to(ROOT)}:{ln}  {text[:80]}")
    assert seen > 80, f"只掃到 {seen} 個樣板"
    assert not bad, ("樣板裡寫死了中文或全形標點，換語言不會變：\n  " + "\n  ".join(bad))


def test_the_template_scan_has_teeth():
    assert _hard_coded("<p>{{ tr('版本') }}：{{ v }}</p>") == [(1, "<p>：</p>")]
    assert _hard_coded("<p>{{ tr('版本：{0}')|replace('{0}', v) }}</p>") == []


_BROKEN_TAIL = re.compile(r"[\w。）\x00>]<$")
_HTML_AS_TEXT = re.compile(r"\.(?:textContent|innerText)\s*=(?!=)[^;\n]*(?:</?[a-z]|\bicon\()", re.I)


def _broken_markup(src: str, js: str) -> list[str]:
    out = [lit.text[-40:] for lit in literals(js) if len(lit.text) > 3 and _BROKEN_TAIL.search(lit.text)]
    return out + [m.group(0)[:120] for m in _HTML_AS_TEXT.finditer(src)]


def test_no_stray_tag_opener_and_no_html_shown_as_text():
    """兩種畫面上看得到的殘渣：句尾多一個 `<`（收尾標籤刪剩一半）、
    把一段 HTML 塞進 `textContent`（按鈕上直接看到 `<span …>` 原始碼）。"""
    bad = []
    for p in sorted(ROOT.glob("app/**/*.html")) + sorted(ROOT.glob("static/js/**/*.js")):
        src = p.read_text(encoding="utf-8")
        blocks = [m.group(1) for m in block_re("script").finditer(src)] if p.suffix == ".html" else [src]
        bad += [f"{p.name}: {x!r}" for b in blocks for x in _broken_markup(b, b)]
    assert not bad, "\n  ".join(bad)


def test_the_markup_scan_has_teeth():
    js = "a = `共 <b>${n}</b> ${tr('句')}<`; b.textContent = ('<span>' + X + '</span>' + tr('複製')); if (c.indexOf('<') > 0 && d < 3) e();"
    assert len(_broken_markup(js, js)) == 2
