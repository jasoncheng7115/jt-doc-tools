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
          sign_url=None, client=None, blind=False):
    """`blind`：存檔時不帶鎖也不帶時間。平常照真的編輯器一樣，自動帶上它拿到的那一版的時間。"""
    qs = query if query is not None else f"access_token={token}&access_token_ttl=0"
    url = f"{src}{suffix}?{qs}"
    t = ts if ts is not None else _ticks()
    h = {"X-WOPI-TimeStamp": str(t), "X-Forwarded-For": SRV_IP,
         "X-WOPI-Proof": _sign(key or e["key"], token, sign_url or url, t)}
    h.update(headers or {})
    if (method == "POST" and suffix == "/contents" and not blind
            and not any(k.lower() == "x-wopi-lock" or k.lower().endswith("-wopi-timestamp") and k != "X-WOPI-TimeStamp"
                        for k in h)):
        ukey, fid = urlsplit(src).path.rsplit("/", 1)[-1].split("-", 1)
        f = next((p for p in (e["ws"]._root() / ukey / fid).glob("file.*")), None)
        if f is not None:
            h["X-COOL-WOPI-Timestamp"] = e["oe"].iso_mtime(f)
    path = urlsplit(url).path + "?" + urlsplit(url).query
    c = client or TestClient(app_main.app, client=("127.0.0.1", 50000))    # 本機的反向代理轉進來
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
    assert info["UserCanNotWriteRelative"] is True and set(info["UserExtraInfo"]) == {"avatar"}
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
    "access_token={t}&permission=admin",                 # permission 只收 edit / readonly / view
    "access_token={t}&permission=edit&permission=edit",  # 各一次
    "access_token={t}&permission=/u1-0",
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


# --------------------------------------------------------------------------- 正在編輯 / 強制中止（2026-12-11 使用者：要讓使用者馬上知道）

def _open_sid(e, who="a", mode="edit"):
    r = _open(e["c" + who], e["fid" if who == "a" else "bfid"], mode)
    assert r.status_code == 200, r.text
    d = r.json()
    src = parse_qs(urlsplit(d["action_url"]).query)["WOPISrc"][0]
    return d["session"], d["access_token"], src


def test_admin_sees_who_is_editing_what(oe_env):
    e = oe_env
    sid, _tok, _src = _open_sid(e)
    rows = e["admin"].get("/admin/office-editor/api/sessions").json()["sessions"]
    row = next(x for x in rows if x["sid"] == sid)
    assert row["file"] == "合約草稿.docx" and row["user"].startswith("oe-alice") and row["mode"] == "edit"
    assert row["server"] == "COOL" and row["kind"] == "cool" and row["state"] == "active" and row["page_open"] is True
    # 一般使用者叫不到管理端
    assert e["ca"].get("/admin/office-editor/api/sessions").status_code in (302, 401, 403)
    assert e["ca"].post("/admin/office-editor/api/sessions/terminate", json={"sid": sid}).status_code in (302, 401, 403)


def test_session_endpoints_only_for_the_owner(oe_env):
    e = oe_env
    sid, _tok, _src = _open_sid(e)
    base = f"/tools/office-editor/api/session/{sid}"
    assert e["cb"].get(base).status_code == 404
    assert e["cb"].post(base + "/ack", json={"saved": True}).status_code == 404
    assert e["cb"].post(base + "/close").status_code == 404
    assert e["ca"].get(base).json()["state"] == "active"
    assert e["ca"].get("/tools/office-editor/api/session/not-a-sid").status_code == 404


