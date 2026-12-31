"""工作區檔案分享（v1.17.70）：真瀏覽器走一次分享與開啟。

* 擁有者在「我的工作區」按「分享」→ 搜尋對象 → 點「加入」→ 儲存：出現分享連結、卡片標上分享人數
* 被分享的人在「與我共用」看到那個檔案 → 開啟 → 分享連結頁真的畫出頁面（圖片載入、不是破圖）、
  沒給下載時看不到「下載」、有「只開放檢視」的說明
* 共編（第二期）：辦公文件的分享對話框有「可編輯」；勾了之後對方在「與我共用」看到「一起編輯」，
  點進辦公文件編輯器標出是誰分享的檔、按鈕可以按（網頁 Office 伺服器是假的，不實際開編輯畫面）
* 版本歷史（第三期）：有舊版本的檔案卡片有「版本」按鈕，對話框列出版本、還原後多一個「還原前」的版本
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
import io, json, zipfile
import fitz
from app.core import auth_settings, auth_db, audit_db, office_editor, permissions, sessions, user_manager, workspace, workspace_share
auth_db.init(); audit_db.init()
pw = "TestAdmin1234"
auth_settings.enable_local_with_admin(admin_username="jtdt-admin", admin_display_name="admin",
    admin_password=pw, admin_password_confirm=pw, actor_ip="127.0.0.1")
workspace.save_settings({"enabled": True, "retention_hours": 24})
workspace_share.save({"enabled": True, "max_days": 30})
a = user_manager.create_local("wsb-alice", "Alice", "UserPass1234")
b = user_manager.create_local("wsb-bob", "Bob Example", "UserPass1234")
doc = fitz.open()
for i in range(2):
    doc.new_page().insert_text((72, 72), f"shared page {i + 1}", fontsize=28)
workspace.save_bytes_for_key(f"u{a}", doc.tobytes(), "季報.pdf", user_label="wsb-alice@local")
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w") as z:
    z.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
               '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.'
               'wordprocessingml.document.main+xml"/></Types>')
    z.writestr("word/document.xml", "<w:document><w:body><w:p><w:r><w:t>x</w:t></w:r></w:p></w:body></w:document>")
docx = workspace.save_bytes_for_key(f"u{a}", buf.getvalue(), "合約.docx", user_label="wsb-alice@local")
from app.core import file_versions
file_versions.snapshot(f"u{a}", docx["file_id"], by="wsb-alice@local", force=True)
office_editor.save({"enabled": True, "servers": [{"name": "COOL", "kind": "cool", "url": "https://office.example.com",
                                                  "allowed_ips": ["192.0.2.0/24"]}], "wopi_base": "https://doc.example.com"})
for u in (a, b):
    permissions.grant_tool("user", str(u), "office-editor")
ta, _ = sessions.issue(a, remember=False, ip="127.0.0.1", ua="pytest")
tb, _ = sessions.issue(b, remember=False, ip="127.0.0.1", ua="pytest")
print(json.dumps({"alice": ta, "bob": tb, "cookie": sessions.COOKIE_NAME}))
"""

_ERRS = ("window.__errs = []; window.addEventListener('error', e => window.__errs.push(String(e.message)));"
         "window.addEventListener('unhandledrejection', e => window.__errs.push('rej:' + String(e.reason)));")


@pytest.fixture(scope="module")
def site():
    data = tempfile.mkdtemp(prefix="wsshare-")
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


def _state(ev):
    """等不到的時候把畫面狀態帶出來（CI 只印一行摘要，沒有這個看不出卡在哪一步）。"""
    try:
        return str(ev("JSON.stringify({u: location.pathname + location.hash, dlg: !document.getElementById('wssDlg')?.hidden,"
                      " pick: document.querySelectorAll('#wssPick button').length, cnt: document.getElementById('wssCount')?.textContent,"
                      " tags: [...document.querySelectorAll('.ws-card .ws-shared-tag')].map(t => t.textContent.trim()),"
                      " n: document.getElementById('wsSharedN')?.textContent, rows: document.querySelectorAll('#wsSharedBody tr').length,"
                      " pages: document.querySelectorAll('img.sh-page').length, errs: window.__errs})"))[:600]
    except Exception as e:  # noqa: BLE001
        return f"(讀不到畫面狀態：{e})"


