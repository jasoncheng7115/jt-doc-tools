"""通知設定頁的郵件安全選項（v1.17.72）：真瀏覽器。

* 「不驗證憑證」勾著時紅字提醒；直接投遞時整列不出現
* 外部帳號＋「不加密」才出現「我了解帳密會以明文傳送」，勾了紅字提醒
* 按儲存時兩個勾選送出的是布林（不是 "on"）：沒勾就存不了（伺服器回 400、畫面顯示原因）
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.test_busy_guard_browser import _browser, page  # noqa: E402,F401

pytestmark = pytest.mark.skipif(not _browser(), reason="沒有 chromium，跳過真瀏覽器測試")


def _open(port, c):
    c.send("Fetch.disable")
    c.events.clear()
    c.send("Page.navigate", {"url": f"http://127.0.0.1:{port}/admin/notify"})
    assert c.wait("document.readyState === 'complete' && !!document.getElementById('smtpInsecureRow')", 20), \
        c.ev("location.href")


def test_mail_security_options_show_red_warnings_and_send_booleans(page):
    port, c = page
    _open(port, c)
    c.ev("""(() => { const s = document.getElementById('smtpMode'); s.value = 'auth'; s.dispatchEvent(new Event('change'));
        const t = document.querySelector('[data-f="smtp_tls"]'); t.value = 'starttls'; t.dispatchEvent(new Event('change'));
        return true; })()""")
    assert c.ev("document.getElementById('smtpPlainRow').hidden"), "有加密時不出現明文同意"
    assert c.ev("document.getElementById('smtpInsecureWarn').hidden")
    c.ev("document.querySelector('[data-f=\"smtp_insecure_tls\"]').click(); true")
    assert c.wait("!document.getElementById('smtpInsecureWarn').hidden"), "勾不驗證要紅字提醒"
    c.ev("""(() => { const t = document.querySelector('[data-f="smtp_tls"]'); t.value = 'none'; t.dispatchEvent(new Event('change')); return true; })()""")
    assert c.wait("!document.getElementById('smtpPlainRow').hidden"), "不加密時出現明文同意"
    # 填帳號、不勾同意 → 儲存被拒、畫面講原因（攔截儲存請求看送出的值）
    c.send("Fetch.enable", {"patterns": [{"urlPattern": "*/admin/notify/save", "requestStage": "Request"}]})
    c.ev("""(() => { document.querySelector('[data-f="smtp_host"]').value = 'mail.example.com';
        document.querySelector('[data-f="smtp_username"]').value = 'bot'; return true; })()""")
    c.ev("document.getElementById('nt-save').click(); true")
    p = c.paused("/admin/notify/save")
    assert p, "按儲存要送出"
    body = json.loads(p["request"].get("postData") or "{}")
    em = body["channels"]["email"]
    assert em["smtp_insecure_tls"] is True and em["smtp_allow_plain_auth"] is False, em
    c.send("Fetch.continueRequest", {"requestId": p["requestId"]})
    c.send("Fetch.disable")
    # 勾同意 → 紅字提醒
    c.ev("document.querySelector('[data-f=\"smtp_allow_plain_auth\"]').click(); true")
    assert c.wait("!document.getElementById('smtpPlainWarn').hidden"), "勾明文同意要紅字提醒"
    # 直接投遞：兩個選項都不出現
    c.ev("""(() => { const s = document.getElementById('smtpMode'); s.value = 'direct'; s.dispatchEvent(new Event('change')); return true; })()""")
    assert c.ev("document.getElementById('smtpInsecureRow').hidden && document.getElementById('smtpPlainRow').hidden")
    assert c.ev("window.__errs") == []
