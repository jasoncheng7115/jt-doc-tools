"""發文匣的畫面（真瀏覽器）：管理員啟用與設定，擬稿 → 送核 → 決行 → 取號 → 下載 → 登記已送出。

規則在 `test_doc_outbox.py`；這裡驗按鈕真的接到 API、不同人看到的按鈕不同、窄螢幕不溢出。
這個檔**開著 CSRF 驗證**、每個人都從登入頁用帳號密碼登入：頁面有沒有把驗證資訊帶上，只有這樣才看得出來。
設 `JTDT_SHOTS=<目錄>` 會順便存截圖。
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
from tests.test_doc_inbox_browser import Page, _lang_cookie  # noqa: E402
from tests.test_doc_outbox import PDF, TEXT  # noqa: E402
from tests.test_doc_straighten_quad_overlay_e2e import _browser, _free_port  # noqa: E402
from tools.browser_probe import profile_arg as _profile_arg  # noqa: E402
from tools.browser_probe import uploadable_dir as _uploadable_dir  # noqa: E402

pytestmark = pytest.mark.skipif(not _browser(), reason="沒有 chromium，跳過真瀏覽器測試")

_SETUP = r"""
import json
from app.core import auth_settings, auth_db, audit_db, sessions, user_manager, doc_inbox_policy as P
auth_db.init(); audit_db.init()
pw = "TestAdmin1234"
auth_settings.enable_local_with_admin(admin_username="jtdt-admin", admin_display_name="admin",
    admin_password=pw, admin_password_confirm=pw, actor_ip="127.0.0.1")
ids = {n: user_manager.create_local(n, d, "UserPass1234") for n, d in
       (("clerk", "林收發"), ("handler", "王承辦"), ("manager", "陳主管"))}
s = lambda n: [{"type": "user", "key": str(ids[n])}]
P.save_unit(None, {"name": "總務組", "clerks": s("clerk"), "handlers": s("handler"), "managers": s("manager")})
ids["admin"] = auth_db.conn().execute("SELECT id FROM users WHERE username='jtdt-admin'").fetchone()["id"]
from app.core import official_doc_sources as ods
print(json.dumps({"cookie": sessions.COOKIE_NAME,
                  **{n: sessions.issue(i, remember=False, ip="127.0.0.1", ua="pytest")[0] for n, i in ids.items()}}))
