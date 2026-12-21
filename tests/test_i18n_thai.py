"""泰文介面語系檔（issue #63，v1.17.84）。

日文那一輪的教訓（`test_i18n_catalog.py`）是「英文的判準不一定適用別的語言」。泰文的情況：

* 泰文譯文**不該有漢字 / 假名**（跟英文一樣）—— 有的話多半是整段沒翻。原文是引用中文字
  當例子時放在反引號裡，或英文版本身也有（那是專有名詞），這兩種不算。
* 泰文譯文**要有泰文字母** —— 沒有的話多半是整段留著英文。跟英文版一字不差的
  （字型名稱、格式代號、產品名稱）不算。
* 結構跟英文版一致：`{佔位符}`、`%s`、HTML 標籤、`**` 與反引號的數量 —— 少一個佔位符
  畫面上會出現 `{0}`，多一個 HTML 標籤會把版面弄壞。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from app.core import ui_locale

I18N = Path(__file__).resolve().parents[1] / "app" / "i18n"
EN = json.loads((I18N / "en.json").read_text(encoding="utf-8"))
TH = json.loads((I18N / "th.json").read_text(encoding="utf-8"))

PH = re.compile(r"\{[^{}]*\}|%\([a-z_]+\)[sd]|%[sd]")
TAG = re.compile(r"</?[a-zA-Z][^>]*>")
HAN_KANA = re.compile(r"[぀-ヿ㐀-鿿豈-﫿]")
THAI = re.compile(r"[฀-๿]")


def _no_code(s: str) -> str:
    return re.sub(r"`[^`]*`", "", s)


def test_thai_is_a_supported_interface_language():
    assert "th" in ui_locale.SUPPORTED
    assert ui_locale.LOCALE_NAMES["th"] == "ไทย"        # 選單用自稱
    for tag in ("th", "th-TH", "TH_th"):
        assert ui_locale.normalise(tag) == "th"
    assert ui_locale.from_accept_language("th-TH,th;q=0.9,en;q=0.8") == "th"


def test_documents_are_in_thai_too():
    """v1.17.84 先出介面、v1.17.85 補上文件（使用者 2026-12-20 決定的順序）。
    文件語言清單是文件產生器與檢查的唯一來源；兩份清單現在一樣，但仍分開放
    （之後再加語言時一樣可以先出介面）。"""
    assert "th" in ui_locale.DOC_LOCALES
    assert set(ui_locale.DOC_LOCALES) <= set(ui_locale.SUPPORTED)


def test_every_english_entry_has_a_thai_translation():
    missing = [k for k in EN if k not in TH]
    extra = [k for k in TH if k not in EN]
    empty = [k for k, v in TH.items() if not str(v).strip()]
    assert not missing, f"泰文缺 {len(missing)} 條（前 3 條）：{missing[:3]}"
    assert not extra, f"泰文多出英文沒有的鍵（前 3 條）：{extra[:3]}"
    assert not empty, f"泰文有空值（前 3 條）：{empty[:3]}"


def test_structure_matches_the_english_catalogue():
    bad = []
    for k, en in EN.items():
        th = TH.get(k, "")
        if sorted(PH.findall(en)) != sorted(PH.findall(th)):
            bad.append((k, "placeholders"))
        elif sorted(t.lower() for t in TAG.findall(en)) != sorted(t.lower() for t in TAG.findall(th)):
            bad.append((k, "html tags"))
        elif en.count("**") != th.count("**") or en.count("`") != th.count("`"):
            bad.append((k, "** or ` count"))
    assert not bad, f"{len(bad)} 條結構跟英文版不同（前 5 條）：{bad[:5]}"


def test_thai_text_is_really_thai():
    untranslated, han = [], []
    for k, en in EN.items():
        th = TH[k]
        if th.strip() == en.strip():
            continue                     # 專有名詞、格式代號：跟英文版一樣是對的
        if not THAI.search(_no_code(th)) and re.search(r"[A-Za-z]{3,}", _no_code(en)):
            untranslated.append(k)
        if HAN_KANA.search(_no_code(th)) and not HAN_KANA.search(_no_code(en)):
            han.append(k)
    assert not untranslated, f"{len(untranslated)} 條看起來沒翻（沒有泰文字母，前 3 條）：{untranslated[:3]}"
    assert not han, f"{len(han)} 條泰文譯文裡有漢字 / 假名（前 3 條）：{han[:3]}"


def test_core_terms_are_consistent():
    """幾個全站都會看到的詞固定譯法（用詞表 `docs-share/thai-locale/glossary-th.md`）；
    同一個詞在不同頁面譯得不一樣，使用者會以為是不同的東西。"""
    fixed = {
        "工作區": "พื้นที่ทำงาน", "我的作業": "งานของฉัน", "登入": "เข้าสู่ระบบ", "登出": "ออกจากระบบ",
        "管理員": "ผู้ดูแลระบบ", "浮水印": "ลายน้ำ", "用印與簽名": "ประทับตราและลงลายมือชื่อ",
        "上傳": "อัปโหลด", "下載": "ดาวน์โหลด",
    }
    for zh, th in fixed.items():
        assert TH[zh].strip() == th, (zh, TH[zh])
    # 「工作區」出現在別的句子裡也要用同一個詞
    rows = [k for k in TH if "工作區" in k]
    off = [k for k in rows if "พื้นที่ทำงาน" not in TH[k]]
    assert len(off) <= len(rows) * 0.02, off[:5]
    # 拼法：โทเค็น（不是 โทเคน）、อัปโหลด（不是 อัพโหลด）
    allv = "\n".join(TH.values())
    for wrong in ("โทเคน", "อัพโหลด", "อีเมล์", "คลิ๊ก"):
        assert wrong not in allv, wrong


def test_file_format_matches_the_other_catalogues():
    raw = (I18N / "th.json").read_text(encoding="utf-8")
    assert raw.startswith('{\n  "') and raw.endswith("}\n")      # 兩格縮排、結尾換行（同 en / ja）
    assert list(TH) == list(EN)                                 # 跟英文版同一個順序，diff 才看得懂
