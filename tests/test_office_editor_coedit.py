"""工作區檔案分享第二期：多人共編（v1.17.70；規格 docs-share/workspace-share/spec-draft-v0.md）。

擁有者把辦公文件分享出去並勾「可編輯」，對方用辦公文件編輯器一起編：
* 權杖綁「操作者」＋擁有者的檔案代號＋分享編號；CheckFileInfo 的 UserId 是操作者、OwnerId 是擁有者
* 存檔改寫擁有者工作區裡的那一份；稽核記分享編號與擁有者
* WOPI 每一次重新檢查分享：撤銷、拿掉編輯權、關掉多人共編、到期 → 下一次讀寫 401；頁面輪詢收到 revoked
* 沒給下載：編輯器關掉匯出與列印
* 沒有編輯權、不是辦公文件、沒有辦公文件編輯器權限 → 開不了（404）
* 權杖帶的分享跟檔案對不上 → 401
* 同一份文件大家同一個代號、綁同一台；輪詢回報一起編輯的人
"""
from __future__ import annotations

import io
import time
import zipfile
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.test_office_editor import BASE, _call, _docx, oe_env  # noqa: F401 —— oe_env 是 fixture


@pytest.fixture
def co(oe_env):
    from app.core import permissions, workspace_share as wsh
    e = oe_env
    wsh.reset_for_tests()
    wsh.save({"enabled": True, "max_days": 30, "coedit": True})
    c0 = wsh.conn()
    with wsh.db.tx(c0):
        c0.execute("DELETE FROM share_targets")
        c0.execute("DELETE FROM shares")
    for u in (e["a"], e["b"]):
        permissions.grant_tool("user", str(u), "workspace-share")
    permissions.invalidate_cache()
    e["wsh"] = wsh
    yield e
    wsh.save({"enabled": False})
    wsh.reset_for_tests()


def _share(e, *, edit=True, download=False, fid=None):
    r = e["ca"].put(f"/workspace/api/share/{fid or e['fid']}",
                    json={"targets": [{"type": "user", "key": str(e["b"]), "edit": edit, "download": download}],
                          "expires_at": time.time() + 7 * 86400})
    assert r.status_code == 200, r.text
    return r.json()["share"]["id"]


def _bob_open(e, sid, mode="edit"):
    r = e["cb"].post("/tools/office-editor/api/open", json={"share_id": sid, "mode": mode})
    assert r.status_code == 200, r.text
    d = r.json()
    return d["access_token"], parse_qs(urlsplit(d["action_url"]).query)["WOPISrc"][0], d["session"]


def test_recipient_edits_the_owners_file(co):
    e = co
    sid = _share(e)
    info = e["cb"].get(f"/tools/office-editor/api/shared/{sid}")
    assert info.status_code == 200 and info.json()["file"]["name"] == "合約草稿.docx"
    tok, src, _ = _bob_open(e, sid)
    assert src == f"{BASE}/wopi/files/u{e['a']}-{e['fid']}", "同一份文件用擁有者的代號"
    r = _call(e, "GET", src, tok)
    assert r.status_code == 200, r.text
    fi = r.json()
    assert fi["UserId"] == f"u{e['b']}" and fi["OwnerId"] == f"u{e['a']}"
    assert fi["UserCanWrite"] is True and fi["ReadOnly"] is False
    assert fi["DisableExport"] is True and fi["HidePrintOption"] is True, "沒給下載：關掉匯出與列印"
    r = _call(e, "POST", src, tok, "/contents", headers={"X-WOPI-Override": "PUT"}, data=_docx("bob-was-here"))
    assert r.status_code == 200, r.text
    path, _meta = e["wsh"].file_path(e["a"], e["fid"])
    assert b"bob-was-here" in zipfile.ZipFile(io.BytesIO(path.read_bytes())).read("word/document.xml"), "改寫擁有者的那一份"
    from app.core import audit_db
    for _ in range(50):
        row = audit_db.conn().execute("SELECT details_json FROM audit_events WHERE event_type='office_editor_save' "
                                      "ORDER BY id DESC LIMIT 1").fetchone()
        if row and sid in (row[0] or ""):
            break
        time.sleep(0.1)
    assert row and sid in row[0], "存檔稽核記分享編號"


