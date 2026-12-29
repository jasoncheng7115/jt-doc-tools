"""使用者自建自管的共用名片簿（v1.17.71）：真瀏覽器走一次。

* 秘書在名片辨識的名片簿分頁按「建立共用名片簿」→ 輸入名稱 → 管理對話框打開；搜尋 bob 加入、儲存
* bob 的名片簿清單看得到那一本、角色是「你只能查詢」、沒有「管理名片簿」按鈕
* 系統管理員在「設定 → 名片簿」看得到那一本與管理人、看不到成員名單（畫面上的按鈕由 API 的 `managed` 決定）
* 整個過程頁面沒有 JavaScript 錯誤
設 `JTDT_SHOT_DIR` 時另存截圖（發版前目視用）。
"""
from __future__ import annotations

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
sys.path.insert(0, str(ROOT))
from tests.test_ai_stamp_pages_browser import _tools  # noqa: E402
from tests.test_business_card_admin_dialog_browser import _click  # noqa: E402
from tests.test_doc_straighten_quad_overlay_e2e import _browser, _free_port  # noqa: E402
from tools.browser_probe import profile_arg as _profile_arg  # noqa: E402

pytestmark = pytest.mark.skipif(not _browser(), reason="沒有 chromium，跳過真瀏覽器測試")

_SETUP = r"""
import json
from app.core import auth_settings, auth_db, audit_db, permissions, sessions, user_manager
auth_db.init(); audit_db.init()
pw = "TestAdmin1234"
auth_settings.enable_local_with_admin(admin_username="jtdt-admin", admin_display_name="admin",
    admin_password=pw, admin_password_confirm=pw, actor_ip="127.0.0.1")
a = user_manager.create_local("bcm-sec", "Secretary", "UserPass1234", roles=[])
b = user_manager.create_local("bcm-bob", "Bob Example", "UserPass1234", roles=[])
for u in (a, b):
    permissions.grant_tool("user", str(u), "business-card-reader")
admin = next(u["id"] for u in user_manager.list_users() if u["username"] == "jtdt-admin")
ta, _ = sessions.issue(a, remember=False, ip="127.0.0.1", ua="pytest")
tb, _ = sessions.issue(b, remember=False, ip="127.0.0.1", ua="pytest")
tz, _ = sessions.issue(admin, remember=False, ip="127.0.0.1", ua="pytest")
print(json.dumps({"alice": ta, "bob": tb, "admin": tz, "cookie": sessions.COOKIE_NAME}))
"""

_ERRS = ("window.__errs = []; window.addEventListener('error', e => window.__errs.push(String(e.message)));"
         "window.addEventListener('unhandledrejection', e => window.__errs.push('rej:' + String(e.reason)));")


@pytest.fixture(scope="module")
def site():
    data = tempfile.mkdtemp(prefix="bcmgr-")
    env = {**os.environ, "JTDT_DATA_DIR": data, "JTDT_CSRF_DISABLE": "1"}
    out = subprocess.run([sys.executable, "-c", _SETUP], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-800:]
    info = json.loads(out.stdout.strip().splitlines()[-1])
    port, cdp = _free_port(), _free_port()
    srv = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
                            "--port", str(port), "--log-level", "warning"],
                           cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    br = subprocess.Popen([_browser(), "--headless=new", "--accept-lang=zh-TW", "--password-store=basic", "--no-sandbox", "--disable-gpu", _profile_arg(),
                           f"--remote-debugging-port={cdp}", "--window-size=1280,900", "about:blank"],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ws = None
    try:
        for _ in range(160):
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
        with urllib.request.urlopen(req, timeout=10) as resp:
            tab = json.loads(resp.read())
        ws = wsc.connect(tab["webSocketDebuggerUrl"], max_size=None, open_timeout=10)
        n = [0]

        def send(method, params=None):
            n[0] += 1
            i = n[0]
            ws.send(json.dumps({"id": i, "method": method, "params": params or {}}))
            while True:
                m = json.loads(ws.recv(timeout=120))
                if m.get("id") == i:
                    return m

        def login(who):
            send("Network.setCookie", {"name": info["cookie"], "value": info[who], "domain": "127.0.0.1", "path": "/"})

        send("Network.enable"); send("Page.enable"); send("Runtime.enable")
        send("Page.addScriptToEvaluateOnNewDocument", {"source": _ERRS})
        yield port, send, login
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        br.terminate(); srv.terminate()
        for p in (br, srv):
            try:
                p.wait(timeout=6)
            except Exception:
                p.kill()
        shutil.rmtree(data, ignore_errors=True)


def test_secretary_creates_and_manages_a_shared_book(site):
    port, send, login = site
    ev, wait, shot = _tools(send)
    login("alice")
    send("Page.navigate", {"url": f"http://127.0.0.1:{port}/tools/business-card-reader/#books"})
    assert wait("document.getElementById('bkCreate') && !document.getElementById('bkCreate').hidden", 20), \
        ev("JSON.stringify({u: location.href, t: document.title, e: window.__errs, has: !!document.getElementById('bkBook')})")
    _click(send, ev, "document.getElementById('bkCreate')")
    assert wait("!!document.querySelector('.modal-overlay .modal-input')")
    ev("(() => { const i = document.querySelector('.modal-overlay .modal-input'); i.value = '秘書處名片'; return true; })()")
    _click(send, ev, "document.querySelector('.modal-overlay .modal-ok')")
    assert wait("!document.getElementById('bkMgrBox').hidden && document.querySelectorAll('#bkMgrList li').length === 1", 20), \
        ev("JSON.stringify(window.__errs)")
    assert ev("document.getElementById('bkMgrName').value") == "秘書處名片"
    assert ev("document.querySelector('#bkMgrList li select').value") == "manage", "建立者是管理人"
    ev("(() => { const i = document.getElementById('bkMgrSearch'); i.value = 'bcm-bob'; i.dispatchEvent(new Event('input')); return true; })()")
    assert wait("document.querySelectorAll('#bkMgrPick button').length === 1")
    _click(send, ev, "document.querySelector('#bkMgrPick button')")
    assert wait("document.querySelectorAll('#bkMgrList li').length === 2")
    shot("bc-book-manage")
    _click(send, ev, "document.getElementById('bkMgrSave')")
    assert wait("document.getElementById('bkMgrBox').hidden", 20), ev("JSON.stringify(window.__errs)")
    assert wait("!document.getElementById('bkManage').hidden")
    assert "管理人" in ev("document.getElementById('bkRole').textContent")
    assert ev("window.__errs") == []
    # bob 與系統管理員：名片辨識頁有「確定離開」提示，換頁會被擋 —— 留在同一頁、換帳號後打 API 驗
    login("bob")
    bob = ev("fetch('/tools/business-card-reader/api/books').then(r => r.json())")
    mine = [b for b in bob["items"] if b["name"] == "秘書處名片"]
    assert mine and mine[0]["role"] == "view" and mine[0]["can_manage"] is False, bob
    login("admin")
    st = ev("fetch('/admin/business-cards/api/state').then(r => r.json())")
    b = next(x for x in st["shared"] if x["name"] == "秘書處名片")
    assert b["managed"] is True and b["members"] == [] and b["member_count"] == 2
    assert [m["name"] for m in b["managers"]] == ["bcm-sec@local"]
    assert ev("window.__errs") == []
