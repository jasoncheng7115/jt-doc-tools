"""越南文介面語系檔（v1.17.96）：判準同泰文版（`test_i18n_thai.py`），差別在越南文也是拉丁字母 ——
「有沒有翻」看有沒有帶聲調的字母。先出介面，公開文件還沒有越南文。
"""
from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path

from app.core import ui_locale

I18N = Path(__file__).resolve().parents[1] / "app" / "i18n"
EN = json.loads((I18N / "en.json").read_text(encoding="utf-8"))
VI = json.loads((I18N / "vi.json").read_text(encoding="utf-8"))

PH = re.compile(r"\{[^{}]*\}|%\([a-z_]+\)[sd]|%[sd]")
TAG = re.compile(r"</?[a-zA-Z][^>]*>")
FOREIGN = re.compile("[฀-๿　-ヿ㐀-鿿＀-￯]")
MARKED = re.compile("[À-ÿĂ-ưẠ-ỹ]")


def _no_code(s: str) -> str:
    return re.sub(r"`[^`]*`", "", s)


def test_vietnamese_is_a_supported_interface_language():
    assert "vi" in ui_locale.SUPPORTED and ui_locale.LOCALE_NAMES["vi"] == "Tiếng Việt"
    for tag in ("vi", "vi-VN", "VI_vn"):
        assert ui_locale.normalise(tag) == "vi"
    assert ui_locale.from_accept_language("en-US,en;q=0.9,vi;q=0.8") == "vi"
    assert "vi" in ui_locale.SITE_DEFAULTS
    assert set(ui_locale.DOC_LOCALES) <= set(ui_locale.SUPPORTED)


def test_same_entries_in_the_same_order_as_english():
    assert list(VI) == list(EN)
    assert not [k for k, v in VI.items() if not str(v).strip()]
    raw = (I18N / "vi.json").read_text(encoding="utf-8")
    assert raw.startswith('{\n  "') and raw.endswith("}\n")


def test_structure_matches_the_english_catalogue():
    bad = []
    for k, en in EN.items():
        vi = VI[k]
        if sorted(PH.findall(en)) != sorted(PH.findall(vi)):
            bad.append((k, "placeholders"))
        elif sorted(t.lower() for t in TAG.findall(en)) != sorted(t.lower() for t in TAG.findall(vi)):
            bad.append((k, "html tags"))
        elif en.count("**") != vi.count("**") or sorted(re.findall(r"`[^`]*`", en)) != sorted(re.findall(r"`[^`]*`", vi)):
            bad.append((k, "** or code"))
    assert not bad, f"{len(bad)} 條結構跟英文版不同（前 5 條）：{bad[:5]}"


def test_text_is_really_vietnamese():
    untranslated, foreign = [], []
    for k, en in EN.items():
        vi = VI[k]
        words = re.findall(r"\b[a-z]{3,}\b", _no_code(en).replace("reverse proxy", ""))
        if len(words) >= 3 and not MARKED.search(_no_code(vi)):
            untranslated.append(k)
        if FOREIGN.search(_no_code(vi)) and not FOREIGN.search(_no_code(en)):
            foreign.append(k)
    assert not untranslated, f"{len(untranslated)} 條看起來沒翻：{untranslated[:3]}"
    assert not foreign, f"{len(foreign)} 條混到別的文字：{foreign[:3]}"


def test_letters_are_composed():
    """一律 NFC：拆開的字母搜尋不到，有些字型聲調會歪。"""
    assert not [k for k, v in VI.items() if unicodedata.normalize("NFC", v) != v]


def test_core_terms_are_consistent():
    fixed = {"工作區": "không gian làm việc", "我的作業": "tác vụ của tôi", "登入": "đăng nhập", "登出": "đăng xuất",
             "管理員": "quản trị viên", "浮水印": "hình mờ", "用印與簽名": "đóng dấu và ký tên",
             "上傳": "tải lên", "下載": "tải xuống", "騎縫章": "dấu giáp lai"}
    for zh, vi in fixed.items():
        assert VI[zh].strip().lower() == vi, (zh, VI[zh])
    rows = [k for k in VI if "工作區" in k]
    off = [k for k in rows if "không gian làm việc" not in VI[k].lower()]
    assert len(off) <= len(rows) * 0.02, off[:5]


def test_rows_and_columns_are_not_swapped():
    """「多頁合併」自訂排列：列＝rows。英文、泰文曾經把「列」標成欄。"""
    assert EN["列"] == "rows" and VI["列"] == "hàng"
    for loc, word in (("ja", "行"), ("th", "แถว")):
        assert json.loads((I18N / f"{loc}.json").read_text(encoding="utf-8"))["列"] == word
