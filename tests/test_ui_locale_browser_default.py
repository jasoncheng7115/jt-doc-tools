"""沒選過語言時依瀏覽器語言決定介面語言（使用者 2026-12-20，issue #63）。

規則（使用者定的）：
* 中文相關語系的瀏覽器 → 繁體中文
* 日文 → 日文、泰文 → 泰文
* 其他 → 英文
* **使用者在語言選單選過，就記住它選的**（cookie 優先於瀏覽器語言）

另外兩條是我補的、跟使用者講過：沒有語言標頭（API、命令列工具）維持繁中；
語言清單裡有中文 / 日文 / 泰文就用它，**不管英文排第幾**（v1.17.86：英文版系統預設就把英文
放第一，「英文、繁中」的人看到英文介面）；同時有好幾種照偏好順序。
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core import ui_locale
from app.core.ui_locale import from_accept_language, resolve

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("header, want", [
    ("zh-TW,zh;q=0.9,en-US;q=0.8", "zh-Hant"),
    ("zh-Hant-HK", "zh-Hant"),
    ("zh", "zh-Hant"),
    ("zh-CN,zh;q=0.9", "zh-Hant"),          # 簡體中文也算中文（沒有簡中介面）
    ("zh-CN", "zh-Hant"),
    ("zh-CN,en;q=0.9", "zh-Hant"),          # 簡中在英文前面 → 中文
    ("zh-Hans-SG", "zh-Hant"),
    ("ja-JP,ja;q=0.9,en;q=0.8", "ja"),
    ("ja", "ja"),
    ("th-TH,th;q=0.9,en;q=0.8", "th"),
    ("th", "th"),
    ("en-US,en;q=0.9", "en"),
    ("en-GB", "en"),
    ("fr-FR,fr;q=0.9", "en"),              # 其他語言 → 英文
    ("de-DE,de;q=0.9,fr;q=0.8", "en"),
    ("ko-KR", "en"),
    # 英文排在前面不代表想看英文：清單裡有中 / 日 / 泰就用它
    ("fr-FR,zh-TW;q=0.9", "zh-Hant"),
    ("en-US,en;q=0.9,zh-TW;q=0.8", "zh-Hant"),
    ("en-US,en;q=0.9,zh-TW;q=0.8,zh;q=0.7", "zh-Hant"),
    ("en-US,en;q=0.9,zh-CN;q=0.8", "zh-Hant"),
    ("en,ja;q=0.5", "ja"),
    ("en-US,th;q=0.1", "th"),
    ("ja,zh-TW;q=0.9,en;q=0.8", "ja"),     # 好幾種都有 → 照偏好順序
    ("en,zh-TW;q=0.8,ja;q=0.7", "zh-Hant"),
    ("yue-HK,en;q=0.9", "zh-Hant"),        # 粵語、閩南語、客語也是中文
    ("nan-TW", "zh-Hant"),
    ("hak-TW,en", "zh-Hant"),
    ("*,zh-TW;q=0.5", "zh-Hant"),
    ("ko,th;q=0.5", "th"),
    # q 值比順序重要；q=0 是「不要」
    ("en;q=0.5,ja;q=0.9", "ja"),
    ("zh-TW;q=0,en", "en"),
    ("TH_th", "th"),                       # 大小寫、底線
])
def test_browser_language_rule(header, want):
    assert from_accept_language(header) == want


@pytest.mark.parametrize("header", [None, "", "   ", "*", "zh-TW;q=0"])
def test_no_header_means_no_browser_preference(header):
    assert from_accept_language(header) is None


@pytest.fixture(autouse=True)
def _follow_browser():
    """這支驗的是「跟著瀏覽器」；站台固定語言的行為在 test_site_default_locale.py。"""
    before = ui_locale.site_default()
    ui_locale.set_site_default(ui_locale.FOLLOW_BROWSER)
    yield
    ui_locale.set_site_default(before)


class _Req:
    def __init__(self, cookie=None, al=None):
        self.cookies = {"jtdt_locale": cookie} if cookie else {}
        self.headers = {"accept-language": al} if al is not None else {}


def test_resolve_order():
    assert resolve(_Req(al="th-TH")) == "th"
    assert resolve(_Req(al="fr")) == "en"
    assert resolve(_Req()) == ui_locale.DEFAULT_LOCALE, "沒有標頭（API / 命令列）維持繁中"
    assert resolve(_Req(cookie="ja", al="th-TH")) == "ja", "選過的要贏"
    assert resolve(_Req(cookie="zh-Hant", al="en-US")) == "zh-Hant"
    assert resolve(_Req(cookie="xx-bogus", al="th")) == "th", "cookie 壞掉就當沒選過"
    # 簡化的假物件（沒有 headers）不可以讓側欄炸掉
    class _Bare:
        cookies = {}
    assert resolve(_Bare()) == ui_locale.DEFAULT_LOCALE
    assert resolve(None) == ui_locale.DEFAULT_LOCALE


def _lang(html: str) -> str:
    return re.search(r'<html[^>]*\blang="([^"]+)"', html).group(1)


def test_pages_follow_the_browser_until_the_user_chooses(auth_off):
    from app.main import app
    with TestClient(app) as c:
        assert _lang(c.get("/", headers={"Accept-Language": "th-TH,th;q=0.9"}).text) == "th"
        assert _lang(c.get("/", headers={"Accept-Language": "ja"}).text) == "ja"
        assert _lang(c.get("/", headers={"Accept-Language": "de-DE"}).text) == "en"
        assert _lang(c.get("/", headers={"Accept-Language": "zh-TW"}).text) == "zh-Hant"
        assert _lang(c.get("/").text) == "zh-Hant"
        # 英文瀏覽器的人在選單選了繁中 → 之後一律繁中
        r = c.post("/ui-locale", data={"locale": "zh-Hant", "next": "/"},
                   headers={"Accept-Language": "en-US"}, follow_redirects=False)
        assert r.status_code == 303
        assert "jtdt_locale=zh-Hant" in r.headers.get("set-cookie", "")
        assert _lang(c.get("/", headers={"Accept-Language": "en-US"}).text) == "zh-Hant"


def test_every_test_browser_has_the_required_flags():
    """`--password-store=basic`：有桌面環境的機器上，Chromium 會等系統的密碼庫，跟 cookie 有關的
    指令全部逾時。

    `--accept-lang=zh-TW`：無頭 Chromium 預設送 `en-US`（實測，環境變數 LANG / LANGUAGE 都改不了）。
    瀏覽器測試與截圖工具要看繁中畫面，就一定要帶 `--accept-lang=zh-TW`；
    漏了的話那支測試會看到英文畫面、找不到中文字而紅（或更糟：截到英文圖）。"""
    missing = []
    for d in ("tests", "tools", "scripts"):
        for p in (ROOT / d).rglob("*.py"):
            s = p.read_text(encoding="utf-8", errors="replace")
            for m in re.finditer(r'"--headless(?:=new)?",', s):
                before = s[max(0, m.start() - 160):m.start()]
                if re.search(r"soffice|so,", before):
                    continue                     # soffice 也有 --headless
                if not re.search(r"CHROME|chrom|\bb,|br_path|browser", before):
                    continue
                for flag in ("--accept-lang=", "--password-store=basic"):
                    if flag not in s[m.start():m.start() + 200]:
                        missing.append(f"{p.relative_to(ROOT)}:{s.count(chr(10), 0, m.start()) + 1} {flag}")
    assert not missing, f"這些 Chromium 少了必要的參數：{missing}"
