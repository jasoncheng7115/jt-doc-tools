"""公文發文補齊（v1.17.93）：文書訊息檔、本文呈現檔、開會與會勘通知單、收發文登記與期限。

自己產生的通知單 DI 拿給收文那一支讀：讀回來要跟草稿一字不差，而且過得了官方 104 版 DTD。
期限用固定的時間算，不靠「現在」。
"""
from __future__ import annotations

import csv
import io
import json
import time
import zipfile

import pytest

from app.core import official_doc_di as di
from app.core import official_doc_incoming as inc
from app.core import official_doc_notice as nt
from app.core import official_doc_register as reg
from tests.test_authz_boundaries import _user_client
from tests.test_official_doc_exchange_package import _build, _zip

HOUR, DAY = 3600, 86400
FORM = {"kind": "meeting", "org": "嘉禾市資訊局", "subject": "資訊系統汰換工作會議", "date": "2027-01-15",
        "start": "14:30", "end": "16:00", "place": "本局第一會議室", "host": "王○○", "host_title": "局長",
        "contact": "李○○", "contact_title": "科員", "phone": "(02)0000-0000",
        "attendees": "嘉禾市政府、安心電腦股份有限公司", "observers": "嘉禾市東湖區公所", "cc": "本局秘書室",
        "notes": "請攜帶會議資料。\n會議室不提供紙杯。", "signature": "局長　王○○", "doc_date": "2027-01-04",
        "doc_no": "嘉資字第1160000001號", "attachment": "會議議程1份"}
CODES = {"嘉禾市資訊局": "Q3", "嘉禾市政府": "Q1", "嘉禾市東湖區公所": "Q2"}


@pytest.fixture(autouse=True)
def _clean_register(client):
    reg._conn().execute("DELETE FROM entries")
    yield
    reg._conn().execute("DELETE FROM entries")


# ------------------------------------------------------------------ 文書訊息檔與本文呈現檔

@pytest.mark.parametrize("code", list(di.DM_CODES))
def test_dm_is_declared_validates_and_is_read_back(code):
    res = _build(dm_code=code, dm_memo="更正說明二")
    z = _zip(res)
    assert res["valid"], res["errors"]
    assert z.namelist() == ["盤點.di", "盤點.sw", "盤點.dm"]
    assert '<!ENTITY 文書訊息表單 SYSTEM "盤點.dm" NDATA DM>' in z.read("盤點.di").decode()
    got = inc.read([("a.zip", res["zip"])])
    assert {"code": "dm_note", "args": [di.DM_CODES[code], "更正說明二"]} in got["notes"]
    assert not got["attachments"], "文書訊息檔不是附件"


def test_dm_with_attachments_and_presentation():
    res = _build(attachments=[("盤點_di.pdf", b"%PDF-1.4 a")], dm_code="4", presentation=b"%PDF-1.4 p")
    assert res["valid"], res["errors"]
    names = _zip(res).namelist()
    assert "盤點_di.pdf" in names and _zip(res).read("盤點_di.pdf") == b"%PDF-1.4 p"
    assert "盤點_ATTCH1.pdf" in names, "附件不可以跟本文呈現檔同名"
    got = inc.read([("a.zip", res["zip"])])
    assert got["presentation"] == "盤點_di.pdf"
    assert [a["status"] for a in got["attachments"]] == ["ok"]


def test_bad_dm_code_and_presentation_size():
    with pytest.raises(di.ExchangeError) as e:
        _build(dm_code="9")
    assert e.value.code == "bad_dm"
    with pytest.raises(di.ExchangeError) as e:
        _build(presentation=b"%PDF" + b"x" * di.EXCHANGE_MAX_BYTES)
    assert e.value.code == "too_big"


# ------------------------------------------------------------------ 通知單

@pytest.mark.parametrize("kind", list(nt.KINDS))
@pytest.mark.parametrize("change", [{}, {"notes": "只有一點"}, {"notes": "", "observers": "", "cc": "", "contact": "",
                                                             "signature": "", "doc_date": "", "doc_no": ""}])
