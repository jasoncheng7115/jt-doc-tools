"""使用者自己建立、自己管理的共用名片簿（v1.17.71）。

客戶：秘書管的共用名片簿，一般帳號不要看到（沒權限的本來就看不到，這裡也驗一次）；而且不要讓系統管理員
把自己加進成員就看得到名片。使用者選「使用者自建自管」：

* 一般使用者在名片辨識裡建立共用名片簿，建立者就是管理人（`manage`）；成員分 view / edit / manage
* 有管理人的名片簿：管理員改不了成員、名稱與保留期限（409），看不到成員名單（只看得到管理人與人數），
  只能刪除整本（會通知管理人、記稽核）
* 不是管理人的成員改不了設定與成員（403）；不是成員的看不到（列表沒有、讀 404）
* 至少要留一位管理人；管理人帳號都停用了，管理員才能重新指定
* 舊版由管理員建立、沒有管理人的：管理員照舊可以改，把成員設成管理人之後就交出去
* 管理員可以關掉「使用者可以建立」

資料全部杜撰。
"""
from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from app import main as app_main
from app.tools.business_card_reader import books, notify

API = "/tools/business-card-reader/api"
ADMIN = "/admin/business-cards/api"


@pytest.fixture
def ppl(admin_session, monkeypatch):
    from app.core import permissions, sessions, user_manager
    admin, *_ = admin_session
    tag = uuid.uuid4().hex[:6]
    ids = {n: user_manager.create_local(f"sm-{n}-{tag}", f"{n}-{tag}", "UserPass1234", roles=[])
           for n in ("sec", "bob", "carol")}
    cl = {"admin": admin}
    for n, uid in ids.items():
        permissions.grant_tool("user", str(uid), "business-card-reader")
        tok, _ = sessions.issue(uid, remember=False, ip="127.0.0.1", ua="pytest")
        c = TestClient(app_main.app)
        c.cookies.set(sessions.COOKIE_NAME, tok)
        cl[n] = c
    books.set_users_can_create(True)
    sent = []
    monkeypatch.setattr(notify, "book_deleted_by_admin", lambda name, uids, by: sent.append((name, list(uids), by)))
    yield cl, ids, sent
    books.set_users_can_create(True)
    for n in ("sec", "bob", "carol"):
        cl[n].close()


def _create(c, name=None):
    name = name or "秘書處-" + uuid.uuid4().hex[:8]
    r = c.post(f"{API}/books", json={"name": name, "keep_days": 0})
    assert r.status_code == 200, r.text
    return r.json()["book"]["id"], name


def _mine(c, bid):
    return next((b for b in c.get(f"{API}/books").json()["items"] if b["id"] == bid), None)


def test_a_user_creates_and_manages_a_shared_book(ppl):
    cl, ids, _ = ppl
    assert cl["sec"].get(f"{API}/books").json()["can_create"] is True
    bid, name = _create(cl["sec"])
    me = _mine(cl["sec"], bid)
    assert me and me["can_manage"] is True and me["role"] == "edit"
    # 不是成員：列表沒有、讀不到
    assert _mine(cl["bob"], bid) is None and _mine(cl["carol"], bid) is None
    assert cl["bob"].get(f"{API}/books/{bid}/people").status_code == 404
    assert cl["bob"].get(f"{API}/books/{bid}/members").status_code == 404
    # 管理人加 bob（可查詢）
    r = cl["sec"].put(f"{API}/books/{bid}/members", json={"members": [
        {"type": "user", "key": str(ids["sec"]), "role": "manage"}, {"type": "user", "key": str(ids["bob"]), "role": "view"}]})
    assert r.status_code == 200, r.text
    assert {m["role"] for m in r.json()["members"]} == {"manage", "view"}
    bob = _mine(cl["bob"], bid)
    assert bob and bob["role"] == "view" and bob["can_manage"] is False
    assert _mine(cl["carol"], bid) is None, "加 bob 不會讓別人看到"
    # bob 不是管理人：改不了成員、名稱、刪除
    assert cl["bob"].put(f"{API}/books/{bid}/members", json={"members": []}).status_code == 403
    assert cl["bob"].patch(f"{API}/books/{bid}", json={"name": "x"}).status_code == 403
    assert cl["bob"].request("DELETE", f"{API}/books/{bid}", json={"confirm": name}).status_code == 403
    assert cl["bob"].get(f"{API}/books/{bid}/members").status_code == 403
    # 管理人改名稱、保留天數
    r = cl["sec"].patch(f"{API}/books/{bid}", json={"name": name + "2", "keep_days": 90})
    assert r.status_code == 200 and r.json()["keep_days"] == 90
    # 至少要留一位管理人
    r = cl["sec"].put(f"{API}/books/{bid}/members", json={"members": [{"type": "user", "key": str(ids["bob"]), "role": "view"}]})
    assert r.status_code == 400
    # 名稱不對不刪；對了刪掉
    assert cl["sec"].request("DELETE", f"{API}/books/{bid}", json={"confirm": "x"}).status_code == 400
    assert cl["sec"].request("DELETE", f"{API}/books/{bid}", json={"confirm": name + "2"}).status_code == 200
    assert _mine(cl["sec"], bid) is None


