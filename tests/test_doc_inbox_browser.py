"""收文匣的畫面（真瀏覽器）：上傳兩份、分文、承辦人退回、刪除確認，以及管理頁挑人。

API 規則在 `test_doc_inbox.py`；這裡驗按鈕真的接到 API、權限不同看到的按鈕不同、窄螢幕不溢出。
設 `JTDT_SHOTS=<目錄>` 會順便存截圖。
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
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
P.set_enabled(True)
P.save_unit(None, {"name": "總務組", "clerks": s("clerk"), "handlers": s("handler"), "managers": s("manager")})
ids["admin"] = auth_db.conn().execute("SELECT id FROM users WHERE username='jtdt-admin'").fetchone()["id"]
print(json.dumps({"cookie": sessions.COOKIE_NAME,
                  **{n: sessions.issue(i, remember=False, ip="127.0.0.1", ua="pytest")[0] for n, i in ids.items()}}))
"""


@pytest.fixture(scope="module")
def site():
    from tests.test_doc_inbox import zipped
    from tests.test_official_doc_incoming_pdf import pack
    import io
    import zipfile
    data = tempfile.mkdtemp(prefix="inboxpage-")
    env = {**os.environ, "JTDT_DATA_DIR": data, "JTDT_CSRF_DISABLE": "1"}
    out = subprocess.run([sys.executable, "-c", _SETUP], cwd=ROOT, env=env, capture_output=True, text=True, timeout=180)
    assert out.returncode == 0, out.stderr[-1200:]
    info = json.loads(out.stdout.strip().splitlines()[-1])
    port, cdp = _free_port(), _free_port()
    srv = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port),
                            "--log-level", "warning"], cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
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
        n = [0]

        def send(method, params=None):
            n[0] += 1
            ws.send(json.dumps({"id": n[0], "method": method, "params": params or {}}))
            while True:
                m = json.loads(ws.recv(timeout=120))
                if m.get("id") == n[0]:
                    return m
        up = Path(_uploadable_dir())
        a, b = up / "inbox-old.zip", up / "inbox-new.zip"
        a.write_bytes(zipped())
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for name, d in pack(body="X12345678A1151201110009.pdf", secrecy="2", subject="修正草案格式的範例公文"):
                z.writestr(name, d)
        b.write_bytes(buf.getvalue())
        yield Page(port, send, info), [str(a), str(b)]
    finally:
        if ws is not None:
            ws.close()
        for p in (br, srv):
            p.terminate()
            try:
                p.wait(timeout=15)
            except subprocess.TimeoutExpired:
                p.kill()
        shutil.rmtree(data, ignore_errors=True)