def test_terminate_notifies_then_revokes(oe_env):
    e = oe_env
    sid, tok, src = _open_sid(e)
    r = e["admin"].post("/admin/office-editor/api/sessions/terminate", json={"sid": sid})
    assert r.status_code == 200 and r.json()["terminated"] == 1
    st = e["ca"].get(f"/tools/office-editor/api/session/{sid}").json()
    assert st["state"] == "terminating" and st["by"]
    # 寬限期內還能存（使用者那頁正在存檔）
    assert _call(e, "POST", src, tok, "/contents", headers={"X-WOPI-Override": "PUT"}, data=_docx("last")).status_code == 200
    # 使用者那頁回報存好 → 立刻收回
    assert e["ca"].post(f"/tools/office-editor/api/session/{sid}/ack", json={"saved": True}).status_code == 200
    assert _call(e, "GET", src, tok).status_code == 401
    rows = e["admin"].get("/admin/office-editor/api/sessions").json()["sessions"]
    assert next(x for x in rows if x["sid"] == sid)["state"] == "terminated"
    # 重新打開是新的工作階段，不受影響
    _sid2, tok2, src2 = _open_sid(e)
    assert _call(e, "GET", src2, tok2).status_code == 200
    from app.core import audit_db
    for _ in range(50):
        if audit_db.conn().execute("SELECT 1 FROM audit_events WHERE event_type='office_editor_settings' "
                                   "AND details_json LIKE '%terminate%'").fetchone():
            break
        time.sleep(0.1)
    else:
        raise AssertionError("強制中止要記稽核")


def test_terminate_revokes_after_the_grace_even_without_the_page(oe_env):
    """使用者那頁已經關了（沒人回報）：寬限期一過權杖照樣失效，而且服務重啟之後還是無效。"""
    e = oe_env
    oe = e["oe"]
    sid, tok, src = _open_sid(e)
    assert oe.terminate(sid, "admin@local") is not None
    # 模擬「寬限期已過、使用者那頁早就關了、服務也重啟了」：記憶體清掉、只剩按下中止時寫的檔案
    with oe._sess_guard:
        oe._revoked[sid][1] = time.time() - 1
        oe.atomic_json.write_json(oe._revoked_path(), oe._revoked)
        oe._sessions.clear()
        oe._revoked = None
    assert _call(e, "GET", src, tok).status_code == 401, "收回的權杖要撐過服務重啟（沒人回報也一樣）"


def test_terminate_a_whole_server_and_close_removes_from_list(oe_env):
    e = oe_env
    sid_a, _t, _s = _open_sid(e)
    sid_b, _t2, _s2 = _open_sid(e, who="b")
    srv = e["oe"].get()["servers"][0]
    r = e["admin"].post("/admin/office-editor/api/sessions/terminate", json={"server_id": srv["id"]})
    assert r.json()["terminated"] == 2
    sid_c, _t3, _s3 = _open_sid(e)
    assert e["ca"].post(f"/tools/office-editor/api/session/{sid_c}/close").status_code == 200
    rows = {x["sid"] for x in e["admin"].get("/admin/office-editor/api/sessions").json()["sessions"]}
    assert sid_c not in rows and sid_a in rows and sid_b in rows


# --------------------------------------------------------------------------- NCODS（Euro-Office，v1.17.65）
# 參考 jt-zbr-doc 對 NCODS 9.3.8 的實測：discovery 的 urlsrc 在 /hosting/wopi/ 底下、結尾 `?&`；淺色用 thm=1；
# 唯讀要 UserCanWrite=true＋ReadOnly=true；只在最後一位編輯者關閉後才存；離開時存檔晚了一步 → 另存一份。

EO = "https://nc.example.com"


def _eo_disc(e, family="eo"):
    oe = e["oe"]
    acts = {}
    for x in oe.EDIT_EXTS:
        app = {".xlsx": "cell", ".xls": "cell", ".ods": "cell", ".pptx": "slide", ".ppt": "slide", ".odp": "slide"}.get(x, "word")
        acts[x] = {"view": f"{EO}/hosting/wopi/{app}/view?<rs=DC_LLCC&>&"}
        if x not in (".doc", ".xls", ".ppt"):                 # 舊格式在 NCODS 只能檢視
            acts[x]["edit"] = f"{EO}/hosting/wopi/{app}/edit?&"
    return oe.Discovery(actions=acts, keys=[e["key"].public_key(), e["old"].public_key()],
                        fetched_at=time.time(), family=family)


def _ws_list(ws, ukey):
    base = ws._root() / ukey
    return [m for m in (ws._read_meta(d) for d in base.iterdir() if d.is_dir()) if m]


