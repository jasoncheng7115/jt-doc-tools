"""找出 PDF 裡「只露出一部分的圖片」，並可把沒露出來的部分清掉。

圖片放進頁面時可以加一條裁切路徑（或直接超出紙張），畫面上只看到其中一塊；整張圖還在檔案裡，
擷取出來就看得到其餘的部分。這裡照頁面內容實際的裁切路徑，把每張圖看得到的範圍畫成遮罩，
同一張圖用了好幾次時合併計算。

列出的條件：沒露出來的部分超過 `MIN_HIDDEN`，而且不是單一顏色。以下不算：

- 超出頁面裁切框、但在紙張內的部分（在「裁切框外的內容」列出）。
- 被別的東西蓋住的部分、圖片自己的透明部分。
- 用文字形狀裁切、裁切路徑太複雜的，一律當作整張看得到。

掃描在隔離子行程裡跑：平常只用 `fitz` 與標準函式庫，真的有圖片被裁切時才載入 Pillow。
"""
from __future__ import annotations

import base64
import io

import fitz

try:
    from . import pdf_hidden_images as _hi
except ImportError:                            # 隔離子行程照檔案路徑載入，沒有套件
    import importlib.util
    from pathlib import Path
    _spec = importlib.util.spec_from_file_location(
        "_clipped_hidden_images", Path(__file__).with_name("pdf_hidden_images.py"))
    _hi = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_hi)

#: 沒露出來的面積超過這個比例才列出
MIN_HIDDEN = 0.03
#: 顏色差距（0～255）超過這個才算有內容；有內容的點要占沒露出部分的這個比例以上
TOLERANCE = 24
MIN_CONTENT = 0.0005
#: 看得到的範圍往外多留一點（占長邊的比例），清除後邊緣的畫面才不會變
KEEP_MARGIN = 0.015
#: 遮罩的長邊（點）
MASK_PX = 800
#: 圖片太大（畫素）就不處理
MAX_PIXELS = 100_000_000
THUMB_PX = 260
MAX_THUMBS = 40


def _invert(m):
    det = m[0] * m[3] - m[1] * m[2]
    if abs(det) < 1e-9:
        return None
    a, b, c, d = m[3] / det, -m[1] / det, -m[2] / det, m[0] / det
    return a, b, c, d, -(m[4] * a + m[5] * c), -(m[4] * b + m[5] * d)


def _at(m, x, y):
    return x * m[0] + y * m[2] + m[4], x * m[1] + y * m[3] + m[5]


def _to_image(path, m):
    """裁切路徑 → 以圖片為 1×1 方格的座標。矩形展開成四條線，圖片轉了角度才不會錯。"""
    out = []
    for op, *n in path:
        if op == "re":
            x, y, w, h = n
            pts = [(x, y), (x + w, y), (x + w, y + h), (x, y + h)]
            out += [("m" if i == 0 else "l", _at(m, *p)) for i, p in enumerate(pts)] + [("h",)]
        else:
            out.append((op, *(_at(m, n[i], n[i + 1]) for i in range(0, len(n), 2))))
    return out


def _covers(path) -> bool:
    """這條裁切是不是蓋住整張圖的正矩形（最常見，不必畫遮罩）。"""
    pts = [p for op, *ps in path for p in ps]
    if [op for op, *_ in path] not in (["m", "l", "l", "l", "h"], ["m", "l", "l", "l"], ["m", "l", "l", "l", "l", "h"]):
        return False
    x0, y0, x1, y1 = (f(p[i] for p in pts) for f, i in ((min, 0), (min, 1), (max, 0), (max, 1)))
    if x0 > 0.002 or y0 > 0.002 or x1 < 0.998 or y1 < 0.998:
        return False
    near = lambda v, a, b: min(abs(v - a), abs(v - b)) < 1e-3 * (b - a)                       # noqa: E731
    return all(near(x, x0, x1) and near(y, y0, y1) for x, y in pts)


def _limits(doc, pno, m, clips):
    """這一處圖片的所有限制（裁切路徑＋紙張範圍），去掉不影響的；圖片縮成一條線時回 None。"""
    inv = _invert(m)
    if inv is None:
        return None
    box = doc[pno].mediabox
    paper = (_hi._rect_path(box.x0, box.y0, box.x1, box.y1), False, (1.0, 0.0, 0.0, 1.0, 0.0, 0.0))
    out = []
    for path, evenodd, ctm in (*clips, paper):
        p = _to_image(path, _hi._mul(ctm, inv))
        if not _covers(p):
            out.append((p, evenodd))
    return out


