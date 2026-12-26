"""Apply a PNG watermark to every page of a PDF.

Two layout modes:
  • single  — one watermark at a fixed (x, y) and size
  • tile    — repeat the watermark across the page in a grid

The watermark is rasterised into the page's content stream via
``page.insert_image``, so the result is part of the page graphics — viewers
cannot select-and-delete it like an annotation. Opacity is baked into the
PNG by multiplying its alpha channel before insertion.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Optional

import fitz
from PIL import Image, ImageDraw, ImageFont

from ...core.unit_convert import pt_to_mm, rect_mm_to_pt_topleft


@dataclass
class WatermarkParams:
    mode: str = "tile"           # "tile" | "single"
    opacity: float = 0.25        # 0..1
    rotation_deg: float = 30.0   # clockwise degrees

    # single mode
    x_mm: float = 80.0
    y_mm: float = 130.0
    width_mm: float = 50.0
    height_mm: float = 50.0

    # tile mode
    # ``tile_size_mm`` is the long-edge size; the short edge is derived from
    # the image's natural aspect ratio so logos don't get squashed. The legacy
    # tile_w_mm/tile_h_mm fields are kept as fallbacks for older callers.
    tile_size_mm: float = 60.0
    tile_w_mm: float = 0.0
    tile_h_mm: float = 0.0
    gap_mm: float = 30.0          # horizontal & vertical gap between tiles

    # text source (when watermark is rendered from typed text instead of an
    # asset image). When ``text`` is non-empty the caller passes ``None`` for
    # the PNG path and the service rasterises the string here.
    text: str = ""
    text_color: str = "#cc0000"
    text_size_pt: float = 18.0
    text_font: str = ""           # path to a TTF/OTF; "" → built-in fallback
    text_bold: bool = False
    text_italic: bool = False
    text_underline: bool = False
    #: 文字太長、轉成浮水印後（含旋轉）會超出頁面時自動換行（v1.17.62，預設開；
    #: 2026-12-07 使用者：字很多會超過頁面外，要換行，預設勾選）
    text_wrap: bool = True

    pages: Optional[list[int]] = None
    #: 加完浮水印後整份壓平：每一頁合成一張圖
    flatten: bool = False
    flatten_dpi: int = 200


# Per-style font search lists. PingFang/微軟正黑/Noto have separate weight
# files; Pillow can't synthesise bold/italic from a single TTC, so we hunt
# for the right physical file.
_CJK_FONT_LISTS = {
    "regular": [
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/STHeiti Medium.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/Library/Fonts/Arial Unicode.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "C:/Windows/Fonts/msjh.ttc",
        "C:/Windows/Fonts/mingliu.ttc",
        "C:/Windows/Fonts/simsun.ttc",
        "C:/Windows/Fonts/simhei.ttf",
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/arialuni.ttf",
    ],
    "bold": [
        "/System/Library/Fonts/PingFang.ttc",  # variant via index handled below
        "/System/Library/Fonts/STHeiti Light.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "C:/Windows/Fonts/msjhbd.ttc",
        "C:/Windows/Fonts/msjh.ttc",
        "C:/Windows/Fonts/msyhbd.ttc",
        "C:/Windows/Fonts/simhei.ttf",
        "C:/Windows/Fonts/simsun.ttc",
        "C:/Windows/Fonts/arialbd.ttf",
    ],
    "italic": [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Oblique.ttf",
        "C:/Windows/Fonts/ariali.ttf",
    ],
    "bold_italic": [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-BoldOblique.ttf",
        "C:/Windows/Fonts/arialbi.ttf",
    ],
}


def _has_cjk(text: str) -> bool:
    """Return True if the string contains any CJK ideograph or kana."""
    for ch in text or "":
        c = ord(ch)
        # CJK Unified, Extension A, Hangul, Kana, fullwidth — covers all East Asian
        if (0x3040 <= c <= 0x30FF or  # Kana
            0x3400 <= c <= 0x4DBF or  # CJK Ext A
            0x4E00 <= c <= 0x9FFF or  # CJK Unified
            0xAC00 <= c <= 0xD7AF or  # Hangul
            0xF900 <= c <= 0xFAFF or  # CJK Compat
            0xFF00 <= c <= 0xFFEF):   # Halfwidth & Fullwidth
            return True
    return False


def _font_covers_cjk(font: ImageFont.FreeTypeFont) -> bool:
    """Test whether the loaded face actually has glyphs for a representative
    CJK char. Pillow happily loads non-CJK fonts (Helvetica, Arial, DejaVuSans)
    and renders missing chars as the .notdef glyph (an empty square / 缺字方框).

    Cheap-and-correct trick: render two visually distinct CJK chars and
    compare their pixel data. A real CJK font produces different masks for
    different chars; a non-CJK font produces the *same* .notdef mask for
    every missing glyph. Width / bbox heuristics don't work — .notdef has a
    perfectly real bbox like (0, 45, 120, 221)."""
    try:
        m1 = font.getmask("中")
        m2 = font.getmask("永")
    except Exception:
        return True  # don't reject if we can't measure
    # Different sizes → different glyphs → real CJK support
    if m1.size != m2.size:
        return True
    try:
        return bytes(m1) != bytes(m2)
    except Exception:
        # Some Pillow versions don't expose bytes() on Imaging objects
        try:
            return m1.tobytes() != m2.tobytes()
        except Exception:
            return True


def _tc_index(path) -> int:
    """`.ttc` 裡繁中那一套的索引。

    Pillow 的 `truetype(index=)` 預設 0，而 Linux 常見的 Noto CJK ttc **第 0 套
    是日文** —— 浮水印打上去的中文會是日文字形（「海」寫成「毎」、「過」「郎」
    「直」的部件也不同）。挑不到就回 0（等同原本行為）。
    """
    try:
        import os

        from ...core import font_catalog
        return font_catalog._ttc_index_for(str(path), os.path.getmtime(path),
                                           "traditional")
    except Exception:  # noqa: BLE001
        return 0


def _load_font(
    font_path: str, size_px: int, bold: bool = False, italic: bool = False,
    text: str = "",
) -> ImageFont.FreeTypeFont:
    """Load a font. If `text` contains CJK chars, the returned font is
    guaranteed (best-effort) to actually render those — Pillow doesn't
    auto-fallback so we have to walk the candidate list ourselves."""
    from ...core import thai_text
    if thai_text.has_thai(text):
        # 泰文：選的字型沒有泰文字形就換內建的泰文字型（Pillow 有 raqm 時聲調位置才會對）
        path, idx = thai_text.font_for(text, font_path, index=_tc_index(font_path) if font_path else 0,
                                       bold=bold)
        try:
            return ImageFont.truetype(path, size_px, index=idx)
        except Exception:
            pass
    from ...core import viet_text
    if viet_text.only_viet(text):
        # 越南文：選的字型沒有越南文字母（標楷體就是）就換內建的
        idx = _tc_index(font_path) if font_path else 0
        path, idx = (font_path, idx) if viet_text.covers(font_path, text, idx) else (
            str(viet_text.font_path("sans", bold)), 0)
        try:
            return ImageFont.truetype(path, size_px, index=idx)
        except Exception:
            pass
    needs_cjk = _has_cjk(text)
    # First try the user-specified font. If text is CJK and it lacks CJK
    # glyphs, ignore it and walk the CJK fallback list.
    if font_path:
        try:
            f = ImageFont.truetype(font_path, size_px, index=_tc_index(font_path))
            if not needs_cjk or _font_covers_cjk(f):
                return f
        except Exception:
            pass
    keys: list[str] = []
    if bold and italic: keys.append("bold_italic")
    if bold: keys.append("bold")
    if italic: keys.append("italic")
    keys.append("regular")
    for k in keys:
        for cand in _CJK_FONT_LISTS.get(k, []):
            try:
                f = ImageFont.truetype(cand, size_px, index=_tc_index(cand))
                if not needs_cjk or _font_covers_cjk(f):
                    return f
            except Exception:
                continue
    # Last-resort: even if it can't render CJK, return something usable.
    if font_path:
        try:
            return ImageFont.truetype(font_path, size_px,
                                       index=_tc_index(font_path))
        except Exception:
            pass
    return ImageFont.load_default()


def _hex_to_rgba(hex_color: str, alpha: int = 255) -> tuple[int, int, int, int]:
    h = (hex_color or "#000000").lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    try:
        r = int(h[0:2], 16); g = int(h[2:4], 16); b = int(h[4:6], 16)
    except Exception:
        r, g, b = 0, 0, 0
    return (r, g, b, alpha)


#: 換行時字距的計算基準（render_dpi 與 `_render_text_png` 相同）
_RENDER_DPI = 300
#: 換行後整塊要落在頁面的這個比例以內（四邊各留一點邊）
_FIT_RATIO = 0.9
_CJK_RE = re.compile(r"[\u2E80-\u9FFF\uAC00-\uD7AF\uF900-\uFAFF\uFF00-\uFFEF\u3000-\u303F]")


#: 不放在行首的標點
_NO_LINE_START = frozenset("，。、；：！？）」』》〉】…,.;:!?)")


def _tokens(paragraph: str) -> list[str]:
    """換行的最小單位：中日韓字一字一段（中文本來就可以在任何字之間斷），英文以字（含後面的空白）為單位，
    泰文以詞為單位（泰文詞與詞之間不用空格，`core.thai_text.words`）。"""
    from ...core import thai_text
    if thai_text.has_thai(paragraph):
        out_th: list[str] = []
        for is_thai, run in thai_text.split_runs(paragraph):
            out_th.extend(thai_text.words(run) if is_thai else _tokens(run))
        return out_th
    out: list[str] = []
    buf = ""
    for ch in paragraph:
        if _CJK_RE.match(ch):
            if buf:
                out.append(buf)
                buf = ""
            out.append(ch)
        elif ch == " ":
            buf += ch
            out.append(buf)
            buf = ""
        else:
            buf += ch
    if buf:
        out.append(buf)
    return out


def wrap_text(text: str, font, max_px: float) -> str:
    """依寬度（像素）把文字折成多行；原本的換行保留。單一個英文字比一行還寬時按字母切開。"""
    lines: list[str] = []
    for para in (text or "").split("\n"):
        cur = ""
        for tok in _tokens(para):
            if not cur or font.getlength((cur + tok).rstrip()) <= max_px or tok in _NO_LINE_START:
                # 標點不放在行首（「，」「。」跟著前一行，寧可那一行稍微超出一點）
                cur += tok
            else:
                lines.append(cur.rstrip())
                cur = tok
            # 一個字比一行還寬（很長的英文字）才按字母切；行尾掛著的標點不算寬度（它刻意跟著前一行）
            while (len(cur.rstrip()) > 1
                   and font.getlength(cur.rstrip().rstrip("".join(_NO_LINE_START))) > max_px):
                cut = len(cur.rstrip())
                while cut > 1 and font.getlength(cur[:cut]) > max_px:
                    cut -= 1
                while cut < len(cur) and cur[cut] in _NO_LINE_START:
                    cut += 1          # 切點後面是標點：標點跟著這一行
                lines.append(cur[:cut])
                cur = cur[cut:]
        lines.append(cur.rstrip())
    return "\n".join(lines)


def _measure_mm(text: str, font, size_px: int, italic: bool) -> tuple[float, float]:
    """跟 `_render_text_png` 同一套量法（含留白與斜體的寬度），回 mm。"""
    d = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    bbox = d.multiline_textbbox((0, 0), text, font=font, align="center")
    pad = max(4, size_px // 10)
    w = max(2, bbox[2] - bbox[0]) + pad * 2
    h = max(2, bbox[3] - bbox[1]) + pad * 2
    if italic:
        w += int(0.25 * h)
    mm = 25.4 / _RENDER_DPI
    return w * mm, h * mm


def fit_text(text: str, size_pt: float, font_path: str, *, bold: bool, italic: bool,
             rotation_deg: float, page_w_mm: float, page_h_mm: float) -> str:
    """文字（轉了角度之後）會超出頁面時，折成多行讓整塊落在頁面裡；放得下就原樣回傳。

    折得越窄行數越多、整塊越高（有角度時高度也會變寬），所以從寬到窄試，取第一個放得下的；
    怎麼折都放不下（字級太大）就取超出最少的那個 —— 不縮小字級，那是使用者自己選的。"""
    if not text or page_w_mm <= 0 or page_h_mm <= 0:
        return text
    size_px = max(8, int(round(size_pt * _RENDER_DPI / 72.0)))
    font = _load_font(font_path, size_px, bold=bold, italic=italic, text=text)
    avail_w, avail_h = page_w_mm * _FIT_RATIO, page_h_mm * _FIT_RATIO

    def over(t: str) -> float:
        w, h = _measure_mm(t, font, size_px, italic)
        rw, rh = _rotated_size(w, h, rotation_deg)
        return max(rw / avail_w, rh / avail_h)

    if over(text) <= 1.0:
        return text
    full_px = max(font.getlength(p) for p in text.split("\n")) or 1.0
    best, best_over = text, over(text)
    for i in range(19, 0, -1):          # 95%、90% … 5% 的原寬度
        cand = wrap_text(text, font, full_px * i / 20)
        o = over(cand)
        if o <= 1.0:
            return cand
        if o < best_over:
            best, best_over = cand, o
    return best


def _render_text_png(
    text: str, color: str, size_pt: float, font_path: str,
    bold: bool = False, italic: bool = False, underline: bool = False,
) -> tuple[bytes, float, float]:
    """Render ``text`` to a transparent PNG. Returns (png_bytes, w_mm, h_mm)
    where mm uses 96 dpi mapping (matches existing image_natural_size_mm).
    多行（含 `fit_text` 折出來的）置中對齊、每一行各自畫底線。"""
    # Convert pt → px at a high render DPI for crispness, then scale via mm.
    render_dpi = _RENDER_DPI
    size_px = max(8, int(round(size_pt * render_dpi / 72.0)))
    font = _load_font(font_path, size_px, bold=bold, italic=italic, text=text)
    # Measure first.
    tmp = Image.new("RGBA", (10, 10))
    d = ImageDraw.Draw(tmp)
    bbox = [int(round(v)) for v in d.multiline_textbbox((0, 0), text, font=font, align="center")]
    tw = max(2, bbox[2] - bbox[0])
    th = max(2, bbox[3] - bbox[1])
    pad = max(4, size_px // 10)
    im = Image.new("RGBA", (tw + pad * 2, th + pad * 2), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    rgba = _hex_to_rgba(color, 255)
    # Faux-italic via shear when no italic font is available — rendered
    # font's italic flag isn't reliable, so always shear when requested.
    target_im = im
    if italic:
        target_im = Image.new("RGBA", im.size, (0, 0, 0, 0))
        d = ImageDraw.Draw(target_im)
    origin = (pad - bbox[0], pad - bbox[1])
    d.multiline_text(origin, text, font=font, fill=rgba, align="center")
    if underline:
        # Underline thickness scales with the size; draw a simple rectangle per line.
        thick = max(2, size_px // 18)
        if "\n" not in text:
            y = pad - bbox[1] + th + max(2, size_px // 12)
            d.rectangle((pad, y, pad + tw, y + thick), fill=rgba)
        else:
            lines = text.split("\n")
            spacing = 4
            line_h = (bbox[3] - bbox[1] + spacing) / len(lines)
            for k, ln in enumerate(lines):
                if not ln.strip():
                    continue
                lw = font.getlength(ln)
                x0 = pad + (tw - lw) / 2
                y = pad + line_h * (k + 1) - spacing - max(0, size_px // 30)
                d.rectangle((x0, y, x0 + lw, y + thick), fill=rgba)
    if italic:
        # Skew horizontally by ~14° (tan ≈ 0.25). Pillow's affine: (a,b,c,d,e,f)
        # → x' = a*x + b*y + c. Negative b shears top to the right.
        shear = -0.25
        out_w = im.size[0] + int(abs(shear) * im.size[1])
        skewed = target_im.transform(
            (out_w, im.size[1]), Image.AFFINE,
            (1, shear, abs(shear) * im.size[1], 0, 1, 0),
            resample=Image.BICUBIC,
        )
        im = skewed
    buf = BytesIO()
    im.save(buf, format="PNG")
    # Map render-dpi pixels back to mm at 72pt-pt (since the user gave size
    # in pt). 1 pt = 25.4/72 mm. The rendered image's typographic size_pt
    # corresponds to size_px at render_dpi → so 1 px = 25.4 / render_dpi mm.
    mm_per_px = 25.4 / render_dpi
    return buf.getvalue(), im.size[0] * mm_per_px, im.size[1] * mm_per_px


def _prepare_image(png_path: Path, opacity: float, rotation_deg: float) -> bytes:
    """Return PNG bytes with alpha multiplied by opacity and rotated."""
    with Image.open(png_path) as im:
        if im.mode != "RGBA":
            im = im.convert("RGBA")
        if 0.0 < opacity < 1.0:
            r, g, b, a = im.split()
            a = a.point(lambda v: int(v * opacity))
            im = Image.merge("RGBA", (r, g, b, a))
        if abs(rotation_deg) > 0.01:
            im = im.rotate(-rotation_deg, resample=Image.BICUBIC, expand=True)
        buf = BytesIO()
        im.save(buf, format="PNG")
        return buf.getvalue()


def _rotated_size(w_mm: float, h_mm: float, rotation_deg: float) -> tuple[float, float]:
    if abs(rotation_deg) < 0.01:
        return w_mm, h_mm
    theta = math.radians(rotation_deg)
    c = abs(math.cos(theta)); s = abs(math.sin(theta))
    return w_mm * c + h_mm * s, h_mm * c + w_mm * s


def apply_watermark(
    src_pdf: Path,
    dst_pdf: Path,
    watermark_png: Optional[Path],
    params: WatermarkParams,
) -> None:
    """``watermark_png`` may be None when ``params.text`` is set — the source
    image is then rendered from the typed text on the fly."""
    if params.text and params.text.strip():
        text = params.text
        if params.text_wrap:
            # 以要加浮水印的頁面裡最小的寬、高為準（每一頁共用同一張文字圖）
            with fitz.open(str(src_pdf)) as _d:
                sizes = [(pt_to_mm(p.rect.width), pt_to_mm(p.rect.height))
                         for i, p in enumerate(_d) if params.pages is None or i in params.pages]
            if sizes:
                text = fit_text(text, params.text_size_pt, params.text_font,
                                bold=params.text_bold, italic=params.text_italic,
                                rotation_deg=params.rotation_deg,
                                page_w_mm=min(s[0] for s in sizes), page_h_mm=min(s[1] for s in sizes))
        text_bytes, text_w_mm, text_h_mm = _render_text_png(
            text, params.text_color, params.text_size_pt, params.text_font,
            bold=params.text_bold, italic=params.text_italic,
            underline=params.text_underline,
        )
        # Apply opacity + rotation to the rendered text the same way as for
        # asset images (re-uses the same alpha-multiplied PNG path).
        from io import BytesIO as _BIO
        from PIL import Image as _Img, ImageChops as _IC
        with _Img.open(_BIO(text_bytes)) as im:
            if 0.0 < params.opacity < 1.0:
                r, g, b, a = im.split()
                a = a.point(lambda v: int(v * params.opacity))
                im = _Img.merge("RGBA", (r, g, b, a))
            if abs(params.rotation_deg) > 0.01:
                im = im.rotate(-params.rotation_deg, resample=_Img.BICUBIC, expand=True)
            buf = _BIO(); im.save(buf, format="PNG")
            img_bytes = buf.getvalue()
        # Override the placement footprint to the natural text size when in
        # single mode so we don't stretch the text. In tile mode, override
        # tile_w / tile_h similarly.
        if params.mode == "single":
            params.width_mm = text_w_mm
            params.height_mm = text_h_mm
        else:
            params.tile_w_mm = text_w_mm
            params.tile_h_mm = text_h_mm
    else:
        if watermark_png is None:
            raise ValueError("either text or watermark_png must be provided")
        img_bytes = _prepare_image(watermark_png, params.opacity, params.rotation_deg)
        # Derive tile_w/h from the image's natural aspect ratio so logos
        # aren't stretched. ``tile_size_mm`` is the long edge.
        if params.mode == "tile":
            try:
                with Image.open(watermark_png) as _im:
                    nw, nh = _im.size
                aspect = (nw / nh) if nh else 1.0
            except Exception:
                aspect = 1.0
            long_mm = params.tile_size_mm if params.tile_size_mm > 0 else max(
                params.tile_w_mm or 0, params.tile_h_mm or 0, 60.0
            )
            if aspect >= 1.0:
                params.tile_w_mm = long_mm
                params.tile_h_mm = long_mm / aspect
            else:
                params.tile_h_mm = long_mm
                params.tile_w_mm = long_mm * aspect
        # Same idea for single mode: keep aspect when only a long edge is set.
        if params.mode == "single":
            try:
                with Image.open(watermark_png) as _im:
                    nw, nh = _im.size
                aspect = (nw / nh) if nh else 1.0
            except Exception:
                aspect = 1.0
            # Only auto-fit when the caller hasn't given explicit width/height.
            if (params.width_mm <= 0 or params.height_mm <= 0):
                long_mm = max(params.width_mm, params.height_mm, params.tile_size_mm or 60.0)
                if aspect >= 1.0:
                    params.width_mm = long_mm; params.height_mm = long_mm / aspect
                else:
                    params.height_mm = long_mm; params.width_mm = long_mm * aspect
    if params.mode == "tile":
        # Use the rotated bounding box for placement so tiles don't visually
        # collide when angled.
        tile_w, tile_h = _rotated_size(
            params.tile_w_mm, params.tile_h_mm, params.rotation_deg
        )
    else:
        tile_w = tile_h = 0.0  # unused

    with fitz.open(str(src_pdf)) as doc:
        for i, page in enumerate(doc):
            if params.pages is not None and i not in params.pages:
                continue
            page_w_mm = pt_to_mm(page.rect.width)
            page_h_mm = pt_to_mm(page.rect.height)
            if params.mode == "single":
                w, h = _rotated_size(
                    params.width_mm, params.height_mm, params.rotation_deg
                )
                # Centre the rotated bbox on the user-given (x, y) anchor —
                # which represents the visual centre, not the top-left, so
                # rotation doesn't drift the watermark off the slot.
                cx = params.x_mm + params.width_mm / 2
                cy = params.y_mm + params.height_mm / 2
                x0_mm = cx - w / 2
                y0_mm = cy - h / 2
                _draw(page, img_bytes, x0_mm, y0_mm, w, h, page_h_mm)
            else:
                step_x = max(2.0, tile_w + params.gap_mm)
                step_y = max(2.0, tile_h + params.gap_mm)
                # Stagger every other row by half a step for a denser look.
                row = 0
                y = -tile_h / 2
                while y < page_h_mm + tile_h:
                    x_start = -tile_w / 2 + (step_x / 2 if row % 2 else 0)
                    x = x_start
                    while x < page_w_mm + tile_w:
                        _draw(page, img_bytes, x, y, tile_w, tile_h, page_h_mm)
                        x += step_x
                    y += step_y
                    row += 1
        doc.save(str(dst_pdf), garbage=3, deflate=True)
    if params.flatten:
        from ...core import pdf_flatten
        pdf_flatten.flatten(Path(dst_pdf), Path(dst_pdf), params.flatten_dpi)


def hidden_image_count(src_pdf: Path) -> int:
    """來源檔有幾張頁面上看不到的圖片（沒有壓平時會留在輸出檔）。判斷不出來回 0。"""
    from ...core import pdf_hidden_images
    try:
        with fitz.open(str(src_pdf)) as doc:
            return len(pdf_hidden_images.find(doc))
    except Exception:
        import logging
        logging.getLogger(__name__).warning("隱藏圖片檢查失敗", exc_info=True)
        return 0


def _draw(
    page: fitz.Page, img: bytes,
    x_mm: float, y_mm: float, w_mm: float, h_mm: float, page_h_mm: float,
) -> None:
    x0, y0, x1, y1 = rect_mm_to_pt_topleft(x_mm, y_mm, w_mm, h_mm, page_h_mm)
    rect = fitz.Rect(x0, y0, x1, y1)
    # Honour page /Rotate: coords are in the displayed (rotated) space but
    # insert_image works in unrotated page space — map back + counter-rotate so
    # the watermark lands correctly on rotated pages (same class as GitHub #28).
    page_rot = page.rotation or 0
    if page_rot:
        rect = rect * page.derotation_matrix
    page.insert_image(rect, stream=img, overlay=True, keep_proportion=False,
                      rotate=page_rot)
