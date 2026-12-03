"""用印申請通知的案件連結（v1.17.60；2026-12-03 使用者：通知要能點進去審核，沒登入先導登入）。

* 用 `?case=`（登入頁轉回來保留查詢字串；`#case=` 會丟掉）。
* 站台網址優先；沒填就用觸發通知那個人連進來的網址；都沒有就不放連結（不猜 localhost）。
* 編號形狀不對不組連結。
"""
from __future__ import annotations

from app.core import job_manager, notify_settings, seal_notify


def test_site_url_wins(monkeypatch):
    monkeypatch.setattr(notify_settings, "get", lambda: {"site_url": "https://doc.example.com/"})
    job_manager.set_current_actor(None, "", "https://other.example.com")
    assert seal_notify._link("SR-1") == "https://doc.example.com/seal-request?case=SR-1"


def test_falls_back_to_the_actor_origin(monkeypatch):
    monkeypatch.setattr(notify_settings, "get", lambda: {"site_url": ""})
    job_manager.set_current_actor(None, "", "https://doc.example.com")
    assert seal_notify._link("abc123") == "https://doc.example.com/seal-request?case=abc123"
    job_manager.set_current_actor(None, "", "")
    assert seal_notify._link("abc123") == "", "沒有網址就不放連結"


def test_bad_case_id_gives_no_link(monkeypatch):
    monkeypatch.setattr(notify_settings, "get", lambda: {"site_url": "https://doc.example.com"})
    assert seal_notify._link("../x") == ""
    assert seal_notify._link("") == ""


def test_page_reads_the_query_string():
    from pathlib import Path
    s = (Path(__file__).resolve().parents[1] / "app/web/templates/seal_request.html").read_text(encoding="utf-8")
    assert "qs.get('case')" in s and "qs.get('req')" in s, "頁面要認得通知連結的 ?case= / ?req="


def _capture(monkeypatch, mod):
    sent = {}

    class _T:
        def __init__(self, target, args, **kw):
            sent["args"] = args

        def start(self):
            pass
    monkeypatch.setattr(mod.threading, "Thread", _T)
    return sent


def test_seal_email_is_a_card_with_a_button(monkeypatch):
    """Email 是跟作業通知同一張卡片，有「開啟案件」按鈕；主旨（申請人寫的）有跳脫。"""
    monkeypatch.setattr(notify_settings, "get", lambda: {"site_url": "https://doc.example.com"})
    sent = _capture(monkeypatch, seal_notify)
    seal_notify.notify("review", {"id": "c1", "number": "SR-2026-001", "subject": "<b onmouseover=x>粗</b>合約",
                                  "flow_name": "一般用印", "applicant_label": "王小明"}, [5])
    _ids, _subject, text, html, images = sent["args"]
    assert "開啟案件：https://doc.example.com/seal-request?case=c1" in text
    assert 'href="https://doc.example.com/seal-request?case=c1"' in html and "開啟案件</a>" in html
    assert "<b onmouseover" not in html and "&lt;b onmouseover=x&gt;" in html
    assert "待你審核" in html and "SR-2026-001" in html
    assert set(images) <= {seal_notify.LOGO_CID, seal_notify.ICON_CID}


def test_ai_stamp_email_has_button_and_no_filename(monkeypatch):
    import json
    from app.core import ai_stamp
    monkeypatch.setattr(notify_settings, "get", lambda: {"site_url": ""})
    sent = _capture(monkeypatch, ai_stamp)
    ai_stamp._notify(1, {"id": "e" * 32, "assets": json.dumps([{"name": "公司大章"}]), "token_label": "mcp",
                         "created_at": 1795000000, "filename": "不可以出現.pdf"}, "https://doc.example.com")
    _ids, _subject, text, html, _images = sent["args"]
    assert "前往確認</a>" in html and "/seal-request?req=" + "e" * 32 in html
    assert "不可以出現" not in html and "不可以出現" not in text, "AI 決定的檔名不放進通知"
    assert "公司大章" in html and "待你確認" in html


def test_no_link_means_no_button_but_a_hint(monkeypatch):
    monkeypatch.setattr(notify_settings, "get", lambda: {"site_url": ""})
    job_manager.set_current_actor(None, "", "")
    sent = _capture(monkeypatch, seal_notify)
    seal_notify.notify("done", {"id": "c2", "number": "SR-2", "subject": "s"}, [5])
    html = sent["args"][3]
    assert "開啟案件</a>" not in html and "側欄的「用印申請」" in html
