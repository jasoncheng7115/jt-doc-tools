"""辦公文件編輯器（office-editor，v1.17.64 試做）：WOPI 檔案主機的資安與行為。

規格 `docs-share/web-office/spec-v1.md` §8 的檢查清單逐條驗：
* 查詢字串只收 access_token（＋ttl）；權杖竄改 / 換檔 / 換人 / 唯讀寫入 → 401
* 簽章（proof key）：沒有、錯的、過期的 → 401；伺服器換鑰匙（舊鑰）照收
* 來源 IP 允許清單；使用者停用；功能關閉 → 404
* 別人的檔開不到（api/open 404、拿自己的權杖打別人的 key 401）
* PutFile：換格式拒絕且原檔不動、鎖與時間戳衝突回 409（COOL 1010）
* 只有工具頁的 CSP 多放網頁 Office 伺服器的來源

網頁 Office 伺服器是假的：自己產 RSA 鑰匙、用它簽，discovery 直接塞給模組（不連網）。
"""
from __future__ import annotations

import base64
import io
import json
import time
import zipfile
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient

from app import main as app_main

BASE = "https://doc.example.com"
OFFICE = "https://office.example.com"
#: 假的網頁 Office 伺服器回連的來源位址（每台伺服器的允許清單必填）
SRV_NET = "192.0.2.0/24"
SRV_IP = "192.0.2.10"


def _docx(text: str = "hello") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml",
                   '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.'
                   'wordprocessingml.document.main+xml"/></Types>')
        z.writestr("word/document.xml", f"<w:document><w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>")
    return buf.getvalue()


def _session(uid):
    from app.core import sessions
    tok, _ = sessions.issue(uid, remember=False, ip="127.0.0.1", ua="pytest")
    c = TestClient(app_main.app)
    c.cookies.set(sessions.COOKIE_NAME, tok)
    return c


def _ticks(t: float | None = None) -> int:
    return int((time.time() if t is None else t) * 1e7) + 621355968000000000


@pytest.fixture
def oe_env(admin_session, monkeypatch):
    from app.core import office_editor as oe, permissions, user_manager, workspace as ws
    ws.save_settings({"enabled": True})
    oe.reset_for_tests()
    key_new = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_old = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    disc = oe.Discovery(actions={e: {"edit": f"{OFFICE}/browser/x/cool.html?", "view": f"{OFFICE}/browser/x/cool.html?"}
                                 for e in oe.EDIT_EXTS},
                        keys=[key_new.public_key(), key_old.public_key()], fetched_at=time.time())
    monkeypatch.setattr(oe, "fetch_discovery", lambda srv, force=False: disc)
    oe.save({"enabled": True, "servers": [{"name": "COOL", "kind": "cool", "url": OFFICE, "allowed_ips": [SRV_NET]}],
             "wopi_base": BASE})
    a = user_manager.create_local("oe-alice", "oe-alice", "UserPass1234")
    b = user_manager.create_local("oe-bob", "oe-bob", "UserPass1234")
    for u in (a, b):
        permissions.grant_tool("user", str(u), "office-editor")
    meta = ws.save_bytes_for_key(f"u{a}", _docx("alice"), "合約草稿.docx", user_label="oe-alice@local")
    bmeta = ws.save_bytes_for_key(f"u{b}", _docx("bob"), "bob.docx", user_label="oe-bob@local")
    ca, cb = _session(a), _session(b)
    yield {"oe": oe, "ws": ws, "a": a, "b": b, "ca": ca, "cb": cb, "fid": meta["file_id"],
           "bfid": bmeta["file_id"], "key": key_new, "old": key_old, "admin": admin_session[0]}
    oe.save({"enabled": False, "servers": [], "wopi_base": "", "allowed_ips": []})
    oe.reset_for_tests()


def _open(c, fid, mode="edit"):
    return c.post("/tools/office-editor/api/open", json={"file_id": fid, "mode": mode})