def _mask(limits, w, h):
    """看得到的範圍：255 ＝ 看得到。照原本的路徑重畫一次，曲線、巢狀、奇偶規則都由 MuPDF 處理。"""
    from PIL import Image, ImageChops
    cmds = [f"{w} 0 0 {h} 0 0 cm"]
    for path, evenodd in limits:
        cmds += [" ".join(f"{x:.6f} {y:.6f}" for x, y in pts) + f" {op}" for op, *pts in path]
        cmds.append("W* n" if evenodd else "W n")
    cmds.append("0 g -1 -1 3 3 re f")
    with fitz.open() as tmp:
        page = tmp.new_page(width=w, height=h)
        x = tmp.get_new_xref()
        tmp.update_object(x, "<<>>")
        tmp.update_stream(x, "\n".join(cmds).encode())
        page.set_contents(x)
        pix = page.get_pixmap(colorspace=fitz.csGRAY, alpha=False)
        im = Image.frombytes("L", (pix.width, pix.height), pix.samples, "raw", "L", pix.stride)
    return ImageChops.invert(im)


def _visible(doc, walker, x, w, h):
    """整份檔案裡這張圖看得到的範圍（遮罩）；整張都看得到、或判斷不了時回 None。"""
    from PIL import ImageChops
    limits = []
    for pno, m, clips in walker.shown.get(x, ()):
        lim = _limits(doc, pno, m, clips)
        if lim is None:
            continue
        if not lim:
            return None
        limits.append(lim)
    if not limits:
        return None
    r = min(1.0, MASK_PX / max(w, h))
    size = max(1, round(w * r)), max(1, round(h * r))
    out = None
    for lim in limits:
        m = _mask(lim, *size)
        out = m if out is None else ImageChops.lighter(out, m)
    return out


def _grow(mask):
    """看得到的範圍往外擴一圈；255 ＝ 要保留。"""
    from PIL import ImageFilter
    r = max(2, round(max(mask.size) * KEEP_MARGIN))
    return mask.filter(ImageFilter.BoxBlur(r)).point(lambda v: 255 if v else 0)


def _picture(doc, x, size=None):
    from PIL import Image
    pix = fitz.Pixmap(doc, x)
    if pix.colorspace is None:                              # 1 位元的遮罩圖
        im = Image.frombytes("L", (pix.width, pix.height), pix.samples, "raw", "L", pix.stride).convert("RGB")
    else:
        if pix.n - pix.alpha != 3:
            pix = fitz.Pixmap(fitz.csRGB, pix)
        if pix.alpha:
            pix = fitz.Pixmap(pix, 0)
        im = Image.frombytes("RGB", (pix.width, pix.height), pix.samples, "raw", "RGB", pix.stride)
    return im.resize(size, Image.BOX) if size and size != im.size else im


def _has_content(im, hidden) -> bool:
    """`hidden`（255 ＝ 沒露出來）那一塊是不是有內容，而不是單一顏色。"""
    from PIL import Image, ImageChops, ImageStat
    total = hidden.histogram()[255]
    if not total:
        return False
    base = Image.new("RGB", im.size, tuple(int(v) for v in ImageStat.Stat(im, hidden).median))
    r, g, b = ImageChops.difference(im, base).split()
    diff = ImageChops.lighter(ImageChops.lighter(r, g), b)
    return sum(diff.histogram(hidden)[TOLERANCE + 1:]) > max(8, total * MIN_CONTENT)


