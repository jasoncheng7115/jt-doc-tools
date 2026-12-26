"""泰文輸出的共用判斷（issue #63，v1.17.84）。

三件事，各工具共用、不要各寫一份：

1. **字型**：泰文要有泰文字形，不然變方框。內建 Noto Sans Thai / Noto Serif Thai
   （`app/fonts/thai/`，OFL；Google Fonts 的版本，有完整 ASCII，可變字型已切成
   一般 / 粗體兩個固定字重）。`font_for()` —— 文字有泰文、選的字型沒有泰文字形時，
   換成內建的泰文字型。
2. **排版**：泰文的上標母音與聲調符號要靠字型排版引擎定位。PyMuPDF 一般的
   `insert_text` 沒有這一層，聲調會疊在母音上看不見（實測「สั่ง」畫成「สัง」）；
   `insert_htmlbox`（HarfBuzz）與 Pillow（raqm）畫得正確。所以畫泰文時走那兩條路。
3. **換行**：泰文詞與詞之間不用空格，要依「詞」斷（pythainlp 的 newmm）。
   沒裝 pythainlp 時退回以「字元群」斷 —— 至少不把母音 / 聲調符號跟前面的子音拆開。
"""
from __future__ import annotations

import functools
import os
import re
from pathlib import Path
from typing import Optional

THAI_RE = re.compile(r"[฀-๿]")
THAI_RUN_RE = re.compile(r"[฀-๿]+")
#: 跟在子音後面、不能單獨成為一個換行單位的符號（上下標母音、聲調、ไม้ไต่คู้ 等）
_COMBINING = frozenset(chr(c) for c in (0x0E31, *range(0x0E34, 0x0E3B), *range(0x0E47, 0x0E4F)))
#: 前置母音（เ แ โ ใ ไ）要跟後面的子音綁在一起，不能留在行尾
_LEADING = frozenset("เแโใไ")

FONT_DIR = Path(__file__).resolve().parents[1] / "fonts" / "thai"
_FILES = {
    ("sans", False): "NotoSansThai-Regular.ttf",
    ("sans", True): "NotoSansThai-Bold.ttf",
    ("serif", False): "NotoSerifThai-Regular.ttf",
    ("serif", True): "NotoSerifThai-Bold.ttf",
}


def has_thai(text: Optional[str]) -> bool:
    return bool(text) and bool(THAI_RE.search(text))


def font_path(style: str = "sans", bold: bool = False) -> Path:
    """內建泰文字型的路徑（style：sans / serif）。"""
    return FONT_DIR / _FILES[("serif" if style == "serif" else "sans", bool(bold))]


@functools.lru_cache(maxsize=256)
def _cmap(path: str, index: int, mtime: float) -> frozenset:
    from fontTools.ttLib import TTCollection, TTFont
    try:
        if path.lower().endswith((".ttc", ".otc")):
            f = TTCollection(path, lazy=True).fonts[index]
        else:
            f = TTFont(path, lazy=True, fontNumber=index)
        return frozenset(f.getBestCmap() or {})
    except Exception:  # noqa: BLE001 —— 讀不出來就當作沒有泰文字形
        return frozenset()


def font_covers(path: Optional[str], text: str, index: int = 0) -> bool:
    """這個字型檔有沒有 `text` 裡所有泰文字的字形（只看泰文，其他字交給原本的判斷）。"""
    if not path or not os.path.exists(path):
        return False
    need = {ord(c) for c in text if THAI_RE.match(c)}
    if not need:
        return True
    return need <= _cmap(str(path), int(index or 0), os.path.getmtime(path))


def font_for(text: str, preferred: Optional[str], *, index: int = 0,
             style: str = "sans", bold: bool = False) -> tuple[str, int]:
    """要畫 `text` 用哪個字型檔：沒有泰文、或選的字型有泰文字形 → 照選的；否則內建泰文字型。"""
    if not has_thai(text) or font_covers(preferred, text, index):
        return (str(preferred) if preferred else "", index)
    return (str(font_path(style, bold)), 0)