class Page:
    def __init__(self, port, send, info):
        self.base, self.send, self.info = f"http://127.0.0.1:{port}", send, info
        for m in ("Page.enable", "Runtime.enable", "DOM.enable", "Network.enable"):
            send(m)
        self.size(1280, 1000)

    def size(self, w, h, mobile=False):
        self.send("Emulation.setDeviceMetricsOverride", {"width": w, "height": h, "deviceScaleFactor": 1, "mobile": mobile})

    def login(self, who):
        self.send("Network.setCookie", {"name": self.info["cookie"], "value": self.info[who], "url": self.base})

    def go(self, path, ready):
        self.send("Page.navigate", {"url": self.base + path})
        self.wait(ready)

    def js(self, expr):
        r = self.send("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True})["result"]
        assert "exceptionDetails" not in r, r["exceptionDetails"]
        return r["result"].get("value")

    def wait(self, expr, secs=90):
        end = time.time() + secs
        while time.time() < end:
            try:
                if self.js(f"!!({expr})"):
                    return
            except AssertionError:
                pass
            time.sleep(0.2)
        self.shot("timeout")
        raise AssertionError(f"等不到：{expr}\n" + str(self.js("document.body.innerText.slice(0, 1500)")))

    def shot(self, name):
        d = os.environ.get("JTDT_SHOTS")
        if d:
            r = self.send("Page.captureScreenshot", {"captureBeyondViewport": True})
            Path(d, name + ".png").write_bytes(base64.b64decode(r["result"]["data"]))

    def upload(self, selector, files):
        doc = self.send("DOM.getDocument")["result"]["root"]["nodeId"]
        node = self.send("DOM.querySelector", {"nodeId": doc, "selector": selector})["result"]["nodeId"]
        self.send("DOM.setFileInputFiles", {"nodeId": node, "files": files})

    def dismiss(self):
        """關掉提示視窗，並等過全站的防連點時間（`busy_guard.js`）再按下一次。"""
        self.js("document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}))")
        self.wait("!document.querySelector('.modal-overlay')")
        time.sleep(1)

    def buttons(self):
        return self.js("[...document.querySelectorAll('#diBtns [data-act]')].filter(b => b.offsetParent).map(b => b.dataset.act)")


def test_whole_flow(site):
    p, files = site
    p.login("clerk")
    p.go("/doc-inbox", "document.getElementById('diEmpty') && !document.getElementById('diEmpty').hidden")
    assert not p.js("document.getElementById('diUnitBox').offsetParent")          # 只有一個單位：不用選
    p.shot("1-empty")
    p.upload("#diUp input[type=file]", files)
    p.wait("document.querySelectorAll('#diUpRows tr').length === 2 && document.querySelectorAll('#diRows tr').length === 2")
    assert p.js("document.getElementById('sbInboxCount').textContent") == "2"
    p.shot("2-uploaded")
    # 再傳一次：說已經收過，清單不會變多
    p.upload("#diUp input[type=file]", files[:1])
    p.wait("document.querySelectorAll('#diUpRows tr').length === 1")
    assert "已經收過" in p.js("document.getElementById('diUpRows').innerText")
    assert p.js("document.querySelectorAll('#diRows tr').length") == 2

    # 打開舊格式那一份，分給承辦人
    p.js("[...document.querySelectorAll('#diRows .di-open')].find(b => b.textContent.startsWith('檢送')).click()")
    p.wait("!document.getElementById('diCase').hidden && document.getElementById('diWho').options.length === 4")
    assert p.buttons() == ["assign", "due", "done", "note", "return", "delete"]
    assert p.js("document.querySelector('#diBtns [data-act=assign]').click(), 1")
    p.wait("document.body.innerText.includes('請選擇承辦人')")
    p.dismiss()
    p.js("(() => { const s = document.getElementById('diWho');"
         " s.value = [...s.options].find(o => o.textContent.startsWith('王承辦')).value; s._jtSelect.refresh();"
         " document.getElementById('diDue').value = '2020-01-31'; document.getElementById('diNote').value = '請先看附件';"
         " document.querySelector('#diBtns [data-act=assign]').click(); })()")
    p.wait("document.getElementById('diTag').textContent === '辦理中'")
    assert p.js("document.getElementById('sbInboxCount').textContent") == "1"
    assert "請先看附件" in p.js("document.getElementById('diLog').innerText")
    assert "已逾期" in p.js("document.getElementById('diFields').innerText")
    p.shot("3-assigned")
    item = p.js("new URLSearchParams(location.search).get('id')")

    # 承辦人：只看得到自己的那一份，按鈕也不同
    p.login("handler")
    p.go("/doc-inbox", "document.querySelectorAll('#diRows tr').length > 0")
    assert p.js("document.querySelectorAll('#diRows tr').length") == 1
    assert p.js("document.getElementById('diUpBox').hidden")
    p.go(f"/doc-inbox?id={item}", "!document.getElementById('diCase').hidden")
    assert p.buttons() == ["done", "send_back", "note"]
    p.js("document.querySelector('#diBtns [data-act=send_back]').click()")
    p.wait("document.body.innerText.includes('填寫原因')")
    p.dismiss()
    p.shot("4-handler")
    p.js("document.getElementById('diNote').value = '不是本組業務';"
         "document.querySelector('#diBtns [data-act=send_back]').click()")
    p.wait("document.getElementById('diCase').hidden && !document.getElementById('diEmpty').hidden")

    # 新格式那一份：密等與本文檔名不符要用紅字
    p.login("clerk")
    p.go("/doc-inbox", "document.querySelectorAll('#diRows tr').length === 2")
    p.js("[...document.querySelectorAll('#diRows .di-open')].find(b => b.textContent.startsWith('修正')).click()")
    p.wait("!document.getElementById('diCase').hidden")
    assert p.js("document.querySelectorAll('#diNotes li.bad').length") == 2
    assert p.js("document.getElementById('diSecret').textContent") == "密"
    p.shot("5-new-format")
    # 返回鍵回到清單
    p.js("history.back()")
    p.wait("document.getElementById('diCase').hidden && document.querySelectorAll('#diRows tr').length === 2")


def test_stale_screen_reloads(site):
    p, _files = site
    p.login("clerk")
    p.go("/doc-inbox", "document.querySelectorAll('#diRows tr').length === 2")
    p.js("document.querySelector('#diRows .di-open').click()")
    p.wait("!document.getElementById('diCase').hidden")
    # 別的分頁先改了期限，這個分頁還停在舊的那一版
    p.js("(async () => { const id = new URLSearchParams(location.search).get('id');"
         " const d = await (await fetch('/doc-inbox/api/items/' + id)).json();"
         " await fetch('/doc-inbox/api/items/' + id + '/due', {method: 'POST', headers: {'Content-Type': 'application/json'},"
         " body: JSON.stringify({rev: d.item.rev, due_date: '2099-12-31'})}); })()")
    p.js("document.querySelector('#diBtns [data-act=done]').click()")
    p.wait("document.body.innerText.includes('剛被別人更新過')")
    p.wait("document.getElementById('diDue').value === '2099-12-31'")
    assert p.js("document.getElementById('diTag').textContent") == "待分文"


@pytest.mark.parametrize("lang", ["zh-Hant", "en", "ja", "th", "vi"])
def test_narrow_screen_does_not_overflow(site, lang):
    p, _files = site
    p.login("clerk")
    p.send("Network.setCookie", {"name": _lang_cookie(), "value": lang, "url": p.base})
    p.size(390, 844, True)
    try:
        p.go("/doc-inbox", "document.querySelectorAll('#diRows tr').length === 2")
        assert p.js("document.documentElement.scrollWidth") <= 391
        p.js("document.querySelector('#diRows .di-open').click()")
        p.wait("!document.getElementById('diCase').hidden")
        assert p.js("document.documentElement.scrollWidth") <= 391
        p.shot(f"6-narrow-{lang}")
    finally:
        p.size(1280, 1000)
        p.send("Network.setCookie", {"name": _lang_cookie(), "value": "zh-Hant", "url": p.base})


def _lang_cookie():
    from app.core import ui_locale
    return ui_locale.COOKIE_NAME


def test_admin_page(site):
    p, _files = site
    p.login("admin")
    p.go("/admin/doc-inbox", "document.querySelectorAll('.dx-unit').length === 1")
    assert "檢送" not in p.js("document.body.innerText")
    p.js("document.getElementById('dxName').value = '業務組'; document.querySelector('#dxAdd button').click()")
    p.wait("document.querySelectorAll('.dx-unit').length === 2")
    p.js("document.querySelectorAll('.dx-unit')[1].querySelector('.dx-who button').click()")
    p.wait("!document.getElementById('dxPicker').hidden && document.querySelectorAll('#dxUsers input').length >= 4")
    p.shot("7-admin")
    p.js("[...document.querySelectorAll('#dxUsers label')].find(l => l.textContent.includes('clerk')).querySelector('input').click();"
         "document.getElementById('dxPickSave').click()")
    p.wait("document.querySelectorAll('.dx-unit')[1].querySelector('.dx-chip').textContent.includes('clerk')")
    assert p.js("document.getElementById('dxPicker').hidden")
    # 收發人員現在有兩個單位：上傳要選單位、清單可以照單位看
    p.login("clerk")
    p.go("/doc-inbox", "document.querySelectorAll('#diRows tr').length === 2")
    assert not p.js("document.getElementById('diUpUnitRow').hidden") and p.js("!!document.getElementById('diUnitBox').offsetParent")
    p.shot("8-two-units")