"""
# 測試站沒有下載機關地址簿：給一份假的，正本機關才對得到代碼
_SERVE = r"""
import sys, uvicorn
from app.core import doc_exchange as X
B = X.AddressBook(lookup=lambda n: {"嘉禾市政府": "376500000A"}.get(n, ""), can_exchange=lambda c: True, available=True, updated_at=None)
X.address_book = lambda: B
uvicorn.run("app.main:app", host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
"""


@pytest.fixture(scope="module")
def site():
    data = tempfile.mkdtemp(prefix="outboxpage-")
    env = {**os.environ, "JTDT_DATA_DIR": data, "JTDT_CSRF_DISABLE": "0"}
    out = subprocess.run([sys.executable, "-c", _SETUP], cwd=ROOT, env=env, capture_output=True, text=True, timeout=180)
    assert out.returncode == 0, out.stderr[-1200:]
    info = json.loads(out.stdout.strip().splitlines()[-1])
    port, cdp = _free_port(), _free_port()
    srv = subprocess.Popen([sys.executable, "-c", _SERVE, str(port)], cwd=ROOT, env=env, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
    br = subprocess.Popen([_browser(), "--headless=new", "--accept-lang=zh-TW", "--password-store=basic", "--no-sandbox",
                           "--disable-gpu", _profile_arg(), f"--remote-debugging-port={cdp}", "--remote-allow-origins=*",
                           "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ws = None
    try:
        for _ in range(480):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1)
                urllib.request.urlopen(f"http://127.0.0.1:{cdp}/json/version", timeout=1)
                break
            except Exception:
                time.sleep(0.5)
        else:
            pytest.skip("實例或瀏覽器起不來")
        import websockets.sync.client as wsc
        req = urllib.request.Request(f"http://127.0.0.1:{cdp}/json/new?about:blank", method="PUT")
        with urllib.request.urlopen(req, timeout=10) as r:
            tab = json.loads(r.read())
        ws = wsc.connect(tab["webSocketDebuggerUrl"], max_size=None, open_timeout=10)
        n, errors = [0], []

        def send(method, params=None):
            n[0] += 1
            ws.send(json.dumps({"id": n[0], "method": method, "params": params or {}}))
            while True:
                m = json.loads(ws.recv(timeout=120))
                if m.get("method") == "Runtime.exceptionThrown":
                    errors.append(m["params"]["exceptionDetails"].get("exception", {}).get("description", "?"))
                if m.get("id") == n[0]:
                    return m
        pdf = Path(_uploadable_dir()) / "維護報告.pdf"
        pdf.write_bytes(PDF)
        p = LoginPage(port, send, {**info, "data": data})
        got = Path(_uploadable_dir()) / f"outbox-{port}"       # 瀏覽器寫得到的地方（snap 版碰不到 /tmp）
        got.mkdir()
        p.send("Browser.setDownloadBehavior", {"behavior": "allow", "downloadPath": str(got)})
        yield p, str(pdf), errors, got
        shutil.rmtree(got, ignore_errors=True)
    finally:
        if ws is not None:
            ws.close()
        for x in (br, srv):
            x.terminate()
            try:
                x.wait(timeout=15)
            except subprocess.TimeoutExpired:
                x.kill()
        shutil.rmtree(data, ignore_errors=True)


class LoginPage(Page):
    """從登入頁用帳號密碼登入，不直接塞登入 cookie。"""

    def login(self, who):
        self.send("Network.deleteCookies", {"name": self.info["cookie"], "url": self.base})
        self.go("/login", "document.getElementById('password')")
        name, pw = ("jtdt-admin", "TestAdmin1234") if who == "admin" else (who, "UserPass1234")
        self.js(f"(() => {{ document.getElementById('username').value = '{name}';"
                f" document.getElementById('password').value = '{pw}';"
                " document.querySelector('.login-card .login-btn').click(); })()")
        self.wait("location.pathname !== '/login' && document.readyState === 'complete'")


def audited(p):
    """發文匣到目前為止的稽核紀錄：[(事件, 帳號), …]"""
    with contextlib.closing(sqlite3.connect(f"file:{Path(p.info['data'], 'audit.sqlite')}?mode=ro", uri=True)) as c:
        return c.execute("SELECT event_type, username FROM audit_events WHERE event_type LIKE 'doc_outbox_%'"
                         " AND event_type != 'doc_outbox_view' ORDER BY id").fetchall()


def buttons(p):
    return p.js("[...document.querySelectorAll('#doBtns [data-act]')].filter(b => b.offsetParent).map(b => b.dataset.act)")


def press(p, act):
    time.sleep(1)                                        # 等過全站的防連點時間
    p.js(f"document.querySelector('#doBtns [data-act={act}]').click()")


def state(p, text):
    p.wait(f"!document.getElementById('doCase').hidden && document.getElementById('doTag').textContent === '{text}'")


def test_whole_flow(site):
    p, pdf, errors, data = site
    # 預設不啟用：一般人看不到入口，頁面說明要管理員啟用
    p.login("handler")
    p.go("/doc-outbox", "document.querySelector('h1')")
    assert "尚未啟用" in p.js("document.body.innerText")
    assert not p.js("!!document.querySelector('.sb-outbox-link')")

    # 管理員啟用、設定文號
    p.login("admin")
    p.go("/admin/doc-outbox", "document.querySelectorAll('#dxUnits .dx-unit').length === 1")
    assert not p.js("document.getElementById('dxOn').checked")
    p.js("document.getElementById('dxOn').click()")
    p.wait("document.getElementById('dxOn').checked && !document.querySelector('.modal-overlay')")
    time.sleep(1)
    p.js("(() => { const u = document.querySelector('#dxUnits .dx-unit'); u.querySelector('input[type=text]').value = '嘉資';"
         " u.querySelector('.dx-num button').click(); })()")
    p.wait("(document.querySelector('.dx-sample b') || {}).textContent.startsWith('嘉資字第')")
    p.shot("o1-admin")

    # 承辦人建立空白函，貼上本文，放附件，送核
    p.login("handler")
    p.go("/doc-outbox", "document.getElementById('doEmpty') && !document.getElementById('doEmpty').hidden")
    assert p.js("!!document.querySelector('.sb-outbox-link')")
    p.shot("o2-empty")
    p.js("document.getElementById('doNewTitle').value = '年度維護報告'; document.getElementById('doNew').click()")
    state(p, "擬稿")
    assert "還沒有填「發文機關」。" in p.js("document.getElementById('doIssues').innerText")
    assert buttons(p) == ["submit", "comment", "withdraw", "delete"]
    text = json.dumps(TEXT.replace("附件：", "附件：如文"))
    p.js(f"(() => {{ const t = document.getElementById('doEdit'); t.value = {text}; t.dispatchEvent(new Event('input')); }})()")
    assert not p.js("document.getElementById('doDirty').hidden")
    p.upload("#doUp input[type=file]", [pdf])            # 沒按儲存就放附件：本文要一起存
    p.wait("document.querySelectorAll('#doAtt tr').length === 1")
    assert p.js("document.getElementById('doEdit').value").count("有關年度維護作業") == 1
    assert "檢查通過" in p.js("document.getElementById('doIssues').innerText")
    p.shot("o3-draft")
    press(p, "submit")
    state(p, "審核中")
    assert "等待審核" in p.js("document.getElementById('doWait').textContent")
    item = p.js("new URLSearchParams(location.search).get('id')")

    # 主管決行；側欄件數跟著變
    p.login("manager")
    p.go(f"/doc-outbox?id={item}", "!document.getElementById('doCase').hidden")
    assert p.js("document.getElementById('sbOutboxCount').textContent") == "1"
    assert p.js("document.getElementById('doApproveText').textContent") == "決行"
    press(p, "return")
    p.wait("document.body.innerText.includes('填寫原因')")
    p.dismiss()
    p.shot("o4-review")
    press(p, "approve")
    state(p, "已決行")
    assert p.js("document.getElementById('sbOutboxCount').hidden")

    # 收發人員取號、下載、登記
    p.login("clerk")
    p.go("/doc-outbox", "document.querySelectorAll('#doRows tr').length === 1")
    p.js("document.querySelector('#doTabs [data-view=desk]').click()")
    time.sleep(1)
    p.js("document.querySelector('#doRows .do-open').click()")
    state(p, "已決行")
    assert not p.js("document.getElementById('doNoBox').offsetParent")   # 自動編號：不用填
    # 登入很久了：取號前要再確認身分。答錯留在原地，取消就不做，答對自動接著做
    with contextlib.closing(sqlite3.connect(Path(p.info["data"], "auth.sqlite"))) as c:
        c.execute("UPDATE sessions SET created_at=created_at-3600, confirmed_at=NULL")
        c.commit()
    press(p, "number")
    p.wait("document.querySelector('.modal-overlay input[type=password]')")
    p.shot("o5a-confirm")
    p.dismiss()                                                          # 取消：不再跳別的訊息
    state(p, "已決行")
    press(p, "number")
    for pw in ("wrong-password", "UserPass1234"):
        p.wait("document.querySelector('.modal-overlay input[type=password]') && !document.querySelector('.modal-overlay input[type=password]').value")
        time.sleep(1)
        p.js(f"(() => {{ const i = document.querySelector('.modal-overlay input[type=password]'); i.value = '{pw}';"
             " i.dispatchEvent(new Event('input', {bubbles: true}));"
             " [...document.querySelectorAll('.modal-overlay button')].find(b => b.textContent.trim() === '確認').click(); })()")
        if pw.startswith("wrong"):
            p.wait("document.body.innerText.includes('密碼錯誤')")
    state(p, "已取號")
    assert "嘉資字第" in p.js("document.getElementById('doText').textContent")
    p.js("document.getElementById('doPdfIn').checked = false")           # 測試機不一定有 Office 引擎
    press(p, "package")
    p.wait("document.getElementById('doLog').innerText.includes('下載交換包')")
    end = time.time() + 20
    while not list(data.glob("*.zip")) and time.time() < end:
        time.sleep(0.2)
    assert list(data.glob("嘉資字第*.zip"))
    p.shot("o5-numbered")
    press(p, "sent")
    state(p, "已登記送出")
    assert buttons(p) == ["package", "unsent", "comment"]
    p.shot("o6-sent")
    # 每一步都留下是誰做的（`@local` 是本機帳號）
    want = [("doc_outbox_" + e, who + "@local") for e, who in (
        ("toggle", "jtdt-admin"), ("numbering", "jtdt-admin"), ("create", "handler"), ("edit", "handler"), ("attach", "handler"), ("submit", "handler"),
        ("approve", "manager"), ("number", "clerk"), ("package", "clerk"), ("sent", "clerk"))]
    end = time.time() + 20                               # 稽核由背景執行緒寫入
    while audited(p) != want and time.time() < end:
        time.sleep(0.2)
    assert audited(p) == want
    assert not errors, errors


def test_a_changed_document_is_marked_and_the_audit_page_finds_it(site):
    """直接改資料庫：畫面用紅字說明，不顯示「檢查通過」；管理員在稽核記錄頁檢查得出改過的那一筆。"""
    p, _pdf, errors, _got = site
    db = Path(p.info["data"], "doc_outbox", "doc_outbox.sqlite")
    db = db if db.exists() else next(Path(p.info["data"]).rglob("*outbox*.sqlite"))
    with contextlib.closing(sqlite3.connect(db, timeout=20)) as c:
        item, was = c.execute("SELECT id, receiver FROM odout_cases WHERE state='sent'").fetchone()
        c.execute("UPDATE odout_cases SET receiver='別的機關' WHERE id=?", (item,))
        c.commit()
    try:
        p.login("clerk")
        p.go(f"/doc-outbox?id={item}", "!document.getElementById('doCase').hidden")
        assert "可能被動過" in p.js("document.getElementById('doBad').innerText")
        assert "檢查通過" not in p.js("document.getElementById('doIssues').innerText")
        assert p.js("document.querySelector('#doBtns [data-act=package]').hidden") is True     # 伺服器會擋的就不顯示
        assert p.js("document.getElementById('doIssuesHead').hidden") is True
        p.shot("o7a-changed")
    finally:
        with contextlib.closing(sqlite3.connect(db, timeout=20)) as c:
            c.execute("UPDATE odout_cases SET receiver=? WHERE id=?", (was, item))
            c.commit()
    p.login("admin")
    p.go("/admin/audit", "document.getElementById('acRun')")
    p.js("document.getElementById('acRun').click()")
    p.wait("document.getElementById('acState').className.includes(' ok')")
    p.shot("o7b-audit-ok")
    with contextlib.closing(sqlite3.connect(Path(p.info["data"], "audit.sqlite"), timeout=20)) as c:
        bad = c.execute("SELECT id FROM audit_events WHERE event_type='doc_outbox_approve'").fetchone()[0]
        c.execute("UPDATE audit_events SET username='somebody@local' WHERE id=?", (bad,))
        c.commit()
    time.sleep(1)
    p.js("document.getElementById('acRun').click()")
    p.wait("document.getElementById('acState').className.includes(' bad')")
    assert str(bad) in p.js("document.getElementById('acList').innerText")
    p.shot("o7c-audit-bad")
    assert not errors, errors


def test_two_step_in_the_account_dialog_asks_first(site):
    """側欄「我的帳號」裡啟用兩步驟驗證：先跳確認身分，取消就什麼都不做，答對才出現 QR。"""
    p = site[0]
    p.login("handler")
    p.go("/doc-outbox", "document.getElementById('userInfoBtn')")
    with contextlib.closing(sqlite3.connect(Path(p.info["data"], "auth.sqlite"), timeout=20)) as c:
        c.execute("UPDATE sessions SET created_at=created_at-3600, confirmed_at=NULL"
                  " WHERE user_id=(SELECT id FROM users WHERE username='handler')")
        c.commit()
    p.js("document.getElementById('userInfoBtn').click()")
    p.wait("document.getElementById('meTotpEnableBtn')")
    time.sleep(1)
    p.js("document.getElementById('meTotpEnableBtn').click()")
    p.wait("document.querySelector('.modal-overlay input[type=password]')")
    assert not p.js("!!document.getElementById('totpQrSlot')")
    p.js("(() => { const i = document.querySelector('.modal-overlay input[type=password]'); i.value = 'UserPass1234';"
         " i.dispatchEvent(new Event('input', {bubbles: true}));"
         " [...document.querySelectorAll('.modal-overlay button')].find(b => b.textContent.trim() === '確認').click(); })()")
    p.wait("document.querySelector('#totpQrSlot img')")
    p.shot("o7e-totp")
    p.js("document.getElementById('totpCancel').click()")


def test_expired_password_page(site):
    """密碼到期：登入後只到得了更換密碼的頁面，換好就回到首頁。"""
    p, _pdf, errors, _got = site

    def limit(days):
        p.login("admin")
        p.go("/admin/auth-settings", "document.getElementById('pwMaxAge')")
        p.js(f"document.getElementById('pwMaxAge').value = '{days}'; document.getElementById('lkSave').click()")
        p.wait("document.getElementById('lkMsg').textContent.includes('已儲存')")
    limit(180)
    with contextlib.closing(sqlite3.connect(Path(p.info["data"], "auth.sqlite"), timeout=20)) as c:
        c.execute("UPDATE users SET password_changed_at=password_changed_at-200*86400 WHERE username='manager'")
        c.commit()
    try:
        p.login("manager")
        assert p.js("location.pathname") == "/password-expired"
        p.shot("o7d-expired")
        p.js("(() => { document.getElementById('peOld').value = 'UserPass1234';"
             " document.getElementById('peNew').value = document.getElementById('peNew2').value = 'NewUserPass5678';"
             " document.getElementById('peOk').click(); })()")
        p.wait("location.pathname === '/' && document.readyState === 'complete'")
    finally:
        limit(0)
    assert not errors, errors


def test_csrf_is_really_on(site):
    """上面那條流程的前提：少了驗證資訊的請求，同一個登入狀態也會被擋。"""
    p, _pdf, _errors, _data = site
    p.login("handler")
    p.go("/doc-outbox", "document.getElementById('doNew')")
    call = ("(() => { const x = new XMLHttpRequest(); x.open('POST', '/doc-outbox/api/items', false);"
            " x.setRequestHeader('Content-Type', 'application/json'); %s x.send('{}'); return x.status; })()")
    assert p.js(call % "x.setRequestHeader('X-CSRF-Token', 'wrong');") == 403


def test_admin_flow_editor(site):
    p, _pdf, errors, _data = site
    p.login("admin")
    p.go("/admin/doc-outbox", "document.querySelectorAll('#dxUnits .dx-unit').length === 1")
    p.js("document.getElementById('dxFlowNew').click()")
    time.sleep(1)
    p.js("document.getElementById('dxStageAdd').click()")
    p.wait("document.querySelectorAll('.dx-stage').length === 2")
    names = "[...document.querySelectorAll('.dx-stage input[type=text]')].map(i => i.value)"
    assert p.js(names) == ["審核", "決行"]                               # 新的一關在決行前面
    for i, who in ((0, "clerk"), (1, "manager")):
        time.sleep(1)
        p.js(f"document.querySelectorAll('.dx-stage')[{i}].querySelector('.dx-chips button').click()")
        p.wait("!document.getElementById('dxPicker').hidden && document.querySelectorAll('#dxUsers label').length >= 4")
        p.js(f"[...document.querySelectorAll('#dxUsers label')].find(l => l.textContent.startsWith('{who}@')).querySelector('input').checked = true")
        time.sleep(1)
        p.js("document.getElementById('dxPickSave').click()")
        p.wait("document.getElementById('dxPicker').hidden")
    p.js("document.getElementById('dxFlowName').value = '兩關'")
    p.shot("o7-flow")
    time.sleep(1)
    p.js("document.getElementById('dxFlowSave').click()")
    p.wait("document.getElementById('dxFlowEd').hidden && document.querySelectorAll('#dxFlows .dx-unit').length === 1")
    assert "1. 審核" in p.js("document.getElementById('dxFlows').innerText")
    assert not errors, errors


@pytest.mark.parametrize("lang", ["zh-Hant", "en", "ja", "th", "vi"])
def test_narrow_screen_does_not_overflow(site, lang):
    p, _pdf, errors, _data = site
    p.send("Network.setCookie", {"name": _lang_cookie(), "value": lang, "url": p.base})
    p.size(390, 844, True)
    try:
        p.login("clerk")
        p.go("/doc-outbox", "document.querySelectorAll('#doRows tr').length === 1")
        assert p.js("document.documentElement.scrollWidth") <= 391
        p.js("document.querySelector('#doRows .do-open').click()")
        p.wait("!document.getElementById('doCase').hidden")
        assert p.js("document.documentElement.scrollWidth") <= 391
        p.shot(f"o8-narrow-{lang}")
        p.login("admin")
        p.go("/admin/doc-outbox", "document.querySelectorAll('#dxUnits .dx-unit').length === 1")
        assert p.js("document.documentElement.scrollWidth") <= 391
        p.shot(f"o9-admin-{lang}")
    finally:
        p.size(1280, 1000)
        p.send("Network.setCookie", {"name": _lang_cookie(), "value": "zh-Hant", "url": p.base})
    assert not errors, errors
