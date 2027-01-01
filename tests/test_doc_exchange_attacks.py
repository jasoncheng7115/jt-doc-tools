"""收文匣與發文匣的攻擊測試：直接改資料庫、改檔案、重放、同時送出、金鑰遺失、惡意檔案。

判準都是「有沒有被擋下、有沒有留下紀錄」，不是「有沒有出錯」。
"""
from __future__ import annotations

import io
import json
import shutil
import threading
import zipfile

import pytest

from app.core import audit_db, db, doc_inbox as D, doc_outbox as O, integrity
from tests import test_doc_inbox as I
from tests.test_doc_inbox import env as inbox  # noqa: F401
from tests.test_doc_outbox import A, B, PDF, TEXT, approved, attach, do, env, new, numbered, pack  # noqa: F401


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    """不真的寄信；記下通知了幾次。"""
    from app.core import admin_notify
    sent = []
    monkeypatch.setattr(admin_notify, "send", lambda subject, body: sent.append((subject, body)))
    integrity._notified.clear()
    yield sent


def sql(box, q, *args):
    c = box.store.conn() if box is O else box._conn()
    with db.tx(c):
        c.execute(q, args)


def events(kind, n=5) -> list[dict]:
    audit_db.shutdown()                                     # 稽核是背景寫的：先寫完再讀
    rows = audit_db.conn().execute("SELECT username, target, details_json FROM audit_events WHERE event_type=? ORDER BY id DESC LIMIT ?",
                                   (kind, n)).fetchall()
    return [{"username": r[0], "target": r[1], **json.loads(r[2] or "{}")} for r in rows]


def view(e, who, it):
    r = e.c[who].get(f"{B}/items/{it['id']}")
    assert r.status_code == 200, r.text
    return r.json()["item"]


# ------------------------------------------------------------------ 發文：直接改資料庫

def test_state_forged_to_approved_is_useless(env):
    """沒有人核准，直接在資料庫把狀態改成已決行：不能取號，也不能產生交換包。"""
    it = do(env, "H", new(env), "submit")
    sql(O, "UPDATE odout_cases SET state='approved' WHERE id=?", it["id"])
    it = view(env, "C", it)
    assert it["integrity"] == "changed" and it["blocked"]
    assert do(env, "C", it, "number", 409)["code"] == "CONTENT_CHANGED"
    assert O.store.conn().execute("SELECT COUNT(*) FROM odout_numbers").fetchone()[0] == 0


def test_draft_forged_to_approved_has_no_signature(env):
    it = new(env)
    sql(O, "UPDATE odout_cases SET state='approved', version=1 WHERE id=?", it["id"])
    assert do(env, "C", it, "number", 409)["code"] == "CONTENT_CHANGED"


@pytest.mark.parametrize("q", [
    "UPDATE odout_cases SET doc_no='嘉資字第9999999999號' WHERE id=?",
    "UPDATE odout_cases SET doc_date='2020-01-01' WHERE id=?",
    "UPDATE odout_cases SET receiver='別的機關' WHERE id=?",
    "UPDATE odout_cases SET applicant_label='somebody@local' WHERE id=?",
    "DELETE FROM odout_votes WHERE case_id=?",
    "UPDATE odout_votes SET user_label='somebody@local' WHERE case_id=?",
    "UPDATE odout_case_versions SET content='{}' WHERE case_id=?",
    "UPDATE odout_cases SET seal='' WHERE id=?",
])
def test_any_change_in_the_database_stops_the_package(env, q):
    it = numbered(env)
    sql(O, q, it["id"])
    assert pack(env, it, want=409)["code"] == "CONTENT_CHANGED"
    assert do(env, "C", it, "sent", 409)["code"] == "CONTENT_CHANGED"
    assert view(env, "C", it)["integrity"] in ("changed", "unsigned", "missing")


