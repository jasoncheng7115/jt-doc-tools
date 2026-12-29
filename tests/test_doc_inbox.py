"""收文匣（v1.18.1）：單位權限、去重、樂觀鎖、狀態、期限提醒、保留期限、檔案下載。"""
from __future__ import annotations

import io
import threading
import time
import zipfile

import pytest

from app.core import doc_inbox as D
from app.core import doc_inbox_policy as P
from app.core.approval.errors import FlowError
from tests.test_official_doc_incoming import ATT, ENT, PDF, make_di
from tests.test_official_doc_incoming_pdf import pack as new_pack

B = "/doc-inbox/api"


def zipped(subject="檢送範例資料，請　查照。", att=PDF, extra=None) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for n, d in {"a.di": make_di(ents=ENT, att=ATT, subject=subject), "清單.pdf": att, **(extra or {})}.items():
            z.writestr(n, d)
    return b.getvalue()


def sub(uid):
    return [{"type": "user", "key": str(uid)}]


@pytest.fixture
def env(admin_session, monkeypatch):
    """兩個單位。甲：收發 C、承辦 H1 / H2、主管 M；乙：收發 C2。X 不在任何單位。"""
    import shutil

    from fastapi.testclient import TestClient

    import app.main as app_main
    from app.core import db, doc_inbox_notify, passwords, sessions, user_manager

    monkeypatch.setattr(passwords, "hash_password", lambda *_a, **_k: "unused")      # 不用密碼登入，省時間
    P._path().unlink(missing_ok=True)
    shutil.rmtree(D.files_dir(), ignore_errors=True)
    conn = D._conn()
    with db.tx(conn):
        for t in ("items", "events", "counters"):
            conn.execute(f"DELETE FROM {t}")
    ids, clients = {}, {"admin": admin_session[0]}
    for n in ("C", "H1", "H2", "M", "C2", "X"):
        ids[n] = user_manager.create_local(f"di_{n.lower()}", f"di_{n.lower()}", "UserPass1234")
        tok, _ = sessions.issue(ids[n], remember=False, ip="127.0.0.1", ua="pytest")
        clients[n] = TestClient(app_main.app)
        clients[n].cookies.set(sessions.COOKIE_NAME, tok)
    P.set_enabled(True)
    a = P.save_unit(None, {"name": "甲單位", "clerks": sub(ids["C"]), "handlers": sub(ids["H1"]) + sub(ids["H2"]),
                           "managers": sub(ids["M"])})
    b = P.save_unit(None, {"name": "乙單位", "clerks": sub(ids["C2"])})
    sent = []
    monkeypatch.setattr(doc_inbox_notify, "_notify",
                        lambda head, badge, kind, item, to, extra: sent.append((head, sorted(to), item)))

    class E:
        pass
    e = E()
    e.ids, e.c, e.a, e.b, e.sent = ids, clients, a["id"], b["id"], sent
    e.user = lambda n: {"id": ids[n], "label": f"di_{n.lower()}@local"}
    yield e
    P._path().unlink(missing_ok=True)


def up(e, who="C", unit=None, data=None, name="x.zip"):
    r = e.c[who].post(f"{B}/units/{unit or e.a}/upload", files=[("files", (name, data or zipped()))])
    return r


def receive(e, **kw) -> dict:
    r = up(e, data=zipped(**kw)).json()["results"][0]
    assert r["status"] == "received", r
    return D.get(r["id"])


def do(e, who, item, action, **body):
    return e.c[who].post(f"{B}/items/{item['id']}/{action}", json={"rev": item["rev"], **body})


# ------------------------------------------------------------------ 收文

def test_receive_and_number(env):
    r = up(env).json()["results"][0]
    assert r["status"] == "received" and r["org"] == "範例市政府" and r["problems"] == 0
    second = receive(env, subject="另一件")
    year = time.localtime().tm_year - 1911
    assert [r["number"], second["number"]] == [f"{year}00001", f"{year}00002"]
    assert second["state"] == "new"
    # 乙單位自己編號
    assert up(env, "C2", env.b).json()["results"][0]["number"] == f"{year}00001"