@pytest.fixture
def eo_env(oe_env, monkeypatch):
    e = oe_env
    oe = e["oe"]
    disc = _eo_disc(e)
    monkeypatch.setattr(oe, "fetch_discovery", lambda srv, force=False: disc)
    oe.save({"enabled": True, "servers": [{"name": "NCODS", "kind": "ncods", "url": EO, "allowed_ips": [SRV_NET]}],
             "wopi_base": BASE})
    return e


def test_discovery_family_is_read_from_the_urlsrc_path():
    from app.core import office_editor as oe
    eo = oe.parse_discovery(f'<wopi-discovery><net-zone><app name="Word"><action ext="docx" name="edit" '
                            f'urlsrc="{EO}/hosting/wopi/word/edit?&amp;&lt;rs=DC_LLCC&amp;&gt;"/></app></net-zone>'
                            f'</wopi-discovery>'.encode())
    cool = oe.parse_discovery(f'<wopi-discovery><net-zone><app name="writer"><action ext="docx" name="edit" '
                              f'urlsrc="{OFFICE}/browser/abc/cool.html?"/></app></net-zone></wopi-discovery>'.encode())
    assert eo.family == "eo" and cool.family == ""
    u = oe.action_url(eo.actions[".docx"]["edit"], f"{BASE}/wopi/files/u1-" + "a" * 32)
    assert "?&" not in u and "&&" not in u and "<" not in u and "/hosting/wopi/word/edit?WOPISrc=" in u


def test_ncods_open_light_theme_and_save_on_close(eo_env):
    e = eo_env
    r = _open(e["ca"], e["fid"])
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["save_on_close"] is True
    assert d["action_url"].endswith("&thm=1") and "darkTheme" not in d["action_url"], "NCODS 的淺色參數是 thm=1"
    rows = e["admin"].get("/admin/office-editor/api/sessions").json()["sessions"]
    assert next(x for x in rows if x["sid"] == d["session"])["save_on_close"] is True
    page = e["ca"].get("/tools/office-editor/").text
    assert "關閉編輯畫面後才會存回工作區" in page and "d.save_on_close" in page, "編輯頁要提示關閉後才存"


def test_ncods_view_says_can_write_but_stays_read_only(eo_env):
    e = eo_env
    tok, src = _grant(e, mode="view")
    info = _call(e, "GET", src, tok).json()
    assert info["UserCanWrite"] is True and info["ReadOnly"] is True, "NCODS 唯讀要這樣說，不然跳「檔案被鎖住」"
    # 只是顯示：唯讀權杖照樣寫不進去
    assert _call(e, "POST", src, tok, "/contents", headers={"X-WOPI-Override": "PUT"}, data=_docx("x")).status_code == 401
    assert _call(e, "POST", src, tok, headers={"X-WOPI-Override": "LOCK", "X-WOPI-Lock": "L"}).status_code == 401
    tok, src = _grant(e, mode="edit")
    info = _call(e, "GET", src, tok).json()
    assert info["UserCanWrite"] is True and info["ReadOnly"] is False


def test_kind_ncods_on_a_non_euro_office_server_behaves_normally(oe_env, monkeypatch):
    """類型選了 ncods、伺服器其實不是 Euro-Office：不套 NCODS 的特殊行為（唯讀照樣說不能寫、主題用 darkTheme）。"""
    e = oe_env
    oe = e["oe"]
    disc = _eo_disc(e, family="")
    monkeypatch.setattr(oe, "fetch_discovery", lambda srv, force=False: disc)
    oe.save({"enabled": True, "servers": [{"name": "X", "kind": "ncods", "url": EO, "allowed_ips": [SRV_NET]}],
             "wopi_base": BASE})
    d = _open(e["ca"], e["fid"], "view").json()
    assert d["save_on_close"] is False and d["action_url"].endswith("&darkTheme=false")
    src = parse_qs(urlsplit(d["action_url"]).query)["WOPISrc"][0]
    assert _call(e, "GET", src, d["access_token"]).json()["UserCanWrite"] is False