def test_signature_copied_from_another_case_does_not_pass(env):
    a, b = numbered(env), do(env, "H", new(env, title="另一件"), "submit")
    seal = O.store.conn().execute("SELECT seal FROM odout_cases WHERE id=?", (a["id"],)).fetchone()[0]
    sql(O, "UPDATE odout_cases SET state='approved', seal=? WHERE id=?", seal, b["id"])
    assert do(env, "C", b, "number", 409)["code"] == "CONTENT_CHANGED"


def test_tampering_is_recorded_and_reported_and_the_way_out_works(env, _quiet):
    it = approved(env)
    sql(O, "UPDATE odout_cases SET receiver='別的機關' WHERE id=?", it["id"])
    it = view(env, "C", it)
    do(env, "C", it, "number", 409)
    ev = events("integrity_failed")[0]
    assert ev["area"] == "發文" and ev["username"] == "do_c@local" and ev["case_id"] == it["id"]
    for t in threading.enumerate():
        if t.name == "integrity-notify":
            t.join(5)
    assert len(_quiet) == 1                                  # 看了又按：同一類半小時只通知一次
    assert "維護" not in _quiet[0][1]                          # 通知不帶公文內容
    do(env, "C", it, "reopen", comment="內容異常")             # 退回擬稿、重新送核之後可以繼續
    it = do(env, "M", do(env, "H", view(env, "H", it), "submit"), "approve")
    assert it["integrity"] == "ok"
    do(env, "C", it, "number")


def test_two_clerks_at_once_cannot_void_a_document_just_numbered(env, monkeypatch):
    """甲讀到已決行、按作廢的同時，乙取了號：甲要拿到「別人剛更新過」，號碼不可以跟著作廢。"""
    it = approved(env)
    real = O._require

    def race(user, roles, case, action):
        real(user, roles, case, action)
        if action == "void":
            monkeypatch.setattr(O, "_require", real)
            do(env, "C", it, "number")
    monkeypatch.setattr(O, "_require", race)
    assert do(env, "C", it, "void", 409, comment="重複")["code"] == "CONFLICT"
    now = O.store.get_case(it["id"])
    assert now["state"] == "numbered" and now["doc_no"]
    num = lambda: O.store.conn().execute("SELECT voided FROM odout_numbers WHERE case_id=?", (it["id"],)).fetchone()[0]  # noqa: E731
    assert num() == 0
    do(env, "C", view(env, "C", it), "void", comment="重複")
    assert num() == 1 and O.integrity_of(O.store.get_case(it["id"])) == "ok"


def test_sent_time_is_written_with_the_state(env):
    it = numbered(env)
    it = do(env, "C", it, "sent")
    row = O.store.get_case(it["id"])
    assert row["sent_at"] and row["closed_at"] and row["rev"] == it["rev"]
    it = do(env, "C", it, "unsent", comment="退件")
    row = O.store.get_case(it["id"])
    assert row["state"] == "numbered" and row["sent_at"] is None and row["closed_at"] is None
    assert O.integrity_of(row) == "ok"


def test_cleaning_up_does_not_delete_a_case_reopened_meanwhile(env, monkeypatch):
    it = do(env, "C", numbered(env), "sent")
    real = O.store.list_cases

    def race(*a, **k):
        rows = real(*a, **k)
        monkeypatch.setattr(O.store, "list_cases", real)
        do(env, "C", view(env, "C", it), "unsent", comment="退件")
        return rows
    monkeypatch.setattr(O.store, "list_cases", race)
    assert O.engine.purge_expired(1, "x", "x", O.store.get_case(it["id"])["closed_at"] + 3 * 86400) == 0
    assert O.store.get_case(it["id"])["state"] == "numbered"


def test_thousands_of_cases_do_not_hit_the_query_limit(env, monkeypatch):
    it = do(env, "H", new(env), "submit")
    monkeypatch.setattr(O.store, "participant_case_ids", lambda uid: {f"{i:032x}" for i in range(40_000)})
    assert [x["id"] for x in env.c["M"].get(f"{B}/items?view=review").json()["items"]] == [it["id"]]