def _candidates(doc):
    """[(xref, 寬, 高, 頁, 看得到的比例, 遮罩, 要保留的範圍, 縮小的圖)]"""
    w = _hi._Walker(doc)
    if not w.images:
        return
    w.walk()
    masks = _hi._masks(doc, w.images)
    full = set()                                            # 別處有整張露出來的同一張圖
    rows = []
    for x in sorted(w.shown):
        if x in masks:
            continue
        if any(box is None for _, box in w.placed[x]):      # 圖樣、註解裡的：一律當作整張看得到
            full.add(x)
            continue
        if _hi._box_reason(doc, w.placed[x], x):            # 整張都看不到：在「沒有顯示的圖片」列出
            continue
        width, height = _hi._size(doc, x)
        if width < 2 or height < 2 or width * height > MAX_PIXELS:
            continue
        try:
            mask = _visible(doc, w, x, width, height)
        except Exception:
            continue
        if mask is None:
            full.add(x)
        else:
            rows.append((x, width, height, mask))
    seen = {_hi._digest(doc, x) for x in full} if rows else set()
    for x, width, height, mask in rows:
        try:
            if _hi._digest(doc, x) in seen:
                continue
            keep = _grow(mask)
            hist = keep.histogram()
            if hist[0] < MIN_HIDDEN * sum(hist):
                continue
            from PIL import ImageChops
            im = _picture(doc, x, mask.size)
            if not _has_content(im, ImageChops.invert(keep)):
                continue
        except Exception:
            continue
        pages = sorted({p for p, _, _ in w.shown[x]})
        shown = sum(i * n for i, n in enumerate(mask.histogram())) / 255 / (mask.size[0] * mask.size[1])
        yield x, width, height, pages, shown, mask, keep, im


def _thumb(im, mask) -> str:
    """整張圖的縮圖，沒露出來的部分蓋上紅色（data URL）。"""
    from PIL import Image
    r = min(1.0, THUMB_PX / max(im.size))
    size = max(1, round(im.width * r)), max(1, round(im.height * r))
    im, mask = im.resize(size, Image.LANCZOS), mask.resize(size)
    out = Image.composite(im, Image.blend(im, Image.new("RGB", size, (220, 38, 38)), 0.35), mask)
    buf = io.BytesIO()
    out.save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def scan(doc, with_thumbs=True) -> list[dict]:
    """[{xref, pages(從 1 起), width, height, visible(看得到的百分比), thumb}]"""
    out = []
    for x, w, h, pages, shown, mask, _keep, im in _candidates(doc):
        row = {"xref": x, "pages": [p + 1 for p in pages], "width": w, "height": h,
               "visible": max(0, min(99, round(shown * 100)))}
        if with_thumbs and len(out) < MAX_THUMBS:
            row["thumb"] = _thumb(im, mask)
        out.append(row)
    return out


_DEVICE = {1: "/DeviceGray", 3: "/DeviceRGB", 4: "/DeviceCMYK"}


def _components(doc, x):
    """圖片的色彩空間可以原樣留著的話，回它有幾個色版；不行（索引色、特別色…）回 0。"""
    cs = doc.xref_get_key(x, "ColorSpace")
    text = cs[1]
    if cs[0] == "xref":
        text = doc.xref_object(int(text.split()[0]), compressed=True)
    text = text.replace(" ", "")
    for name, n in (("/DeviceGray", 1), ("/DeviceRGB", 3), ("/DeviceCMYK", 4), ("[/CalGray", 1), ("[/CalRGB", 3)):
        if text.startswith(name):
            return n
    if text.startswith("[/ICCBased"):
        ref = _hi._REF.search(cs[1] if cs[0] != "xref" else doc.xref_object(int(cs[1].split()[0]), compressed=True))
        n = doc.xref_get_key(int(ref.group(1)), "N")[1] if ref else ""
        return int(n) if n in ("1", "3", "4") else 0
    return 0


def _write(doc, x, data, bits=8, space=None):
    doc.xref_set_key(x, "DecodeParms", "null")
    if bits != 1:                                           # 資料已經照 Decode 換算過
        doc.xref_set_key(x, "Decode", "null")
    if space:
        doc.xref_set_key(x, "ColorSpace", space)
    doc.xref_set_key(x, "BitsPerComponent", str(bits))
    doc.xref_set_key(x, "Filter", "null")
    doc.update_stream(x, data, compress=True)


def _write_image(doc, x, im, space=None) -> None:
    """寫回 8 位元的圖。JPEG2000 的圖存回無損的 JPEG2000：換成別的編碼時畫素相同，但有些檢視器
    縮放的方式不同，看得到的部分會有細微差別。"""
    from PIL import features
    if "JPX" in doc.xref_get_key(x, "Filter")[1] and features.check("jpg_2000"):
        import io
        buf = io.BytesIO()
        im.save(buf, "JPEG2000", irreversible=False, no_jp2=True)
        doc.xref_set_key(x, "Decode", "null")
        doc.xref_set_key(x, "DecodeParms", "null")
        doc.xref_set_key(x, "ColorSpace", space or _DEVICE[len(im.getbands())]
                         if space or doc.xref_get_key(x, "ColorSpace")[0] == "null"
                         else doc.xref_get_key(x, "ColorSpace")[1])
        doc.update_stream(x, buf.getvalue(), compress=False)
        doc.xref_set_key(x, "Filter", "/JPXDecode")
        return
    _write(doc, x, im.tobytes(), 8, space)


