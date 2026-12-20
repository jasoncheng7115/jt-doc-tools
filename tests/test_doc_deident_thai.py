"""去識別化：泰文文件（issue #63，v1.17.84）。

身分證與法人稅號都是 13 碼、同一套檢查碼 —— 不驗的話任何 13 碼數字都會中，畫面還會顯示「已處理」。
泰國式子只在文件語言是泰文時用；泰文文件也不可以套台灣的式子（抓錯不是抓不到）。
所有號碼都是杜撰值（照檢查碼算出來的）。
"""
from __future__ import annotations

import importlib

P = importlib.import_module("app.tools.doc_deident.patterns")


def _id13(prefix12: str) -> str:
    t = sum(int(prefix12[i]) * (13 - i) for i in range(12))
    return prefix12 + str((11 - t % 11) % 10)


def _hits(doc_lang: str, text: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for p in P.catalog_for(doc_lang):
        for m in p.regex.finditer(text):
            if p.validate(m.group(0)):
                out.setdefault(p.id, []).append(m.group(p.value_group or 0))
    return out


PID = _id13("110370012345")
TAX = _id13("010555512345")


def test_thai_patterns_only_in_thai_documents():
    ids = {p.id for p in P.catalog_for("th")}
    assert {"th_national_id", "th_tax_id", "th_phone", "th_name"} <= ids
    for lang in ("zh-Hant", "en", "ja"):
        assert not any(i.startswith("th_") for i in (p.id for p in P.catalog_for(lang)))
    # 台灣專屬的式子不套在泰文文件上
    assert not any(p.locales and "zh-Hant" in p.locales for p in P.catalog_for("th"))
    assert ("th", "ไทย") in P.DOC_LANGS


def test_national_id_and_tax_id_need_a_valid_checksum():
    dashed = f"{PID[0]}-{PID[1:5]}-{PID[5:10]}-{PID[10:12]}-{PID[12]}"
    bad = PID[:12] + str((int(PID[12]) + 1) % 10)
    h = _hits("th", f"เลขประจำตัว {dashed} และ {PID} เลขภาษี {TAX} ผิด {bad}")
    assert h["th_national_id"] == [dashed, PID]
    assert h["th_tax_id"] == [TAX]
    # 檢查碼錯的不算泰國身分證 / 稅號（與語言無關的信用卡式子剛好也可能吃到，那條另外有 Luhn 驗證）
    assert bad not in h["th_national_id"] + h["th_tax_id"]


def test_phone_formats():
    h = _hits("th", "โทร 081-234-5678 / 0812345678 / 02-123-4567 / +66 81 234 5678 รหัส 0812345 รุ่น 081-2345")
    assert h["th_phone"] == ["081-234-5678", "0812345678", "02-123-4567", "+66 81 234 5678"]


def test_name_by_honorific_masks_per_cluster():
    h = _hits("th", "ผู้ติดต่อ นาย สมชาย ใจดี และ นางสาวสมหญิง รักไทย")
    names = h["th_name"]
    assert "สมชาย ใจดี" in names
    masked = P._mask_th_name("สมชาย ใจดี")
    assert masked.startswith("ส") and "*" in masked and " " in masked
    from app.core.thai_text import _COMBINING
    # 遮罩後不會留下沒有子音的上下標符號
    assert not any(ch in _COMBINING for ch in masked.replace("ใจ", ""))
    assert not any(p.default_on for p in P.catalog_for("th") if p.id == "th_name")   # 姓名預設不勾（同日文）


def test_thai_interface_defaults_to_thai_documents():
    class R:
        cookies = {"jtdt_locale": "th"}
    assert P.default_doc_lang(R()) == "th"