def _card_btn(name):
    return ("[...document.querySelectorAll('.ws-card')].find(c => c.querySelector('.ws-name').textContent === "
            + json.dumps(name) + ").querySelector('[data-act=share]')")


def test_owner_shares_and_recipient_opens(site):
    port, send, login = site
    ev, wait, shot = _tools(send)

    # ---- 擁有者：分享
    login("alice")
    send("Page.navigate", {"url": f"http://127.0.0.1:{port}/workspace"})
    assert wait("document.querySelectorAll('.ws-card [data-act=share]').length === 2"), \
        ev("JSON.stringify({tabs: document.getElementById('wsTabs') && document.getElementById('wsTabs').hidden, errs: window.__errs})")
    assert ev("!document.getElementById('wsTabs').hidden")
    # 卡片按鈕排成格線（v1.17.71，使用者：按鈕要排整齊）：每張卡片的按鈕左緣只落在三個位置、同一欄寬度一樣
    cols = json.loads(ev("JSON.stringify([...document.querySelectorAll('.ws-card')].map(c => "
                         "[...c.querySelectorAll('.ws-actions > *')].map(b => { const r = b.getBoundingClientRect(),"
                         " p = c.getBoundingClientRect(); return [Math.round(r.left - p.left), Math.round(r.width)]; })))"))
    lefts = {x for card in cols for x, _w in card}
    widths = {w for card in cols for _x, w in card}
    assert len(lefts) == 3 and len(widths) == 1, cols
    _click(send, ev, _card_btn("季報.pdf"))
    assert wait("!document.getElementById('wssDlg').hidden"), "分享對話框沒打開：" + _state(ev)
    assert ev("document.getElementById('wssFile').textContent") == "季報.pdf"
    assert ev("document.getElementById('wssLinkRow').hidden"), "還沒分享不顯示連結"
    ev("document.getElementById('wssSearch').value = 'bob'; document.getElementById('wssSearch').dispatchEvent(new Event('input'))")
    assert wait("document.querySelectorAll('#wssPick button').length === 1"), "搜尋 bob 沒有結果：" + _state(ev)
    shot("ws-share-dialog-search")
    _click(send, ev, "document.querySelector('#wssPick button')")
    assert wait("document.getElementById('wssCount').textContent === '1'"), "點了搜尋結果沒加進分享對象：" + _state(ev)
    _click(send, ev, "document.getElementById('wssSave')")
    assert wait("!document.getElementById('wssLinkRow').hidden", 15), ev("JSON.stringify(window.__errs)")
    link = ev("document.getElementById('wssLink').value")
    assert "/workspace/shared/" in link
    shot("ws-share-dialog-saved")
    _click(send, ev, "document.getElementById('wssCancel')")
    assert wait("document.querySelectorAll('.ws-card .ws-shared-tag').length === 1 && document.querySelector('.ws-card .ws-shared-tag').textContent.trim() === '1'"), "卡片沒標出分享人數 1：" + _state(ev)
    # 保留期限旁說明分享中的例外；有分享的卡片寫出分享到什麼時候、預計什麼時候清除（v1.17.71）
    assert "分享中的檔案不受此限，分享結束後再保留 1 天" in ev("document.getElementById('ws-retention').textContent")
    until = ev("[...document.querySelectorAll('.ws-card')].map(c => (c.querySelector('.ws-share-until') || {}).textContent || '')")
    assert sum(1 for t in until if t) == 1 and "分享到 " in "".join(until) and "清除" in "".join(until), until
    shot("ws-cards-shared")
    assert ev("window.__errs") == []

    # ---- 擁有者自己打開複製的連結確認（issue #68，原本是 404）
    send("Page.navigate", {"url": link})
    assert wait("location.pathname.startsWith('/workspace/shared/') && document.querySelectorAll('img.sh-page').length === 2", 30), "擁有者打不開自己的分享連結：" + _state(ev)
    assert wait("[...document.querySelectorAll('img.sh-page')].every(i => i.complete && i.naturalWidth > 100)", 20)
    assert ev("!!document.getElementById('shMine') && document.getElementById('shViewOnly').hidden && !document.getElementById('shDownload').hidden")
    shot("ws-shared-page-owner")
    assert ev("window.__errs") == []

    # ---- 被分享的人：與我共用 → 開啟
    login("bob")
    send("Page.navigate", {"url": f"http://127.0.0.1:{port}/workspace"})
    assert wait("document.getElementById('wsSharedN') && document.getElementById('wsSharedN').textContent === '1'"), "bob 的「與我共用」數字不是 1：" + _state(ev)
    _click(send, ev, "document.querySelector('.ws-tab[data-tab=shared]')")
    assert wait("!document.getElementById('wsShared').hidden && document.querySelectorAll('#wsSharedBody tr').length === 1"), "「與我共用」分頁沒列出那一個檔：" + _state(ev)
    assert ev("document.querySelector('#wsSharedBody tr').textContent.includes('季報.pdf')")
    shot("ws-shared-with-me")
    # CI 滿載時那一下偶爾點空（頁面還在排版，座標落在別處；2026-12-14、12-19 CI 各紅一次，
    # 狀態都是還停在 /workspace#shared）→ 沒換頁就再點，最多三次
    for _ in range(3):
        _click(send, ev, "document.querySelector('#wsSharedBody a')")
        if wait("location.pathname.startsWith('/workspace/shared/')", 15):
            break
    assert wait("location.pathname.startsWith('/workspace/shared/') && document.querySelectorAll('img.sh-page').length === 2", 30), "分享連結頁沒畫出兩頁：" + _state(ev)
    assert wait("[...document.querySelectorAll('img.sh-page')].every(i => i.complete && i.naturalWidth > 100)", 20), "頁面圖片要真的載入"
    assert ev("document.getElementById('shName').textContent") == "季報.pdf"
    assert ev("document.getElementById('shDownload').hidden"), "沒給下載不顯示下載"
    assert ev("!document.getElementById('shViewOnly').hidden")
    shot("ws-shared-page")
    assert ev("window.__errs") == []