def test_notice_di_validates_and_reads_back_the_same(kind, change):
    f = nt.parse({**FORM, "kind": kind, **change})
    res = di.pack_exchange(lambda n, d: (nt.build_di(f, "Q3", n, d), []), kind,
                           nt.recipients(f, di._Codes(CODES, None), lambda c: True), base="通知",
                           attachments=[("議程.pdf", b"%PDF-1.4")])
    assert res["valid"], res["errors"]
    got = inc.read([("a.zip", res["zip"])])
    assert got["text"] == nt.to_text(f)
    assert got["fields"]["org_code"] == "Q3" and got["fields"]["kind"] == nt.KINDS[kind][0]


def test_weekday_and_clock_are_computed():
    text = nt.to_text(nt.parse(FORM))
    assert "開會時間：中華民國116年1月15日（星期五）下午2時30分至下午4時" in text
    assert "中午12時" in nt.to_text(nt.parse({**FORM, "start": "12:00", "end": ""}))
    assert "上午0時5分" in nt.to_text(nt.parse({**FORM, "start": "00:05", "end": ""}))


def test_attendees_and_observers_are_originals_and_cc_are_copies():
    f = nt.parse({**FORM, "cc": "嘉禾市東湖區公所、本局秘書室", "observers": ""})
    by = {r["name"]: r for r in nt.recipients(f, di._Codes(CODES, None), lambda c: True)}
    assert by["嘉禾市政府"]["kind"] == "正本" and by["嘉禾市政府"]["included"]
    assert by["安心電腦股份有限公司"]["reason"] == "no_code"
    assert by["嘉禾市東湖區公所"]["kind"] == "副本" and by["本局秘書室"]["reason"] == "internal"


@pytest.mark.parametrize("change,code", [
    ({"host": ""}, "missing"), ({"date": "2027-02-30"}, "bad_date"), ({"start": "25:00"}, "bad_time"),
    ({"end": "14:30"}, "end_before_start"), ({"attendees": "、".join(f"單位{i}" for i in range(61))}, "too_many")])
def test_bad_notice_says_which(change, code):
    with pytest.raises(nt.NoticeError) as e:
        nt.parse({**FORM, **change})
    assert e.value.code == code


def test_notice_values_cannot_break_the_xml():
    f = nt.parse({**FORM, "subject": '<!ENTITY x "a"> & ]]> "測試"', "notes": "\x00控制字元"})
    data = nt.build_di(f)
    assert di.validate(data, "meeting") == (True, []) and data.count(b"<!ENTITY") == 0


def test_notice_endpoints(client):
    r = client.post("/tools/official-doc/notice/preview", json={**FORM, "org_codes": CODES})
    assert r.status_code == 200, r.text
    assert "嘉禾市資訊局　開會通知單" in r.json()["text"]
    r = client.post("/tools/official-doc/notice/preview", json={**FORM, "host": "", "place": ""})
    assert r.status_code == 400 and r.json()["detail"]["args"] == ["地點、主持人"]
    r = client.post("/tools/official-doc/notice/export", json={**FORM, "format": "di"})
    assert r.status_code == 200 and di.validate(r.content, "meeting") == (True, [])
    r = client.post("/tools/official-doc/notice/export", json={**FORM, "format": "odt"})
    assert r.status_code == 200 and zipfile.ZipFile(io.BytesIO(r.content)).read("mimetype")
    assert client.post("/tools/official-doc/notice/export", json={**FORM, "format": "exe"}).status_code == 400
    assert client.post("/tools/official-doc/notice/preview", json=[1]).status_code == 400
    assert client.post("/tools/official-doc/notice/package", data={"inputs": "{"}).status_code == 400
    r = client.post("/tools/official-doc/notice/package", data={"inputs": json.dumps({**FORM, "attendees": "甲", "observers": ""})})
    assert r.status_code == 400 and r.json()["detail"]["code"] == "no_recipient"


def test_package_registers_and_the_notice_can_be_reopened(client):
    raw = {**FORM, "org_codes": CODES}
    r = client.post("/tools/official-doc/notice/package",
                    data={"inputs": json.dumps(raw), "add_to_register": "true", "dm_code": "5"},
                    files=[("attachments", ("議程.txt", b"hi", "text/plain"))])
    assert r.status_code == 200 and r.headers["X-Jtdt-Di-Valid"] == "1", r.text
    rows = client.get("/tools/official-doc/register/list").json()["entries"]
    assert len(rows) == 1 and rows[0]["direction"] == "out" and rows[0]["subject"] == FORM["subject"]
    states = {x["name"]: x["state"] for x in rows[0]["recipients"]}
    assert states == {"嘉禾市政府": "waiting", "安心電腦股份有限公司": "paper", "嘉禾市東湖區公所": "waiting"}
    back = client.get(f"/tools/official-doc/register/{rows[0]['id']}").json()["notice"]
    assert back["place"] == FORM["place"] and back["org_codes"] == CODES
    # 沒勾就不登記
    client.post("/tools/official-doc/notice/package", data={"inputs": json.dumps(raw)})
    assert len(client.get("/tools/official-doc/register/list").json()["entries"]) == 1


