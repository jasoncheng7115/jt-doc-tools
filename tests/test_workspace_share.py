"""工作區檔案分享第一期（v1.17.70；使用者 2026-12-13 規格，決定在 docs-share/workspace-share/spec-draft-v0.md）。

驗：
- 只有對象看得到（使用者、群組；群組成員即時判斷），別人經分享連結一律 404；擁有者自己可以打開確認（issue #68）
- 權限各自一組：沒給下載就下載不到；檢視不交出原檔（畫成 PNG）
- 到期、撤銷、帳號停用、擁有者停用、刪檔當下生效
- 到期上限、分享給自己、不存在的使用者都拒絕；沒有「分享工作區檔案」權限 403；功能關閉 404
- 分享中的檔案不被工作區保留期限清掉；撤銷後從撤銷時間重新算
- 稽核、通知匣、與我共用
"""
from __future__ import annotations

import time

import fitz
import pytest
from fastapi.testclient import TestClient

from app import main as app_main


def _pdf(pages: int = 2, text: str = "shared") -> bytes:
    doc = fitz.open()
    for i in range(pages):
        doc.new_page().insert_text((72, 72), f"{text} {i + 1}")
    return doc.tobytes()


def _session(uid):
    from app.core import sessions
    tok, _ = sessions.issue(uid, remember=False, ip="127.0.0.1", ua="pytest")
    c = TestClient(app_main.app)
    c.cookies.set(sessions.COOKIE_NAME, tok)
    return c


@pytest.fixture
def env(admin_session):
    from app.core import permissions, user_manager, workspace as ws, workspace_share as wsh
    ws.save_settings({"enabled": True, "retention_hours": 24})
    wsh.reset_for_tests()
    wsh.save({"enabled": True, "max_days": 30, "remind_days": 3, "notify_filename": False})
    c0 = wsh.conn()
    with wsh.db.tx(c0):                                 # 上一支測試留下的分享不算
        c0.execute("DELETE FROM share_targets")
        c0.execute("DELETE FROM shares")
    a = user_manager.create_local("sh-alice", "Alice", "UserPass1234")
    b = user_manager.create_local("sh-bob", "Bob", "UserPass1234")
    c = user_manager.create_local("sh-carol", "Carol", "UserPass1234")
    for u in (a, b, c):
        permissions.grant_tool("user", str(u), "workspace-share")
    meta = ws.save_bytes_for_key(f"u{a}", _pdf(), "報價單.pdf", user_label="sh-alice@local")
    yield {"wsh": wsh, "ws": ws, "a": a, "b": b, "c": c, "fid": meta["file_id"],
           "ca": _session(a), "cb": _session(b), "cc": _session(c), "admin": admin_session[0]}
    wsh.save({"enabled": False})
    wsh.reset_for_tests()


def _share(e, targets, days=7):
    return e["ca"].put(f"/workspace/api/share/{e['fid']}",
                       json={"targets": targets, "expires_at": time.time() + days * 86400})


def _sid(e, targets=None, days=7):
    r = _share(e, targets or [{"type": "user", "key": str(e["b"])}], days)
    assert r.status_code == 200, r.text
    return r.json()["share"]["id"]


def test_only_targets_can_open_and_view_does_not_hand_out_the_file(env):
    e = env
    sid = _sid(e)
    info = e["cb"].get(f"/workspace/shared/{sid}/info")
    assert info.status_code == 200, info.text
    d = info.json()
    assert d["name"] == "報價單.pdf" and d["kind"] == "pages" and d["pages"] == 2 and d["download"] is False
    png = e["cb"].get(f"/workspace/shared/{sid}/page/0")
    assert png.status_code == 200 and png.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert e["cb"].get(f"/workspace/shared/{sid}/download").status_code == 404, "沒有下載權限就拿不到原檔"
    # 不是對象：一律 404
    for path in ("", "/info", "/page/0", "/download"):
        assert e["cc"].get(f"/workspace/shared/{sid}{path}").status_code == 404
    # 被分享的人不能管理分享，也拿不到擁有者的檔
    assert e["cb"].get(f"/workspace/api/share/{e['fid']}").status_code == 404
    assert e["cb"].put(f"/workspace/api/share/{e['fid']}", json={"targets": [], "expires_at": 0}).status_code == 404
    assert e["cb"].get(f"/workspace/file/{e['fid']}").status_code == 404


