"""哪些工具頁收得了「從工作區帶過去的檔案」（`?from_ws=<file_id>`），各收哪些副檔名。

「我的工作區」每個檔案的「交給工具」選單用這份（v1.17.70，使用者 2026-12-13：按下後列出本站能用的工具，
選了就把檔案帶到那個工具頁）。接收 `?from_ws=` 的有三種：共用上傳元件（`static/js/file_upload.js` 的
`FileUpload`）、自己寫上傳框但掛了「從工作區載入」按鈕的（`workspace_picker.attachWorkspaceLoadButton`，
v1.17.71 起也接收；使用者：圖片轉 PDF 不在清單上），以及自己處理 `from_ws` 的辦公文件編輯器。

`?from_ws=` 可以帶好幾個（逗號分隔，v1.17.71「批次交給工具」）：只有收多個檔的上傳框（`MULTI`）才列在批次選單。

格式照各工具頁**接收檔案的那個上傳框的 `accept`**（`tests/test_tool_inputs.py` 實際渲染工具頁比對，改了上傳框沒改這裡就紅）。
`application/pdf` 換成 `.pdf`、`image/*` 換成工作區存得下的圖片副檔名。工具頁收到檔案時還會再照自己的
`accept` 檢查一次（`FileUpload._acceptsFile`），這裡只是讓選單不列出收不了的工具。

**權限、設定完整度、介面語言**不在這裡判斷：選單用側欄同一套（`main._nav_tool_groups_visible`）過濾，
反灰的工具不列。
"""
from __future__ import annotations

_PDF = (".pdf",)
_OFFICE = (".doc", ".docx", ".odt", ".xls", ".xlsx", ".ods", ".ppt", ".pptx", ".odp")
_IMG = (".png", ".jpg", ".jpeg", ".tif", ".tiff")

TOOL_INPUTS: dict[str, tuple[str, ...]] = {
    "doc-deident": _PDF + _OFFICE + (".rtf", ".txt", ".csv"),
    "doc-diff": _PDF + _OFFICE,
    "doc-straighten": _PDF + _IMG + (".bmp", ".webp", ".heic", ".heif") + _OFFICE,
    "doc-translate": _OFFICE,
    "meeting-summary": (".vtt", ".srt", ".json", ".txt", ".md", ".docx", ".odt"),
    "office-convert": (".csv", ".dbf", ".dif", ".doc", ".docm", ".docx", ".dot", ".dotx", ".epub", ".fodp",
                       ".fods", ".fodt", ".htm", ".html", ".odp", ".ods", ".odt", ".otp", ".ots", ".ott", ".pot",
                       ".potx", ".pps", ".ppsx", ".ppt", ".pptm", ".pptx", ".rtf", ".slk", ".sxc", ".sxi", ".sxw",
                       ".txt", ".xls", ".xlsm", ".xlsx", ".xlt", ".xltx"),
    "office-to-pdf": _PDF + _OFFICE + (".rtf", ".csv", ".txt"),
    "official-doc": _PDF + (".docx", ".doc", ".odt", ".rtf", ".txt", ".md"),
    "pdf-annotations": _PDF,
    "pdf-annotations-flatten": _PDF,
    "pdf-annotations-strip": _PDF,
    "pdf-attachments": _PDF,
    "pdf-bookmark": _PDF + _OFFICE,
    "pdf-border": _PDF + _OFFICE,
    "pdf-compress": _PDF,
    "pdf-decrypt": _PDF,
    "pdf-editor": _PDF,
    "pdf-encrypt": _PDF,
    "pdf-extract-images": _PDF,
    "pdf-extract-text": _PDF,
    "pdf-fill": _PDF + _OFFICE + (".rtf", ".txt", ".csv"),
    "pdf-hidden-scan": _PDF,
    "pdf-merge": _PDF,
    "pdf-metadata": _PDF,
    "pdf-nup": _PDF + _OFFICE,
    "pdf-ocr": _PDF + _IMG + (".bmp", ".webp"),
    "pdf-page-size": _PDF + _OFFICE,
    "pdf-pageno": _PDF,
    "pdf-pages": _PDF,
    "pdf-rotate": _PDF,
    "pdf-seam-stamp": _PDF + _OFFICE,
    "pdf-split": _PDF,
    "pdf-stamp": _PDF,
    "pdf-to-image": _PDF + _OFFICE + (".rtf", ".txt", ".csv"),
    "pdf-to-markdown": _PDF,
    "pdf-to-office": _PDF,
    "pdf-to-slides": _PDF,
    "pdf-watermark": _PDF,
    "pdf-wordcount": _PDF + (".txt", ".md", ".csv", ".log", ".rtf", ".html", ".htm", ".xml", ".json") + _OFFICE,
    "submission-check": _PDF + (".docx", ".doc") + _IMG,
    # 自己寫上傳框、掛「從工作區載入」按鈕的（v1.17.71）
    "einvoice-scan": _IMG + _PDF,
    "image-to-pdf": _IMG,
    "scan-merge": _PDF + _IMG,
    "text-deident": (".txt", ".md", ".docx", ".doc", ".odt", ".ods", ".odp", ".rtf", ".pdf"),
    "text-list": (".txt", ".csv", ".tsv", ".md", ".markdown", ".log", ".json", ".yaml", ".yml", ".ini", ".conf",
                  ".xlsx", ".ods", ".docx", ".odt", ".pdf"),
    "transit-proof": _PDF,
    "translate-doc": (".pdf", ".docx", ".odt", ".ods", ".odp", ".txt", ".md"),
}

#: 接收檔案的上傳框收得了好幾個檔（`<input multiple>`）—— 只有這些列在「批次交給工具」。
MULTI: frozenset[str] = frozenset({
    "business-card-reader", "doc-straighten", "einvoice-scan", "image-to-pdf", "office-convert", "office-to-pdf",
    "pdf-bookmark", "pdf-decrypt", "pdf-encrypt", "pdf-merge", "pdf-nup", "pdf-pageno", "pdf-split", "pdf-stamp",
    "pdf-watermark", "pdf-wordcount", "scan-merge", "submission-check", "transit-proof",
})


def _dynamic() -> dict[str, tuple[str, ...]]:
    """格式由程式常數或主機環境決定的幾支（辦公文件編輯器、會議錄音、名片辨識）。"""
    from . import audio_formats, office_editor
    from ..tools.business_card_reader import pipeline as _bc
    return {
        "office-editor": tuple(office_editor.EDIT_EXTS),
        "meeting-transcribe": tuple(audio_formats.AUDIO_EXTS),
        # 名片辨識收的格式看主機裝了什麼（HEIC 要另外的解碼器）
        "business-card-reader": tuple(sorted(set(_bc.accepted_exts()) | set(_IMG) | {".pdf"})),
    }


def accepts(tool_id: str, ext: str) -> bool:
    ext = (ext or "").lower()
    exts = TOOL_INPUTS.get(tool_id) or _dynamic().get(tool_id) or ()
    return bool(ext) and ext in exts


def all_tools() -> dict[str, tuple[str, ...]]:
    return {**TOOL_INPUTS, **_dynamic()}
