"""介面語言：目前只有繁體中文，i18n 之後這裡會長出真正的語系選擇。

**先有這一層的用意**：工具的「只在某些語言出現」這件事要有**唯一一份清單**
（`ToolMetadata.locales`），側欄、搜尋、首頁磁磚、文件數字都從這裡讀。
這個專案吃過太多次「同一份清單寫在兩個地方就會漂」的虧。
"""
from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Iterable

log = logging.getLogger(__name__)

#: 預設（也是主要）介面語言。**本專案以繁體中文為主**，英文是附加：
#: 查不到翻譯時一律回退成中文，而不是顯示 key 或空白。
DEFAULT_LOCALE = "zh-Hant"


def current_locale() -> str:
    """沒有請求可問時的回退語言。

    **這支不知道「現在這個請求」是什麼語言** —— 語言記在 cookie 上，只有拿得到
    `Request` 才判斷得出來（`resolve(request)`）。所以呼叫 `tool_visible()` 時
    **一定要把 locale 明確傳進去**；讓它掉到這裡就等於一律當成繁體中文，
    英文介面下那九支中文專用工具會照樣顯示成可用的。
    """
    return DEFAULT_LOCALE


def tool_visible(locales: Iterable[str] | None, locale: str | None = None) -> bool:
    """這支工具要不要列在側欄 / 搜尋裡。

    `locales` 空的（多數工具）代表所有語言都列。有值時只在列出的語言底下出現。
    **這是「列不列」，不是「能不能用」** —— 路由與 API 一律不受影響。
    """
    if not locales:
        return True
    return (locale or current_locale()) in tuple(locales)


#: 常用的語系組合 —— 寫在工具的 `locales` 上，讓「為什麼限這幾種語言」一眼看得出來。
#:
#: `TAIWAN_ONLY`：靠**台灣特有的資料或格式**才成立（統編資料庫、電子發票 QR、
#: 身分證與台灣地址的式子、中文欄位標籤字典）。換成簡體中文環境也不成立。
#:
#: `CHINESE`：靠的是**華人文書慣例**（印章、騎縫章），跟字體無關 ——
#: 之後若支援簡體中文，這些工具照樣留著。
TAIWAN_ONLY: tuple[str, ...] = ("zh-Hant",)
CHINESE: tuple[str, ...] = ("zh-Hant", "zh-Hans")


#: 目前支援的介面語言。加語言時只動這裡與語系檔。
SUPPORTED: tuple[str, ...] = ("zh-Hant", "en", "ja", "th", "vi")

#: 公開文件（README、更新記錄、介紹站、API 文件、合規頁、紙本備份離線包）有哪些語言。
#: **介面語言可以先多、文件晚點補**（泰文：使用者 2026-12-20 決定先出介面、文件下一版；
#: v1.17.85 文件補齊後加進來；越南文 v1.17.96 先出介面，文件還沒有）——
#: 文件的產生器與檢查一律讀這一份，不讀 `SUPPORTED`，不然介面一加語言，文件檢查就要求
#: 那個語言的 README 與介紹站。文件補齊之後把語言加進來即可。
DOC_LOCALES: tuple[str, ...] = ("zh-Hant", "en", "ja", "th")

#: 語言的**自稱**（endonym）—— 語言選單一律用該語言自己的寫法，
#: 不要翻譯（英文使用者看到「Japanese」也不知道那是不是他要的；
#: 日文使用者看得懂「日本語」）。這是選單唯一的來源，樣板不要自己寫死
#: `{% if ... == 'en' %}English{% else %}繁體中文{% endif %}`
#: —— 那種寫法每加一種語言就要改一次，而且**漏改不會有任何錯誤訊息**，
#: 只是選單少一項。
LOCALE_NAMES: dict[str, str] = {
    "zh-Hant": "繁體中文",
    "en": "English",
    "ja": "日本語",
    "th": "ไทย",
    "vi": "Tiếng Việt",
}
#: 記住選擇的 cookie。**不放網址前綴**（`/en/...`）—— 全站樣板都用絕對路徑，
#: 加前綴會踩到反向代理那幾個雷（必須掛在根路徑）。
COOKIE_NAME = "jtdt_locale"
COOKIE_MAX_AGE = 365 * 24 * 3600