def test_ncods_legacy_formats_are_view_only(eo_env):
    oe = eo_env["oe"]
    srv = oe.get()["servers"][0]
    disc = oe.fetch_discovery(srv)
    assert oe._supports(disc, ".doc", "view") and not oe._supports(disc, ".doc", "edit")
    with pytest.raises(oe.OfficeEditorError):
        oe.choose(oe.file_key(eo_env["a"], "c" * 32), eo_env["a"], ".doc", "edit")


def test_ncods_exit_save_after_a_newer_version_becomes_a_copy(eo_env):
    e = eo_env
    oe, ws = e["oe"], e["ws"]
    tok, src = _grant(e)
    ukey = f"u{e['a']}"
    path = ws._root() / ukey / e["fid"] / "file.docx"
    old_ts = oe.iso_mtime(path)
    time.sleep(0.01)
    ws.replace_content_for_key(ukey, e["fid"], _docx("newer"))      # 編輯中，別的地方先存了較新的版本
    put = {"X-WOPI-Override": "PUT", "X-LOOL-WOPI-Timestamp": old_ts}
    # 一般存檔（不是離開時）：照 COOL 的方式回 1010
    r = _call(e, "POST", src, tok, "/contents", headers=put, data=_docx("mine"))
    assert r.status_code == 409 and r.json()["LOOLStatusCode"] == 1010
    r = _call(e, "POST", src, tok, "/contents", headers={**put, "X-LOOL-WOPI-IsExitSave": "true"}, data=_docx("mine"))
    assert r.status_code == 200, r.text
    assert b"newer" in zipfile.ZipFile(path).read("word/document.xml"), "較新的版本不可以被蓋掉"
    copies = [m for m in _ws_list(ws, ukey) if m["name"] == "合約草稿 (編輯衝突).docx"]
    assert len(copies) == 1, [m["name"] for m in _ws_list(ws, ukey)]
    cp = ws._root() / ukey / copies[0]["file_id"] / "file.docx"
    assert b"mine" in zipfile.ZipFile(cp).read("word/document.xml")


def test_cool_exit_save_conflict_is_not_copied(oe_env):
    """不是 NCODS 的伺服器：離開時存檔衝突照樣回 1010，不另存（COOL / OxOOL 會自己問使用者）。"""
    e = oe_env
    oe, ws = e["oe"], e["ws"]
    tok, src = _grant(e)
    ukey = f"u{e['a']}"
    n = len(_ws_list(ws, ukey))
    r = _call(e, "POST", src, tok, "/contents", data=_docx("mine"),
              headers={"X-WOPI-Override": "PUT", "X-COOL-WOPI-Timestamp": "2000-01-01T00:00:00.000Z",
                       "X-COOL-WOPI-IsExitSave": "true"})
    assert r.status_code == 409 and len(_ws_list(ws, ukey)) == n
    del oe


def test_ncods_terminate_leaves_time_for_the_exit_save(eo_env):
    """強制中止 NCODS 的文件：使用者那頁關掉編輯器之後，伺服器才會存 —— 權杖要再撐一段時間，之後一樣失效。"""
    e = eo_env
    oe = e["oe"]
    sid, tok, src = _open_sid(e)
    assert e["admin"].post("/admin/office-editor/api/sessions/terminate", json={"sid": sid}).json()["terminated"] == 1
    assert e["ca"].post(f"/tools/office-editor/api/session/{sid}/ack", json={"saved": False}).status_code == 200
    r = _call(e, "POST", src, tok, "/contents", headers={"X-WOPI-Override": "PUT"}, data=_docx("exit"))
    assert r.status_code == 200, "關閉後的那一次存檔要收得到"
    with oe._sess_guard:
        oe._revoked[sid][1] = time.time() - 1                    # 存檔的時間過了
    assert _call(e, "GET", src, tok).status_code == 401


