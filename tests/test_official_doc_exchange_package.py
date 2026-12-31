"""公文撰擬 DI 第二期：ZIP 交換包（DI＋交換表單 SW＋附件，v1.17.58）。

企業用公文電子交換系統發文時上傳的那一包。要守住的事：

* DI 與 SW 都驗得過官方 104 版 DTD；附件以 NDATA 實體宣告，`附件名` 對得上 zip 裡的檔名。
* 沒有機關代碼、地址簿標 F / D（目前無法電子交換）、本機關內部單位 → **不放進 SW**，講出原因；
  一個都放不進去 → 400。代碼不猜（名稱完全相同而且只有一筆才填）。
*公文電子交換系統上限：DI＋SW＋附件合計、zip 本身都不可超過 2 MB。
* 簽不對外交換（400）；附件格式有白名單；檔名去掉路徑與 XML 不收的字元、不重複。
* 端點綁在案件上、驗歸屬（不會變成「任意文字轉交換包」的服務）。
"""
from __future__ import annotations

import io
import json
import zipfile

import pytest

from app.core import official_doc_di as di
from app.core import official_doc_sources as ods

from tests.test_official_doc_di import BASE, LETTER_BODY, _letter, _sign, book, _root  # noqa: F401
from tests.test_official_doc_sources import clean  # noqa: F401
from tests.test_official_doc_tool import _run, fake_llm  # noqa: F401

CODES = {"嘉禾市政府": "Q1000000", "嘉禾市東湖區公所": "Q20000000B", "嘉禾市暫停處": "Q90000000F"}


def _build(text=None, **kw):
    kw.setdefault("lookup", CODES.get)
    kw.setdefault("can_exchange", lambda c: c != "Q90000000F")
    return di.build_exchange(text or _letter(copies="嘉禾市政府", cc="嘉禾市東湖區公所（含附件）"),
                             "letter", base=kw.pop("base", "盤點"), **kw)


def _zip(res) -> zipfile.ZipFile:
    return zipfile.ZipFile(io.BytesIO(res["zip"]))


# ------------------------------------------------------------------ 產生器

def test_package_has_di_sw_and_attachments_that_validate():
    res = _build(attachments=[("計畫書.pdf", b"%PDF-1.4 demo"), ("預算表.ods", b"PK demo")])
    z = _zip(res)
    assert z.namelist() == ["盤點.di", "盤點.sw", "盤點_ATTCH1.pdf", "盤點_ATTCH2.ods"]
    assert res["valid"] is True, res["errors"]
    di_xml = z.read("盤點.di")
    assert di.validate(di_xml, "letter") == (True, [])
    assert di.validate_sw(z.read("盤點.sw")) == (True, [])
    # 附件實體：宣告的檔名就是 zip 裡的檔名，`附件名` 依序參照
    text = di_xml.decode("utf-8")
    assert '<!ENTITY ATTCH1 SYSTEM "盤點_ATTCH1.pdf" NDATA _X>' in text
    assert '<!ENTITY ATTCH2 SYSTEM "盤點_ATTCH2.ods" NDATA _X>' in text
    assert '附件名="ATTCH1 ATTCH2"' in text


def test_the_entity_check_has_teeth():
    """`附件名` 參照到沒宣告的實體要驗不過 —— 不然附件對不上也看不出來。"""
    res = _build(attachments=[("a.pdf", b"x")])
    data = _zip(res).read("盤點.di").replace('附件名="ATTCH1"'.encode(), '附件名="ATTCH9"'.encode())
    ok, errs = di.validate(data, "letter")
    assert not ok and "ATTCH9" in errs[0]
    assert "/di_dtd/" not in errs[0] and "file://" not in errs[0], "錯誤訊息不可以帶伺服器路徑"


def test_sw_lists_only_exchangeable_recipients_with_their_kind():
    text = _letter(copies="嘉禾市政府、嘉禾市暫停處", cc="嘉禾市東湖區公所（含附件）、沒有代碼的機關、本局資訊安全科")
    res = _build(text, attachments=[("a.pdf", b"x")])
    by = {r["name"]: r for r in res["recipients"]}
    assert by["嘉禾市政府"]["included"] and by["嘉禾市政府"]["kind"] == "正本"
    assert by["嘉禾市東湖區公所"]["included"] and by["嘉禾市東湖區公所"]["kind"] == "副本"
    assert by["嘉禾市暫停處"]["reason"] == "not_exchangeable" and not by["嘉禾市暫停處"]["included"]
    assert by["沒有代碼的機關"]["reason"] == "no_code"
    assert by["本局資訊安全科"]["reason"] == "internal"
    sw = _root(_zip(res).read("盤點.sw"))
    names = [e.text for e in sw.findall("全銜")]
    assert names == ["嘉禾市政府", "嘉禾市東湖區公所"]
    assert [e.text for e in sw.findall("機關代碼")] == ["Q1000000", "Q20000000B"]
    assert [e.get("代碼") for e in sw.iter("收發處理本別")] == ["正本", "副本"]
    # 正本有附件、副本只有寫了（含附件）的才標
    assert len(sw.findall("含附件")) == 2