def test_owner_can_open_own_share_link(env):
    """issue #68：分享的人複製連結自己打開確認，原本是 404。"""
    e = env
    wsh = e["wsh"]
    sid = _sid(e)                                       # 對象只給檢視
    page = e["ca"].get(f"/workspace/shared/{sid}")
    assert page.status_code == 200 and 'id="shMine"' in page.text
    assert 'id="shMine"' not in e["cb"].get(f"/workspace/shared/{sid}").text
    d = e["ca"].get(f"/workspace/shared/{sid}/info").json()
    assert d["mine"] is True and d["name"] == "報價單.pdf" and d["pages"] == 2 and d["coedit"] is False
    assert e["cb"].get(f"/workspace/shared/{sid}/info").json()["mine"] is False
    assert e["ca"].get(f"/workspace/shared/{sid}/page/0").content[:8] == b"\x89PNG\r\n\x1a\n"
    assert e["ca"].get(f"/workspace/shared/{sid}/download").content.startswith(b"%PDF")
    assert e["cb"].get(f"/workspace/shared/{sid}/download").status_code == 404, "對象的權限不受影響"
    # 自己的檔不會跑進「與我共用」，共編也不從分享連結走
    assert e["ca"].get("/workspace/api/shared-with-me").json()["files"] == []
    assert wsh.access(e["a"], sid) is None and wsh.can_coedit(e["a"], sid) is False
    # 別的使用者自己有分享，也開不了這一個
    assert wsh.owner_access(e["b"], sid) is None and wsh.owner_access(None, sid) is None
    # 到期、撤銷、功能關閉：擁有者看到的跟對方一樣是 404
    c = wsh.conn()
    with wsh.db.tx(c):
        c.execute("UPDATE shares SET expires_at=? WHERE id=?", (time.time() - 1, sid))
    assert e["ca"].get(f"/workspace/shared/{sid}").status_code == 404
    sid = _sid(e)
    assert e["ca"].get(f"/workspace/shared/{sid}").status_code == 200
    e["ca"].delete(f"/workspace/api/share/{e['fid']}")
    assert e["ca"].get(f"/workspace/shared/{sid}").status_code == 404
    sid = _sid(e)
    wsh.save({"enabled": False})
    assert e["ca"].get(f"/workspace/shared/{sid}").status_code == 404


def test_download_permission(env):
    e = env
    sid = _sid(e, [{"type": "user", "key": str(e["b"]), "download": True}])
    r = e["cb"].get(f"/workspace/shared/{sid}/download")
    assert r.status_code == 200 and r.content.startswith(b"%PDF") and "attachment" in r.headers["content-disposition"]


def test_group_membership_is_checked_live(env):
    from app.core import group_manager, permissions
    e = env
    gid = group_manager.create_local("sh-team")
    group_manager.set_members(gid, [e["c"]])
    permissions.invalidate_cache()
    sid = _sid(e, [{"type": "group", "key": str(gid)}])
    assert e["cc"].get(f"/workspace/shared/{sid}/info").status_code == 200
    group_manager.set_members(gid, [])
    permissions.invalidate_cache()
    assert e["cc"].get(f"/workspace/shared/{sid}/info").status_code == 404, "離開群組當下就看不到"


