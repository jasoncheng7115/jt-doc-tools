"""zip 炸彈防護 —— **全站唯一一份判斷**。

## 為什麼要集中

辦公文件（.docx / .odt / .xlsx…）、設定備份、資產匯入、工作區收檔 —— 全都是
zip。判斷寫在各處一定會漂（這個專案在「同一份清單寫兩個地方」上吃過很多次虧），
而且漏掉的那一處**完全看不出來**：使用者上傳一個 40 KB 的檔案，伺服器安靜地
展開成幾十 GB。

## 判準

* **解開後的總量**超過 1 GB → 拒絕。正常的辦公文件極少接近，
  而炸彈動輒幾十 GB。
* **壓縮比**超過 200 倍**而且**解開後超過 64 MB → 拒絕。
  只看比例會誤傷「很多重複內容」的正常文件（純文字的 .odt 壓縮比可以很高
  但總量很小），所以兩個條件要同時成立。
* **成員太多**（預設 5 萬個）→ 拒絕。`zipfile` 一開檔就把整份檔案清單讀進記憶體，
  所以要在開檔**之前**看清單有多大 —— 一律用 `open_zip()` 開，不要自己開了再檢查。
* **只看檔頭宣告的大小，不真的解壓** —— 毫秒級，而且不會為了檢查先把炸彈
  展開一次（那就本末倒置了）。

**例外**：設定備份的匯入（`settings_export.import_from_zip`）**有自己更嚴格的
一套**（總量 2 GiB、單檔 512 MiB，外加 zip-slip 的路徑白名單），因為它會把內容
寫進 `data/` 底下 —— 那條路的風險不只是資源耗盡。**不要為了「統一」把它換成
這裡的通用判斷，那是弱化。**

> 檔頭宣告的大小理論上可以造假，但 zipfile 解壓時會以實際資料為準；
> 這一層擋的是「宣稱很大」的那一類，配合上層的上傳大小上限已經足夠。
"""
from __future__ import annotations

import io
import os
import struct
import zipfile
from typing import Union

#: 解開後的總量上限。
MAX_UNCOMPRESSED = 1024 * 1024 * 1024
#: 壓縮比上限（要與 MIN_SIZE_FOR_RATIO 同時成立才判定）。
MAX_RATIO = 200
#: 低於這個大小不看壓縮比 —— 小檔案的高壓縮比很常見且無害。
MIN_SIZE_FOR_RATIO = 64 * 1024 * 1024
#: 成員數上限。正常的辦公文件幾十到幾百個，政府開放資料幾千個。
MAX_MEMBERS = 50_000
#: 檔案清單平均一筆幾個位元組（固定 46 ＋ 檔名 ＋ 附加欄位），換算清單大小的上限用。
BYTES_PER_MEMBER = 200

_TOO_MANY = "這份壓縮檔裡的檔案太多，為了避免耗盡伺服器資源而拒絕處理。"


class ZipBombError(ValueError):
    """這份 zip 解開後大得離譜，拒絕處理。"""


def check(zf: zipfile.ZipFile, *,
          max_uncompressed: int = MAX_UNCOMPRESSED,
          max_ratio: int = MAX_RATIO,
          max_members: int = MAX_MEMBERS) -> None:
    """檢查一個**已開啟**的 ZipFile。超標就丟 `ZipBombError`。

    上限可以依用途調整，但**實作只有這一份** —— 例如統編資料庫的匯入
    （170 萬筆）解開後本來就好幾百 MB，套一般文件的門檻會擋掉合法操作；
    那種地方要**明確傳一個更大的值並寫明理由**，而不是各自再寫一套判斷。
    """
    total = comp = 0
    if len(zf.infolist()) > max_members:
        raise ZipBombError(_TOO_MANY)
    for info in zf.infolist():
        total += info.file_size
        comp += info.compress_size
    if total > max_uncompressed:
        raise ZipBombError(
            "這份檔案解開後異常龐大，為了避免耗盡伺服器資源而拒絕處理。")
    if (comp > 0 and total > MIN_SIZE_FOR_RATIO
            and total // max(comp, 1) > max_ratio):
        raise ZipBombError(
            "這份檔案的壓縮比異常（解開後遠大於檔案本身），"
            "為了避免耗盡伺服器資源而拒絕處理。")


def index_size(fp) -> int:
    """檔案清單有幾個位元組（結尾的紀錄寫的），不開檔就看得到；找不到時回 0（`zipfile` 也開不了）。

    找法跟 `zipfile` 一樣：先看最後 22 個位元組，不是才往前找（結尾可以有註解）。"""
    def read(at: int, n: int) -> bytes:
        if at < 0:
            return b""
        fp.seek(at)
        return fp.read(n)
    length = fp.seek(0, 2)
    length = fp.tell() if length is None else length          # 舊版 Python 的 mmap.seek 不回位置
    end = length - 22
    rec = read(end, 22)
    if not (rec[:4] == b"PK\x05\x06" and rec[-2:] == b"\0\0"):
        start = max(0, length - 65557)
        tail = read(start, 65557)
        at = tail.rfind(b"PK\x05\x06")
        if at < 0 or len(tail) < at + 22:
            return 0
        end, rec = start + at, tail[at:at + 22]
    size = struct.unpack_from("<I", rec, 12)[0]
    loc = read(end - 20, 20)
    if loc[:4] == b"PK\x06\x07":                                   # ZIP64：真正的大小另外記
        big = 0
        for at in (end - 20 - 56, struct.unpack_from("<Q", loc, 8)[0]):
            r = read(at, 56) if at < length else b""
            if len(r) == 56 and r[:4] == b"PK\x06\x06":
                big = max(big, struct.unpack_from("<Q", r, 40)[0])
        size = max(big, 0 if size == 0xFFFFFFFF else size)
    return size


def open_zip(src, *, max_uncompressed: int = MAX_UNCOMPRESSED, max_ratio: int = MAX_RATIO,
             max_members: int = MAX_MEMBERS) -> zipfile.ZipFile:
    """開一個**別人給的** zip 來讀（路徑、bytes 或檔案物件）。超標丟 `ZipBombError`，不是 zip 丟 `BadZipFile`。"""
    if isinstance(src, (bytes, bytearray)):
        src = io.BytesIO(src)
    if isinstance(src, (str, os.PathLike)):
        with open(src, "rb") as f:
            size = index_size(f)
    else:
        size = index_size(src)
        src.seek(0)
    if size > max_members * BYTES_PER_MEMBER:
        raise ZipBombError(_TOO_MANY)
    zf = zipfile.ZipFile(src)
    try:
        check(zf, max_uncompressed=max_uncompressed, max_ratio=max_ratio, max_members=max_members)
    except BaseException:
        zf.close()
        raise
    return zf


def check_path(path: Union[str, "os.PathLike"]) -> None:
    """檢查一個 zip 檔（不是 zip 就直接放行，交給呼叫端自己判斷格式）。"""
    try:
        open_zip(path).close()
    except zipfile.BadZipFile:
        return
