"""越南文輸出的共用判斷（v1.17.96）。

越南文是拉丁字母加聲調，**不需要字型排版**（組合好的字元 NFC 每個字母就是一個碼位），
也用空格斷詞；要處理的只有字型：PDF 內建的 `helv` / `tiro` / `cour` / `china-*`
沒有大部分越南文字母（ạ ế ư ơ đ …），寫進去變成「·」或空白。

* `has_viet()` 只看 Latin-1 以外的越南文字母：é、à 這類西歐語言也有、內建字型也有字形，
  不算 —— 法文、西班牙文的輸出不受影響。
* 內建字型 Noto Sans / Noto Serif（`app/fonts/vietnamese/`，OFL，只留拉丁字母）。
* 輸入可能是拆開的（NFD：字母與聲調分開，macOS 檔名就是）—— 畫之前一律 `nfc()`。
"""
from __future__ import annotations

import functools
import re
import unicodedata
from pathlib import Path
from typing import Optional

#: ă đ ĩ ũ ơ ư 與 U+1EA0–1EF9（ạ…ỹ）
VIET_RE = re.compile("[ĂăĐđĨĩŨũƠơƯưẠ-ỹ]")
#: 中日韓與全形字：內建越南文字型沒有，交給中文字型
_WIDE_RE = re.compile("[⺀-꓏가-퟿豈-﫿︰-﹏＀-￯]+")

FONT_DIR = Path(__file__).resolve().parents[1] / "fonts" / "vietnamese"
#: 在 PDF 頁面上註冊的字型名稱
PDF_FONT = "jtvi"


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def has_viet(text: Optional[str]) -> bool:
    return bool(text) and bool(VIET_RE.search(nfc(text)))


def font_path(style: str = "sans", bold: bool = False) -> Path:
    fam = "NotoSerifViet" if style == "serif" else "NotoSansViet"
    return FONT_DIR / f"{fam}-{'Bold' if bold else 'Regular'}.ttf"


@functools.lru_cache(maxsize=4)
def _font(style: str, bold: bool):
    import fitz
    return fitz.Font(fontfile=str(font_path(style, bold)))


def split_runs(text: str) -> list[tuple[bool, str]]:
    """切成（是不是中日韓, 那一段），順序不變。"""
    out: list[tuple[bool, str]] = []
    pos = 0
    for m in _WIDE_RE.finditer(text):
        if m.start() > pos:
            out.append((False, text[pos:m.start()]))
        out.append((True, m.group(0)))
        pos = m.end()
    if pos < len(text):
        out.append((False, text[pos:]))
    return out


def text_width(text: str, fontsize: float, *, style: str = "sans", bold: bool = False) -> float:
    """一行字多寬（pt）；中日韓字以字級計。"""
    f = _font("serif" if style == "serif" else "sans", bool(bold))
    return sum(len(r) * fontsize if wide else f.text_length(r, fontsize=fontsize)
               for wide, r in split_runs(nfc(text)))


def pdf_line(page, x: float, y: float, text: str, *, fontsize: float, color=(0, 0, 0), morph=None,
             rotate: int = 0, style: str = "sans", bold: bool = False, cjk_font: str = "china-t") -> float:
    """在基線 (x, y) 寫一行含越南文的字，用法同 `page.insert_text`；回傳結束的 x（`rotate` 時不使用）。
    夾雜的中日韓字用 `cjk_font`。"""
    import fitz
    name = register(page, style=style, bold=bold)
    dx, dy = {0: (1, 0), 90: (0, -1), 180: (-1, 0), 270: (0, 1)}[int(rotate) % 360]
    done = 0.0
    for wide, run in split_runs(nfc(text)):
        page.insert_text(fitz.Point(x + dx * done, y + dy * done), run, fontname=cjk_font if wide else name,
                         fontsize=fontsize, color=color, morph=morph, rotate=rotate)
        done += text_width(run, fontsize, style=style, bold=bold)
    return x + done


def has_wide(text: Optional[str]) -> bool:
    return bool(text) and bool(_WIDE_RE.search(text))


def only_viet(text: Optional[str]) -> bool:
    """有越南文字母、而且沒有中日韓字：整段可以直接用內建越南文字型。"""
    return has_viet(text) and not has_wide(text)


def covers(path: Optional[str], text: str, index: int = 0) -> bool:
    """這個字型檔有沒有 `text` 裡所有越南文字母（只看越南文，其他字交給原本的判斷）。"""
    import os

    from . import thai_text
    need = {ord(c) for c in VIET_RE.findall(nfc(text))}
    if not need:
        return True
    if not path or not os.path.exists(path):
        return False
    return need <= thai_text._cmap(str(path), int(index or 0), os.path.getmtime(path))


def pil_needs_font(font, text: str) -> bool:
    """這個 Pillow 字型畫不出 `text` 裡的越南文字母。"""
    return has_viet(text) and not covers(getattr(font, "path", None), text, getattr(font, "index", 0) or 0)


def register(page, *, style: str = "sans", bold: bool = False) -> str:
    """在這一頁註冊內建越南文字型，回傳給 `insert_text` 用的字型名稱。"""
    name = PDF_FONT + ("s" if style == "serif" else "") + ("b" if bold else "")
    page.insert_font(fontname=name, fontfile=str(font_path(style, bold)))
    return name
