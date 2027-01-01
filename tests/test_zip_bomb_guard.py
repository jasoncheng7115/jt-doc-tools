"""zip 炸彈：**每一條讀使用者 zip 的路徑都要擋得住**。

## 由來

辦公文件、設定備份、資產匯入、工作區收檔、送件檢核、文件翻譯 —— 全都是 zip。
2026-09-06 加毀損檔攔截時只在辦公文件那條路加了防護，其餘幾處還敞著：
一個 40 KB 的檔案可以在伺服器上安靜地展開成幾十 GB。

判斷**全站只有一份**（`app/core/zip_guard.py`）—— 寫在各處一定會漂，
而漏掉的那一處完全看不出來。

**唯一的例外是設定備份的匯入**：它有自己更嚴格的一套（總量 2 GiB、
單檔 512 MiB、外加 zip-slip 路徑白名單），因為它會把內容寫進 `data/`。
那條路的風險不只是資源耗盡，所以**不可以為了統一而換成通用判斷**。
"""
from __future__ import annotations

import io
import zipfile

import pytest

from app.core import zip_guard


def _bomb(ratio_only: bool = False) -> bytes:
    """壓縮比高、解開後 200 MB 的 zip。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", b"\0" * (200 * 1024 * 1024))
    return buf.getvalue()


def _normal() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", "<document>" + "x" * 5000 + "</document>")
    return buf.getvalue()


def test_a_bomb_is_rejected():
    with pytest.raises(zip_guard.ZipBombError):
        with zipfile.ZipFile(io.BytesIO(_bomb())) as z:
            zip_guard.check(z)


def test_a_normal_document_passes():
    """**好檔案一個都不能誤擋** —— 誤擋比漏擋更糟，使用者會以為自己的檔壞了。"""
    with zipfile.ZipFile(io.BytesIO(_normal())) as z:
        zip_guard.check(z)


def test_a_small_but_highly_compressible_file_passes():
    """小檔案的高壓縮比很常見且無害（純文字的 .odt）—— 不可以只看比例。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("content.xml", b"a" * (2 * 1024 * 1024))   # 2 MB 全同字元
    with zipfile.ZipFile(buf) as z:
        zip_guard.check(z)          # 不可以丟例外


def test_office_conversion_refuses_a_bomb(tmp_path):
    from app.core import office_convert as oc
    p = tmp_path / "bomb.docx"
    p.write_bytes(_bomb())
    with pytest.raises(oc.OfficeSourceError):
        oc.ensure_readable(p)


def _many(n: int, name: str = "{}") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for i in range(n):
            z.writestr(zipfile.ZipInfo(name.format(i)), b"")
    return buf.getvalue()


def test_too_many_members_are_refused_before_opening(monkeypatch):
    """檔案清單一開檔就整份讀進記憶體：要在開檔之前就擋掉。"""
    data = _many(3000, "{:060d}")
    opened = []
    real = zipfile.ZipFile
    monkeypatch.setattr(zip_guard.zipfile, "ZipFile", lambda *a, **k: opened.append(1) or real(*a, **k))
    with pytest.raises(zip_guard.ZipBombError):
        zip_guard.open_zip(data, max_members=1000)
    assert not opened
    with pytest.raises(zip_guard.ZipBombError):             # 檔名短、清單不大，開了之後數到太多
        zip_guard.open_zip(_many(3000), max_members=2000)
    with zip_guard.open_zip(data, max_members=3000) as z:
        assert len(z.infolist()) == 3000


@pytest.mark.parametrize("comment", [b"", b"hello", b"x" * 60000])
def test_index_size_agrees_with_zipfile(comment, tmp_path):
    """結尾的紀錄要跟 `zipfile` 找到同一個，不然量到的不是它真正會讀的那一份。"""
    buf = io.BytesIO(_many(20))
    with zipfile.ZipFile(buf, "a") as z:
        z.comment = comment
    data = buf.getvalue()
    want = zipfile._EndRecData(io.BytesIO(data))[zipfile._ECD_SIZE]
    assert zip_guard.index_size(io.BytesIO(data)) == want > 0
    p = tmp_path / "a.zip"
    p.write_bytes(b"junk in front" + data)
    with zip_guard.open_zip(p) as z:
        assert len(z.infolist()) == 20


