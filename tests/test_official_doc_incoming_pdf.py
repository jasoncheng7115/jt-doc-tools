"""收到的電子公文，新格式（本文是 PDF、資料在新的交換表單）：讀取、附件、列印標記、壞掉的包。

樣本都是這裡現做的，欄位照檔案局 115 年 4 月 28 日公布的修正草案。"""
from __future__ import annotations

import io
import zipfile

import fitz
import pytest

from app.core import official_doc_incoming as inc
from app.core import official_doc_incoming_pdf as v2

NS = "https://www.archives.gov.tw/xmlschema/roster"
BODY = "X12345678A1151201120001.pdf"
PDF = b"%PDF-1.4\n%x"


def body_pdf(text="主旨：檢送範例資料，請查照。\n說明：第一項說明。", pages=2) -> bytes:
    d = fitz.open()
    for i in range(pages):
        p = d.new_page()
        y = 80
        for ln in text.split("\n"):
            p.insert_text((90, y), ln, fontname="china-t", fontsize=14)
            y += 24
        p.insert_text((250, 800), f"第{i + 1}頁 共{pages}頁", fontname="china-t", fontsize=9)
    return d.tobytes()


def form(*, body=BODY, att="清單.pdf", kind='<公文類別 代碼="2"/><函類別 代碼="1"/>', secrecy="1", extra="",
         no="11500012340", ns=NS, subject="檢送範例資料，請查照。") -> bytes:
    att_xml = f'<附件><附件檔名 附件名="{att}"/></附件>' if att else ""
    return (f'<?xml version="1.0" encoding="UTF-8"?><交換表單 xmlns="{ns}"><公文簡易內容>'
            "<發文日期><年月日>1151201</年月日></發文日期>"
            f"<發文字號><字>範資字</字><文號>{no}</文號></發文字號><速別 代碼=\"2\"/>"
            f'<密等及解密條件或保密期限><密等 代碼="{secrecy}"/></密等及解密條件或保密期限>'
            f"<文別>{kind}</文別>{att_xml}<發文主旨>{subject}</發文主旨>{extra}"
            "<聯絡方式>（承辦人）王小明</聯絡方式></公文簡易內容>"
            "<發文機關><全銜>範例市政府</全銜><機關代碼>X12345678A</機關代碼></發文機關>"
            "<交換對象><全銜>範例股份有限公司</全銜><機關代碼>Y1</機關代碼><含附件>含附件</含附件><本別 代碼=\"1\"/>"
            "<全銜>範例協會</全銜><機關代碼>Y2</機關代碼><含附件>不含附件</含附件><本別 代碼=\"2\"/></交換對象>"
            f'<本文檔><本文檔名 本文名="{body}"/></本文檔></交換表單>').encode()


def pack(**kw) -> list:
    return [("a.sw", form(**kw)), (BODY, body_pdf()), ("清單.pdf", PDF)]


def codes(r):
    return [n["code"] for n in r["notes"]]


def test_complete_package():
    r = inc.read(pack())
    f = r["fields"]
    assert r["format"] == "pdf" and codes(r) == []
    assert (f["kind"], f["org"], f["org_code"]) == ("函", "範例市政府", "X12345678A")
    assert f["date"] == "中華民國115年12月1日" and f["doc_no"] == "範資字第1150001234-0號"
    assert f["receiver"] == "範例股份有限公司"              # 副本不算受文者
    assert (f["speed"], f["secrecy"]) == ("速件", "普通")
    assert r["presentation"] == BODY and r["attachments"] == [{"name": "清單.pdf", "size": len(PDF), "status": "ok"}]
    assert "說明：第一項說明。" in r["text"] and "共2頁" not in r["text"]


def test_zip_with_folder():
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for n, d in pack():
            z.writestr("來文/" + n, d)
    assert codes(inc.read([("x.zip", b.getvalue())])) == []


@pytest.mark.parametrize("no,expect", [("1150001234", "範資字第1150001234號"), ("115000123A1", "範資字第115000123A1號"),
                                       ("11500012341", "範資字第1150001234-1號")])
def test_document_number(no, expect):
    assert inc.read(pack(no=no))["fields"]["doc_no"] == expect


@pytest.mark.parametrize("kind,expect", [
    ('<公文類別 代碼="3"/>', "公告"), ('<公文類別 代碼="2"/><函類別 代碼="2"/>', "書函"),
    ('<公文類別 代碼="1"/><令類別 代碼="2"/>', "獎懲令"), ('<公文類別 代碼="函"/>', "函"), ("", "")])
def test_kinds(kind, expect):
    assert inc.read(pack(kind=kind))["fields"]["kind"] == expect


def test_internal_documents_are_refused():
    with pytest.raises(inc.IncomingError) as e:
        inc.read(pack(kind='<公文類別 代碼="5"/>'))
    assert e.value.code == "kind"


def test_meeting_notice():
    extra = ("<通知單時間><通知單年月日>中華民國115年12月9日</通知單年月日><星期>三</星期>"
             "<通知單時分>下午2時</通知單時分></通知單時間><通知單地點><文字>範例會議室</文字></通知單地點>")
    f = inc.read(pack(kind='<公文類別 代碼="4"/>', extra=extra))["fields"]
    assert f["when"] == "中華民國115年12月9日（星期三）下午2時" and f["place"] == "範例會議室"