def test_download_permission_keeps_export(co):
    e = co
    sid = _share(e, download=True)
    tok, src, _ = _bob_open(e, sid)
    fi = _call(e, "GET", src, tok).json()
    assert fi["DisableExport"] is False and fi["DisablePrint"] is False
    # 擁有者自己開：照舊全開
    r = e["ca"].post("/tools/office-editor/api/open", json={"file_id": e["fid"], "mode": "edit"})
    d = r.json()
    src2 = parse_qs(urlsplit(d["action_url"]).query)["WOPISrc"][0]
    fi = _call(e, "GET", src2, d["access_token"]).json()
    assert fi["UserId"] == fi["OwnerId"] == f"u{e['a']}" and fi["DisableExport"] is False


def test_view_only_share_cannot_open_in_the_editor(co):
    e = co
    sid = _share(e, edit=False)
    assert e["cb"].get(f"/tools/office-editor/api/shared/{sid}").status_code == 404
    r = e["cb"].post("/tools/office-editor/api/open", json={"share_id": sid, "mode": "edit"})
    assert r.status_code == 404
    r = e["cb"].post("/tools/office-editor/api/open", json={"share_id": sid, "mode": "view"})
    assert r.status_code == 404, "只有檢視權的走分享連結頁（轉成圖片），不開編輯器"


@pytest.mark.parametrize("how", ["revoke", "drop_edit", "coedit_off", "expire"])
def test_losing_the_right_blocks_the_next_wopi_call(co, how):
    e = co
    sid = _share(e)
    tok, src, sess = _bob_open(e, sid)
    assert _call(e, "GET", src, tok).status_code == 200
    if how == "revoke":
        e["ca"].delete(f"/workspace/api/share/{e['fid']}")
    elif how == "drop_edit":
        _share(e, edit=False)
    elif how == "coedit_off":
        e["wsh"].save({"coedit": False})
    else:
        c = e["wsh"].conn()
        with e["wsh"].db.tx(c):
            c.execute("UPDATE shares SET expires_at=? WHERE id=?", (time.time() - 1, sid))
    assert _call(e, "GET", src, tok).status_code == 401
    r = _call(e, "POST", src, tok, "/contents", headers={"X-WOPI-Override": "PUT"}, data=_docx("late"))
    assert r.status_code == 401
    st = e["cb"].get(f"/tools/office-editor/api/session/{sess}")
    assert st.status_code == 200 and st.json()["state"] == "revoked", st.text


def test_a_token_cannot_be_moved_to_another_file(co):
    e = co
    from app.core import office_editor as oe, workspace as ws
    other = ws.save_bytes_for_key(f"u{e['a']}", _docx("other"), "另一份.docx", user_label="oe-alice@local")
    sid = _share(e)                                 # 只分享了第一份
    srv = oe.get()["servers"][0]
    key = oe.file_key(e["a"], other["file_id"])
    tok, _ = oe.issue_token(e["b"], key, "edit", srv["id"], BASE, "https://doc.example.com", label="oe-bob", share=sid)
    assert _call(e, "GET", f"{BASE}/wopi/files/{key}", tok).status_code == 401
    # 沒帶分享編號、拿自己的身分打別人的檔：一律 401
    tok2, _ = oe.issue_token(e["b"], oe.file_key(e["a"], e["fid"]), "edit", srv["id"], BASE, "https://doc.example.com")
    assert _call(e, "GET", f"{BASE}/wopi/files/{oe.file_key(e['a'], e['fid'])}", tok2).status_code == 401


def test_non_office_files_cannot_be_co_edited(co):
    e = co
    import fitz
    doc = fitz.open(); doc.new_page()
    pdf = e["ws"].save_bytes_for_key(f"u{e['a']}", doc.tobytes(), "報價.pdf", user_label="oe-alice@local")
    sid = _share(e, fid=pdf["file_id"])
    a = e["wsh"].access(e["b"], sid)
    assert a and a["edit"] is False
    assert e["cb"].get(f"/tools/office-editor/api/shared/{sid}").status_code == 404


def test_needs_the_office_editor_permission(co):
    e = co
    from app.core import permissions
    sid = _share(e)
    permissions.revoke_tool("user", str(e["b"]), "office-editor")
    permissions.set_subject_roles("user", str(e["b"]), [])
    permissions.invalidate_cache()
    assert e["wsh"].can_coedit(e["b"], sid) is False
    assert e["cb"].get("/workspace/api/shared-with-me").json()["files"][0]["coedit"] is False


