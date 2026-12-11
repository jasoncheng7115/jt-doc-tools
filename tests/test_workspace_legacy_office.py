"""工作區收舊版 Office（.doc / .xls / .ppt，v1.17.65；使用者 2026-12-11 要辦公文件編輯器開舊格式）。

認格式一律看內容：微軟複合文件（CFB）最上層的串流名字 —— `WordDocument` / `Workbook`（或 Excel 95 的
`Book`）/ `PowerPoint Document`。其他複合文件（有密碼的 .docx 外殼、MSI、Outlook .msg …）不收；
壞掉或惡意的檔案（截斷、鏈結繞圈）只會被拒絕，不會卡住或吃光記憶體。
"""
from __future__ import annotations

import shutil
import struct
import subprocess

import pytest

from app.core import cfb, workspace as ws

_END, _FREE, _FATSECT = 0xFFFFFFFE, 0xFFFFFFFF, 0xFFFFFFFD


def _cfb(*names: str, dir_loop: bool = False) -> bytes:
    """最小的複合文件：512 位元組區塊，第 0 塊是 FAT、第 1 塊是目錄（根＋最上層的串流）。"""
    hdr = bytearray(512)
    hdr[:8] = cfb.MAGIC
    struct.pack_into("<HH", hdr, 0x18, 0x3E, 3)
    hdr[0x1C:0x1E] = b"\xfe\xff"
    struct.pack_into("<HH", hdr, 0x1E, 9, 6)
    struct.pack_into("<I", hdr, 0x2C, 1)                  # FAT 區塊數
    struct.pack_into("<I", hdr, 0x30, 1)                  # 目錄從第 1 塊開始
    struct.pack_into("<I", hdr, 0x38, 4096)
    struct.pack_into("<IIII", hdr, 0x3C, _END, 0, _END, 0)
    difat = [0] + [_FREE] * 108
    struct.pack_into("<109I", hdr, 0x4C, *difat)
    fat = [_FATSECT, 1 if dir_loop else _END] + [_FREE] * 126
    fat_blk = struct.pack("<128I", *fat)

    def entry(name: str, typ: int, left=_FREE, right=_FREE, child=_FREE) -> bytes:
        e = bytearray(128)
        raw = name.encode("utf-16-le")
        e[:len(raw)] = raw
        struct.pack_into("<HBB", e, 64, len(raw) + 2, typ, 1)
        struct.pack_into("<III", e, 68, left, right, child)
        struct.pack_into("<I", e, 116, _END)
        return bytes(e)

    entries = [entry("Root Entry", 5, child=1 if names else _FREE)]
    for i, n in enumerate(names, start=1):
        entries.append(entry(n, 2, right=(i + 1) if i < len(names) else _FREE))   # 兄弟串成一條
    dir_blk = b"".join(entries).ljust(512, b"\x00")
    return bytes(hdr) + fat_blk + dir_blk


@pytest.mark.parametrize("names, expect", [
    (("WordDocument", "1Table"), (".doc", "application/msword")),
    (("Workbook",), (".xls", "application/vnd.ms-excel")),
    (("Book",), (".xls", "application/vnd.ms-excel")),
    (("PowerPoint Document", "Current User"), (".ppt", "application/vnd.ms-powerpoint")),
    (("worddocument",), (".doc", "application/msword")),          # 名字不分大小寫（規格）
])
def test_legacy_formats_are_recognised_by_content(names, expect):
    ext, mime = expect
    data = _cfb(*names)
    assert cfb.detect(data) == (mime, ext)
    assert ws.detect_kind(data, "whatever.bin") == (mime, ext), "看內容，不看檔名"


@pytest.mark.parametrize("names", [
    ("EncryptionInfo", "EncryptedPackage"),      # 有密碼的 .docx 外殼：網頁 Office 開不了
    ("__properties_version1.0",),                # Outlook .msg 之類
    ("SummaryInformation",),
    (),
])
def test_other_compound_files_are_refused(names):
    assert cfb.detect(_cfb(*names)) is None
    assert ws.detect_kind(_cfb(*names), "x.doc") is None, "副檔名寫 .doc 也不收"


def test_corrupt_files_are_refused_quickly():
    good = _cfb("WordDocument")
    assert cfb.detect(good[:600]) is None                          # 截斷
    assert cfb.detect(cfb.MAGIC + b"\x00" * 600) is None           # 只有魔術位元組
    import time
    t0 = time.monotonic()
    assert cfb.detect(_cfb("WordDocument", dir_loop=True)) is None               # 目錄鏈繞圈
    assert time.monotonic() - t0 < 0.5, "繞圈的鏈要馬上停（原本會一直讀到上限，吃掉大量記憶體）"
    bad = bytearray(good)
    struct.pack_into("<H", bad, 0x1E, 30)                          # 區塊大小亂寫
    assert cfb.detect(bytes(bad)) is None


def test_workspace_lists_and_accepts_legacy_office(tmp_path):
    groups = dict(ws.accepted_type_groups())
    assert {".doc", ".xls", ".ppt"} <= set(groups["辦公文件"])
    from app.core import office_editor as oe
    assert {".doc", ".xls", ".ppt"} <= set(oe.EDIT_EXTS)


@pytest.mark.skipif(not shutil.which("soffice"), reason="沒有 OxOffice / LibreOffice")
def test_real_files_made_by_the_office_engine(tmp_path):
    """真的用 Office 引擎轉出來的 .doc / .xls 也要認得（不是只認自己湊的測試檔）。"""
    import docx
    import openpyxl
    d = docx.Document()
    d.add_paragraph("legacy")
    d.save(tmp_path / "a.docx")
    wb = openpyxl.Workbook()
    wb.active["A1"] = "x"
    wb.save(tmp_path / "b.xlsx")
    for src, fmt in (("a.docx", "doc"), ("b.xlsx", "xls")):
        subprocess.run(["soffice", "--headless", "--convert-to", fmt, "--outdir", str(tmp_path), str(tmp_path / src)],
                       capture_output=True, timeout=180)
    assert ws.detect_kind((tmp_path / "a.doc").read_bytes(), "a.doc") == ("application/msword", ".doc")
    assert ws.detect_kind((tmp_path / "b.xls").read_bytes(), "b.xls") == ("application/vnd.ms-excel", ".xls")