def test_file_keys_are_prefix_free():
    """NCODS 用 WOPISrc 最後一段當文件代號、列印端點收「開頭相同」的代號：我們的代號不可以互為前綴。"""
    import secrets as _s
    from app.core import office_editor as oe
    keys = {oe.file_key(u, _s.token_hex(16)) for u in (1, 2, 12, 123, 1234567890) for _ in range(20)}
    keys |= {oe.file_key(1, "a" * 32), oe.file_key(11, "a" * 32), oe.file_key(1, "a" * 31 + "b")}
    for k in keys:
        assert oe.FILE_KEY_RE.match(k)
        assert not any(o != k and o.startswith(k) for o in keys), k


def test_same_time_and_conflict_name():
    from app.core import office_editor as oe
    assert oe.same_time("2026-12-11T01:02:03.456789Z", "2026-12-11T01:02:03.456Z")
    assert not oe.same_time("2026-12-11T01:02:03.456Z", "2026-12-11T01:02:03.457Z")
    assert not oe.same_time("not-a-time", "2026-12-11T01:02:03.456Z")
    assert oe.same_time("x", "x")
    assert oe.conflict_name("報告.docx", ".docx") == "報告 (編輯衝突).docx"
    assert oe.conflict_name("報告", ".docx") == "報告 (編輯衝突).docx"
    assert oe.conflict_name("報告.docx", ".docx", 2) == "報告 (編輯衝突 2).docx"
    assert len(oe.conflict_name("長" * 400 + ".docx", ".docx")) <= 200


def test_admin_test_gives_the_ncods_allow_rule(eo_env, monkeypatch):
    e = eo_env
    oe = e["oe"]
    monkeypatch.setattr(oe, "capabilities", lambda srv: {})
    d = e["admin"].post("/admin/office-editor/api/test", json={"name": "n", "kind": "ncods", "url": EO}).json()
    assert d["snippet_kind"] == "ncods" and json.loads(d["alias_snippet"]) == {"address": "doc.example.com", "allowed": True}
    assert d["kind_mismatch"] is False and d["family"] == "eo" and ".doc" in d["view_only"] and ".docx" in d["edit"]
    d = e["admin"].post("/admin/office-editor/api/test", json={"name": "n", "kind": "cool", "url": EO}).json()
    assert d["kind_mismatch"] is True and d["snippet_kind"] == "wsd" and "<group>" in d["alias_snippet"]


def test_token_is_never_posted_to_another_origin(oe_env, monkeypatch):
    """discovery 的編輯網址跟設定的伺服器不同源（NCODS 沒設 wopi.host、或被竄改）：不發權杖、不開。"""
    e = oe_env
    oe = e["oe"]
    bad = oe.Discovery(actions={x: {"edit": "https://evil.example.net/browser/cool.html?", "view": "https://evil.example.net/v?"}
                                for x in oe.EDIT_EXTS}, keys=[e["key"].public_key()], fetched_at=time.time())
    monkeypatch.setattr(oe, "fetch_discovery", lambda srv, force=False: bad)
    r = _open(e["ca"], e["fid"])
    assert r.status_code == 502 and r.json()["code"] == "SERVER_ORIGIN" and "access_token" not in r.json()
    assert oe.same_origin("https://office.example.com:443/x?", "https://office.example.com")
    assert oe.same_origin("http://192.0.2.5:9980/hosting/wopi/word/edit?", "http://192.0.2.5:9980")
    assert not oe.same_origin("http://192.0.2.5:9981/x", "http://192.0.2.5:9980")
    assert not oe.same_origin("http://office.example.com/x", "https://office.example.com")


# --------------------------------------------------------------------------- v1.17.66 設定頁

def test_settings_page_checks_unknown_servers(oe_env, monkeypatch):
    """服務剛重啟時每台都是「尚未檢查」：設定頁打開就自動檢查（POST /api/check），結果記進健康狀態。"""
    e = oe_env
    oe = e["oe"]
    oe.reset_for_tests()
    srv = oe.get()["servers"][0]
    assert oe.health(srv["id"]) == "unknown"
    r = e["admin"].post("/admin/office-editor/api/check")
    assert r.status_code == 200 and r.json()["status"][0]["health"] == "up"
    # 連不上的標「連不上」
    oe.reset_for_tests()

    def boom(srv, force=False):
        raise oe.OfficeEditorError("DISCOVERY_FAILED", 502)
    monkeypatch.setattr(oe, "fetch_discovery", boom)
    assert e["admin"].post("/admin/office-editor/api/check").json()["status"][0]["health"] == "down"
    # 一般使用者叫不到
    assert e["ca"].post("/admin/office-editor/api/check").status_code in (302, 401, 403)
    page = e["admin"].get("/admin/office-editor").text
    assert "/admin/office-editor/api/check" in page and "尚未檢查" in page and "還沒連過" not in page


