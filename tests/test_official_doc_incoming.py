"""收到的電子公文（v1.17.91）：讀交換系統下載的那一包、附件檢查、列印標記、端點歸屬。"""
from __future__ import annotations

import io
import zipfile

import fitz
import pytest

from app.core import official_doc_incoming as inc

PDF = b"%PDF-1.4\n%x"


def make_di(kind="函", ents="", att="", extra="", subject="檢送範例資料，請　查照。"):
    cls = '<函類別 代碼="函"/>' if kind == "函" else ""
    return (f'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE {kind} SYSTEM "x.dtd"[{ents}'
            '<!NOTATION _X SYSTEM "">]>'
            f"<{kind}><發文機關><全銜>範例市政府</全銜><機關代碼>X1</機關代碼></發文機關>{cls}"
            "<受文者><全銜>範例股份有限公司</全銜><機關代碼/></受文者>"
            "<發文日期><年月日>中華民國115年12月1日</年月日></發文日期>"
            "<發文字號><字>範資字</字><文號><年度>115</年度><流水號>0001234</流水號><支號/></文號></發文字號>"
            f'<速別 代碼="速件"/>{att}<主旨><文字>{subject}</文字></主旨>'
            '<段落 段名="說明："><文字/><條列 序號="一、"><文字>第一項說明。</文字></條列></段落>'
            f"{extra}<正本><全銜>範例股份有限公司</全銜></正本></{kind}>").encode()


def package(files: dict, flag_utf8=True) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for n, d in files.items():
            z.writestr(n, d)
    return b.getvalue()


ENT = '<!ENTITY ATTCH1 SYSTEM "清單.pdf" NDATA _X>'
ATT = '<附件><文字>清單1份</文字><附件檔名 附件名="ATTCH1"/></附件>'


def codes(r):
    return [n["code"] for n in r["notes"]]


def test_complete_package_has_no_notes():
    r = inc.read([("x.zip", package({"來文/a.di": make_di(ents=ENT, att=ATT), "來文/清單.pdf": PDF, "來文/a.sw": b"<x/>"}))])
    assert codes(r) == []
    assert r["attachments"] == [{"name": "清單.pdf", "size": len(PDF), "status": "ok"}]
    assert r["fields"]["doc_no"] == "範資字第1150001234號" and r["fields"]["org"] == "範例市政府"
    assert "一、第一項說明。" in r["text"]


@pytest.mark.parametrize("files,expect", [
    ({}, "missing"), ({"清單.pdf": b"MZ\x90"}, "risky"), ({"清單.pdf": b"GIF89a"}, "mismatch"),
    ({"清單.pdf": b""}, "empty"), ({"清單.pdf": PDF, "多.png": b"\x89PNG"}, "extra"),
    ({"清單.pdf": PDF, "setup.exe": b"zz"}, "risky")])
def test_attachment_problems_are_reported(files, expect):
    r = inc.read([("a.di", make_di(ents=ENT, att=ATT)), *files.items()])
    assert expect in codes(r)


def test_resent_message_comes_first():
    ents = ENT + '<!ENTITY 文書訊息表單 SYSTEM "m.dm" NDATA _X>'
    dm = ('<文書訊息表單><文書訊息代碼 代碼="4"/><訊息備註>寄錯機關</訊息備註></文書訊息表單>').encode()
    r = inc.read([("a.di", make_di(ents=ents, att=ATT)), ("m.dm", dm)])
    assert r["notes"][0] == {"code": "dm_note", "args": ["錯發", "寄錯機關"]}
    assert [a["name"] for a in r["attachments"]] == ["清單.pdf"]        # .dm 不算附件


@pytest.mark.parametrize("uploads,code", [
    ([("a.pdf", PDF)], "no_di"), ([("a.di", b"not xml")], "not_xml"),
    ([("a.di", make_di()), ("b.di", make_di())], "many_di"),
    ([("a.di", "<簽/>".encode())], "kind"), ([("a.zip", b"PK\x03\x04broken")], "bad_zip")])
def test_unreadable_uploads_say_why(uploads, code):
    with pytest.raises(inc.IncomingError) as e:
        inc.read(uploads)
    assert e.value.code == code


def test_entities_are_never_expanded(tmp_path):
    secret = tmp_path / "s.txt"
    secret.write_text("TOPSECRET", encoding="utf-8")
    ents = f'<!ENTITY x SYSTEM "{secret.as_uri()}"><!ENTITY y "EXPANDED">'
    r = inc.read([("a.di", make_di(ents=ents, subject="前&x;&y;後"))])
    assert "TOPSECRET" not in r["text"] and "EXPANDED" not in r["text"]


def test_total_size_is_capped(monkeypatch):
    monkeypatch.setattr(inc, "MAX_TOTAL", 5000)
    with pytest.raises(inc.IncomingError) as e:
        inc.read([("x.zip", package({"a.di": make_di(), "b.pdf": b"0" * 9000}))])
    assert e.value.code == "too_big"


def _pdf(n):
    d = fitz.open()
    for _ in range(n):
        d.new_page()
    return d.tobytes()