def normalise(tag: str | None) -> str | None:
    """把瀏覽器送來的語言標籤對到我們支援的語言；對不上回 None。

    `zh-TW` / `zh-Hant-TW` / `zh` 都當成繁體中文；`zh-CN` / `zh-Hans` **不算**
    （目前沒有簡體中文，硬對過去會讓簡中使用者看到繁中卻以為系統支援簡中）。

    `ja` / `ja-JP` → 日文。**注意 `ja` 不可以被 `zh` 那條吃掉** ——
    日文裡有大量漢字，但那跟語言標籤無關，判斷一律看標籤的主語言碼。
    `th` / `th-TH` → 泰文；`vi` / `vi-VN` → 越南文。
    """
    if not tag:
        return None
    t = tag.strip().lower().replace("_", "-")
    if t.startswith("zh"):
        if "hans" in t or t.split("-")[-1] in ("cn", "sg"):
            return None
        return "zh-Hant"
    primary = t.split("-")[0]
    if primary == "en":
        return "en"
    if primary == "ja":
        return "ja"
    if primary == "th":
        return "th"
    if primary == "vi":
        return "vi"
    return None


def _accept_language_tags(header: str) -> list[str]:
    """`Accept-Language` 依 q 值由高到低排好的語言標籤（同分照原本順序）。"""
    items = []
    for i, part in enumerate(header.split(",")):
        bits = part.split(";")
        tag = bits[0].strip()
        q = 1.0
        for b in bits[1:]:
            b = b.strip()
            if b.startswith("q="):
                try:
                    q = float(b[2:])
                except ValueError:
                    q = 0.0
        if tag and q > 0:
            items.append((-q, i, tag))
    return [tag for _q, _i, tag in sorted(items)]


#: 中文各語言的主語言碼（粵語、閩南語、客語、吳語、文言…），瀏覽器與系統會送這些。
_CHINESE_PRIMARY = frozenset(("zh", "cmn", "yue", "nan", "hak", "wuu", "gan", "hsn", "lzh"))


def from_accept_language(header: str | None) -> str | None:
    """沒選過語言的人，依瀏覽器語言決定介面語言（使用者 2026-12-20 定的規則）。

    * 中文（含簡體中文）→ 繁體中文；日文 → 日文；泰文 → 泰文；越南文 → 越南文；
    * 其他語言 → 英文。

    **清單裡有中文 / 日文 / 泰文 / 越南文就用它，不管英文排第幾**（v1.17.86；同時有好幾種照偏好
    順序取第一個）。英文不能當成「想看英文」的證據：英文版系統與瀏覽器預設就把英文放第一，
    幾乎每個人的清單裡都有英文；其他幾種則是看得懂的人才會出現。原本照順序取
    第一個，「英文、繁中」的臺灣使用者就看到英文。

    簡體中文在這裡算中文：本站沒有簡中介面，簡中使用者看繁中比看英文好讀。
    （`normalise()` 仍然不收簡中 —— 那是 cookie 與選單用的，不能讓人以為選得到簡中。）

    沒有這個標頭（API、命令列工具、內部呼叫）回 None，交給呼叫端用預設語言。
    """
    if not header or not header.strip():
        return None
    tags = [t.lower().replace("_", "-") for t in _accept_language_tags(header)]
    tags = [t for t in tags if t != "*"]              # `*` 是「都可以」，不是一種語言
    if not tags:
        return None
    for t in tags:
        if t.split("-")[0] in _CHINESE_PRIMARY:
            return "zh-Hant"
        got = normalise(t)
        if got and got != "en":
            return got
    return "en"


# ----- 站台預設語言（v1.17.86）-----
# v1.17.84 起沒選過語言的人看瀏覽器語言。瀏覽器語言順序是英文優先的人在既有站台升級後，
# 介面從繁中變成英文，好幾個客戶反映。所以預設語言改成站台設定：
# 瀏覽器有中文 / 日文 / 泰文 / 越南文就用它；**看不出來的（只有英文或其他語言），既有站台升級後
# 維持繁體中文（跟升級前一樣），全新安裝才用英文**。