def test_same_package_is_received_once(env):
    first = up(env).json()["results"][0]
    again = up(env).json()["results"][0]
    assert again["status"] == "duplicate" and again["id"] == first["id"]
    # 換了交換表單（重新下載）還是同一份；附件換了就是修正重發，照收並互相標示
    assert up(env, data=zipped(extra={"a.sw": b"<x/>"})).json()["results"][0]["status"] == "duplicate"
    fixed = up(env, data=zipped(att=PDF + b"2")).json()["results"][0]
    assert fixed["status"] == "received" and fixed["related"] == 1
    assert up(env, "C2", env.b).json()["results"][0]["status"] == "received"      # 別的單位不算重複


def test_deleted_one_can_be_received_again_with_a_new_number(env):
    it = receive(env)
    assert do(env, "C", it, "delete", comment="傳錯").status_code == 200
    again = receive(env)
    assert again["id"] != it["id"] and again["number"] != it["number"]


def test_many_packages_in_one_upload(env):
    files = [("files", (f"{i}.zip", zipped(subject=f"第{i}件"))) for i in range(3)]
    files += [("files", ("bad.zip", b"PK\x03\x04broken"))]
    files += [("files", (n, d)) for n, d in new_pack()]
    r = env.c["C"].post(f"{B}/units/{env.a}/upload", files=files).json()["results"]
    assert [x["status"] for x in r] == ["received"] * 4 + ["error"]
    assert r[-1]["file"] == "bad.zip" and r[-1]["code"] == "bad_zip"
    formats = {D.get(x["id"])["meta"]["format"] for x in r[:4]}
    assert formats == {"di", "pdf"}