def _grant(e, who="a", mode="edit", fid=None):
    r = _open(e["c" + who], fid or e["fid" if who == "a" else "bfid"], mode)
    assert r.status_code == 200, r.text
    d = r.json()
    src = parse_qs(urlsplit(d["action_url"]).query)["WOPISrc"][0]
    return d["access_token"], src


def _sign(key, token, url, ts):
    from app.core.office_editor import proof_message
    return base64.b64encode(key.sign(proof_message(token, url, ts), padding.PKCS1v15(), hashes.SHA256())).decode()


def _call(e, method, src, token, suffix="", *, query=None, key=None, ts=None, headers=None, data=None,
          sign_url=None, client=None):
    qs = query if query is not None else f"access_token={token}&access_token_ttl=0"
    url = f"{src}{suffix}?{qs}"
    t = ts if ts is not None else _ticks()
    h = {"X-WOPI-TimeStamp": str(t), "X-Forwarded-For": SRV_IP,
         "X-WOPI-Proof": _sign(key or e["key"], token, sign_url or url, t)}
    h.update(headers or {})
    path = urlsplit(url).path + "?" + urlsplit(url).query
    c = client or TestClient(app_main.app)
    return c.request(method, path, headers=h, content=data)


# --------------------------------------------------------------------------- 正常流程

def test_open_and_round_trip(oe_env):
    e = oe_env
    tok, src = _grant(e)
    assert src == f"{BASE}/wopi/files/u{e['a']}-{e['fid']}"
    r = _call(e, "GET", src, tok)
    assert r.status_code == 200, r.text
    info = r.json()
    assert info["BaseFileName"] == "合約草稿.docx" and info["UserCanWrite"] is True and info["ReadOnly"] is False
    assert info["UserCanNotWriteRelative"] is True and info["UserExtraInfo"] == {}
    r = _call(e, "GET", src, tok, "/contents")
    assert r.status_code == 200 and b"alice" in zipfile.ZipFile(io.BytesIO(r.content)).read("word/document.xml")
    r = _call(e, "POST", src, tok, "/contents", headers={"X-WOPI-Override": "PUT"}, data=_docx("edited"))
    assert r.status_code == 200, r.text
    r = _call(e, "GET", src, tok, "/contents")
    assert b"edited" in zipfile.ZipFile(io.BytesIO(r.content)).read("word/document.xml")
    from app.core import audit_db
    for _ in range(50):
        rows = audit_db.conn().execute("SELECT event_type FROM audit_events WHERE event_type LIKE 'office_editor_%' "
                                       "ORDER BY id DESC LIMIT 5").fetchall()
        if any(r["event_type"] == "office_editor_save" for r in rows):
            break
        time.sleep(0.1)
    assert any(r["event_type"] == "office_editor_save" for r in rows), "存檔要記稽核"


def test_tool_page_csp_allows_only_the_office_origin(oe_env):
    e = oe_env
    r = e["ca"].get("/tools/office-editor/")
    assert r.status_code == 200
    csp = r.headers["content-security-policy"]
    assert f"frame-src 'self' {OFFICE}" in csp and f"form-action 'self' {OFFICE}" in csp
    other = e["ca"].get("/tools/pdf-merge/").headers["content-security-policy"]
    assert OFFICE not in other and "form-action 'self'" in other


# --------------------------------------------------------------------------- 查詢字串、權杖

@pytest.mark.parametrize("q", [
    "access_token={t}&x=1",
    "access_token={t}&access_token={t}",
    "access_token={t}&y=/u1-0",
    "access_token={t}%2F",
    "x=1",
])
def test_odd_query_is_rejected(oe_env, q):
    e = oe_env
    tok, src = _grant(e)
    assert _call(e, "GET", src, tok, query=q.format(t=tok)).status_code == 401