def test_cc_without_attachment_mark_is_not_flagged():
    res = _build(_letter(copies="嘉禾市政府", cc="嘉禾市東湖區公所"), attachments=[("a.pdf", b"x")])
    assert len(_root(_zip(res).read("盤點.sw")).findall("含附件")) == 1


def test_no_exchangeable_recipient_is_refused():
    with pytest.raises(di.ExchangeError) as e:
        _build(_letter(copies="嘉禾市暫停處", cc="沒有代碼的機關"))
    assert e.value.code == "no_recipient"


def test_codes_are_never_guessed():
    """名稱差一個字就不填 —— 交換到別的機關比改寄紙本糟。"""
    res = di.plan_exchange(_letter(copies="嘉禾市政府府", cc=""), "letter",
                           lookup=CODES.get, can_exchange=lambda _c: True)
    assert res[0]["code"] == "" and res[0]["reason"] == "no_code"


def test_duplicate_codes_go_in_once():
    res = di.plan_exchange(_letter(copies="嘉禾市政府", cc="嘉禾市政府"), "letter",
                           lookup=CODES.get, can_exchange=lambda _c: True)
    assert [r["included"] for r in res] == [True, False] and res[1]["reason"] == "duplicate"


def test_two_megabyte_limit():
    big = b"x" * (di.EXCHANGE_MAX_BYTES - 500)
    with pytest.raises(di.ExchangeError) as e:
        _build(attachments=[("big.pdf", big), ("b.pdf", b"y" * 2000)])
    assert e.value.code == "too_big"
    assert _build(attachments=[("ok.pdf", b"z" * 1000)])["valid"]


def test_sign_is_not_exchanged():
    with pytest.raises(di.ExchangeError) as e:
        di.build_exchange(_sign(), "sign", base="x", lookup=CODES.get)
    assert e.value.code == "sign"


@pytest.mark.parametrize("name", ["run.exe", "a.zip", "script.js", "noext"])
def test_attachment_types_are_allowlisted(name):
    with pytest.raises(di.ExchangeError) as e:
        _build(attachments=[(name, b"x")])
    assert e.value.code == "bad_ext"


def test_empty_attachment_is_refused():
    with pytest.raises(di.ExchangeError) as e:
        _build(attachments=[("a.pdf", b"")])
    assert e.value.code == "empty_file"


def test_attachments_are_renamed_after_the_main_file():
    """`1150000001.di`、`1150000001.sw`、`1150000001_ATTCH1.pdf`：路徑、怪字元、重複的檔名都不會帶進去。"""
    names = [r"C:\Users\x\計畫 書.PDF", "../../計畫 書.pdf", 'a"<b>&%c.odt', ".pdf", "盤點_di.pdf"]
    res = _build(attachments=[(n, b"%d" % i) for i, n in enumerate(names)])
    z = _zip(res)
    assert res["valid"] and z.namelist()[2:] == [
        "盤點_ATTCH1.pdf", "盤點_ATTCH2.pdf", "盤點_ATTCH3.odt", "盤點_ATTCH4.pdf", "盤點_ATTCH5.pdf"]
    assert [z.read(n) for n in z.namelist()[2:]] == [b"0", b"1", b"2", b"3", b"4"]       # 順序照放進來的


@pytest.mark.parametrize("doc_no,want", [
    ("嘉資字第1150000001號", "1150000001"), ("府資字第１１５００７號", "115007"), ("1229001A00", "1229001A00"),
    ("A1字第1150000002號", "1150000002"), ("", "01020304"), ("../../x", "01020304")])
def test_main_file_is_named_after_the_document_number(doc_no, want):
    import time
    assert di.package_base(doc_no, time.mktime((2026, 1, 2, 3, 4, 0, 0, 0, -1))) == want


def test_without_attachments_the_di_has_no_subset_and_still_validates():
    res = _build()
    data = _zip(res).read("盤點.di")
    assert b"<!ENTITY" not in data and di.validate(data, "letter")[0]


def test_address_book_status_decides_exchangeability(book):
    """真的地址簿：F / D 的機關不放進 SW。"""
    rows = json.dumps([{"orgId": "Q1000000", "orgName": "嘉禾市政府", "statusCode": "T"},
                       {"orgId": "Q20000000B", "orgName": "嘉禾市東湖區公所", "statusCode": "D"}],
                      ensure_ascii=False).encode()
    ods.install_upload("archives-address-book", rows, "ab.json")
    plan = di.plan_exchange(_letter(copies="嘉禾市政府", cc="嘉禾市東湖區公所"), "letter",
                            lookup=ods.exact_org_code, can_exchange=ods.can_exchange)
    assert [(r["name"], r["included"], r["reason"]) for r in plan] == [
        ("嘉禾市政府", True, ""), ("嘉禾市東湖區公所", False, "not_exchangeable")]


