"""存檔的最後一步（v1.17.90）：收完內容之後重新檢查權限，跟版本比對、寫檔綁在同一把鎖裡。

用真的執行緒卡在「內容收完、還沒寫檔」的那一刻，再去撤銷權限或讓別人先存。
"""
from __future__ import annotations

import threading
import time
import zipfile
import io

import pytest
from fastapi.testclient import TestClient

from app import main as app_main
from tests.test_office_editor import _call, _docx, _grant, _ws_list, eo_env, oe_env  # noqa: F401
from tests.test_office_editor_coedit import _bob_open, _share, co  # noqa: F401

PUT = {"X-WOPI-Override": "PUT"}


def _text(e) -> bytes:
    d = e["ws"]._root() / f"u{e['a']}" / e["fid"]
    p = next(f for f in d.iterdir() if f.stem == "file")
    return zipfile.ZipFile(io.BytesIO(p.read_bytes())).read("word/document.xml")


def _lock(e, src, tok, value, op="LOCK", **h):
    return _call(e, "POST", src, tok, headers={"X-WOPI-Override": op, "X-WOPI-Lock": value, **h})


@pytest.mark.parametrize("how", ["revoke", "drop_edit", "disable_user", "permission", "terminate", "expired"])
def test_rights_lost_while_the_body_was_arriving(co, monkeypatch, how):  # noqa: F811
    """進來時有權限，內容收完時已經沒有：不可以寫進去。"""
    from app.core import permissions, user_manager
    from app.web import wopi_routes as wr
    e = co
    sid = _share(e)
    tok, src, sess = _bob_open(e, sid)
    before = _text(e)
    real = wr._put

    def late(request, key, ctx, data):
        if how == "revoke":
            e["wsh"].revoke(e["a"], e["fid"])
        elif how == "drop_edit":
            c = e["wsh"].conn()
            with e["wsh"].db.tx(c):
                c.execute("UPDATE share_targets SET can_edit=0 WHERE share_id=?", (sid,))
        elif how == "disable_user":
            user_manager.update(e["b"], enabled=False)
        elif how == "permission":
            permissions.revoke_tool("user", str(e["b"]), "office-editor")
            permissions.set_subject_roles("user", str(e["b"]), [])
            permissions.invalidate_cache()
        elif how == "terminate":
            e["oe"].terminate(sess, "admin")
            e["oe"].page_ack(sess, e["b"], True)
        else:
            ctx.grant.exp = time.time() - 1 if hasattr(ctx.grant, "__dict__") else 0
        return real(request, key, ctx, data)
    monkeypatch.setattr(wr, "_put", late)
    try:
        r = _call(e, "POST", src, tok, "/contents", headers=PUT, data=_docx("late"))
        assert r.status_code == 401, (r.status_code, r.text)
        assert _text(e) == before
    finally:
        if how == "disable_user":
            user_manager.update(e["b"], enabled=True)


def test_revoke_waits_for_the_write_in_progress(co, monkeypatch):  # noqa: F811
    """已經通過檢查、正在寫的那一次：撤銷要等它寫完才回，回去之後檔案不會再變。"""
    from app.core import workspace as ws
    e = co
    tok, src, _s = _bob_open(e, _share(e))
    writing, go, order = threading.Event(), threading.Event(), []
    real = ws.replace_content_for_key

    def slow(*a, **k):
        writing.set()
        go.wait(20)
        out = real(*a, **k)
        order.append("written")
        return out
    monkeypatch.setattr(ws, "replace_content_for_key", slow)
    res = {}
    t = threading.Thread(target=lambda: res.update(r=_call(e, "POST", src, tok, "/contents", headers=PUT,
                                                          data=_docx("intime"),
                                                          )))

    def _revoke():
        e["wsh"].revoke(e["a"], e["fid"])
        order.append("revoked")
    # 沒有鎖也沒有時間戳的存檔會被拒絕：先拿鎖
    assert _lock(e, src, tok, "L1").status_code == 200
    t = threading.Thread(target=lambda: res.update(r=_call(e, "POST", src, tok, "/contents",
                                                          headers={**PUT, "X-WOPI-Lock": "L1"}, data=_docx("intime"))))
    t.start()
    assert writing.wait(20)
    t2 = threading.Thread(target=_revoke)
    t2.start()
    time.sleep(0.4)
    assert order == [], "還在寫的時候撤銷就回去了"
    go.set()
    t.join(30)
    t2.join(30)
    assert order == ["written", "revoked"] and res["r"].status_code == 200