def test_admin_cannot_add_themselves_to_a_managed_book(ppl):
    cl, ids, sent = ppl
    admin = cl["admin"]
    bid, name = _create(cl["sec"])
    cl["sec"].put(f"{API}/books/{bid}/members", json={"members": [
        {"type": "user", "key": str(ids["sec"]), "role": "manage"}, {"type": "user", "key": str(ids["bob"]), "role": "edit"}]})
    st = admin.get(f"{ADMIN}/state").json()
    b = next(x for x in st["shared"] if x["id"] == bid)
    assert b["managed"] is True and b["members"] == [] and b["member_count"] == 2, "管理員看不到成員名單"
    assert [m["key"] for m in b["managers"]] == [str(ids["sec"])]
    # 管理員要把自己加進去：409
    from app.core import user_manager
    admin_uid = next(u["id"] for u in user_manager.list_users() if u.get("username") == "jtdt-admin") \
        if any(u.get("username") == "jtdt-admin" for u in user_manager.list_users()) else 1
    r = admin.put(f"{ADMIN}/books/{bid}/members", json={"members": [{"type": "user", "key": str(admin_uid), "role": "edit"}]})
    assert r.status_code == 409, r.text
    assert admin.put(f"{ADMIN}/books/{bid}", json={"name": "改名", "keep_days": 1}).status_code == 409
    assert {m["key"] for m in books.get_members(bid)} == {str(ids["sec"]), str(ids["bob"])}, "成員沒被動到"
    # 管理員只能刪除整本，刪除會通知管理人
    assert admin.request("DELETE", f"{ADMIN}/books/{bid}", json={"confirm": name}).status_code == 200
    assert sent and sent[-1][0] == name and sent[-1][1] == [ids["sec"]]


def test_admin_can_reassign_when_managers_are_gone_and_hand_over_legacy_books(ppl):
    from app.core import user_manager
    cl, ids, _ = ppl
    admin = cl["admin"]
    bid, _name = _create(cl["sec"])
    # 管理人帳號停用：沒有可用的管理人 → 管理員可以重新指定
    user_manager.update(ids["sec"], enabled=False)
    try:
        assert books.has_active_manager(bid) is False
        r = admin.put(f"{ADMIN}/books/{bid}/members", json={"members": [{"type": "user", "key": str(ids["bob"]), "role": "manage"}]})
        assert r.status_code == 200, r.text
        assert books.has_active_manager(bid) is True
        assert admin.put(f"{ADMIN}/books/{bid}/members", json={"members": []}).status_code == 409, "交出去之後管理員就改不了"
        assert _mine(cl["bob"], bid)["can_manage"] is True
    finally:
        user_manager.update(ids["sec"], enabled=True)
    # 舊版：管理員建立、沒有管理人 → 照舊可以改
    lname = "舊版共用-" + uuid.uuid4().hex[:8]
    lid = admin.post(f"{ADMIN}/books", json={"name": lname, "keep_days": 0}).json()["created"]
    assert admin.put(f"{ADMIN}/books/{lid}/members", json={"members": [{"type": "user", "key": str(ids["carol"]), "role": "edit"}]}).status_code == 200
    assert admin.put(f"{ADMIN}/books/{lid}", json={"name": lname, "keep_days": 30}).status_code == 200


def test_admin_can_turn_off_self_created_books(ppl):
    cl, _ids, _ = ppl
    admin = cl["admin"]
    r = admin.put(f"{ADMIN}/settings", json={"users_can_create": False})
    assert r.status_code == 200 and r.json()["users_can_create"] is False
    assert cl["sec"].get(f"{API}/books").json()["can_create"] is False
    assert cl["sec"].post(f"{API}/books", json={"name": "不可以-" + uuid.uuid4().hex[:6]}).status_code == 403
    assert admin.put(f"{ADMIN}/settings", json={"users_can_create": "yes"}).status_code == 400
    assert admin.put(f"{ADMIN}/settings", json={"users_can_create": True}).json()["users_can_create"] is True


def test_subject_search_needs_a_query_and_hides_disabled_accounts(ppl):
    from app.core import user_manager
    cl, ids, _ = ppl
    assert cl["sec"].get(f"{API}/subjects").json() == {"users": [], "groups": [], "ous": []}
    bob_name = user_manager.get_by_id(ids["bob"])["username"]
    got = cl["sec"].get(f"{API}/subjects", params={"q": bob_name}).json()["users"]
    assert [u["key"] for u in got] == [str(ids["bob"])]
    user_manager.update(ids["bob"], enabled=False)
    try:
        assert cl["sec"].get(f"{API}/subjects", params={"q": bob_name}).json()["users"] == []
    finally:
        user_manager.update(ids["bob"], enabled=True)