# ------------------------------------------------------------------ 端點

def _case(client):
    _, cid, res = _run(client, **{**LETTER_BODY, "copies": "嘉禾市東湖區公所"})
    return cid, res["draft"]["text"]


def test_plan_and_package_endpoints(client, auth_off, fake_llm, book):  # noqa: F811
    cid, text = _case(client)
    p = client.post(f"{BASE}/exchange-plan", json={"case_id": cid, "text": text})
    assert p.status_code == 200, p.text
    d = p.json()
    assert any(r["included"] for r in d["recipients"])
    assert d["max_bytes"] == di.EXCHANGE_MAX_BYTES and "no_code" in d["reasons"]

    r = client.post(f"{BASE}/exchange-package",
                    data={"case_id": cid, "text": text, "title": "盤點"},
                    files=[("attachments", ("清單.pdf", b"%PDF-1.4 x", "application/pdf"))])
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/zip"
    assert r.headers["x-jtdt-di-valid"] == "1"
    z = zipfile.ZipFile(io.BytesIO(r.content))
    main = next(n for n in z.namelist() if n.endswith(".di"))[:-3]
    assert main.isascii() and main.isalnum()
    assert sorted(z.namelist()) == [f"{main}.di", f"{main}.sw", f"{main}_ATTCH1.pdf"]
    assert _root(z.read(f"{main}.sw")).findtext("機關代碼") == "Q20000000B"


def test_package_endpoint_refuses_oversize_and_bad_types(client, auth_off, fake_llm, book):  # noqa: F811
    cid, text = _case(client)
    big = b"x" * (di.EXCHANGE_MAX_BYTES + 10)
    r = client.post(f"{BASE}/exchange-package", data={"case_id": cid, "text": text},
                    files=[("attachments", ("big.pdf", big, "application/pdf"))])
    assert r.status_code == 400 and r.json()["detail"]["code"] == "too_big"
    r = client.post(f"{BASE}/exchange-package", data={"case_id": cid, "text": text},
                    files=[("attachments", ("run.exe", b"MZ", "application/octet-stream"))])
    assert r.status_code == 400 and r.json()["detail"]["code"] == "bad_ext"


def test_endpoints_check_the_case(client, auth_off):
    """不帶案件、或案件不存在：跟匯出一樣擋。"""
    assert client.post(f"{BASE}/exchange-plan", json={"text": "主旨：測試。"}).status_code in (400, 404)
    gone = client.post(f"{BASE}/di-preview", json={"text": "主旨：測試。", "case_id": "0" * 32})
    for path, kw in (("/exchange-plan", {"json": {"text": "主旨：測試。", "case_id": "0" * 32}}),
                     ("/exchange-package", {"data": {"text": "主旨：測試。", "case_id": "0" * 32}})):
        r = client.post(f"{BASE}{path}", **kw)
        assert r.status_code == gone.status_code and r.status_code >= 400, (path, r.status_code)


def test_sign_case_is_refused_by_the_plan(client, auth_off, fake_llm):  # noqa: F811
    _, cid, res = _run(client)
    if res.get("mode") != "sign":
        pytest.skip("預設案件不是簽")
    r = client.post(f"{BASE}/exchange-plan", json={"case_id": cid, "text": res["draft"]["text"]})
    assert r.status_code == 400 and r.json()["detail"]["code"] == "sign"


def test_invalid_package_log_has_no_injected_lines(client, auth_off, fake_llm, book, monkeypatch, caplog):  # noqa: F811
    """DTD 沒過時記的錯誤可能帶草稿裡的字；換行要拿掉，不讓日誌多出假的一行（CodeQL #238）。"""
    import logging
    cid, text = _case(client)
    real = di.build_exchange

    def fake(*a, **kw):
        res = real(*a, **kw)
        return {**res, "valid": False, "errors": ["第一行\n2026-01-01 [INFO] 假的一行"]}

    monkeypatch.setattr(di, "build_exchange", fake)
    with caplog.at_level(logging.WARNING):
        r = client.post(f"{BASE}/exchange-package", data={"case_id": cid, "text": text})
    assert r.status_code == 200 and r.headers["x-jtdt-di-valid"] == "0"
    msgs = [rec.getMessage() for rec in caplog.records if "交換包沒通過" in rec.getMessage()]
    assert msgs and all("\n" not in m for m in msgs), msgs