def test_co_editing_an_office_file(site):
    port, send, login = site
    ev, wait, shot = _tools(send)
    login("alice")
    send("Page.navigate", {"url": f"http://127.0.0.1:{port}/workspace"})
    assert wait("document.querySelectorAll('.ws-card [data-act=share]').length === 2")
    _click(send, ev, _card_btn("合約.docx"))
    assert wait("!document.getElementById('wssDlg').hidden && document.getElementById('wssFile').textContent === '合約.docx'")
    assert ev("!document.getElementById('wssCoeditHint').hidden"), "辦公文件要有可編輯的說明"
    ev("document.getElementById('wssSearch').value = 'bob'; document.getElementById('wssSearch').dispatchEvent(new Event('input'))")
    assert wait("document.querySelectorAll('#wssPick button').length === 1")
    _click(send, ev, "document.querySelector('#wssPick button')")
    assert wait("document.querySelectorAll('#wssMembers li label').length === 2")
    labels = ev("[...document.querySelectorAll('#wssMembers li label')].filter(l => !l.hidden).map(l => l.textContent.trim())")
    assert labels == ["可編輯", "可下載"], labels
    _click(send, ev, "[...document.querySelectorAll('#wssMembers li label')].find(l => l.textContent.includes('可編輯')).querySelector('input')")
    assert ev("[...document.querySelectorAll('#wssMembers li label')].find(l => l.textContent.includes('可編輯')).querySelector('input').checked")
    shot("ws-coedit-dialog")
    _click(send, ev, "document.getElementById('wssSave')")
    assert wait("!document.getElementById('wssLinkRow').hidden", 15), ev("JSON.stringify(window.__errs)")
    # PDF 的對話框不給「可編輯」
    _click(send, ev, "document.getElementById('wssCancel')")
    _click(send, ev, _card_btn("季報.pdf"))
    assert wait("!document.getElementById('wssDlg').hidden && document.getElementById('wssFile').textContent === '季報.pdf'")
    assert ev("document.getElementById('wssCoeditHint').hidden")
    assert ev("[...document.querySelectorAll('#wssMembers li label')].filter(l => !l.hidden).map(l => l.textContent.trim())") == ["可下載"]
    _click(send, ev, "document.getElementById('wssCancel')")

    login("bob")
    send("Page.navigate", {"url": "about:blank"})          # 換人：整頁重新載入（不然只是 # 改變）
    send("Page.navigate", {"url": f"http://127.0.0.1:{port}/workspace#shared"})
    assert wait("document.getElementById('wsShared')?.hidden === false && document.querySelectorAll('#wsSharedBody a.wss-coedit').length === 1"), \
        ev("JSON.stringify({u: location.href, s: document.readyState, h: !!document.getElementById('wsShared') && document.getElementById('wsShared').hidden, e: window.__errs})")
    shot("ws-coedit-shared-with-me")
    # 同上面那一下：滿載時偶爾點空（2026-12-20 完整測試紅一次）→ 沒換頁就再點，最多三次
    for _ in range(3):
        _click(send, ev, "document.querySelector('#wsSharedBody a.wss-coedit')")
        if wait("location.pathname.startsWith('/tools/office-editor')", 15):
            break
    assert wait("location.pathname.startsWith('/tools/office-editor') && document.getElementById('oePick')?.hidden === false", 30), \
        "沒進到編輯器：" + _state(ev)
    assert ev("document.getElementById('oeFileName').textContent") == "合約.docx"
    assert ev("!document.getElementById('oeSharedNote').hidden && document.getElementById('oeSharedText').textContent.includes('Alice')")
    assert ev("!document.getElementById('oeEdit').disabled")
    assert ev("document.getElementById('oeOwnNote').hidden"), "「要留原檔請先複製一份」只對自己的檔"
    shot("ws-coedit-editor-page")
    assert ev("window.__errs") == []


