"""整頁壓平：每一頁畫成一張圖，重新組成新的 PDF。

新檔只有每頁一張圖，沒有原檔的物件（文字、圖片、註解、連結、書籤、中繼資料都不帶過去），
所以文字不能選取、搜尋；檔案也會比較大。
"""
from __future__ import annotations

from pathlib import Path

import fitz

DEFAULT_DPI = 200
MIN_DPI, MAX_DPI = 100, 300
#: 單頁最多幾個像素；超大圖紙會自動降低解析度
MAX_PIXELS = 40_000_000
JPEG_QUALITY = 90


def clamp_dpi(v) -> int:
    try:
        n = int(float(v))
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_DPI
    return max(MIN_DPI, min(MAX_DPI, n))


def flatten(src: Path, dst: Path, dpi: int = DEFAULT_DPI) -> int:
    """`src` 每一頁壓成一張圖存到 `dst`（可以是同一個檔）；回頁數。頁面大小與方向跟畫面看到的一樣。"""
    zoom = clamp_dpi(dpi) / 72.0
    with fitz.open(str(src)) as doc, fitz.open() as out:
        for page in doc:
            w, h = page.rect.width, page.rect.height
            z = min(zoom, (MAX_PIXELS / max(1.0, w * h)) ** 0.5)
            pix = page.get_pixmap(matrix=fitz.Matrix(z, z), alpha=False, annots=True)
            new = out.new_page(width=w, height=h)
            new.insert_image(new.rect, stream=pix.tobytes("jpeg", jpg_quality=JPEG_QUALITY),
                             keep_proportion=False)
        n = out.page_count
        data = out.tobytes(garbage=4, deflate=True)
    Path(dst).write_bytes(data)
    return n