def test_revoke_expiry_and_disabled_accounts(env):
    from app.core import user_manager
    e = env
    wsh = e["wsh"]
    sid = _sid(e)
    assert e["cb"].get(f"/workspace/shared/{sid}/info").status_code == 200
    user_manager.update(e["b"], enabled=False)
    assert wsh.access(e["b"], sid) is None, "被分享的人停用"
    user_manager.update(e["b"], enabled=True)
    user_manager.update(e["a"], enabled=False)
    assert wsh.access(e["b"], sid) is None, "擁有者停用：分享立即失效"
    user_manager.update(e["a"], enabled=True)
    e["ca"] = _session(e["a"])                          # 停用會登出，重新登入
    c = wsh.conn()
    with wsh.db.tx(c):
        c.execute("UPDATE shares SET expires_at=? WHERE id=?", (time.time() - 1, sid))
    assert wsh.access(e["b"], sid) is None, "到期"
    sid = _sid(e)
    assert e["ca"].delete(f"/workspace/api/share/{e['fid']}").json()["revoked"] is True
    assert wsh.access(e["b"], sid) is None, "撤銷"


def test_validation(env):
    e = env
    assert _share(e, [{"type": "user", "key": str(e["a"])}]).json()["code"] == "SELF_TARGET"
    assert _share(e, [{"type": "user", "key": "99999"}]).json()["code"] == "UNKNOWN_USER"
    assert _share(e, [{"type": "role", "key": "admin"}]).json()["code"] == "BAD_TARGET"
    assert _share(e, [{"type": "user", "key": str(e["b"])}], days=31).json()["code"] == "BAD_EXPIRES"
    assert _share(e, [{"type": "user", "key": str(e["b"])}], days=-1).json()["code"] == "BAD_EXPIRES"
    r = e["ca"].put("/workspace/api/share/" + "f" * 32, json={"targets": [], "expires_at": 0})
    assert r.status_code == 404


def test_needs_the_share_permission_and_the_feature(env):
    from app.core import permissions
    e = env
    permissions.revoke_tool("user", str(e["a"]), "workspace-share")
    permissions.set_subject_roles("user", str(e["a"]), [])    # 預設角色有給分享，拿掉才驗得到
    permissions.invalidate_cache()
    assert not permissions.user_can_use_tool(e["a"], "workspace-share")
    r = _share(e, [{"type": "user", "key": str(e["b"])}])
    assert r.status_code == 403 and r.json()["code"] == "NO_PERMISSION"
    permissions.grant_tool("user", str(e["a"]), "workspace-share")
    permissions.invalidate_cache()
    sid = _sid(e)
    e["wsh"].save({"enabled": False})
    assert e["cb"].get(f"/workspace/shared/{sid}/info").status_code == 404
    assert e["ca"].get(f"/workspace/api/share/{e['fid']}").status_code == 404


def test_shared_files_survive_the_retention_sweep(env):
    e = env
    ws, wsh = e["ws"], e["wsh"]
    sid = _sid(e)
    d = ws._root() / f"u{e['a']}" / e["fid"]
    import json
    m = json.loads((d / "meta.json").read_text(encoding="utf-8"))
    m["saved_at"] = time.time() - 3 * 86400            # 早就超過 24 小時
    (d / "meta.json").write_text(json.dumps(m), encoding="utf-8")
    ws.sweep_older_than(24 * 3600)
    assert d.exists(), "分享中不可以被清掉"
    e["ca"].delete(f"/workspace/api/share/{e['fid']}")
    ws.sweep_older_than(24 * 3600)
    assert d.exists(), "剛撤銷：從撤銷時間重新算 24 小時"
    c = wsh.conn()
    with wsh.db.tx(c):
        c.execute("UPDATE shares SET ended_at=? WHERE id=?", (time.time() - 2 * 86400, sid))
    ws.sweep_older_than(24 * 3600)
    assert not d.exists(), "撤銷超過保留期限就照常清"
    assert wsh.get_share(e["a"], e["fid"]) is None


def test_deleting_the_file_removes_its_shares(env):
    e = env
    sid = _sid(e)
    assert e["ca"].post("/workspace/delete", data={"file_id": e["fid"]}).status_code == 200
    assert e["wsh"].access(e["b"], sid) is None
    assert e["wsh"].conn().execute("SELECT COUNT(*) FROM shares WHERE id=?", (sid,)).fetchone()[0] == 0


