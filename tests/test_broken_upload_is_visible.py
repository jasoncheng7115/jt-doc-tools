"""上傳一份壞檔，畫面上一定要看得到原因（v1.17.88，真瀏覽器、每一支有上傳框的工具）。

多頁合一與 PDF 編輯器把錯誤寫進「還沒顯示的那一步」裡的狀態文字：伺服器回了 400，
畫面卻完全沒有反應。頁碼與頁面整理只寫「載入失敗」，不說為什麼。逐支看程式看不出來
（那一行 `textContent = …` 明明有寫），要看**畫面上看得見的文字**。

判準：選檔之後伺服器只要回了 4xx / 5xx，那句說明就要出現在看得見的地方；
而且不可以是第三方套件的英文原文。
"""
from __future__ import annotations

import json
import os
import re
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
from tools.browser_probe import profile_arg  # noqa: E402

pytestmark = pytest.mark.skipif(not _browser(), reason="沒有 chromium，跳過真瀏覽器測試")

#: 每一頁載入前先放好：記下 `/tools/` 底下回失敗的請求與它的說明
_WATCH = r"""
window.__bad = [];
const note = (status, url, text) => {
  if (status < 400 || String(url).indexOf('/tools/') < 0) return;
  let d = ''; try { d = JSON.parse(text).detail; } catch (_) {}
  window.__bad.push({status, url: String(url), detail: typeof d === 'string' ? d : ''});
};
const f0 = window.fetch;
window.fetch = async (...a) => {
  const r = await f0(...a);
  if (!r.ok) { const c = r.clone(); note(c.status, c.url, await c.text()); }
  return r;
};
const s0 = XMLHttpRequest.prototype.send;
XMLHttpRequest.prototype.send = function (...a) {
  this.addEventListener('load', () => {
    if (this.responseType === '' || this.responseType === 'text') note(this.status, this.responseURL, this.responseText);
    else if (this.status >= 400) window.__bad.push({status: this.status, url: this.responseURL, detail: ''});
  });
  return s0.apply(this, a);
};
"""

_PICK = r"""
(() => {
  const el = document.querySelector('input[type=file]');
  if (!el) return 'none';
  const acc = el.accept || '';
  const ext = (!acc || /pdf/.test(acc)) ? 'pdf' : (/image|png|jpg/.test(acc) ? 'png' : acc.split(',')[0].trim().replace('.', ''));
  const dt = new DataTransfer();
  dt.items.add(new File(['%PDF-1.7\nnot really a pdf'], 'broken.' + ext, {type: ext === 'pdf' ? 'application/pdf' : 'image/png'}));
  el.files = dt.files;
  el.dispatchEvent(new Event('change', {bubbles: true}));
  return ext;
})()
"""

_VISIBLE = r"""
(() => {
  const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT), o = [];
  while (w.nextNode()) {
    const e = w.currentNode.parentElement;
    if (e && !/^(SCRIPT|STYLE|TEMPLATE)$/.test(e.tagName) && e.checkVisibility({visibilityProperty: true})) o.push(w.currentNode.data);
  }
  return {bad: window.__bad, text: o.join('\n')};
})()
"""


@pytest.fixture(scope="module")
def seen():
    data = tempfile.mkdtemp(prefix="jtdt_test_broken_")
    env = {**os.environ, "JTDT_DATA_DIR": data, "JTDT_CSRF_DISABLE": "1"}
    port, cdp = _free_port(), _free_port()
    srv = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port),
                            "--log-level", "warning"], cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    br = subprocess.Popen([_browser(), "--headless=new", "--accept-lang=zh-TW", "--password-store=basic", "--no-sandbox", "--disable-gpu", profile_arg(),
                           f"--remote-debugging-port={cdp}", "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ws = None
    try:
        for _ in range(240):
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

        def send(method, **params):
            n[0] += 1
            i = n[0]
            ws.send(json.dumps({"id": i, "method": method, "params": params}))
            while True:
                m = json.loads(ws.recv(timeout=120))
                if m.get("id") == i:
                    return m

        def ev(expr):
            return send("Runtime.evaluate", expression=expr, returnByValue=True)["result"].get("result", {}).get("value")

        send("Page.enable")
        send("Page.addScriptToEvaluateOnNewDocument", source=_WATCH)
        from app.tool_registry import discover_tools
        out = {}
        for tool in sorted(t.metadata.id for t in discover_tools()):
            send("Page.navigate", url=f"http://127.0.0.1:{port}/tools/{tool}/")
            for _ in range(60):
                if ev(f"location.pathname.indexOf('/tools/{tool}') === 0 && document.readyState") == "complete":
                    break
                time.sleep(0.1)
            time.sleep(0.4)
            if ev(_PICK) in (None, "none"):
                continue
            got = None
            deadline = time.time() + 2.5                       # 選檔就上傳的，兩秒內一定送出去了
            while time.time() < deadline:
                got = ev(_VISIBLE)
                if got and got["bad"] and not _missing(got):
                    break
                time.sleep(0.15)
            out[tool] = got
        yield out
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        for p in (br, srv):
            p.terminate()
        for p in (br, srv):
            try:
                p.wait(timeout=8)
            except Exception:
                p.kill()


def _squash(s: str) -> str:
    return re.sub(r"\s+", "", s)


def _missing(got: dict) -> list[str]:
    """伺服器說了、但畫面上看不到的說明。沒有說明的失敗也算（使用者看不出原因）。"""
    text = _squash(got["text"])
    return [b["detail"] or f"{b['status']} {b['url']}" for b in got["bad"]
            if not b["detail"] or _squash(b["detail"])[:30] not in text]


def test_the_scan_really_reached_the_tools(seen):
    """判準要有牙齒：至少要有一批工具真的把壞檔送出去、而且被擋下來。"""
    hit = [t for t, g in seen.items() if g and g["bad"]]
    assert len(hit) >= 20, hit
    assert {"pdf-nup", "pdf-editor", "pdf-pages", "pdf-pageno"} <= set(hit), hit


def test_the_reason_is_on_the_screen(seen):
    bad = {t: _missing(g) for t, g in seen.items() if g and g["bad"] and _missing(g)}
    assert not bad, f"伺服器回了錯誤，但畫面上看不到原因：{bad}"


def test_no_library_message_reaches_the_user(seen):
    rx = re.compile(r"Failed to open|cannot open|cannot identify|FileDataError|Traceback|empty file|upload expired")
    bad = {t: rx.findall(g["text"]) for t, g in seen.items() if g and rx.search(g["text"])}
    assert not bad, bad
