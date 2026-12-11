"""微軟複合文件（Compound File Binary，舊版 Office 的 .doc / .xls / .ppt 外殼）的最小讀法。

只做一件事：**讀出最上層有哪些串流 / 儲存區的名字**，用來判斷這是 Word、Excel 還是 PowerPoint
（工作區認格式一律看內容、不看副檔名，見 `workspace.detect_kind`）。不讀串流內容、不解巨集。

為什麼自己寫：只要目錄，幾十行就夠，不必為此多一個相依套件。所有位移與長度都先跟檔案大小比，
鏈結（FAT、目錄、兄弟樹）都有次數上限 —— 壞掉或惡意的檔案只會讓這裡回 None，不會無窮迴圈或吃光記憶體。
"""
from __future__ import annotations

import struct
from typing import Optional

MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_FREE, _END = 0xFFFFFFFF, 0xFFFFFFFE
_MAX_SECTORS = 1 << 20          # 鏈結長度上限（512 MB 的 512 位元組區塊）
_MAX_ENTRIES = 1 << 16          # 目錄項目上限


def top_level_names(data: bytes) -> Optional[set[str]]:
    """回最上層（根儲存區底下）的名字（小寫）；不是合法的複合文件回 None。"""
    try:
        return _top_level_names(data)
    except (struct.error, IndexError, ValueError):
        return None


def _top_level_names(data: bytes) -> Optional[set[str]]:
    if len(data) < 512 or data[:8] != MAGIC:
        return None
    if data[0x1C:0x1E] != b"\xfe\xff":                   # 位元組順序固定是小端
        return None
    shift = struct.unpack_from("<H", data, 0x1E)[0]
    if shift not in (9, 12):
        return None
    size = 1 << shift
    n_fat = struct.unpack_from("<I", data, 0x2C)[0]
    first_dir = struct.unpack_from("<I", data, 0x30)[0]
    first_difat, n_difat = struct.unpack_from("<II", data, 0x44)
    n_sectors = (len(data) - size) // size if len(data) > size else 0
    if n_fat > n_sectors + 1:
        return None

    def sector(sid: int) -> bytes:
        off = (sid + 1) * size
        if sid >= n_sectors or off + size > len(data):
            raise ValueError("sector out of range")
        return data[off:off + size]

    # FAT 區塊的位置：表頭裡 109 個，其餘在 DIFAT 鏈
    fat_ids = [x for x in struct.unpack_from("<109I", data, 0x4C) if x not in (_FREE, _END)]
    sid, hops = first_difat, 0
    while sid not in (_FREE, _END) and hops < min(n_difat, n_sectors) and len(fat_ids) < n_fat:
        blk = sector(sid)
        ids = struct.unpack_from(f"<{size // 4}I", blk)
        fat_ids += [x for x in ids[:-1] if x not in (_FREE, _END)]
        sid, hops = ids[-1], hops + 1
    fat: list[int] = []
    for fid in fat_ids[:n_fat]:
        fat += struct.unpack_from(f"<{size // 4}I", sector(fid))

    # 目錄鏈
    # 鏈不可能比檔案裡的區塊數還長；走回走過的區塊＝繞圈（惡意或壞檔）→ 不收
    dir_bytes = bytearray()
    sid, visited = first_dir, set()
    while sid not in (_FREE, _END):
        if sid in visited or len(visited) >= min(n_sectors, _MAX_SECTORS) or sid >= len(fat):
            return None
        visited.add(sid)
        dir_bytes += sector(sid)
        sid = fat[sid]
    n_entries = min(len(dir_bytes) // 128, _MAX_ENTRIES)
    if n_entries == 0:
        return None

    def entry(i: int) -> tuple[str, int, int, int, int]:
        e = dir_bytes[i * 128:(i + 1) * 128]
        name_len = struct.unpack_from("<H", e, 64)[0]
        name = bytes(e[:max(0, min(name_len, 64) - 2)]).decode("utf-16-le", "replace")
        typ = e[66]
        left, right, child = struct.unpack_from("<III", e, 68)
        return name, typ, left, right, child

    root_name, root_type, _l, _r, root_child = entry(0)
    if root_type != 5:                                     # 第一個項目一定是根儲存區
        return None
    names: set[str] = set()
    stack, seen = [root_child], set()
    while stack:
        i = stack.pop()
        if i in (_FREE, _END) or i >= n_entries or i in seen:
            continue
        seen.add(i)
        if len(seen) > _MAX_ENTRIES:
            return None
        name, typ, left, right, _child = entry(i)
        if typ in (1, 2):                                  # 儲存區 / 串流（兄弟樹＝同一層）
            names.add(name.lower())
        stack += [left, right]
    return names


#: 最上層出現這個名字 → 這種舊格式（名字比對不分大小寫，規格如此）
KINDS = (
    ("worddocument", "application/msword", ".doc"),
    ("workbook", "application/vnd.ms-excel", ".xls"),
    ("book", "application/vnd.ms-excel", ".xls"),          # Excel 5 / 95
    ("powerpoint document", "application/vnd.ms-powerpoint", ".ppt"),
)


def detect(data: bytes) -> Optional[tuple[str, str]]:
    """舊版 Office 檔回 (mime, ext)；其他複合文件（加密的新格式、MSI、Outlook .msg …）回 None。"""
    names = top_level_names(data)
    if not names:
        return None
    if "encryptedpackage" in names:                       # 有密碼的 .docx 等：網頁 Office 開不了，不收
        return None
    for key, mime, ext in KINDS:
        if key in names:
            return mime, ext
    return None