def test_shared_with_me_counts_and_inbox(env):
    e = env
    _sid(e, [{"type": "user", "key": str(e["b"]), "download": True}])
    mine = e["cb"].get("/workspace/api/shared-with-me").json()["files"]
    assert [x["name"] for x in mine] == ["報價單.pdf"] and mine[0]["download"] is True
    assert e["cc"].get("/workspace/api/shared-with-me").json()["files"] == []
    assert e["ca"].get("/workspace/api/share-counts").json()["counts"] == {e["fid"]: 1}
    items = e["wsh"].inbox_items(e["b"], seen_at=0)
    assert len(items) == 1 and items[0]["unread"] and items[0]["filename"] == "報價單.pdf"
    assert e["wsh"].inbox_items(e["b"], seen_at=time.time() + 1)[0]["unread"] is False
    assert e["wsh"].inbox_items(e["c"], seen_at=0) == []
    d = e["cb"].get("/api/my/inbox").json()
    assert any(it.get("kind") == "share" and it["link"].startswith("/workspace/shared/") for it in d["items"])
    assert d["unread"] >= 1


def test_share_counts_say_until_when_each_file_is_shared(env):
    """v1.17.71（使用者：保留期限 1 天、分享到 12/20，檔案到底留多久？）：`ends` 給畫面算預計清除時間。
    同一個檔取最晚的那筆；撤銷之後就不在裡面（從撤銷時間重新算保留期限）。"""
    e = env
    assert e["ca"].get("/workspace/api/share-counts").json()["ends"] == {}
    sid = _sid(e, days=5)
    ends = e["ca"].get("/workspace/api/share-counts").json()["ends"]
    assert set(ends) == {e["fid"]} and abs(ends[e["fid"]] - (time.time() + 5 * 86400)) < 60
    c = e["wsh"].conn()
    with e["wsh"].db.tx(c):                             # 另一筆已撤銷、到期更晚的分享：不算
        c.execute("INSERT INTO shares (id, owner_uid, file_id, created_at, updated_at, expires_at, ended_at, created_by) "
                  "SELECT 'x' || id, owner_uid, file_id, created_at, updated_at, expires_at + 86400, ?, created_by FROM shares "
                  "WHERE id=?", (time.time(), sid))
    ends2 = e["ca"].get("/workspace/api/share-counts").json()["ends"]
    assert ends2 == ends, "已撤銷的分享不算"
    assert e["cb"].get("/workspace/api/share-counts").json()["ends"] == {}, "只回自己的檔案"
    e["ca"].delete(f"/workspace/api/share/{e['fid']}")
    assert e["ca"].get("/workspace/api/share-counts").json()["ends"] == {}


def test_subject_search_needs_a_query(env):
    e = env
    assert e["ca"].get("/workspace/api/share-subjects").json()["users"] == []
    r = e["ca"].get("/workspace/api/share-subjects", params={"q": "sh-bo"}).json()
    assert [u["key"] for u in r["users"]] == [str(e["b"])]


def test_audit_events(env):
    from app.core import audit_db
    e = env
    sid = _sid(e, [{"type": "user", "key": str(e["b"]), "download": True}])
    e["cb"].get(f"/workspace/shared/{sid}/download")
    want = {"workspace_share_set", "workspace_share_download"}
    for _ in range(50):
        got = {r["event_type"] for r in audit_db.conn().execute(
            "SELECT event_type FROM audit_events WHERE event_type LIKE 'workspace_share_%'")}
        if want <= got:
            break
        time.sleep(0.1)
    assert want <= got, got


