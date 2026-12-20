"""工具的介面語系白名單（`ToolMetadata.locales`）。

有幾支工具是為**中文 / 台灣的文件與慣例**做的 —— 把英文文件丟進去會「執行成功
但什麼都沒抓到」，**比看不到這支工具更糟**（使用者會以為處理過了）。所以介面
語言不是中文時，它們不列在側欄與搜尋裡。

**最高原則：加 i18n 不可以改壞現有功能。** 所以這支測試的第一條就是
「繁體中文底下，每一支工具都照樣看得到」—— 今天的行為必須跟加這個欄位之前
一模一樣。
"""
from __future__ import annotations

import pytest

from app.core.ui_locale import CHINESE, DEFAULT_LOCALE, TAIWAN_ONLY, tool_visible
from app.tool_registry import discover_tools

#: 靠台灣特有的資料或格式才成立 —— 簡體中文環境也不成立。
#:
#: **v1.15.32 移出兩支**：`doc-deident` / `text-deident` 加了英美的樣式
#: （SSN / NI / IBAN / 電話 / 郵遞區號 / 美式地址 / 英文月份生日），
#: 而且樣式**依文件語言分組** —— 英文模式下台灣專屬的式子會關掉。
#: 反灰的判準一直是「丟進去會不會無聲失敗」：以前英文文件丟進去會**抓錯**
#: （台灣市話式子把護照號、IBAN 片段當成電話），現在不會了。
_TAIWAN_ONLY = {
    "vat-lookup", "einvoice-scan", "transit-proof", "submission-check",
    "pdf-fill",
}
#: 刻意**不**限介面語言的 —— 曾經被限過、判斷錯了的那幾支，留著名字免得有人再限一次。
#: 公文撰擬（2026-10-07 解除）：產出是臺灣公文，但換成英文 / 日文介面照樣寫得出正確的中文公文，
#: 不是「放進去會無聲失敗」那一類。
_NEVER_LOCKED = {"official-doc", "pdf-stamp", "pdf-seam-stamp"}
#: 靠華人文書慣例（印章）—— 曾經限成中文，2026-09-05 使用者指示**解除**：
#: 蓋章 / 簽名 / 跨頁防抽換不是華人專有，英文環境一樣會蓋公司章、貼簽名圖。
#: 這個集合現在是空的，但**留著不刪** —— 下一支「靠華人慣例」的工具還是會用到
#: `CHINESE` 這個常數，而且這裡寫著當初為什麼判斷錯，免得有人再限一次。
_CHINESE: set[str] = set()


@pytest.fixture(scope="module")
def tools():
    return discover_tools()


def test_traditional_chinese_still_shows_every_tool(tools):
    """**這條是最高原則的檢查**：繁中底下一支都不可以少。"""
    hidden = [t.metadata.id for t in tools
              if not tool_visible(t.metadata.locales, DEFAULT_LOCALE)]
    assert hidden == [], f"繁體中文底下不應該有工具被藏起來：{hidden}"


def _non_chinese_locales() -> list[str]:
    """中文以外的介面語言 —— **唯一來源是 `ui_locale.SUPPORTED`**。

    寫死 `en` 的話，加了日文之後這條會**安靜地只驗英文**
    （加日文那一輪就發現整支測試只認 `en`）。
    """
    from app.core.ui_locale import SUPPORTED
    return [c for c in SUPPORTED if not c.startswith("zh")]


@pytest.mark.parametrize("locale", _non_chinese_locales())
def test_other_languages_lock_exactly_the_chinese_only_tools(tools, locale: str):
    """中文以外的介面底下這七支**反灰點不下去**（不是藏起來 —— 使用者要求）。

    印章那兩支曾經也在裡面，2026-09-05 解除 —— **限制要有理由**：
    這七支是「非中文文件丟進去會執行成功但什麼都沒抓到」，
    蓋章不是（英文 / 日文 PDF 一樣蓋得上去）。
    """
    locked = {t.metadata.id for t in tools
              if not tool_visible(t.metadata.locales, locale)}
    assert locked == _TAIWAN_ONLY | _CHINESE, (locale, locked)


