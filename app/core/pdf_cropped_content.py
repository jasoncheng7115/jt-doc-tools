"""找出 PDF 裡「裁切框外的內容」，並可清除。**只 import `fitz` 與標準函式庫**（隔離子行程會載入）。

頁面可以設一個比實際紙張小的裁切框（CropBox），看圖軟體只顯示框內；框外的內容還在檔案裡，
把裁切框改回來就看得到。這裡逐頁列出框外有幾處文字、幾張圖片、幾個線條或色塊。

- 文字：整個字都在框外才算；壓在框線上的字不算，也不清除。
- 圖片：露出框外，而且框外那一塊不是單一顏色。清除時只清掉框外的畫素。
- 線條與色塊：整個在框外才算。跨過框線的（例如整頁底色、表格線）不列出，也不清除；
  零厚度的填色細線也不列出。
"""
from __future__ import annotations

import base64
import contextlib

import fitz

#: 裁切框比頁面小不到這個（pt）就當作沒有裁切
MIN_CROP_PT = 1.0
#: 框外的顏色差距（0～255）小於這個就當作單一顏色
FLAT_TOLERANCE = 24
THUMB_PX = 260
MAX_THUMBS = 40
MAX_TEXT = 80
#: 清除時離框線留一點距離，不動到框線上的畫素。圖片要留得比一個畫素寬
LINE_EDGE_PT = 0.5
IMAGE_EDGE_PT = 2.5
#: 掃描時圖片露出框外要超過這個才算（要比清除時留的距離加一個畫素大）
IMAGE_REPORT_PT = 6.0
#: 填色的細線窄於這個（pt）不列出
HAIRLINE_PT = 1.1
#: 線條會畫到紙張外（例如裁切標記），清除範圍往外多延伸這麼多
BEYOND_PT = 1000.0
#: 跨過框線的圖，一個畫素比這個（pt）大就先放大再清，不然會連框內一起清掉
MAX_PIXEL_PT = 2.0


class _Uncropped:
    """暫時把頁面打開到整張紙、轉正；離開時還原原本的裁切框與旋轉。"""

    def __init__(self, page):
        self.page, self.doc = page, page.parent
        self.media, self.rotation = page.mediabox, page.rotation
        crop = page.cropbox
        #: 裁切框，換算成整張紙左上角為原點的座標
        self.crop = fitz.Rect(crop.x0 - self.media.x0, crop.y0, crop.x1 - self.media.x0, crop.y1)

    def __enter__(self):
        self.raw = {k: self.doc.xref_get_key(self.page.xref, k) for k in ("CropBox", "Rotate")}
        self.page.set_rotation(0)
        m = self.media                      # `set_cropbox()` 在原點不是 (0,0) 的頁面會拒絕，直接寫
        self.doc.xref_set_key(self.page.xref, "CropBox", f"[{m.x0:g} {m.y0:g} {m.x1:g} {m.y1:g}]")
        return self

    def __exit__(self, *exc):
        self.page.set_rotation(self.rotation)
        for k, (t, v) in self.raw.items():
            self.doc.xref_set_key(self.page.xref, k, "null" if t == "null" else v)


def is_cropped(page) -> bool:
    m, c = page.mediabox, page.cropbox
    return m.width - c.width > MIN_CROP_PT or m.height - c.height > MIN_CROP_PT


def _outside(box, crop) -> bool:
    return box[2] <= crop.x0 or box[0] >= crop.x1 or box[3] <= crop.y0 or box[1] >= crop.y1


def _strips(full, crop, gap=0.0):
    """框外的四條（角落重疊，整個在角落的線條才會被其中一條完全蓋住）。"""
    rows = (fitz.Rect(full.x0, full.y0, crop.x0 - gap, full.y1), fitz.Rect(crop.x1 + gap, full.y0, full.x1, full.y1),
            fitz.Rect(full.x0, full.y0, full.x1, crop.y0 - gap), fitz.Rect(full.x0, crop.y1 + gap, full.x1, full.y1))
    return [r for r in rows if r.x1 - r.x0 > 0.01 and r.y1 - r.y0 > 0.01]