def test_save_button_sits_with_everything_it_saves(oe_env):
    """使用者 2026-12-11：「儲存設定」存啟用、伺服器、連線與安全，就要跟它們在同一張卡片裡。"""
    import re
    html = oe_env["admin"].get("/admin/office-editor").text
    start = html.index('id="oeSettings"')
    nxt = html.find('<div class="panel"', start)
    card = html[start:nxt if nxt > 0 else len(html)]
    for el in ('id="oeEnabled"', 'id="oeStrategy"', 'id="oeServers"', 'id="oeBase"', 'id="oeHours"', 'id="oeSave"'):
        assert el in card, el
    assert len(re.findall(r'id="oeSave"', html)) == 1


def test_dependency_page_lists_one_server_per_line(oe_env, monkeypatch):
    from app.core import sys_deps
    oe = oe_env["oe"]
    monkeypatch.setattr(oe, "capabilities", lambda srv: {"productName": "Collabora Online", "productVersion": "26.04"})
    r = sys_deps._probe_office_editor()
    assert r["extra_lines"] == ["✓ COOL：Collabora Online 26.04"] and r["ok"] is True
    tpl = (__import__("pathlib").Path(app_main.__file__).parent / "admin/templates/sys_deps.html").read_text(encoding="utf-8")
    assert "d.extra_lines" in tpl


def test_reconnect_with_permission_parameter_is_accepted(oe_env):
    """OxOOL 5.0.4 / COOL 重新連線時多帶 permission=edit|readonly|view（2026-12-11 正式機的 OxOOL 升級後實際被擋成 401）。
    只是伺服器自報的狀態：唯讀權杖帶 permission=edit 照樣寫不進去。"""
    e = oe_env
    tok, src = _grant(e)
    for perm in ("edit", "readonly", "view"):
        r = _call(e, "GET", src, tok, query=f"access_token={tok}&access_token_ttl=0&permission={perm}")
        assert r.status_code == 200, (perm, r.text)
    vtok, vsrc = _grant(e, mode="view")
    r = _call(e, "POST", vsrc, vtok, "/contents", query=f"access_token={vtok}&access_token_ttl=0&permission=edit",
              headers={"X-WOPI-Override": "PUT"}, data=_docx("x"))
    assert r.status_code == 401


def test_avatar_is_the_jtdt_initials_circle(oe_env):
    """編輯器右上角的頭像用 jtdt「我的帳號」那個縮寫圓圈（使用者 2026-12-13）：前兩個字大寫、依來源配色、data: SVG。"""
    import base64
    e = oe_env
    from app.core import user_manager
    user_manager.update(e["a"], display_name="jason cheng")
    tok, src = _grant(e)
    av = _call(e, "GET", src, tok).json()["UserExtraInfo"]["avatar"]
    assert av.startswith("data:image/svg+xml;base64,")
    svg = base64.b64decode(av.split(",", 1)[1]).decode()
    assert ">JA</text>" in svg and "#16a34a" in svg, "本機帳號綠色、取顯示名稱去空白的前兩個字"
    user_manager.update(e["a"], display_name="<b>&\"x")
    svg = base64.b64decode(_call(e, "GET", src, tok).json()["UserExtraInfo"]["avatar"].split(",", 1)[1]).decode()
    assert "<b>" not in svg and "&lt;B" in svg, "名字要跳脫，不可以變成 SVG 標記"