def test_tampered_or_foreign_token_is_rejected(oe_env):
    e = oe_env
    tok, src = _grant(e)
    body, sig = tok.split(".")
    bad = body[:-2] + ("AA" if body[-2:] != "AA" else "BB") + "." + sig
    assert _call(e, "GET", src, bad).status_code == 401
    # 拿 alice 的權杖去打 bob 的檔
    bob_src = f"{BASE}/wopi/files/u{e['b']}-{e['bfid']}"
    assert _call(e, "GET", bob_src, tok).status_code == 401


def test_token_is_bound_to_one_file(oe_env):
    """同一個人的另一份檔也不行：權杖綁的是那一份檔，不是那個人。"""
    e = oe_env
    tok, _src = _grant(e)
    other = e["ws"].save_bytes_for_key(f"u{e['a']}", _docx("second"), "second.docx")
    src2 = f"{BASE}/wopi/files/u{e['a']}-{other['file_id']}"
    assert _call(e, "GET", src2, tok).status_code == 401
    assert _call(e, "GET", src2, tok, "/contents").status_code == 401


def test_cannot_open_someone_elses_file(oe_env):
    e = oe_env
    assert _open(e["cb"], e["fid"]).status_code == 404
    assert _open(e["ca"], e["bfid"]).status_code == 404


def test_view_token_cannot_write(oe_env):
    e = oe_env
    tok, src = _grant(e, mode="view")
    assert _call(e, "GET", src, tok).json()["UserCanWrite"] is False
    r = _call(e, "POST", src, tok, "/contents", headers={"X-WOPI-Override": "PUT"}, data=_docx("evil"))
    assert r.status_code == 401
    r = _call(e, "POST", src, tok, headers={"X-WOPI-Override": "LOCK", "X-WOPI-Lock": "l1"})
    assert r.status_code == 401


# --------------------------------------------------------------------------- 簽章

def test_proof_required_and_checked(oe_env):
    e = oe_env
    tok, src = _grant(e)
    path = urlsplit(src).path + f"?access_token={tok}"
    c = TestClient(app_main.app)
    assert c.get(path).status_code == 401, "沒有簽章"
    # 別的鑰匙簽的
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert _call(e, "GET", src, tok, key=other).status_code == 401
    # 簽的網址不一樣（例如換了主機）
    assert _call(e, "GET", src, tok, sign_url=f"https://evil.example.com/wopi/files/x?access_token={tok}").status_code == 401
    # 時間戳太舊
    assert _call(e, "GET", src, tok, ts=_ticks(time.time() - 3600)).status_code == 401


def test_old_key_still_accepted(oe_env):
    """伺服器剛換鑰匙、我們的快取比較新：舊鑰簽的也收（MS-WOPI 的三種組合之一）。"""
    e = oe_env
    tok, src = _grant(e)
    assert _call(e, "GET", src, tok, key=e["old"]).status_code == 200


# --------------------------------------------------------------------------- 來源 IP、使用者、開關

def test_ip_allowlist(oe_env):
    e = oe_env
    tok, src = _grant(e)
    assert _call(e, "GET", src, tok, headers={"X-Forwarded-For": "198.51.100.7"}).status_code == 401
    assert _call(e, "GET", src, tok, headers={"X-Forwarded-For": "192.0.2.9"}).status_code == 200
    # 這台的允許清單沒填 ＝ 一律拒絕（預設拒絕）
    srv = e["oe"].get()["servers"][0]
    e["oe"].save({"servers": [dict(srv, allowed_ips=[])]})
    tok, src = _grant(e)
    assert _call(e, "GET", src, tok).status_code == 401


def test_disabled_user_is_rejected(oe_env):
    e = oe_env
    tok, src = _grant(e)
    from app.core import user_manager
    user_manager.update(e["a"], enabled=False)
    try:
        assert _call(e, "GET", src, tok).status_code == 401
    finally:
        user_manager.update(e["a"], enabled=True)