def test_simplified_chinese_keeps_the_seal_tools(tools):
    """簡體中文底下只鎖台灣專用那七支。

    印章類原本列在這裡（靠華人慣例），使用者指示解除之後兩邊都不鎖 ——
    這條測試留著是為了守「簡中不可以誤鎖台灣以外的東西」。
    """
    locked = {t.metadata.id for t in tools
              if not tool_visible(t.metadata.locales, "zh-Hans")}
    assert locked == _TAIWAN_ONLY, locked
    assert _CHINESE & locked == set()


@pytest.mark.parametrize("locale", _non_chinese_locales())
def test_locked_tools_are_still_listed(tools, locale: str):
    """**反灰不等於消失** —— 側欄仍然列得出全部工具，只是有幾支點不下去。"""
    import app.main as app_main

    class _En:
        cookies = {"jtdt_locale": locale}
        headers: dict = {}

    groups = app_main._nav_groups_for_locale(_En())
    listed = {t["id"] for g in groups for t in g["tools"]}
    assert listed == {t.metadata.id for t in tools}, f"{locale} 底下不可以少列任何一支"

    # **反灰有兩種原因，判準要分開**（v1.15.94 起）：
    #   ① 介面語言不符（`ToolMetadata.locales`）—— 這條測試管的是這一種
    #   ② 外部服務還沒設定（`ToolMetadata.requires_setup`）—— 跟語言無關，
    #      繁中底下一樣會反灰，所以不可以混進上面那個相等判斷裡
    # 混在一起的話，加一支需要設定的工具就會讓這條紅，而它根本沒動到語言那一半。
    needs_setup = {t.metadata.id for t in tools if getattr(t.metadata, "requires_setup", "")}
    locked = {t["id"] for g in groups for t in g["tools"] if t.get("locked")}
    # 兩種原因**同時成立**的工具（只靠 LLM、又只給繁中介面）—— 只扣掉
    # 「單純因為沒設定」的那些，不然語言那一半的鎖會被一起扣掉、驗不到
    assert locked - (needs_setup - (_TAIWAN_ONLY | _CHINESE)) == _TAIWAN_ONLY | _CHINESE, locked

    class _Zh:
        cookies: dict = {}
        headers: dict = {}

    zh_locked = {t["id"] for g in app_main._nav_groups_for_locale(_Zh())
                 for t in g["tools"] if t.get("locked")}
    assert zh_locked - needs_setup == set(), f"繁中底下不可以因為語言被鎖住：{zh_locked}"

    # 而且每一支反灰的都要說得出原因 —— 反灰卻不說為什麼比藏起來更糟。
    for g in groups:
        for t in g["tools"]:
            if t.get("locked"):
                assert t.get("lock_reason"), f"{t['id']} 反灰了卻沒有理由"


@pytest.mark.parametrize("locale", _non_chinese_locales())
def test_tools_that_work_in_any_language_are_not_locked(tools, locale: str):
    """公文撰擬、用印、騎縫章：產出跟台灣有關，但換了介面語言照樣做得對 —— 不可以反灰。

    只驗「該鎖的有鎖」的話，把它們加回鎖定清單也會過（相等判斷那條會一起被改掉）。
    """
    locked = {t.metadata.id for t in tools if not tool_visible(t.metadata.locales, locale)}
    present = {t.metadata.id for t in tools}
    assert _NEVER_LOCKED & present == _NEVER_LOCKED, "名單上的工具不見了，名單要跟著改"
    assert not (locked & _NEVER_LOCKED), (locale, locked & _NEVER_LOCKED)


def test_the_marks_use_the_shared_constants(tools):
    """語系值只能用共用常數 —— 每支工具各寫一份 tuple 一定會漂。"""
    for t in tools:
        loc = t.metadata.locales
        if t.metadata.id in _TAIWAN_ONLY:
            assert loc == TAIWAN_ONLY, (t.metadata.id, loc)
        elif t.metadata.id in _CHINESE:
            assert loc == CHINESE, (t.metadata.id, loc)
        else:
            assert loc == (), f"{t.metadata.id} 不該有語系限制：{loc}"