def _text_runs(page, crop):
    """整個字都在框外的文字：[(文字, 要清除的範圍)]，同一行相鄰的字併成一段。"""
    out = []
    flags = fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_IMAGES
    for block in page.get_text("rawdict", flags=flags).get("blocks", []):
        for line in block.get("lines", []):
            run, box = "", None
            for ch in [c for s in line["spans"] for c in s["chars"]] + [None]:
                if ch is not None and _outside(ch["bbox"], crop):
                    b = fitz.Rect(ch["bbox"])
                    dx, dy = b.width * 0.1, b.height * 0.1      # 往內縮一點，不碰到相鄰的字
                    b = fitz.Rect(b.x0 + dx, b.y0 + dy, b.x1 - dx, b.y1 - dy)
                    run, box = run + ch["c"], b if box is None else box | b
                    continue
                if run.strip():
                    out.append((run.strip(), box))
                run, box = "", None
    return out


def _is_flat(page, box) -> bool:
    """這一塊畫出來是不是單一顏色。"""
    box = fitz.Rect(box) & page.rect
    if box.is_empty or box.width < 1 or box.height < 1:
        return True
    zoom = min(1.0, 400 / max(box.width, box.height))
    pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), clip=box, colorspace=fitz.csGRAY, alpha=False, annots=False)
    s = pix.samples
    return not s or max(s) - min(s) < FLAT_TOLERANCE


def _measure(u: _Uncropped) -> dict:
    page, crop = u.page, u.crop
    images = drawings = 0
    text_beyond = False                        # 沒有文字超出框線就不必逐字讀
    strips = _strips(page.rect, crop, IMAGE_REPORT_PT)
    for kind, box, *_ in page.get_bboxlog():
        if "text" in kind:
            text_beyond = text_beyond or not crop.contains(fitz.Rect(box))
            continue
        if "image" in kind or "imgmask" in kind:
            parts = [fitz.Rect(box) & s for s in strips]
            images += any(not _is_flat(page, p) for p in parts if not p.is_empty)
        elif _outside(box, crop) and not _outside(box, page.rect):
            # 零厚度的填色細線（頁首線、裁切標記）清不掉，也不帶內容，不算
            drawings += kind != "fill-path" or min(box[2] - box[0], box[3] - box[1]) >= HAIRLINE_PT
    runs = [t for t, _ in _text_runs(page, crop)] if text_beyond else []
    return {"texts": len(runs), "text": " ".join(runs)[:MAX_TEXT], "images": images, "drawings": drawings}


def _thumb(u: _Uncropped) -> str:
    """整張紙的縮圖，紅框是平常看得到的範圍（data URL）。"""
    try:
        page = u.page
        page.set_rotation(u.rotation)
        frame = u.crop * page.rotation_matrix
        frame.normalize()
        zoom = THUMB_PX / max(page.rect.width, page.rect.height)
        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), colorspace=fitz.csRGB, alpha=False)
        x0, y0, x1, y1 = (round(v * zoom) for v in frame)
        x0, y0 = max(0, x0 - 1), max(0, y0 - 1)
        x1, y1 = min(pix.width, x1 + 1), min(pix.height, y1 + 1)
        for r in ((x0, y0, x1, y0 + 2), (x0, y1 - 2, x1, y1), (x0, y0, x0 + 2, y1), (x1 - 2, y0, x1, y1)):
            pix.set_rect(fitz.IRect(*r), (220, 38, 38))
        return "data:image/png;base64," + base64.b64encode(pix.tobytes("png")).decode()
    except Exception:
        return ""


def scan(doc, with_thumbs=True) -> list[dict]:
    """[{page(從 1 起), texts, text, images, drawings, crop, media, thumb}]；沒有框外內容的頁不列。"""
    out = []
    for pno in range(doc.page_count):
        try:
            page = doc[pno]
            if not is_cropped(page):
                continue
            with _Uncropped(page) as u:
                row = _measure(u)
                if not (row["texts"] or row["images"] or row["drawings"]):
                    continue
                row = {"page": pno + 1, **row,
                       "crop": [round(u.crop.width, 1), round(u.crop.height, 1)],
                       "media": [round(u.media.width, 1), round(u.media.height, 1)]}
                if with_thumbs and len(out) < MAX_THUMBS:
                    row["thumb"] = _thumb(u)
                out.append(row)
        except Exception:
            continue
    return out


