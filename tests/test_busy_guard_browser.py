"""處理中的按鈕（static/js/busy_guard.js，v1.17.71）：真瀏覽器驗證。

使用者 2026-12-14：所有頁面按下「開始轉檔」之類的按鈕，應該先把自己變成不可按、處理完才恢復，
避免連按觸發好幾次轉檔。全站共用一支，在請求那一層接手：

* 按下後送出 POST：請求還沒回來時按鈕是 disabled，再按也不會多送；回來之後恢復
* 按下後先等一下才送請求（先讀檔、先問伺服器）：0.8 秒內連按兩下只送一次
* 請求回來交給 JobProgress 追蹤作業：作業跑完才恢復，跑的時候一直不能按
* 頁面自己先設成 disabled 的按鈕不接手（不會被提早放開）；頁面放開之後順手送的請求（存偏好）也不再鎖它
  （事務機頁實際踩到：結果出來後存偏好，按鈕又被鎖 0.5 秒，緊接著再按「列出檔案」沒反應）
* 本站確認對話框（showConfirm）按確定之後送的請求，算原本那顆按鈕的
* GET 不算（查詢、輪詢不會讓按鈕閃一下）
* 加了 `data-no-busy` 的不管
* 實際工具頁（辦公文件轉 PDF）照原本的程式碼走一次：送出到作業完成之間按鈕都不能按

請求用 CDP 的 Fetch 攔下來、由測試決定什麼時候回應，所以「請求還沒回來」那一段是確定的，不靠計時。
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
from tests.test_doc_straighten_quad_overlay_e2e import _browser, _free_port  # noqa: E402
from tools.browser_probe import profile_arg as _profile_arg  # noqa: E402

pytestmark = pytest.mark.skipif(not _browser(), reason="沒有 chromium，跳過真瀏覽器測試")


class _Cdp:
    """記下事件的小 CDP 用戶端（Fetch.requestPaused 要等得到）。"""

    def __init__(self, ws):
        self.ws, self.n, self.events = ws, 0, []

    def send(self, method, params=None):
        self.n += 1
        i = self.n
        self.ws.send(json.dumps({"id": i, "method": method, "params": params or {}}))
        while True:
            m = json.loads(self.ws.recv(timeout=60))
            if m.get("id") == i:
                return m
            if "method" in m:
                self.events.append(m)

    def pump(self, secs=0.05):
        end = time.time() + secs
        while time.time() < end:
            try:
                m = json.loads(self.ws.recv(timeout=max(0.01, end - time.time())))
            except TimeoutError:
                break
            if "method" in m:
                self.events.append(m)

    def ev(self, expr):
        r = self.send("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True})
        return r.get("result", {}).get("result", {}).get("value")

    def wait(self, expr, secs=10):
        end = time.time() + secs
        while time.time() < end:
            if self.ev(expr):
                return True
            self.pump(0.1)
        return False

    def paused(self, part, secs=10):
        """等到網址含 `part` 的請求被攔下，回傳那一筆（拿走，不重複給）。"""
        end = time.time() + secs
        while time.time() < end:
            for i, m in enumerate(self.events):
                if m["method"] == "Fetch.requestPaused" and part in m["params"]["request"]["url"]:
                    return self.events.pop(i)["params"]
            self.pump(0.1)
        return None

    def count_paused(self, part):
        self.pump(0.3)
        return sum(1 for m in self.events if m["method"] == "Fetch.requestPaused" and part in m["params"]["request"]["url"])

    def reply(self, p, body="{}", status=200):
        import base64
        self.send("Fetch.fulfillRequest", {"requestId": p["requestId"], "responseCode": status,
                                           "responseHeaders": [{"name": "Content-Type", "value": "application/json"}],
                                           "body": base64.b64encode(body.encode()).decode()})

    def click(self, sel):
        box = self.ev(f"(() => {{ const e = document.querySelector({json.dumps(sel)}); if (!e) return null;"
                      " e.scrollIntoView({block:'center'}); const r = e.getBoundingClientRect();"
                      " return [r.x + r.width / 2, r.y + r.height / 2]; })()")
        assert box, f"找不到 {sel}"
        for t in ("mousePressed", "mouseReleased"):
            self.send("Input.dispatchMouseEvent", {"type": t, "x": box[0], "y": box[1], "button": "left", "clickCount": 1})


@pytest.fixture(scope="module")
def page():
    data = tempfile.mkdtemp(prefix="busy-")
    env = {**os.environ, "JTDT_DATA_DIR": data, "JTDT_CSRF_DISABLE": "1"}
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
        c = _Cdp(ws)
        c.send("Page.enable"); c.send("Runtime.enable")
        c.send("Page.addScriptToEvaluateOnNewDocument", {"source":
               "window.__errs = []; window.addEventListener('error', e => window.__errs.push(String(e.message)));"
               "window.addEventListener('unhandledrejection', e => window.__errs.push('rej:' + String(e.reason)));"})
        yield port, c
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


def _open(port, c, intercept):
    c.send("Fetch.disable")
    c.events.clear()
    c.send("Page.navigate", {"url": f"http://127.0.0.1:{port}/tools/office-to-pdf/"})
    assert c.wait("document.readyState === 'complete' && !!window.jtBusy && !!document.getElementById('btn-submit')", 20)
    c.send("Fetch.enable", {"patterns": [{"urlPattern": p, "requestStage": "Request"} for p in intercept]})


_SETUP_BTNS = r"""
(() => {
  window.__posts = 0;
  const mk = (id, cls, fn, attrs) => { const b = document.createElement('button'); b.type = 'button';
    b.className = cls; b.id = id; b.textContent = id; Object.entries(attrs || {}).forEach(([k, v]) => b.setAttribute(k, v));
    b.addEventListener('click', fn); document.querySelector('h1').after(b); return b; };
  mk('tPlain', 'btn btn-primary', async () => { window.__posts++; await fetch('/__busy/plain', {method: 'POST'}); });
  mk('tLate', 'btn btn-primary', async () => { await new Promise(r => setTimeout(r, 300)); window.__posts++;
    await fetch('/__busy/late', {method: 'POST'}); });
  mk('tGet', 'btn', async () => { await fetch('/__busy/get'); });
  mk('tSelf', 'btn', async (e) => { const b = e.currentTarget; b.disabled = true;
    await fetch('/__busy/self', {method: 'POST'}); setTimeout(() => { b.disabled = false; }, 3000); });
  mk('tConfirm', 'btn', async () => { if (!(await window.showConfirm('ok?'))) return;
    await fetch('/__busy/confirm', {method: 'POST'}); });
  mk('tExempt', 'btn', async () => { await fetch('/__busy/exempt', {method: 'POST'}); }, {'data-no-busy': ''});
  mk('tPage', 'btn btn-primary', async (e) => { const b = e.currentTarget; b.disabled = true;
    await fetch('/__busy/page', {method: 'POST'}); b.disabled = false;
    await fetch('/__busy/after', {method: 'PUT'}); });
  mk('tXhr', 'btn', () => { const x = new XMLHttpRequest(); x.open('POST', '/__busy/xhr'); x.send('a'); });
  return true;
})()
"""


def test_post_disables_until_the_response_and_blocks_repeat_clicks(page):
    port, c = page
    _open(port, c, ["*/__busy/*"])
    assert c.ev(_SETUP_BTNS)
    c.click("#tPlain")
    p = c.paused("/__busy/plain")
    assert p, "按下去要送出請求"
    assert c.ev("document.getElementById('tPlain').disabled"), "請求還沒回來，按鈕要不能按"
    c.click("#tPlain")
    assert c.count_paused("/__busy/plain") == 0, "不能按的時候再按不會多送"
    c.reply(p)
    assert c.wait("!document.getElementById('tPlain').disabled", 5), "請求回來要恢復"
    assert c.ev("window.__posts") == 1
    assert c.ev("window.__errs") == []


def test_double_click_before_the_request_goes_out_sends_once(page):
    port, c = page
    _open(port, c, ["*/__busy/*"])
    assert c.ev(_SETUP_BTNS)
    c.click("#tLate")
    c.click("#tLate")
    p = c.paused("/__busy/late")
    assert p
    assert c.count_paused("/__busy/late") == 0, "連按兩下只能送一次"
    c.reply(p)
    assert c.wait("!document.getElementById('tLate').disabled", 5)
    assert c.ev("window.__posts") == 1


def test_get_and_page_managed_and_exempt_buttons_are_left_alone(page):
    port, c = page
    _open(port, c, ["*/__busy/*"])
    assert c.ev(_SETUP_BTNS)
    c.click("#tGet")
    p = c.paused("/__busy/get")
    assert p
    assert not c.ev("document.getElementById('tGet').disabled"), "GET 不擋"
    c.reply(p)

    c.click("#tExempt")
    p = c.paused("/__busy/exempt")
    assert p
    assert not c.ev("document.getElementById('tExempt').disabled"), "data-no-busy 不管"
    c.reply(p)

    c.click("#tSelf")
    p = c.paused("/__busy/self")
    assert p
    c.reply(p)
    c.pump(1.0)
    assert c.ev("document.getElementById('tSelf').disabled"), "頁面自己管的按鈕不可以被提早放開"
    assert c.ev("!document.getElementById('tSelf').classList.contains('jt-busy')")


def test_confirm_dialog_keeps_the_original_button_busy_and_xhr_counts(page):
    port, c = page
    _open(port, c, ["*/__busy/*"])
    assert c.ev(_SETUP_BTNS)
    c.click("#tConfirm")
    assert c.wait("!!document.querySelector('.modal-overlay .modal-ok')", 5)
    c.pump(0.4)
    c.click(".modal-overlay .modal-ok")
    p = c.paused("/__busy/confirm")
    assert p
    assert c.ev("document.getElementById('tConfirm').disabled"), "確認之後送的請求算原本那顆按鈕的"
    c.reply(p)
    assert c.wait("!document.getElementById('tConfirm').disabled", 5)

    c.click("#tXhr")
    p = c.paused("/__busy/xhr")
    assert p
    assert c.ev("document.getElementById('tXhr').disabled"), "XHR（上傳）也要擋"
    c.reply(p)
    assert c.wait("!document.getElementById('tXhr').disabled", 5)


def test_real_tool_stays_disabled_until_the_job_finishes(page):
    """辦公文件轉 PDF 原本的程式碼：上傳 → 拿到作業編號 → JobProgress 追蹤。作業跑的時候不能再送。"""
    port, c = page
    _open(port, c, ["*/tools/office-to-pdf/submit*", "*/api/jobs/*"])
    # 用頁面原本的上傳框放一個檔案進去（DataTransfer 塞進 input，觸發頁面原本的 change）
    assert c.ev("""(() => { const inp = document.querySelector('#upO input[type=file]');
        const dt = new DataTransfer(); dt.items.add(new File(['x'], 'a.docx'));
        inp.files = dt.files; inp.dispatchEvent(new Event('change', {bubbles: true})); return true; })()""")
    c.pump(0.5)
    c.click("#btn-submit")
    p = c.paused("/tools/office-to-pdf/submit")
    assert p, c.ev("JSON.stringify(window.__errs)")
    assert c.ev("document.getElementById('btn-submit').disabled")
    c.reply(p, json.dumps({"job_id": "abc123"}))
    # 作業還在跑：回幾次 running，按鈕要一直不能按
    for _ in range(3):
        q = c.paused("/api/jobs/abc123")
        assert q
        c.reply(q, json.dumps({"status": "running", "progress": 0.3, "message": "轉檔中"}))
        assert c.ev("document.getElementById('btn-submit').disabled"), "作業還在跑，不能再送"
    c.click("#btn-submit")
    assert c.count_paused("/tools/office-to-pdf/submit") == 0
    q = c.paused("/api/jobs/abc123")
    c.reply(q, json.dumps({"status": "done", "progress": 1, "message": "完成", "result_filename": "a.pdf"}))
    assert c.wait("!document.getElementById('btn-submit').disabled", 5), "作業結束要恢復"
    assert c.ev("window.__errs") == []


def test_follow_up_requests_after_a_page_managed_click_do_not_lock_the_button(page):
    port, c = page
    _open(port, c, ["*/__busy/*"])
    assert c.ev(_SETUP_BTNS)
    c.click("#tPage")
    p = c.paused("/__busy/page")
    assert p
    c.reply(p)
    q = c.paused("/__busy/after")
    assert q, "頁面放開之後送出第二個請求"
    assert not c.ev("document.getElementById('tPage').disabled"), "頁面已經放開，不可以被別的請求又鎖住"
    c.reply(q)