# ------------------------------------------------------------------ 登記

def _add(owner=None, direction="out", **kw):
    kw.setdefault("subject", "測試公文")
    return reg.add(owner, direction, kw)


def _codes(e, at):
    return {d["code"]: d["state"] for d in reg.deadlines(e, at)}


def test_outgoing_deadlines_follow_the_terms():
    e = _add(event_at=time.time() - 1, recipients=[{"name": "甲", "state": "waiting"}])
    t0 = e["event_at"]
    assert _codes(e, t0 + HOUR) == {"check": "later", "paper": "later", "expire": "later", "download": "later"}
    assert _codes(e, t0 + 24 * HOUR)["check"] == "over" and _codes(e, t0 + 24 * HOUR)["paper"] == "later"
    assert _codes(e, t0 + 72 * HOUR)["paper"] == "over"
    assert _codes(e, t0 + 12 * DAY)["expire"] == "soon"
    assert _codes(e, t0 + 83 * DAY)["download"] == "soon"
    assert "download" not in _codes(e, t0 + 90 * DAY)
    assert _codes({**e, "track": False}, t0 + 5 * DAY) == {}
    assert _codes({**e, "status": "done"}, t0 + 5 * DAY) == {"download": "later"}


def test_every_recipient_confirmed_closes_it_and_undo_reopens():
    e = _add(recipients=[{"name": "甲"}, {"name": "乙"}])
    r = [{"name": "甲", "state": "received"}, {"name": "乙", "state": "waiting"}]
    assert reg.update(None, e["id"], {"recipients": r})["status"] == "open"
    r[1]["state"] = "paper"
    assert reg.update(None, e["id"], {"recipients": r})["status"] == "done"
    r[0]["state"] = "waiting"
    assert reg.update(None, e["id"], {"recipients": r})["status"] == "open"


def test_each_reminder_is_sent_once(monkeypatch):
    sent = []
    monkeypatch.setattr(reg, "_remind", lambda e, d: sent.append(d["code"]))
    e = _add(owner=7, event_at=time.time() - 1, recipients=[{"name": "甲"}])
    t0 = e["event_at"]
    for at in (HOUR, 25 * HOUR, 26 * HOUR, 73 * HOUR, 74 * HOUR, 12.5 * DAY, 13 * DAY, 84 * DAY, 85 * DAY):
        reg.run_reminders(t0 + at)
    assert sent == ["check", "paper", "expire", "download"]


def test_after_downtime_only_the_latest_is_sent(monkeypatch):
    sent = []
    monkeypatch.setattr(reg, "_remind", lambda e, d: sent.append(d["code"]))
    e = _add(owner=7, event_at=time.time() - 1, recipients=[{"name": "甲"}])
    reg.run_reminders(e["event_at"] + 13 * DAY)
    reg.run_reminders(e["event_at"] + 13 * DAY + HOUR)
    assert sent == ["expire"]


def test_due_date_reminds_the_day_before_and_again_when_changed(monkeypatch):
    sent = []
    monkeypatch.setattr(reg, "_remind", lambda e, d: sent.append((d["code"], d["state"])))
    e = _add(owner=7, direction="in", due_date="2027-03-10", track=False)
    end = reg._day_end("2027-03-10")
    reg.run_reminders(end - 2 * DAY)
    reg.run_reminders(end - HOUR)
    reg.run_reminders(end + HOUR)
    assert sent == [("due", "soon"), ("due", "over")]
    reg.update(7, e["id"], {"due_date": "2027-03-20"})
    reg.run_reminders(reg._day_end("2027-03-20") - HOUR)
    assert sent[-1] == ("due", "soon") and len(sent) == 3
    reg.update(7, e["id"], {"status": "done"})
    reg.run_reminders(reg._day_end("2027-03-20") + HOUR)
    assert len(sent) == 3, "辦完了就不再提醒"