def test_body_name_mismatch_is_reported_not_refused():
    r = inc.read(pack(body="X12345678A1151201110009.pdf"))
    assert r["presentation"] == BODY and codes(r) == ["body_name"]


def test_missing_body():
    with pytest.raises(inc.IncomingError) as e:
        inc.read([("a.sw", form()), ("清單.pdf", PDF)])
    assert e.value.code == "no_body" and BODY in str(e.value)


@pytest.mark.parametrize("uploads", [
    [("a.sw", form(body=BODY[:-3] + "so")), (BODY[:-3] + "so", b"x")], [("x.so", b"x")]])
def test_sealed_package(uploads):
    with pytest.raises(inc.IncomingError) as e:
        inc.read(uploads)
    assert e.value.code == "sealed"


def test_classified_comes_first():
    assert codes(inc.read(pack(secrecy="2", att="缺.pdf")))[0] == "encrypted"


def test_attachment_problems():
    r = inc.read(pack(att="清單.pdf 缺.ods"))
    assert codes(r) == ["missing"]
    assert codes(inc.read([*pack(), ("多.png", b"\x89PNG")])) == ["extra"]


@pytest.mark.parametrize("raw,actual,expect", [
    ("a.pdf b.odt", ["a.pdf", "b.odt"], ["a.pdf", "b.odt"]),
    ("會議 資料.pdf b.odt", ["b.odt", "會議 資料.pdf"], ["會議 資料.pdf", "b.odt"]),
    ("第 1 案.pdf 1 案.pdf", ["1 案.pdf", "第 1 案.pdf"], ["第 1 案.pdf", "1 案.pdf"]),
    ("缺 件.pdf b.odt", ["b.odt"], ["缺 件.pdf", "b.odt"]), ("", ["a.pdf"], [])])
def test_attachment_names_with_spaces(raw, actual, expect):
    assert v2.attachment_names(raw, actual) == expect


def test_scanned_body_falls_back_to_the_form():
    d = fitz.open()
    d.new_page()
    r = inc.read([("a.sw", form(att="")), (BODY, d.tobytes())])
    assert codes(r) == ["no_text"]
    assert "主旨：檢送範例資料" in r["text"] and "發文字號：範資字第1150001234-0號" in r["text"]


def test_dm_with_namespace():
    dm = ('<文書訊息表單 xmlns="https://www.archives.gov.tw/xmlschema/dm"><文書訊息代碼 代碼="2"/>'
          "<訊息備註>換附件</訊息備註></文書訊息表單>").encode()
    assert inc.read([*pack(), ("m.dm", dm)])["notes"][0] == {"code": "dm_note", "args": ["附件修正重發", "換附件"]}


def test_old_exchange_form_is_not_mistaken_for_the_new_one():
    with pytest.raises(inc.IncomingError) as e:
        inc.read([("a.sw", "<交換表單><傳送機關/></交換表單>".encode()), (BODY, body_pdf())])
    assert e.value.code == "no_di"


def test_entities_are_not_expanded(tmp_path):
    secret = tmp_path / "s.txt"
    secret.write_text("TOPSECRET", encoding="utf-8")
    raw = form(subject="前&x;&y;後").replace(
        b'encoding="UTF-8"?>', b'encoding="UTF-8"?><!DOCTYPE a [<!ENTITY x SYSTEM "' + secret.as_uri().encode()
        + b'"><!ENTITY y "EXPANDED">]>')
    r = inc.read([("a.sw", raw), (BODY, body_pdf()), ("清單.pdf", PDF)])
    assert "TOPSECRET" not in str(r["fields"]) and "EXPANDED" not in str(r["fields"])


def test_print_adds_only_the_received_time():
    r = inc.read(pack())
    out = fitz.open(stream=inc.build_pdf(r, body_pdf(), marks=True, received_at=0))
    text = "".join(p.get_text() for p in out)
    assert "電子收文" in text and "收文時間：" in text
    assert inc.STAMP_TEXT not in text and "騎縫" not in text and all(not p.get_images() for p in out)
    assert "第 1 頁，共" not in text                        # 發文機關加過了，不可以有兩套頁碼
    raw = body_pdf()
    assert inc.build_pdf(r, raw, marks=False, received_at=0) == raw


def test_endpoint_round_trip():
    from fastapi.testclient import TestClient

    from app.main import app
    c = TestClient(app)
    r = c.post("/tools/official-doc/incoming/read", files=[("files", (n, d)) for n, d in pack()])
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["format"] == "pdf"
    pdf = c.get(f"/tools/official-doc/incoming/{d['upload_id']}/pdf")
    assert pdf.status_code == 200 and "電子收文" in fitz.open(stream=pdf.content)[-1].get_text()
    p = c.get(f"/tools/official-doc/incoming/{d['upload_id']}/prefill").json()
    assert "第一項說明" in p["inputs"]["source"]