def test_the_note_written_when_submitting_is_kept(env):
    it = do(env, "H", new(env), "submit", comment="請核示")
    assert [e["comment"] for e in it["events"] if e["action"] == "submit"] == ["請核示"]


def test_buttons_that_would_fail_are_not_offered(env):
    it = numbered(env)
    assert {"package", "sent"} <= set(view(env, "C", it)["actions"])
    sql(O, "UPDATE odout_cases SET receiver='別的機關' WHERE id=?", it["id"])
    left = view(env, "C", it)["actions"]
    assert not set(left) & set(O.NEEDS_INTACT) and "reopen" in left


def test_a_changed_draft_attachment_can_still_be_opened_and_removed(env):
    it = attach(env, new(env), [("報告.pdf", PDF)])
    f = next((O._dir(O.store.get_case(it["id"])) / "att").iterdir())
    f.write_bytes(PDF + b"x")
    it = view(env, "H", it)
    assert it["integrity"] == "changed" and it["blocked"]
    do(env, "H", it, "submit", 409)
    att = it["attachments"][0]["id"]
    assert env.c["H"].get(f"{B}/items/{it['id']}/attachments/{att}").status_code == 409
    assert env.c["H"].delete(f"{B}/items/{it['id']}/attachments/{att}?rev={it['rev']}").json()["item"]["integrity"] == "ok"


# ------------------------------------------------------------------ 發文：重放與同時送出

def test_replaying_an_old_request_changes_nothing(env):
    it = do(env, "H", new(env), "submit")
    body = {"rev": it["rev"]}
    first = env.c["M"].post(f"{B}/items/{it['id']}/approve", json=body)
    again = env.c["M"].post(f"{B}/items/{it['id']}/approve", json=body)
    assert (first.status_code, again.status_code) == (200, 409)
    done = do(env, "C", first.json()["item"], "number")
    do(env, "C", first.json()["item"], "number", 409)
    assert O.store.conn().execute("SELECT COUNT(*) FROM odout_numbers").fetchone()[0] == 1 and done["doc_no"]


def test_number_and_reopen_at_the_same_time(env):
    """同一個畫面版本同時取號又退回：只有一個成立，簽章都對得起來。"""
    it = approved(env)
    got, gate = [], threading.Barrier(6)

    def go(action, body):
        gate.wait()
        got.append(env.c["C"].post(f"{B}/items/{it['id']}/{action}", json={"rev": it["rev"], **body}).status_code)
    ts = [threading.Thread(target=go, args=a) for a in [("number", {}), ("reopen", {"comment": "x"})] * 3]
    [t.start() for t in ts]
    [t.join(60) for t in ts]
    assert sorted(got).count(200) == 1 and len(got) == 6, got
    assert O.integrity_of(O.store.get_case(it["id"])) == "ok"


def test_viewing_while_others_work_is_never_reported_as_tampered(env):
    it = do(env, "H", new(env), "submit")
    stop, bad = threading.Event(), []

    def watch():
        while not stop.is_set():
            r = env.c["M2"].get(f"{B}/items/{it['id']}").json()
            if r["item"]["integrity"] != "ok":
                bad.append(r["item"]["state"])
    ts = [threading.Thread(target=watch) for _ in range(3)]
    [t.start() for t in ts]
    cur = it
    for who, act in [("M", "approve"), ("C", "number"), ("C", "sent")]:
        cur = do(env, who, cur, act)
    stop.set()
    [t.join(60) for t in ts]
    assert not bad


def test_who_looked_is_recorded_and_outsiders_leave_no_trace_of_content(env):
    it = numbered(env)
    view(env, "M2", it)
    assert any(x["username"] == "do_m2@local" and x["case_id"] == it["id"] for x in events("doc_outbox_view", 20))
    n = len(events("doc_outbox_view", 500))
    env.c["X"].get(f"{B}/items/{it['id']}")
    assert len(events("doc_outbox_view", 500)) == n