def test_same_server_and_participants(co):
    e = co
    sid = _share(e)
    ra = e["ca"].post("/tools/office-editor/api/open", json={"file_id": e["fid"], "mode": "edit"}).json()
    _tok, _src, sb = _bob_open(e, sid)
    rb = e["cb"].post("/tools/office-editor/api/open", json={"share_id": sid, "mode": "edit"}).json()
    assert ra["server"]["id"] == rb["server"]["id"]
    st = e["cb"].get(f"/tools/office-editor/api/session/{sb}").json()
    assert "oe-alice@local" in [o["user"] for o in st["others"]], st
    ed = e["ca"].get("/workspace/api/share-counts").json()["editing"]
    assert set(ed.get(e["fid"], [])) >= {"oe-alice@local", "oe-bob@local"}
    mine = e["cb"].get("/workspace/api/shared-with-me").json()["files"]
    assert mine[0]["coedit"] is True and "oe-alice@local" in mine[0]["editing"]


def test_sessions_survive_a_restart(co):
    """「誰正在編輯」寫進資料目錄：服務重啟後讀得回來，頁面的輪詢接得上（原本重新部署後一律 404、卡片看不到編輯中）。"""
    e = co
    from app.core import office_editor as oe
    sid = _share(e)
    _tok, _src, sess = _bob_open(e, sid)
    key = oe.file_key(e["a"], e["fid"])
    assert [p["user"] for p in oe.participants(key)] == ["oe-bob@local"]
    # 模擬重啟：記憶體清掉、檔案留著
    with oe._sess_guard:
        oe._sessions.clear()
    oe._sess_loaded = False
    assert [p["user"] for p in oe.participants(key)] == ["oe-bob@local"]
    assert e["cb"].get(f"/tools/office-editor/api/session/{sess}").status_code == 200
    assert e["fid"] in e["ca"].get("/workspace/api/share-counts").json()["editing"]
    # 關掉的不讀回來
    e["cb"].post(f"/tools/office-editor/api/session/{sess}/close")
    with oe._sess_guard:
        oe._sessions.clear()
    oe._sess_loaded = False
    assert oe.participants(key) == []


@pytest.mark.parametrize("how", ["terminate", "revoke_share"])
def test_a_revoked_token_can_still_release_its_lock(co, how):
    """強制中止 / 撤銷分享之後，伺服器關閉文件時要能用那張權杖 UNLOCK —— 擋掉的話鎖留著，之後 30 分鐘每個人開都只能唯讀
    （正式機 2026-12-13 20:58 實際發生：中止被分享者的編輯 → UNLOCK 401 → 後面每次開啟 LOCK 409）。
    其他讀寫照樣拒絕；鎖的值不對照樣 409。"""
    e = co
    oe = e["oe"]
    sid = _share(e)
    tok, src, sess = _bob_open(e, sid)
    assert _call(e, "POST", src, tok, headers={"X-WOPI-Override": "LOCK", "X-WOPI-Lock": "L-bob"}).status_code == 200
    if how == "terminate":
        oe.terminate(sess, "admin")
        oe.page_ack(sess, e["b"], True)               # 使用者那頁回報 → 權杖立刻失效
    else:
        e["ca"].delete(f"/workspace/api/share/{e['fid']}")
    assert _call(e, "GET", src, tok).status_code == 401
    assert _call(e, "POST", src, tok, headers={"X-WOPI-Override": "REFRESH_LOCK", "X-WOPI-Lock": "L-bob"}).status_code == 401
    assert _call(e, "POST", src, tok, "/contents", headers={"X-WOPI-Override": "PUT", "X-WOPI-Lock": "L-bob"},
                 data=_docx("late")).status_code == 401
    assert _call(e, "POST", src, tok, headers={"X-WOPI-Override": "UNLOCK", "X-WOPI-Lock": "wrong"}).status_code == 409
    assert _call(e, "POST", src, tok, headers={"X-WOPI-Override": "UNLOCK", "X-WOPI-Lock": "L-bob"}).status_code == 200
    key = oe.file_key(e["a"], e["fid"])
    assert oe.get_lock(key) == ""
    # 擁有者再開：拿得到鎖（不會變唯讀）
    d = e["ca"].post("/tools/office-editor/api/open", json={"file_id": e["fid"], "mode": "edit"}).json()
    src2 = parse_qs(urlsplit(d["action_url"]).query)["WOPISrc"][0]
    assert _call(e, "POST", src2, d["access_token"], headers={"X-WOPI-Override": "LOCK", "X-WOPI-Lock": "L-alice"}).status_code == 200