def _prepare_images(u: _Uncropped) -> None:
    """跨過框線的圖先換成清得了的樣子：畫素很粗的（例如 1x1 拉成整頁底色）放大成細畫素，
    特別色之類 MuPDF 不能改畫素的色彩空間轉成 RGB。畫面不變。"""
    import io
    import math

    from PIL import Image
    page, doc, done = u.page, u.doc, set()
    special = {i[0] for i in page.get_images(full=True) if i[5] in ("Separation", "DeviceN", "Lab")}
    for info in page.get_image_info(xrefs=True):
        x, (a, b, c, d, _e, _f) = info["xref"], info["transform"]
        w, h = info["width"], info["height"]
        if not x or x in done or not w or not h or _outside(info["bbox"], u.crop) or u.crop.contains(info["bbox"]):
            continue
        kx, ky = (math.ceil(size / n / MAX_PIXEL_PT) for size, n in ((math.hypot(a, b), w), (math.hypot(c, d), h)))
        if (max(kx, ky) <= 1 and x not in special) or doc.xref_get_key(x, "ImageMask")[1] == "true" or w * kx * h * ky > 20_000_000:
            continue
        done.add(x)
        pix = fitz.Pixmap(doc, x)
        if pix.colorspace is None or pix.colorspace.n != 3 or pix.alpha:
            pix = fitz.Pixmap(fitz.csRGB, pix)
        im = Image.open(io.BytesIO(pix.tobytes("png"))).convert("RGB")
        size = (w * max(kx, 1), h * max(ky, 1))
        im = im.resize(size, Image.NEAREST)
        t, v = doc.xref_get_key(x, "SMask")
        if t == "xref":
            m = fitz.Pixmap(doc, int(v.split()[0]))
            im.putalpha(Image.frombytes("L", (m.width, m.height), m.samples, "raw", "L", m.stride).resize(size))
        buf = io.BytesIO()
        im.save(buf, "PNG")
        page.replace_image(x, stream=buf.getvalue())


def _redact(page, boxes, images=fitz.PDF_REDACT_IMAGE_NONE, graphics=fitz.PDF_REDACT_LINE_ART_NONE,
            text=fitz.PDF_REDACT_TEXT_NONE) -> None:
    for b in boxes:
        page.add_redact_annot(b, fill=False)
    if boxes:
        page.apply_redactions(images=images, graphics=graphics, text=text)


def _clean_page(page) -> None:
    with _Uncropped(page) as u:
        full = page.rect + (-BEYOND_PT, -BEYOND_PT, BEYOND_PT, BEYOND_PT)
        try:
            _redact(page, _strips(full, u.crop, LINE_EDGE_PT),
                    graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED)
            _redact(page, [b for _, b in _text_runs(page, u.crop)], text=fitz.PDF_REDACT_TEXT_REMOVE)
            _prepare_images(u)
            _redact(page, _strips(full, u.crop, IMAGE_EDGE_PT), images=fitz.PDF_REDACT_IMAGE_PIXELS)
        finally:                               # 中途失敗時，不可以把清除用的標記留在頁面上
            for a in list(page.annots(types=[fitz.PDF_ANNOT_REDACT])):
                page.delete_annot(a)


@contextlib.contextmanager
def keep_redact_marks(doc, pno: int):
    """檔案裡原本就有、還沒套用的密文標記先換成別的類型，免得被一起套用；結束後（含失敗）換回來。"""
    page = doc[pno]
    kept = [a.xref for a in page.annots(types=[fitz.PDF_ANNOT_REDACT])]
    for x in kept:
        doc.xref_set_key(x, "Subtype", "/Square")
    try:
        yield doc.reload_page(page) if kept else page
    finally:
        for x in kept:
            doc.xref_set_key(x, "Subtype", "/Redact")


def remove(doc) -> tuple[int, list[int]]:
    """清掉裁切框外的內容，回 (清了幾頁, 沒清乾淨的頁碼)。裁切框本身不變，看得到的畫面不變；
    要接著用 `garbage=4` 完整存檔，換下來的舊內容才會真的從檔案消失。"""
    done, failed = 0, []
    for pno in [r["page"] - 1 for r in scan(doc, with_thumbs=False)]:
        with keep_redact_marks(doc, pno) as page:
            try:
                _clean_page(page)
                done += 1
            except Exception:
                failed.append(pno + 1)
    return done, failed