def test_edits_and_attachments_are_recorded(env):
    it = attach(env, new(env), [("報告.pdf", PDF)])
    env.c["H"].delete(f"{B}/items/{it['id']}/attachments/{it['attachments'][0]['id']}?rev={it['rev']}")
    env.c["H"].put(f"{B}/items/{it['id']}", json={"rev": it["rev"] + 1, "title": "新名稱"})
    assert events("doc_outbox_attach")[0]["files"] == ["報告.pdf"]
    assert events("doc_outbox_detach")[0]["case_id"] == it["id"]
    assert events("doc_outbox_edit")[0]["fields"] == ["title"]
    assert "新名稱" not in json.dumps(events("doc_outbox_edit"), ensure_ascii=False)


# ------------------------------------------------------------------ 收文

@pytest.mark.parametrize("q", ["UPDATE items SET subject='假的主旨' WHERE id=?", "UPDATE items SET org='假的機關' WHERE id=?",
                               "UPDATE items SET meta=json_set(meta,'$.sha256','0') WHERE id=?",
                               "UPDATE items SET unit_id=unit_id, number='99900001' WHERE id=?"])
def test_inbox_change_in_the_database_stops_every_use(inbox, q):
    it = I.receive(inbox)
    sql(D, q, it["id"])
    c, p = inbox.c["C"], f"{I.B}/items/{it['id']}"
    got = c.get(p).json()["item"]
    assert got["integrity"] == "changed"
    for path in ("/original", "/pdf", "/attachment/0"):
        r = c.get(p + path)
        assert r.status_code == 409 and r.json()["code"] == "CONTENT_CHANGED", (path, r.text)
    assert events("integrity_failed")[0]["area"] == "收文"
    assert I.do(inbox, "C", it, "note", comment="內容異常，洽管理員").status_code == 200      # 還是可以處理、留下說明


def test_inbox_replaced_package_is_noticed_even_with_a_valid_zip(inbox):
    it = I.receive(inbox)
    (D.files_dir() / it["id"] / "original.zip").write_bytes(I.zipped(subject="換掉的"))
    assert inbox.c["C"].get(f"{I.B}/items/{it['id']}").json()["item"]["integrity"] == "changed"
    assert inbox.c["C"].get(f"{I.B}/items/{it['id']}/pdf").status_code == 409
    assert D.verify_all()["bad"][0]["status"] == "changed"


def test_inbox_missing_package_is_not_reported_as_fine(inbox):
    """還原備份時漏了檔案：詳情頁與檢查都要看得出來，不是等到下載才知道。"""
    it = I.receive(inbox)
    (D.files_dir() / it["id"] / "original.zip").unlink()
    assert inbox.c["C"].get(f"{I.B}/items/{it['id']}").json()["item"]["integrity"] == "missing"
    assert D.verify_all()["bad"][0]["status"] == "missing" and D.verify_all(files=False)["bad"] == []


def test_one_broken_old_item_does_not_close_the_inbox(inbox):
    good, bad = I.receive(inbox), I.receive(inbox, subject="另一件")
    sql(D, "UPDATE items SET meta='{broken' WHERE id=?", bad["id"])
    _downgrade(D.db_path(), "items")
    D._INITED.clear()
    assert D.get(good["id"])["integrity"] == "ok"
    r = D.verify_all()
    assert r["checked"] == 2 and [b["number"] for b in r["bad"]] == [bad["number"]]


def test_inbox_replaced_package_and_matching_hash_is_still_noticed(inbox):
    """只存雜湊擋不住這一種：檔案與資料庫裡的雜湊一起換。"""
    import hashlib
    it = I.receive(inbox)
    data = I.zipped(subject="換掉的")
    (D.files_dir() / it["id"] / "original.zip").write_bytes(data)
    sql(D, "UPDATE items SET meta=json_set(meta,'$.sha256',?) WHERE id=?", hashlib.sha256(data).hexdigest(), it["id"])
    assert D.get(it["id"])["integrity"] == "changed"
    with pytest.raises(D.FlowError):
        D.original(D.get(it["id"]))


