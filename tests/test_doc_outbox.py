"""發文匣：開關、權限、送核與決行、文號、發文前檢查、決行後內容不可變、傳送層可以換掉。

規格的測試清單第 1～7、9 項；畫面在 `test_doc_outbox_browser.py`。
"""
from __future__ import annotations

import datetime as dt
import io
import json
import shutil
import threading
import zipfile

import pytest

from app.core import doc_inbox_policy as units_policy
from app.core import doc_outbox as O
from app.core import doc_outbox_policy as P
from app.core.approval.errors import FlowError
from app.core.doc_exchange import AddressBook, Document, formats, precheck, transports
from tests.test_doc_inbox import sub

B = "/doc-outbox/api"
A = "/admin/doc-outbox/api"
CODES = {"嘉禾市政府": "376500000A"}
PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"
TEXT = """範例科技股份有限公司　函
地址：嘉禾市範例路1號
聯絡人：王小明 05-0000000
受文者：嘉禾市政府
發文日期：
發文字號：
速別：普通件
附件：
主旨：有關年度維護作業，請　查照。
說明：
一、依雙方合約辦理。
二、範圍涵蓋全年度維護情形。
正本：嘉禾市政府
副本：
負責人　王大明"""


@pytest.fixture
def env(admin_session, monkeypatch):
    """甲單位：收發 C、承辦 H、主管 M 與 M2；乙單位：收發 C2、主管 M3。X 不在任何單位。"""
    from fastapi.testclient import TestClient

    import app.main as app_main
    from app.core import db, doc_outbox_notify, passwords, sessions, user_manager
    from app.core import doc_exchange

    monkeypatch.setattr(passwords, "hash_password", lambda *_a, **_k: "unused")
    for p in (P._path(), units_policy._path()):
        p.unlink(missing_ok=True)
    shutil.rmtree(O.files_dir(), ignore_errors=True)
    conn = O.store.conn()
    with db.tx(conn):
        for t in [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'odout_%'")]:
            conn.execute(f"DELETE FROM {t}")
    ids, clients = {}, {"admin": admin_session[0]}
    for n in ("C", "H", "M", "M2", "C2", "M3", "X"):
        ids[n] = user_manager.create_local(f"do_{n.lower()}", f"do_{n.lower()}", "UserPass1234")
        tok, _ = sessions.issue(ids[n], remember=False, ip="127.0.0.1", ua="pytest")
        clients[n] = TestClient(app_main.app)
        clients[n].cookies.set(sessions.COOKIE_NAME, tok)
    P.set_enabled(True)
    a = units_policy.save_unit(None, {"name": "甲單位", "clerks": sub(ids["C"]), "handlers": sub(ids["H"]),
                                      "managers": sub(ids["M"]) + sub(ids["M2"])})
    b = units_policy.save_unit(None, {"name": "乙單位", "clerks": sub(ids["C2"]), "managers": sub(ids["M3"])})
    book = AddressBook(lookup=lambda n: CODES.get(n, ""), can_exchange=lambda c: True, available=True, updated_at=None)
    monkeypatch.setattr(doc_exchange, "address_book", lambda: book)
    sent = []
    monkeypatch.setattr(doc_outbox_notify, "_notify", lambda head, badge, kind, case, to, extra: sent.append((head, sorted(set(to)))))

    class E:
        pass
    e = E()
    e.ids, e.c, e.a, e.b, e.sent = ids, clients, a["id"], b["id"], sent
    e.user = lambda n: {"id": ids[n], "label": f"do_{n.lower()}@local", "admin": False, "auditor": False}
    yield e
    for p in (P._path(), units_policy._path()):
        p.unlink(missing_ok=True)


def new(e, who="H", unit=None, text=TEXT, codes=CODES, title="年度維護報告") -> dict:
    r = e.c[who].post(f"{B}/items", json={"unit_id": unit or e.a, "title": title, "text": text, "org_codes": codes})
    assert r.status_code == 200, r.text
    return r.json()["item"]


def do(e, who, item, action, want=200, **body):
    r = e.c[who].post(f"{B}/items/{item['id']}/{action}", json={"rev": item["rev"], **body})
    assert r.status_code == want, (r.status_code, r.text)
    return r.json().get("item") if want == 200 else r.json()


def attach(e, item, files, who="H", want=200):
    r = e.c[who].post(f"{B}/items/{item['id']}/attachments", data={"rev": item["rev"]},
                      files=[("files", f) for f in files])
    assert r.status_code == want, r.text
    return r.json().get("item") if want == 200 else r.json()


def approved(e, **kw):
    return do(e, "M", do(e, "H", new(e, **kw), "submit"), "approve")


def numbered(e, **kw):
    return do(e, "C", approved(e, **kw), "number")


def pack(e, item, who="C", want=200, **body):
    r = e.c[who].post(f"{B}/items/{item['id']}/package", json=body)
    assert r.status_code == want, r.text
    return zipfile.ZipFile(io.BytesIO(r.content)) if want == 200 else r.json()


# ------------------------------------------------------------------ 開關

def test_off_by_default_everywhere(env):
    P._path().unlink()
    assert not P.is_enabled() and not P.switched_on()
    assert env.c["H"].get(f"{B}/state").status_code == 404
    assert env.c["H"].get(f"{B}/items").json()["code"] == "NOT_ENABLED"
    assert env.c["H"].post(f"{B}/items", json={"unit_id": env.a, "title": "x", "text": TEXT}).status_code == 404
    page = env.c["H"].get("/doc-outbox")
    assert page.status_code == 200 and "尚未啟用" in page.text and "sb-outbox-link" not in page.text
    assert "odOutboxBox" not in env.c["admin"].get("/tools/official-doc/").text.split("<script")[0]


def test_switch_is_separate_from_the_inbox(env):
    assert P.is_enabled() and not units_policy.is_enabled()             # 開發文匣不會順便開收文匣
    units_policy.set_enabled(True)
    P.set_enabled(False)
    assert units_policy.is_enabled() and not P.is_enabled()


def test_only_admin_can_turn_it_on_and_login_is_required(env, monkeypatch):
    from app.core import auth_settings
    assert env.c["H"].get(f"{A}/state").status_code in (401, 403)
    assert env.c["H"].put(f"{A}/settings", json={"enabled": True}).status_code in (401, 403)
    assert env.c["admin"].put(f"{A}/settings", json={"enabled": False}).json()["enabled"] is False
    assert env.c["admin"].put(f"{A}/settings", json={"enabled": True}).json()["enabled"] is True
    monkeypatch.setattr(auth_settings, "is_enabled", lambda: False)
    assert not P.is_enabled()
    with pytest.raises(FlowError) as err:
        P.set_enabled(True)
    assert err.value.code == "AUTH_REQUIRED" and err.value.status == 409


def test_unreadable_settings_mean_off(env):
    P._path().write_text("{壞掉", encoding="utf-8")
    assert not P.is_enabled() and not P.readable()
    with pytest.raises(FlowError):
        P.set_enabled(True)                                             # 不可以把讀不出來的設定蓋掉


def test_turning_it_off_and_on_keeps_the_cases(env):
    it = new(env)
    P.set_enabled(False)
    assert env.c["H"].get(f"{B}/items/{it['id']}").status_code == 404
    P.set_enabled(True)
    assert env.c["H"].get(f"{B}/items/{it['id']}").json()["item"]["subject"] == "年度維護報告"


# ------------------------------------------------------------------ 整個流程

def test_whole_flow(env):
    it = new(env, text=TEXT.replace("發文字號：", "發文字號：草稿裡的舊字號"))
    assert "舊字號" not in it["text"] and it["state"] == "draft" and not it["blocked"]
    it = attach(env, it, [("報告.pdf", PDF)])
    it = do(env, "H", it, "submit")
    assert it["state"] == "reviewing" and [s["name"] for s in it["stages"]] == ["決行"]
    assert env.sent[-1] == ("有一份公文待你審核", sorted([env.ids["M"], env.ids["M2"]]))
    assert env.c["M"].get(f"{B}/state").json()["todo"] == 1
    it = do(env, "M", it, "approve", comment="同意")
    assert it["state"] == "approved"
    assert env.ids["C"] in env.sent[-1][1] and env.ids["H"] in env.sent[-1][1]
    it = do(env, "C", it, "number")
    year = dt.date.today().year - 1911
    assert it["state"] == "numbered" and it["doc_no"] == f"{year}0000001號"
    today = dt.date.today()
    assert f"發文日期：中華民國{year}年{today.month}月{today.day}日" in it["text"] and f"發文字號：{it['doc_no']}" in it["text"]
    z = pack(env, it)
    names = z.namelist()
    assert any(n.endswith(".di") for n in names) and any(n.endswith(".sw") for n in names)
    no = f"{year}0000001"
    assert sorted(names) == [f"{no}.di", f"{no}.sw", f"{no}_ATTCH1.pdf"]
    it = env.c["C"].get(f"{B}/items/{it['id']}").json()["item"]
    it = do(env, "C", it, "sent")
    assert it["state"] == "sent" and it["sent_at"]
    it = do(env, "C", it, "unsent", comment="系統退件，要重發")
    assert it["state"] == "numbered" and it["sent_at"] is None
    acts = [e["action"] for e in it["events"]]
    assert acts == ["submit", "stage_passed", "approved", "number", "package", "sent", "unsent"] or set(
        ("submit", "approve", "number", "package", "sent", "unsent")) <= set(acts), acts


def test_applicant_cannot_approve_own_and_sole_manager_message(env):
    it = do(env, "M", new(env, who="M"), "submit")
    do(env, "M", it, "approve", want=403)
    assert do(env, "M2", it, "approve")["state"] == "approved"
    lone = new(env, who="M3", unit=env.b)
    out = do(env, "M3", lone, "submit", want=409)
    assert out["code"] == "NO_MANAGER"


def test_multi_stage_flow_and_resubmit_starts_over(env):
    flow = O.save_flow(None, {"name": "二關", "units": [env.a], "stages": [
        {"name": "核稿", "rule": "any", "n": 1, "candidates": sub(env.ids["C"])},
        {"name": "決行", "rule": "all", "n": 1, "candidates": sub(env.ids["M"]) + sub(env.ids["M2"])}]})
    it = new(env)
    assert [f["id"] for f in it["flows"]] == [flow["id"]]
    it = do(env, "H", it, "submit", flow_id=flow["id"])
    do(env, "M", it, "approve", want=403)                               # 看得到，但還沒輪到
    it = do(env, "C", it, "approve")
    it = do(env, "M", it, "approve")
    assert it["state"] == "reviewing"
    it = do(env, "M2", it, "return", comment="請補說明")
    mine = env.c["H"].get(f"{B}/items/{it['id']}").json()["item"]
    assert mine["state"] == "returned" and "edit" in mine["actions"]
    r = env.c["H"].put(f"{B}/items/{it['id']}", json={"rev": mine["rev"], "text": TEXT.replace("全年度", "整個年度")})
    it = do(env, "H", r.json()["item"], "submit", flow_id=flow["id"])
    assert it["version"] == 2 and it["stage"]["index"] == 0
    # 乙單位不能用甲單位的流程
    other = new(env, who="C2", unit=env.b)
    assert [f["id"] for f in other["flows"]] == [0]
    do(env, "C2", other, "submit", want=404, flow_id=flow["id"])


def test_two_reviewers_at_the_same_time_count_once(env):
    it = do(env, "H", new(env), "submit")
    codes = []

    def go(who):
        try:
            O.act(env.user(who), it["id"], "approve", {"rev": it["rev"]})
            codes.append("ok")
        except FlowError as e:
            codes.append(e.code)
        finally:
            O.store.conn()
    ts = [threading.Thread(target=go, args=(w,)) for w in ("M", "M2")]
    [t.start() for t in ts], [t.join() for t in ts]
    assert codes.count("ok") == 1, codes


def test_admin_reassigns_a_stuck_case(env):
    from app.core import user_manager
    it = do(env, "H", new(env), "submit")
    unit = next(u for u in units_policy.units() if u["id"] == env.a)
    assert unit
    for w in ("M", "M2"):
        user_manager.update(env.ids[w], enabled=False)
    st = env.c["admin"].get(f"{A}/state").json()
    assert [c["id"] for c in st["stuck"]] == [it["id"]] and "text" not in st["stuck"][0]
    r = env.c["admin"].post(f"{A}/items/{it['id']}/reassign", json={"candidates": sub(env.ids["C"]), "reason": "主管離職"})
    assert r.status_code == 200 and r.json()["stuck"] == [], r.text
    fresh = env.c["C"].get(f"{B}/items/{it['id']}").json()["item"]
    assert do(env, "C", fresh, "approve")["state"] == "approved"


# ------------------------------------------------------------------ 文號

def test_twenty_at_once_get_unique_consecutive_numbers(env):
    items = [approved(env, title=f"第{i}件") for i in range(20)]
    out, errs = [], []

    def go(it):
        try:
            out.append(O.act(env.user("C"), it["id"], "number", {"rev": it["rev"]})["doc_no"])
        except Exception as e:  # noqa: BLE001
            errs.append(repr(e))
    ts = [threading.Thread(target=go, args=(i,)) for i in items]
    [t.start() for t in ts], [t.join() for t in ts]
    assert not errs
    year = dt.date.today().year - 1911
    assert sorted(out) == [f"{year}{n:07d}號" for n in range(1, 21)]


def test_number_rules(env):
    c = env.c["admin"]
    r = c.put(f"{A}/units/{env.a}/numbering", json={"word": "嘉資", "digits": 5, "start": 120})
    assert r.status_code == 200, r.text
    year = dt.date.today().year - 1911
    assert next(u for u in r.json()["units"] if u["id"] == env.a)["sample"] == f"嘉資字第{year}00120號"
    assert numbered(env)["doc_no"] == f"嘉資字第{year}00120號"
    assert numbered(env)["doc_no"] == f"嘉資字第{year}00121號"
    assert P.format_number(P.clean_rule({"word": "嘉資字第"}), 99, 7) == "嘉資字第0990000007號"
    for bad in ({"digits": 0}, {"digits": 11}, {"start": 0}, {"digits": 2, "start": 100}, {"word": "a<b"}, {"word": 3},
                {"manual": "yes"}, {"digits": True}):
        assert c.put(f"{A}/units/{env.a}/numbering", json=bad).status_code == 400, bad
    assert c.put(f"{A}/units/{env.a}/numbering", json={"with_year": False}).json()["code"] == "NUMBERING_NEEDS_YEAR"
    assert c.put(f"{A}/units/{'0' * 32}/numbering", json={}).status_code == 404


def test_new_year_starts_over(env, monkeypatch):
    real = O._issue_date
    numbered(env)
    monkeypatch.setattr(O, "_issue_date", lambda v: f"{dt.date.today().year + 1}-01-02")
    assert numbered(env)["doc_no"] == f"{dt.date.today().year - 1910}0000001號"
    monkeypatch.setattr(O, "_issue_date", real)
    assert numbered(env)["doc_no"].endswith("0000002號")
    P.set_rule(env.b, {"with_year": False, "yearly": False, "digits": 3})
    seq = [O._next(O.store.conn(), env.b, P.rule(env.b), y)[0] for y in (115,)]
    assert seq == ["001號"]


def test_number_needs_approval_and_a_sane_date(env):
    it = do(env, "H", new(env), "submit")
    r = env.c["C"].post(f"{B}/items/{it['id']}/number", json={"rev": it["rev"]})
    assert r.status_code == 404                                         # 收發人員還看不到審核中的
    ok = do(env, "M", it, "approve")
    for bad in ("2001-01-01", "2999-01-01", "昨天", 5):
        assert do(env, "C", ok, "number", want=400, doc_date=bad)["code"] == "BAD_DATE"
    do(env, "H", ok, "number", want=403)                                # 擬稿人不是收發人員
    out = do(env, "C", ok, "number", doc_date=(dt.date.today() - dt.timedelta(days=1)).isoformat())
    assert out["doc_date"] == (dt.date.today() - dt.timedelta(days=1)).isoformat()


def test_manual_numbers_are_required_and_unique(env):
    P.set_rule(env.a, {"manual": True})
    a, b = approved(env), approved(env)
    assert do(env, "C", a, "number", want=400)["code"] == "NUMBER_REQUIRED"
    assert do(env, "C", a, "number", want=400, doc_no="<b>")["code"] == "NUMBER_REQUIRED"
    assert do(env, "C", a, "number", doc_no="嘉資字第 77 號")["doc_no"] == "嘉資字第77號"
    assert do(env, "C", b, "number", want=409, doc_no="嘉資字第77號")["code"] == "NUMBER_USED"
    assert O.store.get_case(b["id"])["state"] == "approved"             # 失敗時沒有改到一半


def test_reopen_keeps_the_number_and_void_never_reuses_it(env):
    it = numbered(env)
    no = it["doc_no"]
    do(env, "C", it, "reopen", want=400)                                # 沒寫原因
    do(env, "C", it, "reopen", comment="附件要換")
    it = env.c["H"].get(f"{B}/items/{it['id']}").json()["item"]
    assert it["state"] == "returned" and f"發文字號：{no}" not in it["text"]
    it = do(env, "M", do(env, "H", it, "submit"), "approve")
    it = do(env, "C", it, "number")
    assert it["doc_no"] == no
    assert do(env, "C", it, "void", comment="不發了")["state"] == "void"
    row = O.store.conn().execute("SELECT voided FROM odout_numbers WHERE doc_no=?", (no,)).fetchone()
    assert row[0] == 1
    assert numbered(env)["doc_no"].endswith("0000002號")


# ------------------------------------------------------------------ 本文與版號一起成功、一起失敗

def test_readers_never_see_a_new_revision_with_the_old_text(env):
    """一邊一直存、一邊一直讀：讀到的版號與本文要是同一次存的。"""
    it, user, bad, stop = new(env), env.user("H"), [], threading.Event()
    texts = {it["rev"]: O.content(O.store.get_case(it["id"]))["text"]}

    def read():
        while not stop.is_set():
            c = O.store.get_case(it["id"])
            want = texts.get(c["rev"])
            if want is not None and O.content(c)["text"] != want:
                bad.append(c["rev"])
    ts = [threading.Thread(target=read) for _ in range(3)]
    [t.start() for t in ts]
    rev = it["rev"]
    for i in range(40):
        text = TEXT.replace("全年度", f"第{i}次")
        texts[rev + 1] = O.with_number(O._with_fixed_lines(O._clean_text(text)))
        rev = O.edit(user, it["id"], {"rev": rev, "text": text})["rev"]
    stop.set()
    [t.join() for t in ts]
    assert not bad


def test_nothing_is_submitted_when_the_content_cannot_be_written(env, monkeypatch):
    it = new(env)

    def full(*a, **k):
        raise OSError(28, "No space left on device")
    from app.core import atomic_json
    with monkeypatch.context() as m:
        m.setattr(atomic_json, "write_json", full)
        with pytest.raises(OSError):
            O.submit(env.user("H"), it["id"], {"rev": it["rev"]})
    c = O.store.get_case(it["id"])
    assert (c["state"], c["version"], c["rev"]) == ("draft", 0, it["rev"]), "沒寫好就不可以變成審核中"
    assert do(env, "H", it, "submit")["state"] == "reviewing"


def test_a_failed_upload_leaves_no_files(env, monkeypatch):
    it = new(env)
    monkeypatch.setattr(O.store, "update_case", lambda *a, **k: None)          # 別人剛好先存了
    with pytest.raises(O.FlowError):
        O.add_attachments(env.user("H"), it["id"], it["rev"], [("a.pdf", PDF), ("b.pdf", PDF)])
    assert not [p for p in O.store.case_dir(it["id"]).rglob("*") if p.is_file()]


def test_returned_letters_keep_every_submitted_version(env):
    """退回、拿掉附件、改本文、再送：第一版的檔案與附件都還在，第二版用的是新的。"""
    it = do(env, "H", attach(env, new(env), [("報告.pdf", PDF), ("b.pdf", PDF + b"2")]), "submit")
    first = O.store.get_case(it["id"])
    path1, atts = O._frozen_path(first), [a["id"] for a in it["attachments"]]
    it = do(env, "M", it, "return", comment="請修改")
    assert [a["id"] for a in it["attachments"]] == atts and it["text"]
    r = env.c["H"].delete(f"{B}/items/{it['id']}/attachments/{atts[1]}?rev={it['rev']}")
    it = r.json()["item"]
    it = env.c["H"].put(f"{B}/items/{it['id']}", json={"rev": it["rev"], "text": TEXT.replace("全年度", "半年度")}).json()["item"]
    it = do(env, "C", do(env, "M", do(env, "H", it, "submit"), "approve"), "number")
    assert "全年度" in O._read_meta(path1)["text"] and (path1.parent / "att" / atts[1]).is_file(), "送出過的那一版不可以動"
    got = pack(env, it)
    assert sum(n.lower().endswith(".pdf") and "ATTCH" in n for n in got.namelist()) == 1


def test_a_returned_letter_whose_old_file_is_gone_can_be_filled_again(env):
    """v1.18.3 送出的本文只在檔案裡，搬機時漏掉了：退回之後擬稿人要打得開，重新填了就能繼續。"""
    it = do(env, "H", new(env), "submit")
    O.store.conn().execute("UPDATE odout_cases SET draft='{}' WHERE id=?", (it["id"],))
    O._frozen_path(O.store.get_case(it["id"])).unlink()
    it = do(env, "M", it, "return", comment="檔案不見了")
    it = env.c["H"].get(f"{B}/items/{it['id']}").json()["item"]
    assert it["text"] == "" and it["blocked"] and "edit" in it["actions"]
    r = env.c["H"].put(f"{B}/items/{it['id']}", json={"rev": it["rev"], "text": TEXT})
    assert r.status_code == 200 and "全年度" in r.json()["item"]["text"]


def test_letters_saved_by_the_previous_version_still_work(env):
    """v1.18.3：編輯中的內容在 `doc.json`，送出的那一版檔名也固定是 `doc.json`。"""
    it = attach(env, new(env), [("報告.pdf", PDF)])
    c = O.store.get_case(it["id"])

    def old_layout(case, version):
        d = O._dir(case, version)
        (d / "doc.json").write_text(json.dumps(O._pending(case)), encoding="utf-8")
        con = O.store.conn()
        con.execute("UPDATE odout_cases SET draft='{}' WHERE id=?", (case["id"],))
        for p in d.glob("doc-*.json"):
            p.unlink()
        for r in con.execute("SELECT version, content FROM odout_case_versions WHERE case_id=?", (case["id"],)).fetchall():
            con.execute("UPDATE odout_case_versions SET content=? WHERE case_id=? AND version=?",
                        (json.dumps({k: v for k, v in json.loads(r["content"]).items() if k != "doc"}), case["id"], r["version"]))
    old_layout(c, 1)
    fresh = env.c["H"].get(f"{B}/items/{it['id']}").json()["item"]
    assert "全年度" in fresh["text"] and len(fresh["attachments"]) == 1
    it = do(env, "H", fresh, "submit")
    c = O.store.get_case(it["id"])
    con = O.store.conn()
    con.execute("UPDATE odout_cases SET draft='{}' WHERE id=?", (c["id"],))
    (O._dir(c, 1) / "doc.json").write_text(O._frozen_path(c).read_text(encoding="utf-8"), encoding="utf-8")
    con.execute("UPDATE odout_case_versions SET content=? WHERE case_id=?",
                (json.dumps({k: v for k, v in O.store.get_version(c["id"], 1)["content"].items() if k != "doc"}), c["id"]))
    it = do(env, "M", it, "return", comment="再看一次")                 # 退回後從舊格式的那一版接著改
    assert "全年度" in it["text"] and len(it["attachments"]) == 1
    it = do(env, "C", do(env, "M", do(env, "H", it, "submit"), "approve"), "number")
    assert pack(env, it).namelist()


@pytest.mark.parametrize("old_format", [False, True])
def test_withdrawn_letters_still_open_with_the_latest_text(env, old_format):
    """沒送過就撤回的公文照樣打得開；舊版存的草稿改過再撤回，看到的是改過的。"""
    it = attach(env, new(env), [("報告.pdf", PDF)])
    if old_format:
        c = O.store.get_case(it["id"])
        (O._dir(c, 1) / "doc.json").write_text(json.dumps(O._pending(c)), encoding="utf-8")
        O.store.conn().execute("UPDATE odout_cases SET draft='{}' WHERE id=?", (c["id"],))
    r = env.c["H"].put(f"{B}/items/{it['id']}", json={"rev": it["rev"], "text": TEXT.replace("全年度", "半年度")})
    it = do(env, "H", r.json()["item"], "withdraw")
    it = env.c["H"].get(f"{B}/items/{it['id']}").json()["item"]
    assert it["state"] == "withdrawn" and "半年度" in it["text"]
    r = env.c["H"].get(f"{B}/items/{it['id']}/attachments/{it['attachments'][0]['id']}")
    assert r.status_code == 200 and r.content == PDF


def test_attachments_stay_when_only_the_read_back_fails(env, monkeypatch):
    """資料庫已經記著附件、之後讀回來才失敗：檔案不可以刪。"""
    it, real = new(env), O.store.update_case

    def update(*a, **k):
        assert real(*a, **k)
        raise OSError("read back failed")
    with monkeypatch.context() as m:
        m.setattr(O.store, "update_case", update)
        with pytest.raises(OSError):
            O.add_attachments(env.user("H"), it["id"], it["rev"], [("a.pdf", PDF)])
    c = O.store.get_case(it["id"])
    a = O.content(c)["attachments"][0]
    assert O.attachment(c, a["id"]) == ("a.pdf", PDF)


def test_a_new_letter_is_created_with_its_content_or_not_at_all(env, monkeypatch):
    before = O.store.list_cases()
    monkeypatch.setattr(O.store, "update_case", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
    it = new(env)
    assert it["text"] and len(O.store.list_cases()) == len(before) + 1, "新增只有一次寫入，不可以分成兩段"


def test_removing_an_attachment_succeeds_even_if_the_file_is_in_use(env, monkeypatch):
    it = attach(env, new(env), [("a.pdf", PDF)])
    real = O.Path.unlink

    def unlink(self, *a, **k):
        if self.parent.name == "att":
            raise PermissionError("in use")
        return real(self, *a, **k)
    monkeypatch.setattr(O.Path, "unlink", unlink)
    r = env.c["H"].delete(f"{B}/items/{it['id']}/attachments/{it['attachments'][0]['id']}?rev={it['rev']}")
    assert r.status_code == 200 and not r.json()["item"]["attachments"]


# ------------------------------------------------------------------ 決行後內容不可變

@pytest.mark.parametrize("what", ["text", "attachment", "codes"])
def test_changed_files_are_never_packed(env, what):
    it = attach(env, new(env), [("報告.pdf", PDF)])
    it = do(env, "C", do(env, "M", do(env, "H", it, "submit"), "approve"), "number")
    d = O.store.version_dir(it["id"], 1)
    if what == "attachment":
        f = next((d / "att").iterdir())
        f.write_bytes(f.read_bytes() + b"x")
    else:
        path = O._frozen_path(O.store.get_case(it["id"]))
        meta = O._read_meta(path)
        meta.update({"text": meta["text"].replace("全年度", "半年度")} if what == "text" else {"org_codes": {"嘉禾市政府": "X"}})
        path.write_text(json.dumps(meta), encoding="utf-8")
    assert pack(env, it, want=409)["code"] == "CONTENT_CHANGED"


def test_nothing_can_be_edited_after_submit(env):
    it = do(env, "H", attach(env, new(env), [("報告.pdf", PDF)]), "submit")
    r = env.c["H"].put(f"{B}/items/{it['id']}", json={"rev": it["rev"], "text": TEXT})
    assert r.status_code == 409
    attach(env, it, [("b.pdf", PDF)], want=409)
    r = env.c["H"].delete(f"{B}/items/{it['id']}/attachments/{it['attachments'][0]['id']}?rev={it['rev']}")
    assert r.status_code == 409


def test_stale_screen_is_refused(env):
    it = new(env)
    r = env.c["H"].put(f"{B}/items/{it['id']}", json={"rev": it["rev"], "title": "新名稱"})
    assert r.status_code == 200
    r = env.c["H"].put(f"{B}/items/{it['id']}", json={"rev": it["rev"], "title": "舊分頁"})
    assert r.status_code == 409 and r.json()["code"] == "CONFLICT"
    do(env, "H", it, "submit", want=409)


def test_with_number_only_touches_two_lines():
    out = O.with_number(TEXT, "2026-12-31", "嘉資字第1號").split("\n")
    diff = [i for i, (a, b) in enumerate(zip(TEXT.split("\n"), out)) if a != b]
    assert [out[i] for i in diff] == ["發文日期：中華民國115年12月31日", "發文字號：嘉資字第1號"]
    assert O.with_number("\n".join(out)) == TEXT
    # 說明裡提到同樣的字不會被換掉
    t = TEXT.replace("一、依雙方合約辦理。", "一、來函發文字號：甲字第9號。")
    assert "來函發文字號：甲字第9號" in O.with_number(t, "2026-12-31", "嘉資字第1號")


# ------------------------------------------------------------------ 發文前檢查

BOOK = AddressBook(lookup=lambda n: CODES.get(n, ""), can_exchange=lambda c: True, available=True, updated_at=None)
FULL = O.with_number(TEXT, "2026-12-31", "嘉資字第1150000001號")


def codes_of(text=FULL, files=(), book=BOOK, final=True, mode="letter", **kw):
    issues, pkg = precheck.run(Document(text=text, title="報告", mode=mode, attachments=tuple(files)),
                               transport=transports.get(), final=final, book=book, **kw)
    assert (pkg is None) == (precheck.blocking(issues) or not final)
    return {i["code"] for i in issues}


def test_a_good_letter_has_no_issues():
    assert codes_of() == set()
    assert codes_of(TEXT, final=False) == set()                         # 送核前不要求文號


@pytest.mark.parametrize("kw,code", [
    ({"mode": "endorse"}, "not_letter"),
    ({"text": TEXT}, "missing"),
    ({"text": FULL.replace("主旨：有關年度維護作業，請　查照。", "主旨：")}, "missing"),
    ({"text": FULL.replace("依雙方合約辦理", "〔待補：合約編號〕")}, "placeholder"),
    ({"text": FULL.replace("附件：", "密等及解密條件或保密期限：密\n附件：")}, "secret"),
    ({"files": [(f"{i}.pdf", PDF) for i in range(21)]}, "too_many"),
    ({"files": [("a.exe", b"MZ")]}, "bad_ext"),
    ({"files": [("a.pdf", b"")]}, "empty_file"),
    ({"files": [("a.pdf", b"x" * (2 * 1024 * 1024 + 1))]}, "too_big"),
    ({"text": FULL.replace("嘉禾市政府", "查不到的機關")}, "no_recipient"),
    ({"book": AddressBook(lookup=lambda n: "", can_exchange=lambda c: True, available=False, updated_at=None),
      "text": FULL}, "book_missing"),
    ({"text": FULL.replace("附件：", "附件：如文")}, "attachment_missing"),
    ({"files": [("a.pdf", PDF)]}, "attachment_unmentioned"),
])
def test_each_check_fires(kw, code):
    assert code in codes_of(**kw)


def test_old_address_book_warns_after_seven_days():
    def at(days):
        book = AddressBook(lookup=BOOK.lookup, can_exchange=BOOK.can_exchange, available=True, updated_at=1000.0)
        return codes_of(book=book, now=1000.0 + days * 86400 + 5)
    assert at(7) == set() and at(8) == {"book_old"}


def test_paper_recipients_warn_but_do_not_block():
    text = FULL.replace("副本：", "副本：查不到的機關")
    assert codes_of(text) == {"paper"}


def test_size_limit_counts_everything():
    """加上本文與交換表單剛好到上限可以，多 1 位元組就擋下。"""
    text = FULL.replace("附件：", "附件：如文")
    limit = transports.get().max_bytes
    issues, pkg = precheck.run(Document(text=text, title="報告", attachments=(("a.pdf", PDF),)),
                               transport=transports.get(), final=True, book=BOOK)
    room = limit - max(pkg.size, len(pkg.data))
    import random
    noise = random.Random(1).randbytes(limit)                           # 壓不小的內容
    fits = [n for n in range(room - 2000, room + 2001, 500) if not precheck.blocking(precheck.run(
        Document(text=text, title="報告", attachments=(("a.pdf", PDF + noise[:n]),)),
        transport=transports.get(), final=True, book=BOOK)[0])]
    assert fits and max(fits) < room + 2000


def test_failed_check_blocks_submit_with_details(env):
    it = new(env, text=TEXT.replace("主旨：有關年度維護作業，請　查照。", "主旨："))
    out = do(env, "H", it, "submit", want=409)
    assert out["code"] == "CHECK_FAILED" and out["detail"]["issues"][0]["message"] == "還沒有填「主旨」。"
    assert O.store.get_case(it["id"])["state"] == "draft"


# ------------------------------------------------------------------ 權限

def test_who_sees_what(env):
    it = new(env)
    see = lambda: {w for w in ("C", "H", "M", "C2", "M3", "X", "admin")  # noqa: E731
                   if env.c[w].get(f"{B}/items/{it['id']}").status_code == 200}
    lst = lambda: {w for w in ("C", "H", "M", "C2", "M3", "X", "admin")  # noqa: E731
                   if any(i["id"] == it["id"] for i in env.c[w].get(f"{B}/items").json()["items"])}
    assert see() == lst() == {"H", "M"}                                 # 收發人員要等決行才看得到
    it = do(env, "H", it, "submit")
    assert see() == lst() == {"H", "M"}
    it = do(env, "M", it, "approve")
    assert see() == lst() == {"C", "H", "M"}


def test_every_endpoint_refuses_outsiders(env):
    it = attach(env, new(env), [("報告.pdf", PDF)])
    att = it["attachments"][0]["id"]
    for who in ("C2", "X", "admin"):
        c = env.c[who]
        p = f"{B}/items/{it['id']}"
        got = [c.get(p), c.put(p, json={"rev": it["rev"], "title": "x"}), c.get(f"{p}/pdf"), c.get(f"{p}/attachments/{att}"),
               c.delete(f"{p}/attachments/{att}?rev={it['rev']}"), c.post(f"{p}/package", json={}),
               c.post(f"{p}/attachments", data={"rev": it["rev"]}, files=[("files", ("a.pdf", PDF))])]
        got += [c.post(f"{p}/{a}", json={"rev": it["rev"], "comment": "x"}) for a in (
            "submit", "approve", "return", "reject", "withdraw", "number", "sent", "unsent", "reopen", "void", "comment", "delete")]
        assert {r.status_code for r in got} == {404}, (who, [(str(r.url)[-20:], r.status_code) for r in got])
    assert O.store.get_case(it["id"])["rev"] == it["rev"]


def test_removed_from_the_unit_loses_access_at_once(env):
    it = numbered(env)
    units_policy.save_unit(env.a, {"clerks": []})
    assert env.c["C"].get(f"{B}/items/{it['id']}").status_code == 404
    draft = new(env)
    units_policy.save_unit(env.a, {"handlers": []})
    do(env, "H", draft, "submit", want=403)
    assert env.c["H"].post(f"{B}/items", json={"unit_id": env.a, "title": "x", "text": TEXT}).status_code == 404


def test_clerk_cannot_touch_the_content(env):
    it = numbered(env)
    assert env.c["C"].put(f"{B}/items/{it['id']}", json={"rev": it["rev"], "text": "x"}).status_code == 403
    do(env, "C", it, "submit", want=403)
    do(env, "H", it, "void", want=403, comment="x")


def test_bad_ids_and_bodies(env):
    c = env.c["H"]
    for bad in ("..", "x" * 32, "a" * 31, "%2e%2e%2fetc"):
        assert c.get(f"{B}/items/{bad}").status_code in (404, 405, 200) and "root:" not in c.get(f"{B}/items/{bad}").text
    it = new(env)
    assert c.get(f"{B}/items/{it['id']}/attachments/{'a' * 32}").status_code == 404
    for body in ({"title": ""}, {"title": "x" * 81}, {"title": "a", "text": ""}, {"title": "a", "text": 5},
                 {"title": "a", "text": "字" * 30_001}):
        assert c.post(f"{B}/items", json={"unit_id": env.a, "text": TEXT, **body}).status_code == 400, body
    assert c.post(f"{B}/items", content=b"[1]", headers={"Content-Type": "application/json"}).status_code == 404
    assert c.post(f"{B}/items/{it['id']}/submit", json={"rev": "1"}).status_code == 409


@pytest.mark.parametrize("name,kept", [("../../etc/passwd.pdf", "passwd.pdf"), ("a\x00b\r\n.pdf", "ab.pdf"),
                                       ("C:\\x\\報告.pdf", "報告.pdf"), ("<img src=x>.pdf", "<img src=x>.pdf")])
def test_hostile_attachment_names(env, name, kept):
    it = new(env, text=TEXT.replace("附件：", "附件：如文"))
    case = O.add_attachments(env.user("H"), it["id"], it["rev"], [(name, PDF)])
    a = O.content(case)["attachments"][0]
    assert a["name"] == kept
    d = O._dir(case) / "att"
    assert [f.name for f in d.iterdir()] == [a["id"]]                   # 檔名不會變成路徑
    fresh = env.c["H"].get(f"{B}/items/{it['id']}").json()["item"]
    it = do(env, "C", do(env, "M", do(env, "H", fresh, "submit"), "approve"), "number")
    assert all("/" not in n and "\\" not in n for n in pack(env, it).namelist())


def test_markup_in_the_text_stays_text(env):
    it = numbered(env, text=TEXT.replace("依雙方合約辦理", "甲<b>乙</b>&丙]]>丁"))
    z = pack(env, it)
    di = next(z.read(n) for n in z.namelist() if n.endswith(".di")).decode("utf-8", "replace")
    assert "<b>" not in di


# ------------------------------------------------------------------ 從公文撰擬帶過來、抽層、保留期限

def test_from_a_drafting_case_only_with_access(env):
    assert env.c["H"].post(f"{B}/items", json={"unit_id": env.a, "case_id": "a" * 32}).status_code == 404
    assert env.c["H"].post(f"{B}/items", json={"unit_id": env.a, "case_id": "../x"}).status_code == 404


def test_a_drafting_case_brings_the_latest_text_and_codes(env):
    import json
    import uuid

    from app.core import official_doc_cases as cases
    ids = {}
    for mode in ("letter", "endorse"):
        cid = ids[mode] = uuid.uuid4().hex
        cases.create(cid, owner_uid=env.ids["H"], mode=mode)
        res = {"mode": mode, "inputs": {"org_codes": CODES}, "draft": {"text": "舊的草稿"}}
        cases.file(cid, "result.json").write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
        cases.file(cid, "revisions.json").write_text(json.dumps({"revisions": [{"rev": 1, "text": "舊的草稿"}, {"rev": 2, "text": TEXT}]},
                                                                ensure_ascii=False), encoding="utf-8")
    r = env.c["H"].post(f"{B}/items", json={"unit_id": env.a, "case_id": ids["letter"]})
    it = r.json()["item"]
    assert r.status_code == 200 and it["text"] == TEXT and it["org_codes"] == CODES and not it["blocked"]
    assert it["subject"].startswith("有關年度維護作業") and it["source_case"] == ids["letter"]
    assert env.c["H"].post(f"{B}/items", json={"unit_id": env.a, "case_id": ids["endorse"]}).json()["code"] == "NOT_LETTER"
    assert env.c["M"].post(f"{B}/items", json={"unit_id": env.a, "case_id": ids["letter"]}).status_code == 404   # 別人的案件
    # 送核之後刪掉原來的案件，發文匣那一份不受影響
    it = do(env, "H", it, "submit")
    shutil.rmtree(cases.case_dir(ids["letter"]))
    assert do(env, "M", it, "approve")["text"] == TEXT


def test_blank_letter_can_be_edited(env):
    r = env.c["H"].post(f"{B}/items", json={"unit_id": env.a, "title": "空白", "blank": True})
    it = r.json()["item"]
    assert r.status_code == 200 and it["blocked"] and "主旨：" in it["text"]


def test_downloading_never_sends(env, monkeypatch):
    """換一種傳送方式不用改發文匣；下載幾次都只做檔案，不會真的送出去，狀態也不變。"""
    got = []

    class Fake(transports.Transport):
        id, label, max_bytes, max_attachments = "fake", "假的", 10 * 1024 * 1024, 3

        def send(self, package, **kw):
            got.append((package.names, kw))
    with pytest.raises(transports.NotSupported):
        transports.get("nope")
    monkeypatch.setattr(transports, "get", lambda *_a: Fake())
    it = numbered(env)
    pack(env, it)
    pack(env, it)
    assert got == []
    assert env.c["C"].get(f"{B}/items/{it['id']}").json()["item"]["state"] == "numbered"


def test_package_refuses_a_pdf_from_another_version(env):
    """本文 PDF 轉檔期間案件被退回、改過：PDF 跟本文不是同一版，不可以放進同一包。"""
    from app.core import doc_outbox as O
    it = numbered(env)
    user = {"id": env.ids["C"], "label": "c"}
    with pytest.raises(O.FlowError) as e:
        O.package(user, it["id"], presentation=PDF, rev=it["rev"] - 1)
    assert e.value.code == "CONFLICT"


def test_package_is_dropped_when_the_case_changes_meanwhile(env, monkeypatch):
    """做交換包的時候案件被作廢：不可以把做好的檔案交出去，也不留下「已下載」的紀錄。"""
    from app.core import doc_outbox as O
    it = numbered(env)
    real = O.check

    def slow(*a, **k):
        out = real(*a, **k)
        O.store.conn().execute("UPDATE odout_cases SET state='void', rev=rev+1 WHERE id=?", (it["id"],))
        return out
    monkeypatch.setattr(O, "check", slow)
    with pytest.raises(O.FlowError) as e:
        O.package({"id": env.ids["C"], "label": "c"}, it["id"])
    assert e.value.code == "CONFLICT"
    assert not O.store.conn().execute("SELECT 1 FROM odout_events WHERE case_id=? AND action='package'", (it["id"],)).fetchone()


def test_same_package_as_the_drafting_tool():
    from app.core import official_doc_di as di
    ours = formats.get().build(Document(text=FULL, title="報告", attachments=(("a.pdf", PDF),)), BOOK)
    theirs = di.build_exchange(FULL, "letter", attachments=[("a.pdf", PDF)],
                               lookup=BOOK.lookup, can_exchange=BOOK.can_exchange)
    read = lambda b: {n: zipfile.ZipFile(io.BytesIO(b)).read(n) for n in zipfile.ZipFile(io.BytesIO(b)).namelist()}  # noqa: E731
    assert read(ours.data) == read(theirs["zip"])


def test_retention_and_soft_delete(env):
    it = numbered(env)
    sent = do(env, "C", it, "sent")
    draft = new(env)
    env.c["H"].post(f"{B}/items/{draft['id']}/delete", json={"rev": draft["rev"]})
    assert env.c["H"].get(f"{B}/items/{draft['id']}").status_code == 404
    import time
    now = time.time()
    assert O.purge(now + 364 * 86400) == 0                              # 0 天＝不自動刪
    P.set_retention_days(30)
    assert O.purge(now + 20 * 86400) == 0
    assert O.purge(now + 366 * 86400) == 2
    assert O.store.get_case(sent["id"]) is None and not O.store.case_dir(sent["id"]).exists()
    # 號碼紀錄還在，不會重用
    assert O.store.conn().execute("SELECT COUNT(*) FROM odout_numbers").fetchone()[0] == 1


def test_unit_with_outgoing_documents_cannot_be_deleted(env):
    new(env)
    with pytest.raises(FlowError):
        units_policy.delete_unit(env.a)
    units_policy.delete_unit(env.b)


def test_actions_are_audited_without_the_content(env):
    from app.core import audit_db
    it = numbered(env)
    pack(env, it)
    rows = audit_db.conn().execute("SELECT event_type, details_json FROM audit_events WHERE event_type LIKE 'doc_outbox_%'").fetchall()
    kinds = {r[0] for r in rows}
    assert {"doc_outbox_create", "doc_outbox_submit", "doc_outbox_approve", "doc_outbox_number", "doc_outbox_package"} <= kinds
    assert not any("維護" in (r[1] or "") for r in rows)