def test_admin_settings_list_and_revoke(env):
    e = env
    admin = e["admin"]
    sid = _sid(e)
    s = admin.get("/admin/workspace-share/api/settings").json()
    assert s["enabled"] is True and s["active"] is True and s["max_days"] == 30
    lst = admin.get("/admin/workspace-share/api/shares").json()["shares"]
    assert [x["id"] for x in lst] == [sid] and lst[0]["name"] == "報價單.pdf" and lst[0]["targets"] == 1
    assert admin.delete(f"/admin/workspace-share/api/shares/{sid}").status_code == 200
    assert e["wsh"].access(e["b"], sid) is None
    assert admin.delete(f"/admin/workspace-share/api/shares/{sid}").status_code == 404
    r = admin.put("/admin/workspace-share/api/settings", json={"max_days": 0})
    assert r.status_code == 400
    assert admin.put("/admin/workspace-share/api/settings", json={"max_days": 5}).json()["max_days"] == 5
    assert _share(e, [{"type": "user", "key": str(e["b"])}], days=6).json()["code"] == "BAD_EXPIRES"
    # 一般使用者打不到管理端
    assert e["cb"].get("/admin/workspace-share/api/shares").status_code in (302, 303, 401, 403)
    assert admin.get("/admin/workspace-share").status_code == 200


def test_enabling_needs_login(env, monkeypatch):
    wsh = env["wsh"]
    monkeypatch.setattr(wsh, "_auth_enabled", lambda: False)
    with pytest.raises(wsh.ShareError) as ei:
        wsh.save({"enabled": True})
    assert ei.value.code == "AUTH_REQUIRED"
    assert wsh.is_enabled() is False


def test_expiry_reminder_once(env, monkeypatch):
    e = env
    wsh = e["wsh"]
    sent = []
    monkeypatch.setattr("app.core.notify_channels.broadcast", lambda *a, **k: sent.append(a) or {})
    monkeypatch.setattr("app.core.notify_settings.resolve_for_user", lambda key: (["email"], {}))
    _sid(e, days=1)
    assert wsh.remind_owners() == 1
    assert wsh.remind_owners() == 0, "同一筆只提醒一次"


def test_shared_page_renders(env):
    e = env
    sid = _sid(e)
    r = e["cb"].get(f"/workspace/shared/{sid}")
    assert r.status_code == 200 and "shName" in r.text
    assert e["cc"].get(f"/workspace/shared/{sid}").status_code == 404
    page = e["ca"].get("/workspace")
    assert page.status_code == 200 and "wssDlg" in page.text


def test_owner_info_tells_same_names_apart(env):
    """分享者名字移過去彈出卡片（使用者 2026-12-13：接了多種認證、同名的人分不出來）：各處都帶帳號與認證來源，不帶 email。"""
    e = env
    sid = _sid(e)
    want = {"name": "Alice", "account": "sh-alice@local", "source": "local"}
    assert e["cb"].get(f"/workspace/shared/{sid}/info").json()["owner_info"] == want
    assert e["cb"].get("/workspace/api/shared-with-me").json()["files"][0]["owner_info"] == want
    assert e["wsh"].inbox_items(e["b"], seen_at=0)[0]["owner_info"] == want
    assert "email" not in want and all("@" not in v for k, v in want.items() if k != "account")