def test_an_oversized_zip_is_refused_on_its_own_and_does_not_block_the_letter():
    """零散選取時夾了解開後過大的壓縮檔：它自己算一份並說明拒收，旁邊的本文照樣收得到。"""
    from app.core import zip_guard
    huge = io.BytesIO()
    with zipfile.ZipFile(huge, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("附圖.png", b"\0" * (zip_guard.MIN_SIZE_FOR_RATIO + 1))
    got = D.split_packages([("a.di", b"d"), ("過大.zip", huge.getvalue())])
    assert [[n for n, _d in parts] for _name, parts in got] == [["a.di"], ["過大.zip"]]
    with pytest.raises(D.inc.IncomingError):
        D.inc.read(got[1][1])


def test_loose_files_with_a_zip_attachment_are_one_document():
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as z:
        z.writestr("圖.png", b"x")
    got = D.split_packages([("a.di", b"d"), ("附圖.zip", inner.getvalue()), ("別件.zip", zipped())])
    assert [(n, [f for f, _d in p]) for n, p in got] == [("a.di", ["a.di", "附圖.zip"]), ("別件.zip", ["別件.zip"])]


def test_simultaneous_uploads_make_one_item(env):
    data, out, gate = zipped(), [], threading.Barrier(4)

    def run():
        gate.wait()
        out.append(D.receive(env.user("C"), env.a, [("x.zip", data)])["duplicate"])
    ts = [threading.Thread(target=run) for _ in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(out) == [False, True, True, True]
    assert D.count_in_unit(env.a) == 1 and len(list(D.files_dir().iterdir())) == 1


# ------------------------------------------------------------------ 權限

def test_only_clerks_can_receive(env):
    assert [up(env, w).status_code for w in ("H1", "M", "C2", "X", "admin")] == [403, 403, 404, 404, 404]


def test_who_can_see_what(env):
    it = receive(env)
    it = do(env, "C", it, "assign", assignee=env.ids["H1"]).json()["item"]
    paths = ["", "/original", "/attachment/0"]
    for who, code in (("C", 200), ("M", 200), ("H1", 200), ("H2", 404), ("C2", 404), ("X", 404), ("admin", 404)):
        assert [env.c[who].get(f"{B}/items/{it['id']}{p}").status_code for p in paths] == [code] * 3, who
        assert env.c[who].get(f"{B}/items/{it['id']}/pdf").status_code in ((code,) if code == 404 else (200, 503))
        rows = env.c[who].get(f"{B}/items").json()["items"]
        assert len(rows) == (1 if code == 200 else 0), who
        csv = env.c[who].get(f"{B}/export.csv").text
        assert ("範例市政府" in csv) is (code == 200)
    assert env.c["H2"].post(f"{B}/items/{it['id']}/draft", json={}).status_code == 404


def test_every_action_is_refused_to_outsiders(env):
    it = receive(env)
    for a in ("assign", "due", "done", "send-back", "return", "reopen", "note", "delete"):
        for who in ("H1", "C2", "X", "admin"):
            assert do(env, who, it, a, comment="x", assignee=env.ids["H1"]).status_code == 404, (a, who)
    assert D.get(it["id"])["rev"] == it["rev"]


def test_handler_cannot_do_the_clerks_work(env):
    it = do(env, "C", receive(env), "assign", assignee=env.ids["H1"]).json()["item"]
    for a in ("assign", "due", "return", "delete"):
        assert do(env, "H1", it, a, comment="x", assignee=env.ids["H2"]).status_code == 403, a
    assert do(env, "M", it, "delete", comment="x").status_code == 403


def test_leaving_the_unit_ends_access(env):
    it = do(env, "C", receive(env), "assign", assignee=env.ids["H1"]).json()["item"]
    P.save_unit(env.a, {"handlers": sub(env.ids["H2"])})
    assert env.c["H1"].get(f"{B}/items/{it['id']}").status_code == 404
    assert env.c["C"].get(f"{B}/items/{it['id']}").json()["item"]["assignee_gone"] is True


def test_assignee_must_be_in_the_unit(env):
    it = receive(env)
    for who in (env.ids["X"], env.ids["C2"], None, "1 OR 1=1", str(env.ids["H1"])):
        assert do(env, "C", it, "assign", assignee=who).status_code == 400
    assert {u["id"] for u in env.c["C"].get(f"{B}/units/{env.a}/candidates").json()["users"]} == {
        env.ids[k] for k in ("C", "H1", "H2", "M")}
    assert env.c["H1"].get(f"{B}/units/{env.a}/candidates").status_code == 404


def test_off_means_404_everywhere(env):
    it = receive(env)
    P.set_enabled(False)
    assert env.c["C"].get(f"{B}/items/{it['id']}").status_code == 404
    assert env.c["C"].get(f"{B}/state").status_code == 404 and up(env).status_code == 404
    page = env.c["C"].get("/doc-inbox")
    assert page.status_code == 200 and "尚未啟用" in page.text and "sb-inbox-link" not in page.text


def test_unreadable_settings_close_the_inbox(env):
    P._path().write_text("{", encoding="utf-8")
    assert P.is_enabled() is False and env.c["C"].get(f"{B}/items").status_code == 404
    with pytest.raises(FlowError):                       # 不可以拿空的設定蓋掉壞掉的檔案
        P.save_unit(None, {"name": "新"})
    assert P._path().read_text(encoding="utf-8") == "{"


@pytest.mark.parametrize("bad", ["..", "x" * 32, "0" * 31, "%2e%2e%2fetc"])
def test_bad_ids(env, bad):
    assert env.c["C"].get(f"{B}/items/{bad}").status_code == 404
    assert env.c["C"].get(f"{B}/items/{bad}/original").status_code == 404


def test_cannot_enable_without_login(monkeypatch):
    from app.core import auth_settings
    monkeypatch.setattr(auth_settings, "is_enabled", lambda: False)
    with pytest.raises(FlowError) as e:
        P.set_enabled(True)
    assert e.value.code == "AUTH_REQUIRED"


# ------------------------------------------------------------------ 狀態

def test_normal_flow(env):
    it = receive(env)
    r = do(env, "C", it, "assign", assignee=env.ids["H1"], due_date="2099-01-31", comment="請先看附件").json()
    it = r["item"]
    assert (it["state"], it["due_date"], it["due_state"]) == ("open", "2099-01-31", "later")
    assert env.sent[-1][0] == "有一份公文分給你辦理" and env.sent[-1][1] == [env.ids["H1"]]
    r = do(env, "H1", it, "send-back", comment="不是本組業務").json()
    assert r["item"] is None                              # 退回之後承辦人就看不到了
    assert env.sent[-1][1] == [env.ids["C"]]
    it = D.get(it["id"])
    assert it["state"] == "new" and it["assignee_id"] is None
    it = do(env, "M", it, "assign", assignee=env.ids["H2"]).json()["item"]
    assert it["due_date"] == "2099-01-31"                 # 沒送期限就不動
    it = do(env, "H2", it, "done", comment="已函復").json()["item"]
    assert it["state"] == "done" and it["due_state"] == ""
    assert do(env, "H2", it, "reopen").status_code == 403
    it = do(env, "C", it, "reopen").json()["item"]
    assert it["state"] == "open" and it["closed_at"] is None
    assert [e["action"] for e in it["events"]] == ["received", "assigned", "sent_back", "assigned", "done", "reopened"]


def test_return_needs_a_reason_and_closes(env):
    it = receive(env)
    assert do(env, "C", it, "return", comment=" ").json()["code"] == "COMMENT_REQUIRED"
    it = do(env, "C", it, "return", comment="非本單位業務").json()["item"]
    assert it["state"] == "returned" and it["closed_at"]
    r = do(env, "C", it, "done")
    assert r.status_code == 409 and r.json()["code"] == "BAD_STATE"


def test_two_people_assigning_only_one_wins(env):
    it = receive(env)
    codes, gate = [], threading.Barrier(2)

    def run(who, to):
        gate.wait()
        try:
            D.act(env.user(who), it["id"], "assign", {"rev": it["rev"], "assignee": env.ids[to]})
            codes.append(200)
        except FlowError as e:
            codes.append(e.status)
    ts = [threading.Thread(target=run, args=a) for a in (("C", "H1"), ("M", "H2"))]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(codes) == [200, 409]
    assert [e["action"] for e in D.events(it["id"])] == ["received", "assigned"]


@pytest.mark.parametrize("rev", [None, 0, 99, "1"])
def test_stale_screen_is_refused(env, rev):
    it = receive(env)
    assert do(env, "C", {**it, "rev": rev}, "done").status_code == 409


@pytest.mark.parametrize("d", ["2026-02-30", "明天", 5, "2026/01/01"])
def test_bad_due_date(env, d):
    assert do(env, "C", receive(env), "due", due_date=d).json()["code"] == "BAD_DATE"


def test_search_and_filters(env):
    a, b = receive(env, subject="採購 100% 案"), receive(env, subject="開會通知")
    do(env, "C", a, "assign", assignee=env.ids["H1"], due_date="2020-01-01")
    get = lambda **p: {x["id"] for x in env.c["C"].get(f"{B}/items", params=p).json()["items"]}  # noqa: E731
    assert get(q="100%") == {a["id"]} and get(q="%") == {a["id"]} and get(q="範例市政府 開會") == {b["id"]}
    assert get(state="new") == {b["id"]} and get(state="active") == {a["id"], b["id"]} and get(state="done") == set()
    assert get(overdue="true") == {a["id"]} and get(mine="true") == set()
    assert get(unit=env.b) == set() and get(q="' OR 1=1 --") == set()
    assert env.c["H1"].get(f"{B}/state").json()["todo"] == 1 and env.c["C"].get(f"{B}/state").json()["todo"] == 1


def test_csv_neutralises_formulas(env):
    receive(env, subject="=HYPERLINK(1)")
    assert ',"=HYPERLINK' not in env.c["C"].get(f"{B}/export.csv").text
    assert ",=HYPERLINK" not in env.c["C"].get(f"{B}/export.csv").text


# ------------------------------------------------------------------ 檔案

def test_downloads(env):
    data = zipped()
    it = D.get(up(env, data=data).json()["results"][0]["id"])
    r = env.c["C"].get(f"{B}/items/{it['id']}/original")
    assert r.content == data and r.headers["content-disposition"].startswith("attachment")
    a = env.c["C"].get(f"{B}/items/{it['id']}/attachment/0")
    assert a.content == PDF and a.headers["x-content-type-options"] == "nosniff"
    assert env.c["C"].get(f"{B}/items/{it['id']}/attachment/7").status_code == 404


def test_new_format_pdf_shows_the_received_time(env):
    import fitz
    r = env.c["C"].post(f"{B}/units/{env.a}/upload", files=[("files", f) for f in new_pack()]).json()["results"][0]
    pdf = env.c["C"].get(f"{B}/items/{r['id']}/pdf")
    text = fitz.open(stream=pdf.content)[-1].get_text()
    when = time.strftime("%Y/%m/%d %H:%M", time.localtime(D.get(r["id"])["created_at"]))
    assert "電子收文" in text and when in text


def test_draft_hands_over_to_the_writer(env, monkeypatch):
    from app.web import doc_inbox_routes as R
    it = receive(env)
    monkeypatch.setattr(R, "_can_draft", lambda u: False)
    assert env.c["C"].post(f"{B}/items/{it['id']}/draft", json={}).status_code == 403
    monkeypatch.setattr(R, "_can_draft", lambda u: True)
    d = env.c["C"].post(f"{B}/items/{it['id']}/draft", json={}).json()
    assert d["letter"].endswith("&as=letter")
    from app.core import upload_owner
    assert upload_owner.owner_of(d["upload_id"]) == env.ids["C"]


# ------------------------------------------------------------------ 提醒、通知、清理

def test_reminders_once_per_deadline(env):
    it = do(env, "C", receive(env), "assign", assignee=env.ids["H1"], due_date="2030-06-10").json()["item"]
    end = D._day_end("2030-06-10")
    env.sent.clear()
    assert D.run_reminders(end - 3 * D.DAY) == 0
    assert D.run_reminders(end - 3600) == 1 and env.sent[-1][1] == [env.ids["H1"]]
    assert D.run_reminders(end - 1800) == 0
    assert D.run_reminders(end + 10) == 1 and env.sent[-1][1] == sorted([env.ids["H1"], env.ids["M"]])
    assert D.run_reminders(end + 9999) == 0
    do(env, "C", D.get(it["id"]), "due", due_date="2030-06-20")          # 改了期限：重新算
    assert D.run_reminders(D._day_end("2030-06-20") - 60) == 1
    do(env, "H1", D.get(it["id"]), "done")
    assert D.run_reminders(D._day_end("2030-06-20") + 60) == 0


def test_unassigned_reminder_goes_to_the_clerks(env):
    do(env, "C", receive(env), "due", due_date="2030-06-10")
    env.sent.clear()
    D.run_reminders(D._day_end("2030-06-10") - 60)
    assert env.sent[-1][1] == [env.ids["C"]]


def test_classified_subject_stays_out_of_notifications(monkeypatch):
    from app.core import doc_inbox_notify as N
    from app.core import seal_notify
    out = []

    class Now:
        def __init__(self, target, **_k):
            self.go = target

        def start(self):
            self.go()
    monkeypatch.setattr(N.threading, "Thread", Now)
    monkeypatch.setattr(seal_notify, "_send", lambda ids, subject, text, html, images: out.append(subject + text + html))
    item = {"id": "0" * 32, "number": "11500001", "org": "範例市政府", "doc_no": "範資字第1號", "subject": "不可外寄的主旨",
            "due_date": "", "assignee_id": 1, "assignee_label": "王小明", "secrecy": "密"}
    N.assigned(item, "")
    assert "不可外寄的主旨" not in out[0] and "11500001" in out[0]
    N.assigned({**item, "secrecy": "普通"}, "")
    assert "不可外寄的主旨" in out[1]


def test_retention(env):
    kept, gone, open_ = receive(env, subject="甲"), receive(env, subject="乙"), receive(env, subject="丙")
    do(env, "C", kept, "done")
    do(env, "C", gone, "delete", comment="傳錯")
    now = time.time()
    assert D.purge(now + 364 * D.DAY) == 0
    assert D.purge(now + 366 * D.DAY) == 1                  # 預設：結案的不自動刪，刪除的 365 天後移除
    assert not (D.files_dir() / gone["id"]).exists() and (D.files_dir() / kept["id"]).exists()
    P.set_retention_days(30)
    assert D.purge(now + 29 * D.DAY) == 0 and D.purge(now + 31 * D.DAY) == 1
    assert D.get(kept["id"]) is None and D.get(open_["id"]) is not None      # 沒結案的不會被清掉


# ------------------------------------------------------------------ 管理頁

def test_admin_api(env):
    c, A = env.c["admin"], "/admin/doc-inbox/api"
    assert env.c["C"].get(f"{A}/state").status_code in (302, 303, 403)
    assert c.get("/admin/doc-inbox").status_code == 200
    r = c.post(f"{A}/units", json={"name": " 丙　單位 "}).json()
    u = next(x for x in r["units"] if x["name"] == "丙 單位")
    assert c.post(f"{A}/units", json={"name": "丙 單位"}).status_code == 409
    assert c.post(f"{A}/units", json={"name": ""}).status_code == 400
    assert c.put(f"{A}/units/{u['id']}", json={"clerks": [{"type": "x", "key": "1"}]}).status_code == 400
    assert c.put(f"{A}/units/{'0' * 32}", json={"name": "z"}).status_code == 404
    assert c.delete(f"{A}/units/{u['id']}").status_code == 200
    receive(env)
    assert c.delete(f"{A}/units/{env.a}").json()["code"] == "UNIT_NOT_EMPTY"
    assert "範例市政府" not in c.get(f"{A}/state").text       # 只有件數，沒有公文
    assert c.put(f"{A}/settings", json={"retention_days": -1}).status_code == 400
    assert c.put(f"{A}/settings", json={"retention_days": 90}).json()["retention_days"] == 90


def test_disabled_unit_is_closed(env):
    it = receive(env)
    env.c["admin"].put(f"/admin/doc-inbox/api/units/{env.a}", json={"enabled": False})
    assert env.c["C"].get(f"{B}/items/{it['id']}").status_code == 404


def test_actions_are_audited(env, monkeypatch):
    from app.core import audit_db
    seen = []
    monkeypatch.setattr(audit_db, "log_event", lambda ev, **k: seen.append((ev, k.get("username"), k.get("target"))))
    it = receive(env)
    do(env, "C", it, "done")
    env.c["C"].get(f"{B}/items/{it['id']}/original")
    got = [s for s in seen if s[0].startswith("doc_inbox")]
    assert [g[0] for g in got] == ["doc_inbox_receive", "doc_inbox_done", "doc_inbox_download"]
    assert all(g[1] and g[2] == it["number"] for g in got)


def test_sidebar_only_for_members(env):
    assert "sb-inbox-link" in env.c["C"].get("/doc-inbox").text
    page = env.c["X"].get("/doc-inbox").text
    assert "sb-inbox-link" not in page and "不在任何單位" in page