def _clusters(run: str) -> list[str]:
    """沒有斷詞器時的退路：以字元群為單位（子音＋後面的上下標母音 / 聲調；前置母音跟後面那個字）。"""
    out: list[str] = []
    for ch in run:
        if out and (ch in _COMBINING or out[-1][-1] in _LEADING):
            out[-1] += ch
        else:
            out.append(ch)
    return out


@functools.lru_cache(maxsize=1)
def _tokenizer():
    try:
        from pythainlp.tokenize import word_tokenize
        return word_tokenize
    except Exception:  # noqa: BLE001 —— 沒裝或載不起來：退回字元群
        return None


def words(run: str) -> list[str]:
    """一段泰文（不含空白）切成可以換行的單位。"""
    if not run:
        return []
    tok = _tokenizer()
    if tok is None:
        return _clusters(run)
    try:
        parts = [w for w in tok(run, engine="newmm", keep_whitespace=True) if w]
    except Exception:  # noqa: BLE001
        return _clusters(run)
    # 斷詞器偶爾把上下標符號單獨切成一段：併回前一段，絕不讓它落在行首
    out: list[str] = []
    for w in parts:
        if out and (w[0] in _COMBINING or out[-1][-1] in _LEADING):
            out[-1] += w
        else:
            out.append(w)
    return out


def split_runs(text: str) -> list[tuple[bool, str]]:
    """切成（是不是泰文, 那一段）的串列，順序不變。"""
    out: list[tuple[bool, str]] = []
    pos = 0
    for m in THAI_RUN_RE.finditer(text):
        if m.start() > pos:
            out.append((False, text[pos:m.start()]))
        out.append((True, m.group(0)))
        pos = m.end()
    if pos < len(text):
        out.append((False, text[pos:]))
    return out


def pil_font(font, text: str, size_px: int, *, style: str = "sans", bold: bool = False):
    """Pillow 字型補泰文：`font` 沒有 `text` 裡的泰文字形就換成內建泰文字型（同一個大小），
    有就原樣回傳。沒有泰文的文字一律原樣回傳。"""
    if not has_thai(text):
        return font
    path = getattr(font, "path", None)
    idx = getattr(font, "index", 0) or 0
    if path and font_covers(str(path), text, idx):
        return font
    from PIL import ImageFont
    try:
        return ImageFont.truetype(str(font_path(style, bold)), size_px)
    except Exception:  # noqa: BLE001
        return font


def _style_of(font) -> str:
    """從字型名稱猜要配哪一種泰文字型（黑體 / 無襯線配 Sans，其餘配 Serif）。"""
    try:
        fam = " ".join(font.getname()).lower()
    except Exception:  # noqa: BLE001
        fam = ""
    return "sans" if any(k in fam for k in ("sans", "hei", "gothic", "黑")) else "serif"


def _runs(text: str, font, *, bold: bool = False) -> list[tuple[str, object]]:
    """一行文字切成（那一段, 用哪個字型）：泰文段用涵蓋泰文的字型，其他段用原本的字型。"""
    size = getattr(font, "size", 12)
    out: list[tuple[str, object]] = []
    for is_thai, run in split_runs(text):
        if not is_thai and _viet_missing(run, font):
            from PIL import ImageFont

            from . import viet_text
            vf = ImageFont.truetype(str(viet_text.font_path(_style_of(font), bold)), size)
            out.extend((part, font if wide else vf) for wide, part in viet_text.split_runs(viet_text.nfc(run)))
            continue
        out.append((run, pil_font(font, run, size, style=_style_of(font), bold=bold) if is_thai else font))
    return out


def needs_mixing(text: str, font) -> bool:
    """這行字要不要分段畫：有泰文（或越南文字母）、而這個字型沒有那些字形。"""
    if _viet_missing(text, font):
        return True
    if not has_thai(text):
        return False
    path = getattr(font, "path", None)
    return not (path and font_covers(str(path), text, getattr(font, "index", 0) or 0))


def _viet_missing(text: str, font) -> bool:
    from . import viet_text
    return viet_text.pil_needs_font(font, text)