def test_hiding_is_not_disabling(tools):
    """**隱藏 ≠ 停用。** 路由照常掛載、工具照常啟用。

    有人可能介面用英文、手上卻正好有一份中文表單；而 `/api/<tool-id>` 是給機器
    呼叫的，更不可以跟著介面語言變。
    """
    for t in tools:
        if t.metadata.id in _TAIWAN_ONLY | _CHINESE:
            assert t.metadata.enabled, t.metadata.id
            assert t.router is not None, t.metadata.id
            assert t.router.routes, f"{t.metadata.id} 應該仍然有路由"


def test_permissions_do_not_depend_on_locale():
    """權限不可以因為使用者換了介面語言就改變 —— 內建角色不認得語系這回事。"""
    import inspect

    from app.core import roles
    src = inspect.getsource(roles)
    assert "locale" not in src.lower(), "角色定義不應該跟介面語言有關"


def test_locale_resolution_survives_a_partial_request():
    """**不可以假設拿到的是完整的 Request。**

    側欄那條路徑在測試與部分內部呼叫裡會收到簡化的假物件（甚至 None）。
    語言只是顯示偏好 —— 取不到就回繁中，絕不可以因此讓整個側欄炸掉。
    （這條是實際踩到的：加了語言判斷之後，既有的
    `test_nav_tool_groups_auth_on_no_user_empty` 立刻紅了。）
    """
    from app.core.ui_locale import DEFAULT_LOCALE, resolve

    class _Bare:            # 沒有 cookies、也沒有 headers
        pass

    assert resolve(None) == DEFAULT_LOCALE
    assert resolve(_Bare()) == DEFAULT_LOCALE

    class _OnlyCookies:
        cookies = {"jtdt_locale": "en"}

    assert resolve(_OnlyCookies()) == "en"


def test_a_chosen_language_beats_the_browser_language():
    """選單選過的（cookie）一律優先；沒選過才看瀏覽器語言（使用者 2026-12-20）。
    完整規則見 `tests/test_ui_locale_browser_default.py`。"""
    from app.core.ui_locale import resolve

    class _Chose:
        cookies = {"jtdt_locale": "en"}
        headers = {"accept-language": "zh-TW"}

    assert resolve(_Chose()) == "en", "明確選過的要贏"

    class _ChoseChinese:
        cookies = {"jtdt_locale": "zh-Hant"}
        headers = {"accept-language": "en-US,en;q=0.9"}

    assert resolve(_ChoseChinese()) == "zh-Hant", "選了繁中也要記住，不可以被英文瀏覽器蓋掉"


def test_no_two_tools_in_one_group_share_an_icon(tools):
    """同一組裡不可以有兩支工具用同一個圖示。

    2026-09-05 使用者問「用印跟騎縫章 icon 是不是長的一樣？」—— 是。
    兩支都在「填單用印」、都用 `stamp`，側欄相鄰，**要讀完字才分得出來**。
    一起清出另外三對（`image-to-pdf` / `pdf-to-image`、
    `doc-deident` / `text-deident`、`doc-diff` / `text-diff`）。

    **跨組重複不管** —— 那是兩個不同的清單，不會擺在一起比。
    """
    import collections
    by = collections.defaultdict(list)
    for t in tools:
        by[(t.metadata.category, t.metadata.icon)].append(t.metadata.id)
    dup = {k: v for k, v in by.items() if len(v) > 1}
    assert not dup, f"同一組內圖示重複：{dup}"


def test_every_icon_name_exists(tools):
    """圖示名稱打錯**不會報錯，只是沒有圖** —— 那種缺陷只有用眼睛看得到。"""
    import re
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent
           / "app" / "web" / "templates" / "components" / "icons.html").read_text(encoding="utf-8")
    known = set(re.findall(r"name == '([a-z0-9-]+)'", src))
    missing = sorted({t.metadata.icon for t in tools if t.metadata.icon not in known})
    assert not missing, f"這些圖示名稱在 icons.html 裡不存在：{missing}"