def test_two_saves_with_the_same_baseline(oe_env):  # noqa: F811
    """兩個人從同一版改起、同時存：只有一個成功，另一個 409，不會默默蓋掉。"""
    from datetime import datetime, timezone
    e = oe_env
    tok, src = _grant(e)
    ts = _call(e, "GET", src, tok).json()["LastModifiedTime"]
    assert datetime.fromisoformat(ts.replace("Z", "+00:00")).tzinfo or timezone.utc
    time.sleep(0.05)
    barrier, out = threading.Barrier(4), []

    def one(i):
        c = TestClient(app_main.app, client=("127.0.0.1", 50000))
        barrier.wait()
        out.append(_call(e, "POST", src, tok, "/contents", client=c, data=_docx(f"writer{i}"),
                         headers={**PUT, "X-COOL-WOPI-Timestamp": ts}).status_code)
    th = [threading.Thread(target=one, args=(i,)) for i in range(4)]
    [t.start() for t in th]
    [t.join(60) for t in th]
    assert sorted(out) == [200, 409, 409, 409], out


def test_only_one_of_many_locks_wins(oe_env):  # noqa: F811
    e = oe_env
    oe = e["oe"]
    key = oe.file_key(e["a"], e["fid"])
    for _ in range(30):
        oe.clear_lock(key)
        b, won = threading.Barrier(8), []

        def one(i):
            b.wait()
            if oe.lock_op(key, "LOCK", f"L{i}", "srv")[0]:
                won.append(i)
        th = [threading.Thread(target=one, args=(i,)) for i in range(8)]
        [t.start() for t in th]
        [t.join(20) for t in th]
        assert len(won) == 1 and oe.get_lock(key) == f"L{won[0]}"
    oe.clear_lock(key)


def test_a_lock_belongs_to_the_server_that_took_it(oe_env):  # noqa: F811
    oe = oe_env["oe"]
    key = oe.file_key(oe_env["a"], oe_env["fid"])
    assert oe.lock_op(key, "LOCK", "same", "s1") == (True, "same")
    for op in ("LOCK", "REFRESH_LOCK", "UNLOCK"):
        assert oe.lock_op(key, op, "same", "s2") == (False, "same"), op
    assert oe.lock_op(key, "LOCK", "new", "s2", old="same")[0] is False
    assert oe.lock_op(key, "LOCK", "new", "s1", old="same") == (True, "new")
    assert oe.lock_op(key, "UNLOCK", "new", "s1")[0] and oe.get_lock(key) == ""


def test_saving_without_a_lock_or_a_baseline(oe_env):  # noqa: F811
    e = oe_env
    tok, src = _grant(e)
    before = _text(e)
    r = _call(e, "POST", src, tok, "/contents", headers=PUT, data=_docx("blind"), blind=True)
    assert r.status_code == 409 and _text(e) == before
    # 拿著鎖、沒帶時間：使用者在衝突視窗選了「覆寫」
    assert _lock(e, src, tok, "L1").status_code == 200
    r = _call(e, "POST", src, tok, "/contents", headers={**PUT, "X-WOPI-Lock": "L1"}, data=_docx("overwrite"))
    assert r.status_code == 200 and b"overwrite" in _text(e)


def test_ncods_exit_save_without_a_lock_is_kept_as_a_copy(eo_env):  # noqa: F811
    """服務重啟過、鎖不見了：NCODS 關閉後的那次存檔不可以丟，也不可以蓋掉原檔。"""
    e = eo_env
    tok, src = _grant(e)
    before = _text(e)
    r = _call(e, "POST", src, tok, "/contents", headers=PUT, data=_docx("exit"), blind=True)
    assert r.status_code == 200 and _text(e) == before
    assert any("編輯衝突" in m["name"] for m in _ws_list(e["ws"], f"u{e['a']}"))