def test_version_history_dialog_and_restore(site):
    port, send, login = site
    ev, wait, shot = _tools(send)
    login("alice")
    send("Page.navigate", {"url": "about:blank"})
    send("Page.navigate", {"url": f"http://127.0.0.1:{port}/workspace"})
    btn = ("[...document.querySelectorAll('.ws-card')].find(c => c.querySelector('.ws-name').textContent === '合約.docx')"
           "?.querySelector('[data-act=versions]')")
    assert wait(f"!!({btn})"), "有舊版本的檔案要有「版本」按鈕"
    assert ev(f"({btn}).textContent.trim()") == "版本 1", "版本按鈕要有文字，不是只有圖示（使用者 2026-12-13）"
    assert ev("[...document.querySelectorAll('.ws-card')].find(c => c.querySelector('.ws-name').textContent === '季報.pdf')"
              ".querySelector('[data-act=versions]') === null")
    _click(send, ev, btn)
    assert wait("!document.getElementById('wsvDlg').hidden && document.querySelectorAll('#wsvBody tr').length === 1")
    assert ev("document.getElementById('wsvRule').textContent").startswith("用辦公文件編輯器存檔時")
    shot("ws-version-dialog")
    _click(send, ev, "document.querySelector('#wsvBody tr .btn-primary')")
    assert wait("!!document.querySelector('.modal-ok')")
    _click(send, ev, "document.querySelector('.modal-ok')")
    assert wait("document.querySelectorAll('#wsvBody tr').length === 2", 15), ev("JSON.stringify(window.__errs)")
    assert ev("document.querySelector('#wsvBody tr td:nth-child(2)').textContent") == "還原前"
    assert ev("window.__errs") == []


