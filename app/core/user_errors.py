"""給使用者看的錯誤訊息：第三方套件的英文例外換成看得懂的句子，暫存檔的完整路徑只留檔名。

畫面上的作業失敗原因是任意例外的 `str(e)`。PyMuPDF 打不開檔案時長這樣：

    Failed to open file '/var/lib/…/temp/split_1a2b_in.pdf'.

使用者看不懂，還把伺服器的目錄結構給了出去（而且一整串沒有斷點，把版面撐破）。
"""
from __future__ import annotations

import re

from ..config import settings

#: 檔案本身打不開（毀損、空的、副檔名改過）。`main.py` 的 400 與背景作業的失敗原因用同一句。
BROKEN_FILE_MESSAGE = "檔案打不開：可能已毀損、內容不完整，或副檔名與實際格式不符。請確認來源檔可以正常開啟後再上傳一次。"

#: 圖片解不開。不要把 Pillow 的原文（`cannot identify image file <_io.BytesIO object at 0x…>`）給使用者看。
BROKEN_IMAGE_MESSAGE = "圖片打不開：可能已毀損，或副檔名與實際格式不符"

_BROKEN = re.compile(r"Failed to open (?:file|stream)|cannot open (?:broken|empty) (?:document|file)", re.I)


def strip_temp_paths(text: str) -> str:
    """把暫存目錄底下的完整路徑換成檔名；其他路徑（設定頁會刻意寫出來的）不動。"""
    base = re.escape(str(settings.temp_dir)) + r"[\\/]"
    return re.sub(base + r"(?:[^\s'\"\\/]+[\\/])*", "", text)


def friendly(text) -> str:
    """作業失敗原因：檔案打不開的那幾種換成固定的一句，其餘只拿掉暫存路徑。"""
    s = str(text or "")
    return BROKEN_FILE_MESSAGE if _BROKEN.search(s) else strip_temp_paths(s)
