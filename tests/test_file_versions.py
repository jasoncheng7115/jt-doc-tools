"""工作區檔案分享第三期：版本歷史與還原（v1.17.70；`app/core/file_versions.py`）。

* 辦公文件編輯器存回來：新一輪編輯的第一次存檔前把舊內容存成一個版本；同一輪的自動存檔不重複存；
  隔了 30 分鐘（新一輪）或距離上個版本 2 小時才再存
* 分享對象一起編輯的存檔一樣留版本（記是誰存的）
* 保留數、天數；保留數 0 ＝不留；排程清理
* 版本算在擁有者額度；放不下先丟最舊的、還是放不下就不留，**存檔照常**
* 還原只給擁有者：先把目前內容存成一個版本再寫回；正在編輯（有鎖）時 409；別人 / 分享對象 404
* 下載、刪除；刪檔時版本一起刪
"""
from __future__ import annotations

import io
import time
import zipfile

import pytest

from tests.test_office_editor import _call, _docx, _grant, oe_env  # noqa: F401 —— oe_env 是 fixture


def _text(data: bytes) -> bytes:
    return zipfile.ZipFile(io.BytesIO(data)).read("word/document.xml")


def _put(e, tok, src, body):
    r = _call(e, "POST", src, tok, "/contents", headers={"X-WOPI-Override": "PUT"}, data=_docx(body))
    assert r.status_code == 200, r.text


def _versions(e, c=None):
    r = (c or e["ca"]).get(f"/workspace/api/versions/{e['fid']}")
    return r


def _age(e, **kw):
    """把版本索引裡的時間往回撥（模擬過了一段時間）。"""
    from app.core import file_versions as fv
    d = fv._entry(f"u{e['a']}", e["fid"])
    idx = fv._index(d)
    for k, sec in kw.items():
        idx[k] = float(idx.get(k) or time.time()) - sec
    fv._write_index(d, idx)


@pytest.fixture
def ve(oe_env):
    e = oe_env
    e["ws"].save_settings({"enabled": True, "versions_keep": 10, "versions_days": 30, "per_user_quota_mb": 500})
    yield e
    e["ws"].save_settings({"versions_keep": 10, "versions_days": 30, "per_user_quota_mb": 500})


def test_first_save_of_a_round_keeps_the_old_content(ve):
    e = ve
    tok, src = _grant(e)
    _put(e, tok, src, "v1")
    _put(e, tok, src, "v2")                              # 同一輪的自動存檔：不再留
    vs = _versions(e).json()["versions"]
    assert len(vs) == 1 and vs[0]["reason"] == "edit" and vs[0]["by"]
    r = e["ca"].get(f"/workspace/api/versions/{e['fid']}/{vs[0]['id']}")
    assert r.status_code == 200 and b"alice" in _text(r.content), "版本是編輯之前的原檔"
    assert "attachment" in r.headers["content-disposition"]
    _age(e, last_save_at=31 * 60)                        # 隔了 30 分鐘＝新一輪
    _put(e, tok, src, "v3")
    vs = _versions(e).json()["versions"]
    assert len(vs) == 2
    r = e["ca"].get(f"/workspace/api/versions/{e['fid']}/{vs[0]['id']}")
    assert b"v2" in _text(r.content), "新的在前：新一輪之前的內容"
    _age(e, last_snapshot_at=2 * 3600 + 60)               # 一直開著編：兩小時再留一個
    _put(e, tok, src, "v4")
    assert len(_versions(e).json()["versions"]) == 3
    lst = e["ca"].get("/workspace/api/list").json()["files"]
    assert [f.get("versions") for f in lst if f["file_id"] == e["fid"]] == [3]


def test_keep_limit_days_and_off(ve):
    e = ve
    from app.core import file_versions as fv
    e["ws"].save_settings({"versions_keep": 2})
    tok, src = _grant(e)
    for i in range(4):
        _age(e, last_save_at=31 * 60) if i else None
        _put(e, tok, src, f"k{i}")
    vs = _versions(e).json()["versions"]
    assert len(vs) == 2, "最多留 2 個"
    files = list((fv._entry(f"u{e['a']}", e["fid"]) / "versions").glob("*.docx"))
    assert len(files) == 2, "丟掉的版本檔要真的刪掉"
    e["ws"].save_settings({"versions_keep": 10, "versions_days": 1})
    d = fv._entry(f"u{e['a']}", e["fid"])
    idx = fv._index(d)
    idx["versions"][0]["archived_at"] -= 2 * 86400
    fv._write_index(d, idx)
    assert fv.prune_all() >= 1 and len(_versions(e).json()["versions"]) == 1
    e["ws"].save_settings({"versions_keep": 0})
    assert fv.prune_all() >= 1 and _versions(e).json()["versions"] == []
    _age(e, last_save_at=31 * 60)
    _put(e, tok, src, "off")
    assert _versions(e).json()["versions"] == [], "保留數 0：不留版本"