def test_server_theme_is_optional_and_only_sent_for_cool_and_oxool(oe_env):
    """佈景主題（選填）：開編輯器時多送 theme，伺服器改載入那個主題目錄的樣式（OxOOL 共編名字標籤一直顯示）。
    主題目錄不存在時編輯器會跑版 → 預設空白、不送；只收英數、底線、連字號；NCODS 不送。"""
    e = oe_env
    oe = e["oe"]
    srv = dict(oe.get()["servers"][0])
    assert srv.get("theme", "") == ""
    assert _open(e["ca"], e["fid"]).json()["theme"] == ""
    for bad in ("../x", "a b", "x" * 33, "<b>"):
        with pytest.raises(oe.OfficeEditorError) as ei:
            oe.clean_server({**srv, "theme": bad})
        assert ei.value.code == "BAD_THEME"
    oe.save({"servers": [{**srv, "theme": "jtdt", "kind": "oxool"}]})
    assert _open(e["ca"], e["fid"]).json()["theme"] == "jtdt"
    oe.save({"servers": [{**srv, "theme": "jtdt", "kind": "ncods"}]})
    assert _open(e["ca"], e["fid"]).json()["theme"] == "", "NCODS 沒有這個機制，不送"
    tpl = __import__("pathlib").Path(__file__).resolve().parents[1] / "app/tools/office_editor/templates/office_editor.html"
    assert "if (d.theme) fields.push(['theme', d.theme]);" in tpl.read_text(encoding="utf-8")


def test_binding_is_released_once_nobody_has_the_document_open(oe_env):
    """同一份文件綁同一台只在有人開著（或還有鎖）時；都關了再留 2 分鐘就照新的優先順序挑（使用者 2026-12-13：
    第一優先改成別台、也沒人開文件，還是開在舊的那台 —— 原本不管有沒有人開著一律綁 20 分鐘）。"""
    e = oe_env
    oe = e["oe"]
    key = oe.file_key(e["a"], e["fid"])
    d = _open(e["ca"], e["fid"]).json()
    first = d["server"]["id"]
    assert oe.bound_server(key) == first
    # 有人開著：一直綁著（就算最後一次讀寫是很久以前）
    with oe._route_guard:
        oe._bindings[key]["seen"] -= 10 * 60
    assert oe.bound_server(key) == first, "有人開著要綁同一台（同一個編輯工作階段）"
    e["ca"].post(f"/tools/office-editor/api/session/{d['session']}/close")
    assert oe.bound_server(key) == "", "都關了、超過 2 分鐘：放掉綁定"
    # 剛關（2 分鐘內）：還綁著，讓伺服器把最後一次存檔送回來
    with oe._route_guard:
        oe._bindings[key]["seen"] = time.time() - 30
    assert oe.bound_server(key) == first
    # 有鎖：不管多久一律那台
    with oe._route_guard:
        oe._bindings[key]["seen"] -= 10 * 60
    oe.set_lock(key, "L1", first)
    assert oe.bound_server(key) == first
    oe.clear_lock(key)


def test_settings_page_points_to_the_offline_install(oe_env):
    """設定頁的簡易 SOP 要講伺服器連不到外網時怎麼裝（v1.17.75 離線包），並連到 OFFLINE.md 那一節。"""
    html = oe_env["admin"].get("/admin/office-editor").text
    assert "<code>--make-bundle &lt;資料夾&gt;</code>" in html and "<code>--bundle &lt;資料夾&gt;</code>" in html
    assert 'href="https://github.com/jasoncheng7115/jt-doc-tools/blob/main/OFFLINE.md#c-' in html
    assert "離線安裝步驟" in html


def test_editor_language_is_sent_for_every_ui_language():
    """少送一種語言，那種介面打開的編輯器會改看瀏覽器語言（曾漏掉泰文，選單變中文）。"""
    from starlette.requests import Request
    from app.core import ui_locale
    from app.tools.office_editor.router import _office_lang
    got = {}
    for loc in ui_locale.SUPPORTED:
        req = Request({"type": "http", "method": "GET", "path": "/", "query_string": b"",
                       "headers": [(b"cookie", f"{ui_locale.COOKIE_NAME}={loc}".encode())]})
        got[loc] = _office_lang(req)
    assert got == {loc: {"zh-Hant": "zh-TW"}.get(loc, loc) for loc in ui_locale.SUPPORTED}