def test_share_from_the_office_editor(site):
    """辦公文件編輯器選好自己的檔案之後也能分享（使用者 2026-12-13）；分享進來的檔不出現分享鈕。"""
    port, send, login = site
    ev, wait, shot = _tools(send)
    login("alice")
    send("Page.navigate", {"url": "about:blank"})
    send("Page.navigate", {"url": f"http://127.0.0.1:{port}/workspace"})
    assert wait("document.querySelectorAll('.ws-card').length === 2")
    fid = ev("[...document.querySelectorAll('.ws-card')].find(c => c.querySelector('.ws-name').textContent === '合約.docx').dataset.id")
    send("Page.navigate", {"url": f"http://127.0.0.1:{port}/tools/office-editor/?from_ws={fid}"})
    assert wait("document.getElementById('oePick')?.hidden === false && document.getElementById('oeShare')?.hidden === false"), \
        ev("JSON.stringify({pick: document.getElementById('oePick')?.hidden, share: document.getElementById('oeShare')?.hidden, errs: window.__errs})")
    assert ev("document.getElementById('oeShareState').textContent").startswith("已分享給 1"), "前面那支已經分享給 Bob"
    shot("oe-share-button")
    _click(send, ev, "document.getElementById('oeShare')")
    assert wait("!document.getElementById('wssDlg').hidden && document.getElementById('wssFile').textContent === '合約.docx'")
    assert wait("document.querySelectorAll('#wssMembers li').length === 1")
    assert ev("!document.getElementById('wssCoeditHint').hidden")
    shot("oe-share-dialog")
    _click(send, ev, "document.getElementById('wssCancel')")
    # 分享進來的檔（Bob）：不給分享
    login("bob")
    send("Page.navigate", {"url": "about:blank"})
    send("Page.navigate", {"url": f"http://127.0.0.1:{port}/workspace#shared"})
    assert wait("document.querySelectorAll('#wsSharedBody a.wss-coedit').length === 1")
    href = ev("document.querySelector('#wsSharedBody a.wss-coedit').getAttribute('href')")
    send("Page.navigate", {"url": f"http://127.0.0.1:{port}{href}"})
    assert wait("document.getElementById('oePick')?.hidden === false && document.getElementById('oeFileName').textContent === '合約.docx'")
    assert ev("document.getElementById('oeShare').hidden"), "別人分享進來的檔不能再分享出去"
    assert ev("window.__errs") == []


def test_send_a_workspace_file_to_a_tool(site):
    """「交給工具」（使用者 2026-12-13）：列出能用、收得了這個格式的工具，選了就帶著檔案打開那個工具頁。"""
    port, send, login = site
    ev, wait, shot = _tools(send)
    login("alice")
    send("Page.navigate", {"url": "about:blank"})
    send("Page.navigate", {"url": f"http://127.0.0.1:{port}/workspace"})
    pdf = ("[...document.querySelectorAll('.ws-card')].find(c => c.querySelector('.ws-name').textContent === '季報.pdf')"
           "?.querySelector('[data-act=handoff]')")
    assert wait(f"!!({pdf})")
    _click(send, ev, pdf)
    assert wait("!document.getElementById('wshDlg').hidden && document.querySelectorAll('#wshList .wsh-item').length > 3")
    tools = ev("[...document.querySelectorAll('#wshList .wsh-item')].map(b => b.dataset.tool)")
    assert "pdf-compress" in tools and "office-editor" not in tools and "doc-translate" not in tools, tools
    assert ev("document.querySelectorAll('#wshList .wsh-item .jt-tile svg').length") == len(tools), "每一項都有工具圖示"
    shot("ws-handoff-dialog")
    _click(send, ev, "document.querySelector('#wshList .wsh-item[data-tool=pdf-compress]')")
    assert wait("location.pathname === '/tools/pdf-compress/' && !location.search.includes('from_ws')", 20), \
        ev("location.href")
    assert wait("document.body.innerText.includes('季報.pdf')", 20), "檔案帶過去、工具頁收到了"
    # 辦公文件：辦公文件編輯器設定好了就列出來
    send("Page.navigate", {"url": f"http://127.0.0.1:{port}/workspace"})
    docx = ("[...document.querySelectorAll('.ws-card')].find(c => c.querySelector('.ws-name').textContent === '合約.docx')"
            "?.querySelector('[data-act=handoff]')")
    assert wait(f"!!({docx})")
    _click(send, ev, docx)
    assert wait("document.querySelectorAll('#wshList .wsh-item').length > 0")
    tools = ev("[...document.querySelectorAll('#wshList .wsh-item')].map(b => b.dataset.tool)")
    assert "office-editor" in tools and "office-to-pdf" in tools and "pdf-compress" not in tools, tools
    assert ev("window.__errs") == []