def test_quota_full_skips_the_version_but_still_saves(ve):
    e = ve
    from app.core import file_versions as fv, workspace as ws
    tok, src = _grant(e)
    used = ws.usage_for_key(f"u{e['a']}")["used_bytes"]
    # 額度只夠新內容、不夠再多一份舊版本（額度照目前用量設，前面測試留下的檔案也算在內）
    ws.save_settings({"per_user_quota_mb": used // (1024 * 1024) + 1})
    q = ws.usage_for_key(f"u{e['a']}")["quota_bytes"]
    big = q - used - 2000
    filler = ws.save_bytes_for_key(f"u{e['a']}", b"x" * big, "填滿.txt", user_label="oe-alice@local")
    left = q - ws.usage_for_key(f"u{e['a']}")["used_bytes"]
    # 剩 300 位元組：放得下新內容（只多幾個位元組），放不下一份舊版本（約 570）
    ws.replace_content_for_key(f"u{e['a']}", filler["file_id"], b"x" * (big + left - 300))
    # meta.json 記的大小位數會跟著變（剩 300 或 301）：只要「放得下新內容、放不下一份舊版本」就好
    assert 150 <= q - ws.usage_for_key(f"u{e['a']}")["used_bytes"] <= 450
    _put(e, tok, src, "still-saved")
    path = fv._entry(f"u{e['a']}", e["fid"]) / "file.docx"
    assert b"still-saved" in _text(path.read_bytes())
    assert _versions(e).json()["versions"] == []


def test_restore_owner_only_and_not_while_editing(ve):
    e = ve
    from app.core import office_editor as oe
    tok, src = _grant(e)
    _put(e, tok, src, "after-edit")
    vid = _versions(e).json()["versions"][0]["id"]
    # 編輯中（WOPI 鎖還在）不准還原
    oe.set_lock(oe.file_key(e["a"], e["fid"]), "L1", oe.get()["servers"][0]["id"])
    r = e["ca"].post(f"/workspace/api/versions/{e['fid']}/{vid}/restore")
    assert r.status_code == 409 and r.json()["code"] == "EDITING"
    oe.clear_lock(oe.file_key(e["a"], e["fid"]))
    oe.reset_for_tests()                                  # 沒有人開著
    oe.save({"enabled": True, "servers": [{"name": "COOL", "kind": "cool", "url": "https://office.example.com",
                                           "allowed_ips": ["192.0.2.0/24"]}], "wopi_base": "https://doc.example.com"})
    # 別人看不到、還原不了、刪不了
    assert e["cb"].get(f"/workspace/api/versions/{e['fid']}").status_code == 404
    assert e["cb"].post(f"/workspace/api/versions/{e['fid']}/{vid}/restore").status_code == 404
    assert e["cb"].delete(f"/workspace/api/versions/{e['fid']}/{vid}").status_code == 404
    assert e["cb"].get(f"/workspace/api/versions/{e['fid']}/{vid}").status_code == 404
    r = e["ca"].post(f"/workspace/api/versions/{e['fid']}/{vid}/restore")
    assert r.status_code == 200, r.text
    from app.core import file_versions as fv
    path = fv._entry(f"u{e['a']}", e["fid"]) / "file.docx"
    assert b"alice" in _text(path.read_bytes()), "寫回那一版"
    vs = _versions(e).json()["versions"]
    assert vs[0]["reason"] == "restore" and len(vs) == 2, "還原前的內容也留成一個版本"
    got = e["ca"].get(f"/workspace/api/versions/{e['fid']}/{vs[0]['id']}")
    assert b"after-edit" in _text(got.content)


def test_shared_recipient_saves_keep_versions_but_cannot_see_them(ve):
    e = ve
    from app.core import permissions, workspace_share as wsh
    wsh.reset_for_tests()
    wsh.save({"enabled": True, "coedit": True})
    permissions.grant_tool("user", str(e["a"]), "workspace-share")
    permissions.invalidate_cache()
    r = e["ca"].put(f"/workspace/api/share/{e['fid']}",
                    json={"targets": [{"type": "user", "key": str(e["b"]), "edit": True}], "expires_at": time.time() + 86400})
    sid = r.json()["share"]["id"]
    d = e["cb"].post("/tools/office-editor/api/open", json={"share_id": sid, "mode": "edit"}).json()
    from urllib.parse import parse_qs, urlsplit
    src = parse_qs(urlsplit(d["action_url"]).query)["WOPISrc"][0]
    _put(e, d["access_token"], src, "bob-edit")
    vs = _versions(e).json()["versions"]
    assert len(vs) == 1 and vs[0]["by"] == "oe-bob@local", "記是誰存的"
    assert e["cb"].get(f"/workspace/api/versions/{e['fid']}").status_code == 404
    wsh.save({"enabled": False})
    wsh.reset_for_tests()


def test_delete_version_and_file(ve):
    e = ve
    from app.core import file_versions as fv
    tok, src = _grant(e)
    _put(e, tok, src, "x")
    vid = _versions(e).json()["versions"][0]["id"]
    assert e["ca"].delete(f"/workspace/api/versions/{e['fid']}/{vid}").status_code == 200
    assert _versions(e).json()["versions"] == []
    assert e["ca"].delete(f"/workspace/api/versions/{e['fid']}/{vid}").status_code == 404
    _age(e, last_save_at=31 * 60)
    _put(e, tok, src, "y")
    d = fv._entry(f"u{e['a']}", e["fid"])
    assert (d / "versions").is_dir()
    assert e["ca"].post("/workspace/delete", data={"file_id": e["fid"]}).status_code == 200
    assert not d.exists(), "刪檔時版本一起刪"
    assert e["ca"].get(f"/workspace/api/versions/{e['fid']}").status_code == 404