def test_index_size_reads_zip64(monkeypatch):
    monkeypatch.setattr(zipfile, "ZIP_FILECOUNT_LIMIT", 5)
    data = _many(20)
    assert b"PK\x06\x06" in data
    want = zipfile._EndRecData(io.BytesIO(data))[zipfile._ECD_SIZE]
    at = data.rfind(b"PK\x05\x06")
    lied = data[:at + 12] + b"\x01\0\0\0" + data[at + 16:]        # 一般紀錄寫很小，真正的在 ZIP64
    assert zip_guard.index_size(io.BytesIO(lied)) == want


def test_not_a_zip_is_reported_as_such():
    for data in (b"", b"hello", b"PK\x05\x06"):
        with pytest.raises(zipfile.BadZipFile):
            zip_guard.open_zip(data)


def test_every_user_facing_zip_read_is_guarded():
    """**檢查的檢查**：新增一處讀使用者 zip 卻沒接防護時要紅。

    判準是原始碼形狀 —— 除了例外清單，讀 zip 一律要用 `zip_guard.open_zip()`：
    自己先 `ZipFile()` 再檢查，檔案清單已經整份讀進記憶體了。已知的例外寫在 `EXEMPT` 並附理由（設定匯入有自己更嚴格的
    一套；讀我們自己產出的檔不算使用者輸入）。
    """
    import ast
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent / "app"
    #: 檔案 → 為什麼不需要走通用防護
    EXEMPT = {
        "core/settings_export.py":
            "有自己更嚴格的一套（2 GiB / 512 MiB / zip-slip 白名單）",
        "main.py": "讀的是我們自己產出的作業結果，不是使用者輸入",
        "tools/aes_zip/router.py": "工具已停用",
        "tools/pdf_to_office/engines/doc_merge.py": "讀 soffice 產出的中間檔",
        "tools/pdf_to_office/engines/draw_engine.py": "讀 soffice 產出的中間檔",
        "tools/pdf_to_slides/engines/slides_engine.py": "讀 soffice 產出的中間檔",
        "core/zip_guard.py": "防護本身",
        "core/upload_rules.py":
            "檢查上傳內容用：每個成員只讀到額度為止（單一、總量、個數、層數、時間都有上限），"
            "超過就停下來標成沒有全部看到；見 test_upload_rules.py 的壓縮炸彈測試",
    }
    bad = []
    for p in sorted(root.rglob("*.py")):
        if "__pycache__" in str(p):
            continue
        rel = p.relative_to(root).as_posix()
        if rel in EXEMPT:
            continue
        src = p.read_text(encoding="utf-8")
        if "ZipFile(" not in src:
            continue
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            # **用 AST 找真正的呼叫，不要用字串比對** —— 第一版檢查
            # `"zip_guard" not in body`，結果被我自己寫的**註解**騙過去
            # （註解裡就有 `zip_guard` 四個字），變異驗證時才發現檢查是假的。
            # 這個坑本專案記過很多次：靜態掃描不可以連註解一起掃。
            reads = False
            for sub in ast.walk(node):
                if not isinstance(sub, ast.Call):
                    continue
                fname = getattr(sub.func, "attr", None) or getattr(sub.func, "id", None)
                if fname == "ZipFile":
                    # 寫出用的第二個參數是 "w"
                    mode = (sub.args[1].value
                            if len(sub.args) > 1 and isinstance(sub.args[1], ast.Constant)
                            else None)
                    if mode != "w":
                        reads = True
            if reads:
                bad.append(f"{rel}::{node.name}")
    assert not bad, (
        "這些地方自己開 zip 來讀，要改用 `zip_guard.open_zip()`：\n  "
        + "\n  ".join(bad)
        + "\n真的不需要就加進本測試的 EXEMPT 並寫明理由。")