def test_print_marks_on_every_seam():
    out = fitz.open(stream=inc.printable(_pdf(3), "ab", stamp_lines=["範例市政府"]))
    assert [len(p.get_images()) for p in out] == [1, 2, 1]
    assert "第 1 頁，共 3 頁" in out[0].get_text()
    assert inc.STAMP_TEXT in out[2].get_text() and inc.STAMP_TEXT not in out[0].get_text()


def test_single_page_has_no_seam():
    out = fitz.open(stream=inc.printable(_pdf(1), "ab", stamp_lines=[]))
    assert out[0].get_images() == [] and inc.STAMP_TEXT in out[0].get_text()


# ------------------------------------------------------------------ 端點

@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    from app.main import app
    return TestClient(app)


B = "/tools/official-doc/incoming"


def _upload(client):
    z = package({"a.di": make_di(ents=ENT, att=ATT), "清單.pdf": PDF, "a_di.pdf": _pdf(2)})
    r = client.post(B + "/read", files={"files": ("x.zip", z, "application/zip")})
    assert r.status_code == 200, r.text
    return r.json()


def test_upload_then_download(client):
    d = _upload(client)
    assert d["has_presentation"] and "title_line" not in d["fields"]
    u = f"{B}/{d['upload_id']}"
    a = client.get(f"{u}/attachment/0")
    assert a.content == PDF and a.headers["content-disposition"].startswith("attachment")
    assert client.get(f"{u}/attachment/9").status_code == 404
    pdf = client.get(f"{u}/pdf")
    assert pdf.status_code == 200 and inc.STAMP_TEXT in fitz.open(stream=pdf.content)[1].get_text()
    plain = client.get(f"{u}/pdf?marks=false")
    assert inc.STAMP_TEXT not in fitz.open(stream=plain.content)[1].get_text()


def test_prefill_reply_and_endorsement(client):
    d = _upload(client)
    u = f"{B}/{d['upload_id']}/prefill"
    r = client.get(u + "?as=letter").json()
    assert r["mode"] == "letter" and r["inputs"]["receiver"] == "範例市政府"
    assert r["inputs"]["org"] == "範例股份有限公司" and r["inputs"]["issuer"] == "company"
    assert "範資字第1150001234號" in r["inputs"]["narrative"]
    e = client.get(u + "?as=endorse").json()
    assert e["mode"] == "endorse" and "第一項說明" in e["inputs"]["source"]


def test_bad_id_and_expired(client):
    assert client.get(B + "/..x/pdf").status_code in (400, 404)
    assert client.get(f"{B}/{'0' * 32}/pdf").status_code == 410


def test_other_users_cannot_read(client, monkeypatch):
    from fastapi import HTTPException

    from app.tools.official_doc import incoming
    d = _upload(client)

    def deny(uid, request):
        raise HTTPException(403, "access denied")
    monkeypatch.setattr(incoming._uo, "require", deny)
    for tail in ("pdf", "attachment/0", "prefill"):
        assert client.get(f"{B}/{d['upload_id']}/{tail}").status_code == 403


def test_page_renders(client):
    r = client.get(B)
    assert r.status_code == 200 and "收到的電子公文" in r.text and "不驗證電子簽章" in r.text


@pytest.mark.parametrize("name", ["清單.pdf", "100% 清單 (1).pdf", "a%41.pdf", "list.pdf"])
def test_file_names_are_valid_uris_before_parsing(name, monkeypatch):
    """舊版 libxml2（Windows 版 lxml）遇到檔名有中文就整份拒讀；新版不檢查，
    所以這裡直接看交給 lxml 的位元組，不靠這台機器的版本。"""
    import re

    from lxml import etree

    from app.core import official_doc_di as di
    data = (f'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE 函 SYSTEM "x.dtd"['
            f'<!ENTITY A1 SYSTEM "{name}" NDATA _X><!NOTATION _X SYSTEM "">]>\n'
            '<函><主旨><文字>宣告寫法是 SYSTEM "中文.pdf"</文字></主旨></函>').encode()
    seen = []
    real = etree.fromstring
    monkeypatch.setattr(etree, "fromstring", lambda d, *a, **k: seen.append(d) or real(d, *a, **k))
    root = inc._parse(data)
    assert inc._entities(root) == {"A1": name}
    assert "SYSTEM \"中文.pdf\"" in "".join(root.itertext())      # 本文不可以被改到
    di.read(data)
    assert len(seen) == 2
    for d in seen:
        uris = re.findall(rb'<!(?:DOCTYPE|ENTITY)[^>]*?SYSTEM "([^"]*)"', d)
        assert len(uris) == 2 and all(re.fullmatch(rb"[\w.~/:%-]+", u) for u in uris), uris


def test_uri_safe_leaves_other_encodings_and_cdata_alone():
    from app.core import official_doc_di as di
    raw = '<?xml version="1.0" encoding="GB18030"?><!DOCTYPE a SYSTEM "清單.dtd"><a/>'.encode("gb18030")
    assert di.uri_safe(raw) == raw
    body = '<a><![CDATA[<!ENTITY x SYSTEM "中.pdf">]]></a>'.encode()
    assert di.uri_safe(body) == body