def test_inbox_export_and_view_are_recorded(inbox):
    it = I.receive(inbox)
    inbox.c["M"].get(f"{I.B}/items/{it['id']}")
    inbox.c["M"].get(f"{I.B}/export.csv")
    assert events("doc_inbox_view")[0]["username"] == "di_m@local"
    assert events("doc_inbox_export")[0]["rows"] == 1


HOSTILE = {
    "實體展開": b'<?xml version="1.0"?><!DOCTYPE a [<!ENTITY b "' + b"x" * 1000 + b'"><!ENTITY c "' + b"&b;" * 1000
                + b'"><!ENTITY d "' + b"&c;" * 1000 + b'">]><a>&d;</a>',
    "外部實體": '<?xml version="1.0"?><!DOCTYPE 函 SYSTEM "104_2_utf8.dtd" [<!ENTITY x SYSTEM "file:///etc/passwd">]><函>&x;</函>'.encode(),
    "不是 XML": b"\x00\xff" * 500,
    "很深": b"<a>" * 20000 + b"</a>" * 20000,
}


@pytest.mark.parametrize("name", HOSTILE)
def test_inbox_hostile_documents_are_refused_or_harmless(inbox, name):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("a.di", HOSTILE[name])
    r = I.up(inbox, data=b.getvalue())
    assert r.status_code in (200, 400, 413), r.status_code
    assert "root:" not in r.text
    for it in r.json().get("results", []):
        if it["status"] == "received":
            page = inbox.c["C"].get(f"{I.B}/items/{it['id']}")
            assert page.status_code == 200 and "root:" not in page.text


@pytest.mark.parametrize("member", ["../../../evil.di", "/etc/evil.di", "..\\..\\evil.di", "a/../../b.di"])
def test_inbox_hostile_member_names_write_nothing_outside(inbox, member, tmp_path):
    before = {p for p in D.files_dir().parent.rglob("*evil*")}
    b = io.BytesIO(I.zipped())
    with zipfile.ZipFile(b, "a") as z:
        z.writestr(member, b"x")
    assert I.up(inbox, data=b.getvalue()).status_code in (200, 400)
    assert {p for p in D.files_dir().parent.rglob("*evil*")} == before
    for d in D.files_dir().glob("*"):
        if d.is_dir():
            assert {f.name for f in d.iterdir()} <= {"original.zip"}


# ------------------------------------------------------------------ 金鑰遺失、每日檢查、舊版資料庫

@pytest.fixture
def swap_key():
    """把金鑰換成另一把，結束時還原。"""
    p = integrity.key_path()
    integrity.key_id()
    old = p.read_bytes()

    def go(data=b"k" * 32):
        p.unlink()
        if data is not None:
            p.write_bytes(data)
    yield go
    p.unlink(missing_ok=True)
    p.write_bytes(old)
    p.chmod(0o600)


def test_lost_key_stops_use_and_reseal_brings_it_back(env, swap_key):
    it = numbered(env)
    swap_key(None)                                          # 遺失：會建新的一把
    got = view(env, "C", it)
    assert got["integrity"] == "other_key"
    assert pack(env, it, want=409)["code"] == "SEAL_UNKNOWN"
    assert O.reseal() == {"resealed": 1, "changed": [], "missing": []}
    pack(env, it)


def test_damaged_key_is_an_error_not_a_new_key(env, swap_key):
    it = numbered(env)
    swap_key(b"short")
    assert view(env, "C", it)["integrity"] == "no_key"
    assert pack(env, it, want=409)["code"] == "SEAL_UNKNOWN"
    draft = new(env)
    do(env, "H", draft, "submit", 503)                       # 簽不了就不送，不可以無聲少了簽章
    assert integrity.key_path().read_bytes() == b"short"


