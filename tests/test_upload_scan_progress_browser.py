"""上傳中顯示「正在掃描病毒碼 / 檢查文件規則」、完成後列出通過哪些檢查（v1.17.94）—— 真的瀏覽器。"""
from __future__ import annotations

import importlib.util
import json
import re
import socketserver
import threading
import time
import urllib.request

import pytest

from app.core import upload_scan as us
from tests.test_language_and_upload_scan_browser import _go, _tab
from tests.test_mcp_admin_browser import _browser, _open, live  # noqa: F401
from tests.test_upload_scan import _clamd_handler

pytestmark = pytest.mark.skipif(
    _browser() is None or importlib.util.find_spec("websockets") is None, reason="沒有 chromium / websockets")

RULES = importlib.util.find_spec("yara_x") is not None
HAN = re.compile(r"[㐀-鿿]")


@pytest.fixture(scope="module")
def slow_clamd():
    """每次掃描 1.5 秒的假 clamd，畫面才來得及看。"""
    base = _clamd_handler(us.eicar())

    class H(base):
        def _recv(self, n):
            if not getattr(self, "_slept", False):
                self._slept = True
                time.sleep(1.5)
            return super()._recv(n)

    class S(socketserver.ThreadingTCPServer):
        allow_reuse_address = daemon_threads = True
    srv = S(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"tcp://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def _settings(port, clamd, enabled=True, max_mb=1):
    body = {"av": {"enabled": enabled, "engine": "clamav", "clamd": clamd, "max_mb": max_mb, "timeout_s": 10},
            "rules": {"enabled": enabled and RULES, "extra_dir": ""}}
    urllib.request.urlopen(urllib.request.Request(
        f"http://127.0.0.1:{port}/admin/upload-scan/api/settings", method="PUT", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"}), timeout=60)


def _record(t):
    """把出現過的進度文字與小條都記下來。"""
    t.js("""window.__seen = []; setInterval(() => {
      document.querySelectorAll('.fu-progress:not([hidden]) .fu-progress-label, .jt-scan-chip:not([hidden]):not(.jt-scan-notice)')
        .forEach((e) => { const s = e.textContent.trim(); if (s && !window.__seen.includes(s)) window.__seen.push(s); }); }, 20), 1""")


def _file(name, size=2000):
    return f"new File(['x'.repeat({size})], '{name}', {{type: 'text/plain'}})"


ZONE = "document.querySelector('#wsUpload .fu-scan-results')"
NOTICE = "document.querySelector('.jt-scan-notice:not([hidden])')"


@pytest.mark.parametrize("locale", ["zh-Hant", "en", "ja", "th"])
def test_workspace_upload_shows_each_step_and_what_passed(live, slow_clamd, locale):  # noqa: F811
    port, cdp = live
    base = f"http://127.0.0.1:{port}"
    _settings(port, slow_clamd)
    with _open(cdp) as ws:
        t = _tab(ws, base, locale=locale)
        _go(t, base + "/workspace", "!!document.querySelector('#wsUpload .drop-zone')._jtFu")
        _record(t)
        t.js(f"document.querySelector('#wsUpload .drop-zone')._jtFu.loadFiles([{_file('scan-' + locale + '.txt')}]), 1")
        assert t.wait_for("window.__seen.some((s) => s.includes('ClamAV'))"), t.js("window.__seen")
        # 檔名與進度那一行不可以疊在一起
        gap = t.js("(() => { const q = (s) => document.querySelector('#wsUpload ' + s).getBoundingClientRect();"
                   " return q('.fu-progress').top - q('.drop-zone-filename').bottom; })()")
        assert gap >= 0, gap
        t.shot(f"scan_progress_{locale}", 1280)
        assert t.wait_for(f"!!{NOTICE} && {NOTICE}.textContent.includes('ClamAV')"), "完成後要列出通過的檢查"
        text = t.js(NOTICE + ".innerText")
        assert f"scan-{locale}.txt" in text, "要看得出是哪個檔案的結果"
        assert not t.js(f"({ZONE} || {{}}).textContent || ''"), "上傳框已經清空，不可以還列著結果"
        assert t.js(NOTICE + ".querySelectorAll('.jt-scan-result.ok svg path').length") and "✓" not in text
        assert not t.js(NOTICE + ".querySelectorAll('.jt-scan-result.warn').length") and (("YARA-X" in text) == RULES), text
        if locale in ("en", "th"):
            assert not HAN.search(text + "".join(t.js("window.__seen"))), text
            busy = t.js("document.querySelector('#wsUpload .drop-zone').dataset.busyText")
            assert not HAN.search(busy), busy
        t.shot(f"scan_result_{locale}", 1280)
        assert not t.errs, t.errs


def test_workspace_several_files_are_named_together(live, slow_clamd):  # noqa: F811
    port, cdp = live
    base = f"http://127.0.0.1:{port}"
    _settings(port, slow_clamd)
    with _open(cdp) as ws:
        t = _tab(ws, base, locale="zh-Hant")
        _go(t, base + "/workspace", "!!document.querySelector('#wsUpload .drop-zone')._jtFu")
        t.js(f"document.querySelector('#wsUpload .drop-zone')._jtFu.loadFiles([{_file('m1.txt')}, {_file('m2.txt')},"
             f" {_file('m3.txt', 1_500_000)}]), 1")
        assert t.wait_for(f"!!{NOTICE} && {NOTICE}.textContent.includes('m3.txt')")
        text = t.js(NOTICE + ".innerText")
        assert "2 個檔案：m1.txt、m2.txt" in text, text
        assert "沒有經過完整的病毒碼掃描" in text.split("m3.txt", 1)[1], text
        assert not t.js(f"({ZONE} || {{}}).textContent || ''")
        t.shot("scan_notice_many", 1280)
        assert not t.errs, t.errs


def test_result_stays_under_the_name_while_the_box_keeps_the_file(live, slow_clamd):  # noqa: F811
    """挑檔就上傳、檔名留在框裡的工具：結果列在檔名下面，不另外跳；清空時一起清掉。"""
    port, cdp = live
    base = f"http://127.0.0.1:{port}"
    _settings(port, slow_clamd)
    fu = "document.querySelector('#wsUpload .drop-zone')._jtFu"
    with _open(cdp) as ws:
        t = _tab(ws, base, locale="zh-Hant")
        _go(t, base + "/workspace", f"!!{fu}")
        t.js(f"{fu}.onFile = async (fs) => {{ const fd = new FormData(); fd.append('ops', '[]'); fd.append('file', fs[0]);"
             f" await {fu}.upload('/tools/text-list/upload', fd); }}; {fu}.loadFiles([{_file('keep.txt')}]), 1")
        assert t.wait_for(f"!!{ZONE} && {ZONE}.textContent.includes('病毒碼掃描通過')")
        time.sleep(1.2)
        assert t.js(f"!!{NOTICE}") is False
        t.shot("scan_result_in_box", 1280)
        t.js(f"{fu}.reset(), 1")
        assert t.js(ZONE + ".textContent") == ""
        assert t.js(f"!!{NOTICE}") is False


def test_several_files_in_one_request_count_and_a_skipped_one_is_not_passed(live, slow_clamd):  # noqa: F811
    port, cdp = live
    base = f"http://127.0.0.1:{port}"
    _settings(port, slow_clamd)
    with _open(cdp) as ws:
        t = _tab(ws, base, locale="zh-Hant")
        _go(t, base + "/", "!!window.jtUploadScan")
        _record(t)
        t.js("(() => { const fd = new FormData(); fd.append('ops', '[]');"
             f" fd.append('file', {_file('a.txt')}); fd.append('file', {_file('b.txt', 1_500_000)});"
             " fetch('/tools/text-list/upload', {method: 'POST', body: fd}).then((r) => { window.__st = r.status; }); return 1; })()")
        assert t.wait_for("window.__seen.includes('正在掃描病毒碼（ClamAV），第 1 / 2 個檔案…')"), t.js("window.__seen")
        assert t.wait_for("!!document.querySelector('.jt-scan-notice:not([hidden])')")
        text = t.js("document.querySelector('.jt-scan-notice').innerText")
        assert "沒有經過完整的病毒碼掃描" in text and "病毒碼掃描通過" not in text, text
        t.shot("scan_notice", 1280)


def test_page_without_the_upload_box_uses_the_bar_and_does_not_repeat(live, slow_clamd):  # noqa: F811
    port, cdp = live
    base = f"http://127.0.0.1:{port}"
    _settings(port, slow_clamd)
    with _open(cdp) as ws:
        t = _tab(ws, base, locale="zh-Hant")
        _go(t, base + "/", "!!window.jtUploadScan")
        _record(t)
        send = ("(() => { window.__done = 0; window.__f = window.__f || " + _file("a.txt") + "; const fd = new FormData();"
                " fd.append('ops', '[]'); fd.append('file', window.__f); fetch('/tools/text-list/upload', {method: 'POST', body: fd})"
                ".then(() => { window.__done = 1; }); return 1; })()")
        t.js(send)
        assert t.wait_for("window.__seen.includes('正在掃描病毒碼（ClamAV）…')"), t.js("window.__seen")
        assert t.wait_for("!!document.querySelector('.jt-scan-notice:not([hidden])')")
        assert "病毒碼掃描通過（ClamAV）" in t.js("document.querySelector('.jt-scan-notice').innerText")
        assert t.js("document.querySelector('.jt-scan-chip:not(.jt-scan-notice)').hidden") is True
        t.js("document.querySelector('.jt-scan-notice').hidden = true, 1")
        t.js(send)                                       # 同一個檔案再送一次（預覽、套用）：不重複跳結果
        assert t.wait_for("window.__done === 1")
        time.sleep(1.2)
        assert t.js("document.querySelector('.jt-scan-notice').hidden") is True


def test_blocked_file_never_says_passed(live, slow_clamd):  # noqa: F811
    port, cdp = live
    base = f"http://127.0.0.1:{port}"
    _settings(port, slow_clamd)
    parts = json.dumps([us.eicar().decode()[:30], us.eicar().decode()[30:]])
    with _open(cdp) as ws:
        t = _tab(ws, base, locale="zh-Hant")
        _go(t, base + "/", "!!window.jtUploadScan")
        t.js("(() => { const fd = new FormData(); fd.append('ops', '[]');"
             f" fd.append('file', new File({parts}, 'bad.txt', {{type: 'text/plain'}}));"
             " fetch('/tools/text-list/upload', {method: 'POST', body: fd}).then((r) => { window.__st = r.status; }); return 1; })()")
        assert t.wait_for("window.__st === 400")
        time.sleep(1.2)
        assert t.js("!!document.querySelector('.jt-scan-notice:not([hidden])')") is False


def test_nothing_is_loaded_when_checks_are_off(live, slow_clamd):  # noqa: F811
    port, cdp = live
    base = f"http://127.0.0.1:{port}"
    _settings(port, slow_clamd, enabled=False)
    with _open(cdp) as ws:
        t = _tab(ws, base, locale="zh-Hant")
        _go(t, base + "/workspace")
        assert t.js("typeof window.jtUploadScan") == "undefined"