def _blank_bits(doc, x, keep, is_mask) -> None:
    """1 位元的圖：直接在原本的位元上清，色彩與 Decode 都不動（換成 8 位元的話，放大時畫面會變）。"""
    from PIL import Image
    w, h = _hi._size(doc, x)
    data = doc.xref_stream(x) or b""
    if len(data) < (w + 7) // 8 * h:
        raise ValueError("unexpected image data")
    im = Image.frombytes("1", (w, h), data[:(w + 7) // 8 * h])
    decode = [float(v) for v in doc.xref_get_key(x, "Decode")[1].strip("[] ").split()] \
        if doc.xref_get_key(x, "Decode")[0] == "array" else [0.0, 1.0]
    if is_mask:                                             # 遮罩圖：清掉的部分不上色
        fill = 255 if decode[0] < 0.5 else 0
    else:
        fill = 255 if im.histogram()[255] * 2 >= w * h else 0
    im = Image.composite(im, Image.new("1", im.size, fill), keep.resize(im.size, Image.NEAREST).convert("1"))
    _write(doc, x, im.tobytes(), 1)


def _blank(doc, x, mask, keep) -> None:
    """把 `keep` 以外的畫素換成單一顏色；尺寸、位置、看得到的畫素都不變。
    顏色取自看得到的範圍外緣：縮小顯示時邊緣會混到旁邊的畫素，顏色相近才看不出來。"""
    from PIL import Image, ImageChops, ImageStat
    is_mask = doc.xref_get_key(x, "ImageMask")[1] == "true"
    if is_mask or doc.xref_get_key(x, "BitsPerComponent")[1] == "1":
        _blank_bits(doc, x, keep, is_mask)
        return
    if doc.xref_get_key(x, "SMaskInData")[1] in ("1", "2"):   # 透明度藏在圖片資料裡：寫回會遺失，不動它
        raise ValueError("embedded alpha")
    pix = fitz.Pixmap(doc, x)
    if pix.alpha:
        pix = fitz.Pixmap(pix, 0)
    n, space = _components(doc, x), None
    if pix.n != n:
        if pix.colorspace is None or pix.n != 3:
            pix = fitz.Pixmap(fitz.csRGB, pix)
        space = _DEVICE[3]
    mode = {1: "L", 3: "RGB", 4: "CMYK"}[pix.n]
    im = Image.frombytes(mode, (pix.width, pix.height), pix.samples, "raw", mode, pix.stride)
    fill = tuple(round(v) for v in ImageStat.Stat(im.resize(keep.size), ImageChops.subtract(keep, mask)).mean)
    im = Image.composite(im, Image.new(mode, im.size, fill if len(fill) > 1 else fill[0]),
                         keep.resize(im.size, Image.NEAREST))
    _write_image(doc, x, im, space)
    if doc.xref_get_key(x, "Mask")[0] == "array":           # 指定透明色的圖：清掉的部分維持不透明即可
        return
    t, v = doc.xref_get_key(x, "SMask")
    s = int(v.split()[0]) if t == "xref" else 0             # 透明度的形狀也會透露內容
    if s and sum(doc.xref_get_key(i, "SMask")[1] == v for i in range(1, doc.xref_length())) == 1:
        sp = fitz.Pixmap(doc, s)
        if sp.n == 1:
            a = Image.frombytes("L", (sp.width, sp.height), sp.samples, "raw", "L", sp.stride)
            a = Image.composite(a, Image.new("L", a.size, 0), keep.resize(a.size, Image.NEAREST))
            _write_image(doc, s, a)


def remove(doc) -> tuple[int, list[int]]:
    """清掉沒露出來的部分，回 (處理了幾張, 沒清乾淨的圖在哪幾頁)。
    要接著用 `garbage=4` 完整存檔，舊內容才會從檔案消失。"""
    done, failed = 0, set()
    for x, _w, _h, pages, _shown, mask, keep, _im in list(_candidates(doc)):
        try:
            _blank(doc, x, mask, keep)
            done += 1
        except Exception:                                   # 這張清不掉：其他的照清
            failed |= {p + 1 for p in pages}
    return done, sorted(failed)