def test_reseal_refuses_documents_that_were_changed(env, swap_key):
    good, text, row = numbered(env), numbered(env, title="改本文"), numbered(env, title="改資料庫")
    path = O._frozen_path(O.store.get_case(text["id"]))
    meta = O._read_meta(path)
    path.write_text(json.dumps({**meta, "text": meta["text"] + "多的"}), encoding="utf-8")
    sql(O, "UPDATE odout_cases SET receiver='別的機關' WHERE id=?", row["id"])
    out = O.reseal()                                        # 沒換金鑰：改過的一律不簽
    assert out["resealed"] == 0 and len(out["changed"]) == 2
    assert view(env, "C", good)["integrity"] == "ok"
    swap_key(b"n" * 32)
    assert text["number"] in O.reseal()["changed"]


def test_daily_check_reports_documents(env, _quiet, monkeypatch):
    from app.core import audit_chain
    it = numbered(env)
    sql(O, "UPDATE odout_cases SET doc_no='x' WHERE id=?", it["id"])
    audit_chain.result_path().unlink(missing_ok=True)
    audit_chain.check_now("amy")                             # 有人剛手動檢查過稽核記錄：公文的每日檢查照做
    audit_chain.daily()
    ev = events("integrity_failed")
    assert ev[0]["username"] == "system" and ev[0]["target"] == it["number"]
    audit_chain.daily()
    assert len(events("integrity_failed")) == len(ev)        # 一天一次


def test_one_failing_daily_check_does_not_skip_the_others(env, monkeypatch):
    from app.core import audit_chain
    audit_chain.result_path().unlink(missing_ok=True)
    done = []
    monkeypatch.setattr(audit_chain, "_check_inbox", lambda: 1 / 0)
    monkeypatch.setattr(audit_chain, "_check_outbox", lambda: done.append(1))
    audit_chain.daily()
    audit_chain.daily()
    assert done == [1]
    monkeypatch.setattr(audit_chain, "_check_inbox", lambda: done.append(2))
    audit_chain.daily()                                      # 上次沒做完的這次補
    assert done == [1, 2]


def _downgrade(path, table):
    """變回上一版的資料庫：沒有簽章欄。"""
    c = db.get_conn(path)
    v = c.execute("PRAGMA user_version").fetchone()[0]
    c.execute(f"ALTER TABLE {table} DROP COLUMN seal")
    c.execute(f"PRAGMA user_version={v - 1}")
    c.commit()


def test_upgrade_signs_what_is_already_there(env):
    it = numbered(env)
    draft = new(env)
    _downgrade(O.db_path(), "odout_cases")
    O.store._inited.clear()
    assert view(env, "C", it)["integrity"] == "ok"
    pack(env, it)
    assert view(env, "H", draft)["integrity"] == "ok"


def test_inbox_upgrade_signs_what_is_already_there(inbox):
    it = I.receive(inbox)
    _downgrade(D.db_path(), "items")
    D._INITED.clear()
    assert D.get(it["id"])["integrity"] == "ok"


# ------------------------------------------------------------------ 命令列

def test_cli_verify_and_reseal(env, monkeypatch, capsys):
    """命令列真的跑得起來，而且輸出全是 ASCII。"""
    from app import cli
    it = numbered(env)
    monkeypatch.setattr(cli, "_run_auth_helper", lambda code: _run(code))
    assert cli.svc_integrity("verify") in (0, 1)
    out = capsys.readouterr().out
    assert "Document outbox: OK" in out and out.isascii()
    sql(O, "UPDATE odout_cases SET doc_no='嘉' WHERE id=?", it["id"])
    assert cli.svc_integrity("verify") == 1
    out = capsys.readouterr().out
    assert it["number"] in out and "changed" in out and out.isascii()
    assert cli.svc_integrity("reseal") == 1
    assert "NOT resealed, changed" in capsys.readouterr().out
    assert cli.svc_integrity("status") == 0
    assert "Key: " in capsys.readouterr().out


def _run(code) -> int:
    try:
        exec(compile(code, "<cli>", "exec"), {})            # noqa: S102 - 本專案自己的程式碼
    except SystemExit as e:
        return int(e.code or 0)
    return 0