def test_a_paused_server_can_still_finish_saving(oe_env):  # noqa: F811
    """設定頁把伺服器停用（沒刪）：不再開新的，正在編輯的人照樣存得回來。刪掉就立刻不收。"""
    e = oe_env
    oe = e["oe"]
    tok, src = _grant(e)
    assert _lock(e, src, tok, "L1").status_code == 200
    s = oe.get()
    oe.save({"servers": [dict(s["servers"][0], enabled=False)]})
    h = {**PUT, "X-WOPI-Lock": "L1"}
    assert _call(e, "POST", src, tok, "/contents", headers=h, data=_docx("draining")).status_code == 200
    try:
        oe.save({"enabled": True, "servers": []})
    except oe.OfficeEditorError:
        oe.save({"enabled": False, "servers": []})
    assert _call(e, "POST", src, tok, "/contents", headers=h, data=_docx("gone")).status_code in (401, 404)


def test_forged_source_address_does_not_pass_the_allow_list(oe_env):  # noqa: F811
    """不經過代理、自己帶「我是文件伺服器」的標頭：不算。"""
    e = oe_env
    tok, src = _grant(e)
    c = TestClient(app_main.app, client=("198.51.100.66", 50000))
    assert _call(e, "GET", src, tok, client=c).status_code == 401
    assert _call(e, "GET", src, tok).status_code == 200


def test_callback_address_never_comes_from_the_host_header(oe_env):  # noqa: F811
    from starlette.requests import Request
    from app.core import notify_settings
    oe = oe_env["oe"]
    oe.save({"wopi_base": ""})
    old = notify_settings.get().get("site_url")
    notify_settings.save({"site_url": ""})

    def base(host, server="192.0.2.5"):
        return oe.wopi_base(Request({"type": "http", "method": "GET", "path": "/", "scheme": "http", "query_string": b"",
                                     "headers": [(b"host", host.encode())], "server": (server, 8765),
                                     "client": ("198.51.100.1", 1)}))
    try:
        assert base("evil.example.net") == "" and base("192.0.2.99:8765") == ""
        assert base("192.0.2.5:8765") == "http://192.0.2.5:8765"
        assert base("127.0.0.1:8765", "127.0.0.1") == ""
        r = oe_env["ca"].post("/tools/office-editor/api/open", json={"file_id": oe_env["fid"], "mode": "edit"},
                              headers={"Host": "evil.example.net"})
        assert r.status_code == 409 and "access_token" not in r.text
        # 管理員儲存設定時，自動帶入他正在用的網址
        s = oe.get()
        r = oe_env["admin"].put("/admin/office-editor/api/settings", headers={"Origin": "https://doc.example.org"},
                                json={"enabled": True, "servers": s["servers"], "wopi_base": ""})
        assert r.status_code == 200 and oe.get()["wopi_base"] == "https://doc.example.org"
    finally:
        notify_settings.save({"site_url": old or ""})


def test_discovery_stops_reading_a_huge_answer():
    """真的起一個一直送資料的伺服器：讀到上限就停，不把它全收下來。"""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from app.core import office_editor as oe
    sent = {"n": 0}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.end_headers()
            try:
                for _ in range(2000):
                    self.wfile.write(b"x" * 65536)
                    sent["n"] += 65536
            except OSError:
                pass

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with pytest.raises(oe._TooLarge):
            oe._get_limited(f"http://127.0.0.1:{srv.server_address[1]}/", 200_000)
        time.sleep(0.3)
        assert sent["n"] < 30 * 1024 * 1024
    finally:
        srv.shutdown()


def test_doc_lock_is_reclaimed_and_exclusive():
    from app.core import doc_commit
    n, peak = [0], [0]

    def w():
        for _ in range(200):
            with doc_commit.lock("u1-x"), doc_commit.lock("u1-x"):
                n[0] += 1
                peak[0] = max(peak[0], n[0])
                n[0] -= 1
    th = [threading.Thread(target=w) for _ in range(8)]
    [t.start() for t in th]
    [t.join(30) for t in th]
    assert peak[0] == 1 and "u1-x" not in doc_commit._locks
    doc_commit.barrier("u1-x")
    doc_commit.barrier()