def test_feature_off_hides_wopi(oe_env):
    e = oe_env
    tok, src = _grant(e)
    e["oe"].save({"enabled": False})
    assert _call(e, "GET", src, tok).status_code == 404
    assert _open(e["ca"], e["fid"]).status_code == 409


def test_cannot_enable_without_login(oe_env, monkeypatch):
    oe = oe_env["oe"]
    monkeypatch.setattr(oe, "_auth_enabled", lambda: False)
    with pytest.raises(oe.OfficeEditorError) as ei:
        oe.save({"enabled": True})
    assert ei.value.code == "AUTH_REQUIRED"
    assert oe.is_enabled() is False


# --------------------------------------------------------------------------- PutFile

def test_put_rejects_other_types_and_keeps_original(oe_env):
    e = oe_env
    tok, src = _grant(e)
    for bad in (b"%PDF-1.4 not a docx", b"PK\x03\x04garbage", b"MZ\x90\x00exe"):
        r = _call(e, "POST", src, tok, "/contents", headers={"X-WOPI-Override": "PUT"}, data=bad)
        assert r.status_code == 400, (bad[:8], r.status_code)
    r = _call(e, "GET", src, tok, "/contents")
    assert b"alice" in zipfile.ZipFile(io.BytesIO(r.content)).read("word/document.xml")


def test_locks_and_cool_timestamp_conflict(oe_env):
    e = oe_env
    tok, src = _grant(e)
    put = {"X-WOPI-Override": "PUT"}
    assert _call(e, "POST", src, tok, headers={"X-WOPI-Override": "LOCK", "X-WOPI-Lock": "L1"}).status_code == 200
    r = _call(e, "POST", src, tok, headers={"X-WOPI-Override": "LOCK", "X-WOPI-Lock": "L2"})
    assert r.status_code == 409 and r.headers["X-WOPI-Lock"] == "L1"
    assert _call(e, "POST", src, tok, "/contents", headers={**put, "X-WOPI-Lock": "L2"},
                 data=_docx("x")).status_code == 409
    assert _call(e, "POST", src, tok, "/contents", headers={**put, "X-WOPI-Lock": "L1"},
                 data=_docx("y")).status_code == 200
    # 編輯器以為的檔案時間跟現在不一樣（別的分頁先存了）→ 409＋1010
    r = _call(e, "POST", src, tok, "/contents",
              headers={**put, "X-WOPI-Lock": "L1", "X-COOL-WOPI-Timestamp": "2000-01-01T00:00:00.000000Z"},
              data=_docx("z"))
    assert r.status_code == 409 and r.json()["COOLStatusCode"] == 1010
    assert _call(e, "POST", src, tok, headers={"X-WOPI-Override": "UNLOCK", "X-WOPI-Lock": "L1"}).status_code == 200


def test_unsupported_operations_are_501(oe_env):
    e = oe_env
    tok, src = _grant(e)
    for op in ("PUT_RELATIVE", "RENAME_FILE", "DELETE"):
        assert _call(e, "POST", src, tok, headers={"X-WOPI-Override": op}).status_code == 501


# --------------------------------------------------------------------------- 單元