def test_admin_can_make_a_share_permanent(env):
    """v1.17.71（客戶：常態共用的檔案由管理員設成永久不刪除，一般資料維持 30 天清除）：
    長期分享不到期、檔案不被保留期限清掉；擁有者改對象不會把它變回有期限；改回一般分享＝現在起算上限天數；
    只有管理員能設；記稽核。"""
    from app.core import audit_db
    e = env
    ws, wsh, admin = e["ws"], e["wsh"], e["admin"]
    sid = _sid(e)
    assert e["ca"].put(f"/admin/workspace-share/api/shares/{sid}/permanent", json={"permanent": True}).status_code \
        in (302, 303, 401, 403), "一般使用者（擁有者也一樣）不能設長期分享"
    assert admin.put(f"/admin/workspace-share/api/shares/{sid}/permanent", json={"permanent": "yes"}).status_code == 400
    assert admin.put("/admin/workspace-share/api/shares/" + "0" * 32 + "/permanent", json={"permanent": True}).status_code == 404
    r = admin.put(f"/admin/workspace-share/api/shares/{sid}/permanent", json={"permanent": True})
    assert r.status_code == 200, r.text
    lst = admin.get("/admin/workspace-share/api/shares").json()["shares"]
    assert lst[0]["permanent"] is True and lst[0]["expires_at"] is None
    sh = e["ca"].get(f"/workspace/api/share/{e['fid']}").json()["share"]
    assert sh["permanent"] is True and sh["expires_at"] is None, "對外不露出 9999 年"
    assert e["ca"].get("/workspace/api/share-counts").json()["ends"] == {e["fid"]: None}
    mine = e["cb"].get("/workspace/api/shared-with-me").json()["files"]
    assert mine[0]["permanent"] is True and mine[0]["expires_at"] is None
    assert wsh.access(e["b"], sid)["permanent"] is True
    # 擁有者改對象：送什麼到期日都不影響（超過上限、亂寫都一樣），仍是長期
    r = e["ca"].put(f"/workspace/api/share/{e['fid']}", json={"targets": [{"type": "user", "key": str(e["b"])},
                                                                         {"type": "user", "key": str(e["c"])}],
                                                             "expires_at": "x"})
    assert r.status_code == 200, r.text
    assert r.json()["share"]["permanent"] is True and len(r.json()["share"]["targets"]) == 2
    # 放很久也不清
    d = ws._root() / f"u{e['a']}" / e["fid"]
    import json
    m = json.loads((d / "meta.json").read_text(encoding="utf-8"))
    m["saved_at"] = time.time() - 400 * 86400
    (d / "meta.json").write_text(json.dumps(m), encoding="utf-8")
    ws.sweep_older_than(24 * 3600)
    assert d.exists(), "長期分享的檔案不可以被清掉"
    assert wsh.due_reminders() == [], "長期分享不寄到期提醒"
    # 改回一般分享：到期＝現在起算上限天數
    assert admin.put(f"/admin/workspace-share/api/shares/{sid}/permanent", json={"permanent": False}).status_code == 200
    sh = e["ca"].get(f"/workspace/api/share/{e['fid']}").json()["share"]
    assert sh["permanent"] is False and abs(sh["expires_at"] - (time.time() + 30 * 86400)) < 60
    # 擁有者撤銷長期分享也可以（擁有者控制自己的檔案）
    assert admin.put(f"/admin/workspace-share/api/shares/{sid}/permanent", json={"permanent": True}).status_code == 200
    e["ca"].delete(f"/workspace/api/share/{e['fid']}")
    assert wsh.access(e["b"], sid) is None
    assert admin.put(f"/admin/workspace-share/api/shares/{sid}/permanent", json={"permanent": True}).status_code == 404
    for _ in range(50):
        n = audit_db.conn().execute("SELECT COUNT(*) FROM audit_events WHERE event_type='workspace_share_permanent'").fetchone()[0]
        if n >= 3:
            break
        time.sleep(0.1)
    assert n >= 3


def test_permanent_column_migration_keeps_existing_shares(tmp_path, monkeypatch):
    """舊版（第 1 版資料表、沒有 permanent 欄）升級：既有分享照讀、預設不是長期。"""
    import sqlite3
    from app.core import workspace_share as wsh
    p = tmp_path / "ws.sqlite"
    c = sqlite3.connect(p)
    wsh._m1_initial(c)
    c.execute("INSERT INTO shares(id, owner_uid, file_id, created_at, updated_at, expires_at) VALUES ('a'||'1',1,'f',1,1,?)",
              (time.time() + 86400,))
    c.execute("PRAGMA user_version=1"); c.commit(); c.close()
    from app.core import db
    db.migrate(p, wsh._MIGRATIONS)
    c = sqlite3.connect(p); c.row_factory = sqlite3.Row
    r = c.execute("SELECT * FROM shares").fetchone()
    assert r["permanent"] == 0 and r["file_id"] == "f"