def test_batch_handoff_to_a_custom_upload_tool(site):
    """v1.17.71（使用者 2026-12-14）：選圖片時「圖片轉 PDF」要在清單上（它自己寫上傳框，原本收不到 `?from_ws=`）；
    一次勾好幾個檔有「批次交給工具」，只列收多個檔的工具，選了就一起帶過去。"""
    port, send, login = site
    ev, wait, shot = _tools(send)
    login("bob")
    send("Page.navigate", {"url": "about:blank"})
    send("Page.navigate", {"url": f"http://127.0.0.1:{port}/workspace"})
    assert wait("document.readyState === 'complete' && !!document.getElementById('ws-handoff-selected')")
    made = ev("""(async () => {
        for (const [name, color] of [['紅.png', '#d33'], ['藍.png', '#33d']]) {
          const cv = document.createElement('canvas'); cv.width = 40; cv.height = 30;
          const g = cv.getContext('2d'); g.fillStyle = color; g.fillRect(0, 0, 40, 30);
          const blob = await new Promise(r => cv.toBlob(r, 'image/png'));
          const fd = new FormData(); fd.append('file', new File([blob], name, {type: 'image/png'})); fd.append('name', name);
          const r = await fetch('/workspace/save', {method: 'POST', body: fd});
          if (!r.ok) return 'save ' + r.status;
        }
        return 'ok';
    })()""")
    assert made == "ok", made
    send("Page.navigate", {"url": f"http://127.0.0.1:{port}/workspace"})
    assert wait("document.querySelectorAll('.ws-card .ws-check').length === 2")
    # 單選一張：選單上有圖片轉 PDF
    _click(send, ev, "document.querySelector('.ws-card [data-act=handoff]')")
    assert wait("document.querySelectorAll('#wshList .wsh-item').length > 0")
    assert "image-to-pdf" in ev("[...document.querySelectorAll('#wshList .wsh-item')].map(b => b.dataset.tool)")
    _click(send, ev, "document.getElementById('wshClose')")
    # 兩張都勾：批次交給工具
    assert ev("document.getElementById('ws-handoff-selected').disabled")
    _click(send, ev, "document.getElementById('ws-select-all')")
    assert wait("!document.getElementById('ws-handoff-selected').disabled "
                "&& document.getElementById('ws-sel-count2').textContent === '2'")
    _click(send, ev, "document.getElementById('ws-handoff-selected')")
    assert wait("!document.getElementById('wshDlg').hidden && document.querySelectorAll('#wshList .wsh-item').length > 0")
    tools = ev("[...document.querySelectorAll('#wshList .wsh-item')].map(b => b.dataset.tool)")
    assert "image-to-pdf" in tools and "scan-merge" in tools, tools
    assert "pdf-ocr" not in tools, "只收一個檔的工具不列在批次選單"
    shot("ws-handoff-batch")
    _click(send, ev, "document.querySelector('#wshList .wsh-item[data-tool=image-to-pdf]')")
    assert wait("location.pathname === '/tools/image-to-pdf/' && !location.search.includes('from_ws')", 20), ev("location.href")
    assert wait("typeof pages !== 'undefined' && pages.length === 2 && pages.every(p => !p.uploading)", 30), \
        ev("JSON.stringify({n: typeof pages !== 'undefined' && pages.length, errs: window.__errs})")
    names = ev("pages.map(p => p.filename).sort()")
    assert names == sorted(["紅.png", "藍.png"]), names
    # 編號不是 32 位十六進位就不送請求（CodeQL #239：網址帶進來的值不可以改寫請求路徑）
    bad = ev("window.workspaceFileAsFile('../../admin/x').then(() => 'fetched', e => 'rejected')")
    assert bad == "rejected", bad
    assert ev("window.__errs") == []