def mixed_bbox(draw, text: str, font, *, stroke_width: int = 0, bold: bool = False) -> tuple[int, int, int, int]:
    """跟 `draw.textbbox((0, 0), text, font=font)` 同一個原點（左上、ascender 錨點），但泰文段換字型量。"""
    if not needs_mixing(text, font):
        return draw.textbbox((0, 0), text, font=font, stroke_width=stroke_width)
    base = font.getmetrics()[0]
    x = 0.0
    box = None
    for run, f in _runs(text, font, bold=bold):
        b = draw.textbbox((x, base), run, font=f, anchor="ls", stroke_width=stroke_width)
        box = b if box is None else (min(box[0], b[0]), min(box[1], b[1]), max(box[2], b[2]), max(box[3], b[3]))
        x += draw.textlength(run, font=f)
    if box is None:
        return (0, 0, 0, 0)
    import math
    return (math.floor(box[0]), math.floor(box[1]), math.ceil(box[2]), math.ceil(box[3]))


def mixed_text(draw, xy, text: str, font, fill, *, stroke_width: int = 0, stroke_fill=None,
               bold: bool = False) -> None:
    """跟 `draw.text(xy, text, font=font)` 一樣的位置（左上、ascender 錨點），泰文段換字型畫。"""
    if not needs_mixing(text, font):
        draw.text(xy, text, font=font, fill=fill, stroke_width=stroke_width, stroke_fill=stroke_fill)
        return
    x, y = xy
    base = y + font.getmetrics()[0]
    for run, f in _runs(text, font, bold=bold):
        draw.text((x, base), run, font=f, fill=fill, anchor="ls", stroke_width=stroke_width, stroke_fill=stroke_fill)
        x += draw.textlength(run, font=f)


ZWSP = "​"


def with_break_points(text: str) -> str:
    """泰文詞與詞之間插零寬空白，讓排版引擎（MuPDF 的 HTML 排版）可以在詞之間換行 ——
    不插的話整段泰文沒有任何斷點，只會被整行縮小塞進框裡。"""
    out = []
    for is_thai, run in split_runs(text):
        out.append(ZWSP.join(words(run)) if is_thai else run)
    return "".join(out)


def _css_color(color) -> str:
    try:
        r, g, b = (max(0, min(255, int(round(float(c) * 255)))) for c in (color or (0, 0, 0))[:3])
        return f"rgb({r},{g},{b})"
    except Exception:  # noqa: BLE001
        return "rgb(0,0,0)"


def pdf_text(page, rect, text: str, *, fontsize: float, color=(0, 0, 0), align: str = "left",
             valign: str = "top", style: str = "sans", bold: bool = False,
             min_scale: float = 1.0, line_height: float = 1.2) -> float:
    """用 MuPDF 的 HTML 排版（HarfBuzz）把含泰文的文字寫進 `rect`：上下標母音與聲調位置正確、
    泰文在詞之間換行、中日韓與拉丁字自動用後備字型。放不下時最多縮到 `min_scale`。
    回傳實際用的縮放比例。

    已知限制：從 PDF 複製這段文字時，部分聲調符號會變成別的字元（排版後的字形沒有對應回 Unicode）。"""
    import html as _html

    import fitz
    face = font_path(style, bold).name
    body = _html.escape(with_break_points(text)).replace("\n", "<br>")
    css = (f"@font-face {{font-family: jtth; src: url({face});}} "
           f"* {{font-family: jtth, sans-serif; font-size: {fontsize:.2f}px; color: {_css_color(color)}; "
           f"line-height: {line_height}; margin: 0; padding: 0; "
           f"text-align: {'center' if align == 'center' else ('right' if align == 'right' else 'left')};"
           f"{' font-weight: bold;' if bold else ''}}}")
    arch = fitz.Archive(str(FONT_DIR))
    r = fitz.Rect(rect)
    if valign == "middle":
        # 先在暫存頁量一次用掉多高，再往下移一半的剩餘高度
        with fitz.open() as tmp:
            tp = tmp.new_page(width=max(page.rect.width, r.x1 + 1), height=max(page.rect.height, r.y1 + 1))
            spare, scale = tp.insert_htmlbox(r, body, css=css, archive=arch, scale_low=min_scale)
        if spare > 0:
            r = fitz.Rect(r.x0, r.y0 + spare / 2, r.x1, r.y1 + spare / 2)
    spare, scale = page.insert_htmlbox(r, body, css=css, archive=arch, scale_low=min_scale, overlay=True)
    return scale