def test_parse_discovery_reads_actions_and_keys():
    from app.core import office_editor as oe
    k = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key().public_numbers()
    mod = base64.b64encode(k.n.to_bytes((k.n.bit_length() + 7) // 8, "big")).decode()
    exp = base64.b64encode(k.e.to_bytes(3, "big")).decode()
    xml = (f'<wopi-discovery><net-zone name="external-http"><app name="writer">'
           f'<action ext="docx" name="edit" urlsrc="{OFFICE}/browser/abc/cool.html?"/>'
           f'<action ext="odt" name="view" urlsrc="{OFFICE}/browser/abc/cool.html?"/></app></net-zone>'
           f'<proof-key value="x" modulus="{mod}" exponent="{exp}" oldmodulus="{mod}" oldexponent="{exp}"/>'
           f'</wopi-discovery>').encode()
    d = oe.parse_discovery(xml)
    assert d.actions[".docx"]["edit"].startswith(OFFICE) and d.actions[".odt"] == {"view": f"{OFFICE}/browser/abc/cool.html?"}
    assert len(d.keys) == 2


def test_action_url_strips_placeholders():
    from app.core import office_editor as oe
    u = oe.action_url(f"{OFFICE}/x/cool.html?<ui=UI_LLCC&><rs=DC_LLCC&>", f"{BASE}/wopi/files/u1-" + "a" * 32, "zh-TW")
    assert "<" not in u and "WOPISrc=https%3A%2F%2Fdoc.example.com%2Fwopi%2Ffiles%2Fu1-" in u and u.endswith("&lang=zh-TW")


def test_settings_validation():
    from app.core import office_editor as oe
    for bad in ({"name": "", "kind": "cool", "url": OFFICE}, {"name": "x", "kind": "onlyoffice", "url": OFFICE},
                {"name": "x", "kind": "cool", "url": "ftp://x"}, {"name": "x", "kind": "cool", "url": "https://u:p@x"}):
        with pytest.raises(oe.OfficeEditorError):
            oe.clean_server(bad)
    with pytest.raises(oe.OfficeEditorError):
        oe.clean_ips(["not-an-ip"])
    assert oe.clean_ips(["192.0.2.55", "10.0.0.0/8", "192.0.2.55"]) == ["192.0.2.55", "10.0.0.0/8"]


# --------------------------------------------------------------------------- 版面（2026-12-11 使用者回饋）

def test_page_uses_the_shared_upload_box_and_edits_inside_the_content_area(oe_env):
    """①跟其他工具一樣用共用上傳框（拖曳、點選、從工作區載入）②編輯畫面在右邊內容區，
    不是蓋滿整個視窗（左邊選單要看得到）③關閉鈕是 X（不是沒定義的圖示畫出來的空心圓）。"""
    html = oe_env["ca"].get("/tools/office-editor/").text
    assert 'class="file-upload" id="oeUp"' in html and 'class="drop-zone"' in html and "ws-load-btn" in html
    assert "onWorkspacePick" in html, "從工作區載入要直接開那一份，不要下載再存一份"
    css = html.split(".oe-editor {", 1)[1].split("}", 1)[0]
    assert "position: fixed" not in css and "inset" not in css, css
    from pathlib import Path
    tpl = Path("app/tools/office_editor/templates/office_editor.html").read_text(encoding="utf-8")
    close_btn = tpl.split('id="oeClose"', 1)[1].split("</button>", 1)[0]
    assert "icon('close')" in close_btn, close_btn
    head = tpl.split('id="oeClose"', 1)[0].rsplit("<button", 1)[1]
    assert "btn-danger" in head, "關閉鈕用紅色（警告意味，防止誤按；使用者 2026-12-11）"
    assert ".oe-ic-max, .oe-ic-min { display: inline-flex; }" in tpl, \
        "放大鈕的圖示外層要是 flex，不然比關閉鈕高 2px（實量 36 vs 34）"


def test_maximize_button_light_theme_and_settings_page_layout(oe_env):
    """2026-12-11 使用者：①關閉鈕左邊加「放大」，佔滿選單以外的整個視窗、選單收起 / 展開時跟著變
    ②本站是淺色，編輯器也要淺色 ③設定頁的說明框跟其他設定頁一樣、下面的卡片不可以黏在一起。"""
    from pathlib import Path
    tpl = Path("app/tools/office_editor/templates/office_editor.html").read_text(encoding="utf-8")
    assert tpl.index('id="oeMax"') < tpl.index('id="oeClose"'), "放大鈕在關閉鈕左邊"
    css = tpl.split(".oe-editor.oe-max {", 1)[1].split("}", 1)[0]
    assert "position: fixed" in css and "bottom: 0" in css and "height: auto" in css, css
    assert "body.sidebar-collapsed .oe-editor.oe-max { left: 0; }" in tpl, "選單收起時要跟著變寬"
    tok, src = _grant(oe_env)
    r = _open(oe_env["ca"], oe_env["fid"])
    assert "darkTheme=false" in r.json()["action_url"]
    html = oe_env["admin"].get("/admin/office-editor").text
    help_box = html.split("說明：", 1)[0].rsplit("<div", 1)[1]
    assert 'data-s="s5fb956f2"' in help_box, "說明框要跟其他設定頁同一套樣式"
    after = html.split("說明：", 1)[1].split("</ul>", 1)[1]
    assert after.lstrip().startswith("</div>") and after.lstrip()[len("</div>"):].lstrip().startswith('<div class="panel">'), \
        "說明框後面直接接下一張卡片（中間夾別的元素卡片會黏在一起）"


# --------------------------------------------------------------------------- 多台伺服器（2026-12-11 使用者：可以多設幾台、優先順序與策略）

OFFICE_B = "https://office-b.example.com"


@pytest.fixture
def two(oe_env, monkeypatch):
    """兩台假伺服器 A、B，各有自己的鑰匙；`down` 裡的那台 discovery 讀不到。"""
    oe = oe_env["oe"]
    kb = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    acts = {x: {"edit": "{u}/browser/x/cool.html?", "view": "{u}/browser/x/cool.html?"} for x in oe.EDIT_EXTS}
    discs = {
        OFFICE: oe.Discovery(actions={k: {m: v.format(u=OFFICE) for m, v in a.items()} for k, a in acts.items()},
                             keys=[oe_env["key"].public_key()], fetched_at=time.time()),
        OFFICE_B: oe.Discovery(actions={k: {m: v.format(u=OFFICE_B) for m, v in a.items()} for k, a in acts.items()},
                               keys=[kb.public_key()], fetched_at=time.time()),
    }
    down: set = set()

    def fake(srv, force=False):
        if srv["url"] in down:
            raise oe.OfficeEditorError("DISCOVERY_FAILED", 502)
        return discs[srv["url"]]
    monkeypatch.setattr(oe, "fetch_discovery", fake)
    oe.save({"servers": [{"name": "A", "kind": "cool", "url": OFFICE, "allowed_ips": [SRV_NET]},
                         {"name": "B", "kind": "oxool", "url": OFFICE_B, "allowed_ips": [SRV_NET]}],
             "strategy": "priority"})
    return {**oe_env, "kb": kb, "down": down}


def _server_of(r):
    return r.json()["server"]["origin"]


def test_priority_and_failover(two):
    e = two
    assert _server_of(_open(e["ca"], e["fid"])) == OFFICE
    e["oe"]._bindings.clear()
    e["down"].add(OFFICE)
    r = _open(e["ca"], e["fid"])
    assert _server_of(r) == OFFICE_B, "A 連不上要換 B"
    assert e["oe"].health([x for x in e["oe"].get()["servers"] if x["url"] == OFFICE][0]["id"]) == "down"
    e["down"].add(OFFICE_B)
    e["oe"]._bindings.clear()
    r = _open(e["cb"], e["bfid"])
    assert r.status_code == 503 and r.json()["code"] == "NO_AVAILABLE_SERVER"


def test_same_file_stays_on_the_same_server(two):
    """同一個帳號在兩台電腦開同一份：一律同一台（balance 本來會挑另一台）。"""
    e = two
    e["oe"].save({"strategy": "balance"})
    first = _server_of(_open(e["ca"], e["fid"]))
    other = _session(e["a"])                       # 同一個帳號、另一台電腦（另一個登入階段）
    assert _server_of(_open(other, e["fid"])) == first
    # 鎖住之後那台掛了：不可以換台（兩台各存各的），回 BOUND_SERVER_DOWN
    sid = [x for x in e["oe"].get()["servers"] if x["url"] == first][0]["id"]
    e["oe"].set_lock(f"u{e['a']}-{e['fid']}", "L1", sid)
    e["down"].add(first)
    r = _open(other, e["fid"])
    assert r.status_code == 503 and r.json()["code"] == "BOUND_SERVER_DOWN"


def test_by_format_and_fixed(two):
    e = two
    srv = e["oe"].get()["servers"]
    e["oe"].save({"strategy": "by_format", "servers": [dict(srv[0], formats=[".odt"]), dict(srv[1], formats=[".docx"])]})
    assert _server_of(_open(e["ca"], e["fid"])) == OFFICE_B, "docx 只勾在 B"
    e["oe"]._bindings.clear()
    srv = e["oe"].get()["servers"]
    e["oe"].save({"strategy": "fixed", "servers": [dict(srv[0], use=False), dict(srv[1], use=True)]})
    assert _server_of(_open(e["ca"], e["fid"])) == OFFICE_B
    e["oe"]._bindings.clear()
    srv = e["oe"].get()["servers"]
    e["oe"].save({"strategy": "priority", "servers": [dict(srv[0], enabled=False), srv[1]]})
    assert _server_of(_open(e["ca"], e["fid"])) == OFFICE_B, "停用的那台不用"


def test_per_user_cap_moves_to_the_next_server(two):
    """一台上限 4 份＝一個人最多 1 份；同一個人開第二份換下一台。"""
    e = two
    srv = e["oe"].get()["servers"]
    e["oe"].save({"servers": [dict(srv[0], max_docs=4), srv[1]]})
    second = e["ws"].save_bytes_for_key(f"u{e['a']}", _docx("2"), "second.docx")
    assert _server_of(_open(e["ca"], e["fid"])) == OFFICE
    assert _server_of(_open(e["ca"], second["file_id"])) == OFFICE_B


def test_token_for_one_server_cannot_be_used_by_another(two):
    """權杖綁伺服器：A 的權杖拿到 B 用 B 的鑰匙簽 → 401（簽章只認權杖裡那台的鑰匙）。"""
    e = two
    tok, src = _grant(e)                            # 開在 A
    assert _call(e, "GET", src, tok).status_code == 200
    assert _call(e, "GET", src, tok, key=e["kb"]).status_code == 401


def test_old_settings_are_upgraded(oe_env, tmp_path):
    """試做第一版的設定（全站一份允許 IP、伺服器沒有新欄位）升級後補到每一台。"""
    oe = oe_env["oe"]
    p = oe._path()
    p.write_text(json.dumps({"enabled": True, "allowed_ips": ["192.0.2.55"], "wopi_base": BASE,
                             "servers": [{"id": "abcdef123456", "name": "office-1", "kind": "cool", "url": OFFICE}]}),
                 encoding="utf-8")
    oe.reset_for_tests()
    srv = oe.get()["servers"][0]
    assert srv["allowed_ips"] == ["192.0.2.55"] and srv["enabled"] is True
    assert srv["max_docs"] == oe.DEFAULT_MAX_DOCS and srv["formats"] == list(oe.EDIT_EXTS)
    assert oe.get()["strategy"] == "priority"


def test_a_down_server_is_not_retried_until_the_health_ttl(two, monkeypatch):
    """掛掉的那台在 HEALTH_TTL 內不再試（不然每次開檔都要等它逾時）。"""
    e = two
    oe = e["oe"]
    calls = []
    real = oe.fetch_discovery

    def counting(srv, force=False):
        calls.append(srv["url"])
        return real(srv, force)
    monkeypatch.setattr(oe, "fetch_discovery", counting)
    e["down"].add(OFFICE)
    assert _server_of(_open(e["ca"], e["fid"])) == OFFICE_B
    oe._bindings.clear()
    calls.clear()
    assert _server_of(_open(e["cb"], e["bfid"])) == OFFICE_B
    assert OFFICE not in calls, ("剛標成掛了的伺服器又被連了一次", calls)