#: 站台預設語言的特殊值：跟著瀏覽器語言。其他值就是 `SUPPORTED` 裡的語言代碼。
FOLLOW_BROWSER = "browser"             # 看不出來時用英文
FOLLOW_BROWSER_ZH = "browser-zh"       # 看不出來時用繁體中文
SITE_DEFAULTS: tuple[str, ...] = (FOLLOW_BROWSER_ZH, FOLLOW_BROWSER, *SUPPORTED)
_CACHE_S = 1.0
_site_lock = threading.Lock()
_site_cache: tuple[str, float, str] | None = None      # (路徑, 讀取時間, 值)


def _site_default_path() -> Path:
    from ..config import settings
    return settings.branding_dir / "ui_language.txt"


def site_default() -> str:
    """站台預設語言：`SITE_DEFAULTS` 裡的一個值。沒設過就是跟著瀏覽器。

    一頁會呼叫幾百次（每個 `tr()` 一次），所以記一秒；設定還原、直接改檔一秒後就生效。"""
    global _site_cache
    path = _site_default_path()
    now = time.monotonic()
    hit = _site_cache
    if hit and hit[0] == str(path) and now - hit[1] < _CACHE_S:
        return hit[2]
    try:
        value = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        value = ""
    if value not in SITE_DEFAULTS:
        value = FOLLOW_BROWSER
    _site_cache = (str(path), now, value)
    return value


def set_site_default(value: str) -> str:
    """存站台預設語言；不認得的值丟 ValueError。"""
    global _site_cache
    if value not in SITE_DEFAULTS:
        raise ValueError("unknown locale")
    path = _site_default_path()
    with _site_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(value + "\n", encoding="utf-8")
        os.replace(tmp, path)
        _site_cache = None
    return value


def init_site_default() -> None:
    """啟動時呼叫一次，**要在建立任何資料庫之前**：還沒有這份設定時，
    資料目錄裡已經有資料庫（＝既有站台升級上來）時，瀏覽器看不出語言就用繁體中文，
    全新安裝用英文。"""
    if _site_default_path().exists():
        return
    from ..config import settings
    existing = any((settings.data_dir / n).exists()
                   for n in ("auth.sqlite", "audit.sqlite", "jobs.sqlite"))
    try:
        set_site_default(FOLLOW_BROWSER_ZH if existing else FOLLOW_BROWSER)
    except OSError:
        log.exception("站台預設語言寫不進去")


def resolve(request) -> str:
    """這個請求要用哪個介面語言。

    1. **選過的優先**：語言選單選過就記在 cookie，之後一律照它（使用者 2026-12-20：
       「使用者有選過的話 就記住它選的」）。
    2. **沒選過看站台預設語言**（`site_default()`）：固定某一種語言就用它；
       設成跟著瀏覽器時：中文 → 繁中、日文 → 日文、泰文 → 泰文、越南文 → 越南文，其他 → 英文
       （既有站台升級上來的是繁中）（`from_accept_language()`，使用者 2026-12-20 定的規則；原本刻意不看瀏覽器語言，
       issue #63 泰國據點的同仁第一次進來要直接是泰文才改）。
    3. **沒有語言標頭**（API、命令列工具）→ 繁體中文。

    切成非中文介面時，台灣專用的工具會從側欄拿掉；在語言選單選一次繁中就會記住。

    沒有帳號設定也要能用 —— 單機模式（未啟用認證）根本沒有「使用者」這回事，
    所以用 cookie；之後要加「跟著帳號走」再疊上去即可。
    """
    # **不可以假設拿到的是完整的 Request** —— 側欄那條路徑在測試與部分內部呼叫
    # 裡會收到簡化的假物件（甚至 None）。語言只是顯示偏好，取不到就回繁中，
    # 絕不可以因此讓整個側欄炸掉。
    cookies = getattr(request, "cookies", None) or {}
    chosen = normalise(cookies.get(COOKIE_NAME))
    if chosen:
        return chosen
    try:
        headers = getattr(request, "headers", None) or {}
        header = headers.get("accept-language")
    except Exception:
        header = None
    from_browser = from_accept_language(header)
    if from_browser is None:
        return DEFAULT_LOCALE
    fixed = site_default()
    if fixed == FOLLOW_BROWSER_ZH:
        return DEFAULT_LOCALE if from_browser == "en" else from_browser
    return from_browser if fixed == FOLLOW_BROWSER else fixed