def pdf_line(page, x: float, y: float, text: str, *, fontsize: float, color=(0, 0, 0),
             morph=None, style: str = "sans", bold: bool = False) -> float:
    """在基線 (x, y) 寫一行含泰文的字，用法對應 `page.insert_text(Point(x, y), text, morph=...)`；
    回傳結束的 x。先用 MuPDF 的 HTML 排版畫在暫存頁上（聲調位置正確），再以向量貼回
    （`show_pdf_page`，任意角度）。`morph` 同 `insert_text`：(軸心, 旋轉矩陣)。"""
    import fitz
    w = max(4.0, fontsize * 1.2 * max(1, len(text)))          # 先給足寬度，量出實際寬再裁
    h = fontsize * 2.2
    with fitz.open() as tmp:
        tp = tmp.new_page(width=w + 4, height=h)
        pdf_text(tp, fitz.Rect(0, 0, w + 4, h), text.replace("\n", " "), fontsize=fontsize, color=color,
                 style=style, bold=bold)
        spans = [s for b in tp.get_text("dict")["blocks"] for l in b.get("lines", []) for s in l["spans"]]
        if not spans:
            return x
        ox, oy = spans[0]["origin"]
        x1 = max(s["bbox"][2] for s in spans)
        clip = fitz.Rect(0, 0, x1 + 1, h)
        # 裁成剛好的寬度：另開一頁只放這一塊，貼回去時大小才是 1:1
        with fitz.open() as one:
            op = one.new_page(width=clip.width, height=clip.height)
            op.show_pdf_page(op.rect, tmp, 0, clip=clip)
            target = fitz.Rect(x - ox, y - oy, x - ox + clip.width, y - oy + clip.height)
            if morph:
                pivot, mat = morph
                c = (target.tl + target.br) / 2
                c2 = fitz.Point(pivot) + (c - fitz.Point(pivot)) * ~mat   # 頁面座標 y 向下，跟 morph 互為反向
                target = fitz.Rect(c2.x - target.width / 2, c2.y - target.height / 2,
                                   c2.x + target.width / 2, c2.y + target.height / 2)
                # show_pdf_page 的 rotate 跟 morph 矩陣同一個方向（實測對過 insert_text）
                ang = _matrix_angle(mat)
                page.show_pdf_page(_bbox_for_rotated(target, ang), one, 0, rotate=ang, keep_proportion=True)
            else:
                page.show_pdf_page(target, one, 0)
        return x + (x1 - ox)


def _matrix_angle(m) -> float:
    import math
    return math.degrees(math.atan2(m.b, m.a))


def _bbox_for_rotated(r, ang: float):
    """show_pdf_page 轉角度時，來源會等比縮放塞進目標框 —— 目標框要用「轉完之後的外接矩形」，
    大小才不變。"""
    import math

    import fitz
    a = math.radians(ang)
    cw = abs(r.width * math.cos(a)) + abs(r.height * math.sin(a))
    ch = abs(r.width * math.sin(a)) + abs(r.height * math.cos(a))
    c = (r.tl + r.br) / 2
    return fitz.Rect(c.x - cw / 2, c.y - ch / 2, c.x + cw / 2, c.y + ch / 2)


def text_width(text: str, fontsize: float, *, style: str = "sans", bold: bool = False) -> float:
    """含泰文的一行字大約多寬（pt）：用內建泰文字型量（它有完整 ASCII）；中日韓字以字級計。"""
    import fitz
    f = fitz.Font(fontfile=str(font_path(style, bold)))
    w = 0.0
    for is_thai, run in split_runs(text):
        for ch in run:
            if not is_thai and ord(ch) > 0x2E7F:
                w += fontsize                  # 中日韓全形字
            else:
                w += f.text_length(ch, fontsize=fontsize)
    return w