def test_the_real_reminder_message(monkeypatch):
    """不 mock `_remind`：真的組出信，只換掉最後送出去的那一步。"""
    from app.core import seal_notify
    got = []
    monkeypatch.setattr(seal_notify, "_send", lambda ids, s, t, h="", i=None: got.append((ids, s, t, h)))
    e = _add(owner=7, event_at=time.time() - 1, subject="設備汰換", recipients=[{"name": "甲局"}, {"name": "乙局", "state": "received"}])
    assert reg.run_reminders(e["event_at"] + 73 * HOUR) == 1
    ids, subject, text, html = got[0]
    assert ids == [7] and "還沒接收的改寄紙本" in subject and "甲局" in text and "乙局" not in text
    assert "設備汰換" in html


@pytest.mark.parametrize("bad", [{"subject": ""}, {"subject": "a", "due_date": "2027/1/1"},
                                 {"subject": "a", "event_at": "x"}, {"subject": "a", "event_at": 9e12},
                                 {"subject": "a", "direction": "x"}])
def test_bad_entries_are_400(client, bad):
    r = client.post("/tools/official-doc/register", json={"direction": "in", **bad})
    assert r.status_code == 400, r.text


def test_register_crud_search_and_csv(client):
    base = "/tools/official-doc/register"
    e = client.post(base, json={"direction": "in", "subject": "=1+1", "org": "嘉禾市政府", "note": "50%_x"}).json()
    client.post(base, json={"direction": "out", "subject": "別的"})
    q = lambda **p: [x["subject"] for x in client.get(base + "/list", params=p).json()["entries"]]
    assert q(q="嘉禾") == ["=1+1"] and q(q="50%_") == ["=1+1"] and q(q="5_%") == [] and q(direction="out") == ["別的"]
    r = client.get(base + "/export.csv", params={"direction": "in"})
    rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
    assert len(rows) == 2 and not rows[1][5].startswith("="), "CSV 公式注入"
    assert client.post(f"{base}/{e['id']}", json={"due_date": "2027-01-01"}).json()["subject"] == "=1+1"
    assert client.delete(f"{base}/{e['id']}").status_code == 200
    assert client.get(f"{base}/{e['id']}").status_code == 404
    assert client.get(f"{base}/zz").status_code in (400, 404)
    reg._conn().execute("UPDATE entries SET deleted_at=? WHERE id=?", (time.time() - 366 * DAY, e["id"]))
    assert reg.purge_deleted() == 1


def test_nobody_else_can_see_or_change_an_entry(admin_session):
    admin, _u, _p = admin_session
    base = "/tools/official-doc/register"
    _, ca = _user_client("odreg_alice")
    _, cb = _user_client("odreg_bob")
    old = reg.add(None, "in", {"subject": "未啟用登入時的"})
    eid = ca.post(base, json={"direction": "in", "subject": "甲的公文"}).json()["id"]
    for other in (cb, admin):
        assert other.get(base + "/list").json()["entries"] == []
        assert "甲的公文" not in other.get(base + "/export.csv").text
        for i in (eid, old["id"]):
            assert other.get(f"{base}/{i}").status_code == 404
            assert other.post(f"{base}/{i}", json={"subject": "x"}).status_code == 404
            assert other.delete(f"{base}/{i}").status_code == 404
    assert ca.get(f"{base}/{eid}").json()["subject"] == "甲的公文"


def test_incoming_can_be_registered(client):
    f = nt.parse(FORM)
    r = client.post("/tools/official-doc/incoming/read", files=[("files", ("a.di", nt.build_di(f, "Q3"), "text/xml"))])
    assert r.status_code == 200, r.text
    uid = r.json()["upload_id"]
    r = client.post(f"/tools/official-doc/incoming/{uid}/register", json={"due_date": "2027-01-20", "subject": "假的"})
    assert r.status_code == 200, r.text
    e = client.get(f"/tools/official-doc/register/{r.json()['id']}").json()
    assert (e["subject"], e["org"], e["doc_no"], e["due_date"]) == (
        FORM["subject"], FORM["org"], FORM["doc_no"], "2027-01-20")
    assert client.post(f"/tools/official-doc/incoming/{uid}/register", json={"due_date": "bad"}).status_code == 400


@pytest.mark.parametrize("path", ["notice", "register"])
def test_pages_open(client, path):
    r = client.get(f"/tools/official-doc/{path}")
    assert r.status_code == 200 and "nonce=" in r.text
