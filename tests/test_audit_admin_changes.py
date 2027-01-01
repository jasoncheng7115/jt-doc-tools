"""稽核缺口第二批（v1.17.88）：管理區的每一種變更、工作區刪除改名、上傳過大、作業失敗、服務啟停。

管理區有一百多個會改東西的端點，逐一接稽核一定會漏。判準改成反過來：
處理期間一筆事件都沒寫的就補一筆，之後新加的設定頁不用另外接。
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

import app.main as app_main
from app.core import access_audit
from tests.test_asset_image_acl import _non_admin_client
from tests.test_download_and_api_audit import _max_id, _rows, _ws_upload
from tools.route_index import iter_routes


@pytest.fixture(autouse=True)
def _fresh():
    access_audit.reset()
    yield
    access_audit.reset()


def _one(rows: list[dict]) -> dict:
    assert len(rows) == 1, rows
    return rows[0]


# ------------------------------------------------------------ 管理區的變更 --

def test_a_settings_page_without_its_own_audit_is_still_recorded(admin_session):
    c, admin, _ = admin_session
    start = _max_id()
    r = c.post("/admin/branding/site-name", json={"name": "範例文件平台"}, follow_redirects=False)
    assert r.status_code < 400, r.text[:300]
    row = _one(_rows(start, "settings_change"))
    assert row["target"] == "branding" and row["username"] == admin
    assert row["details"]["path"] == "/admin/branding/site-name"
    assert row["details"]["method"] == "POST"


def test_a_page_that_logs_its_own_event_is_not_recorded_twice(admin_session):
    c, _, _ = admin_session
    start = _max_id()
    from app.core import retention
    r = c.post("/admin/retention/save", json=retention.get())
    assert r.status_code < 400, r.text[:300]
    row = _one(_rows(start, "settings_change"))
    assert row["target"] == "retention" and "path" not in row["details"]


def test_a_change_that_was_refused_is_not_recorded(admin_session):
    c, _, _ = admin_session
    start = _max_id()
    r = c.post("/admin/fonts/delete", json={"id": "../nope"})
    assert r.status_code >= 400, r.text[:200]
    assert _rows(start, "settings_change") == []


def test_reading_an_admin_page_is_not_a_change(admin_session):
    c, _, _ = admin_session
    start = _max_id()
    assert c.get("/admin/branding").status_code == 200
    assert _rows(start, "settings_change") == []


@pytest.mark.parametrize("method,path,target", [
    ("POST", "/admin/branding/upload", "branding"),
    ("POST", "/admin/vat-db/clear", "vat-db"),
    ("PUT", "/admin/api/update-check", "update-check"),
    ("DELETE", "/admin/knowledge/api/docs/3", "knowledge"),
    ("POST", "/admin/notify/test/email", ""),
    ("POST", "/admin/sso/test", ""),
    ("POST", "/admin/auth-settings/ldap-test-login", ""),
    ("GET", "/admin/branding", ""),
    ("POST", "/tools/pdf-merge/submit", ""),
])
def test_which_requests_count_as_a_change(method, path, target):
    assert access_audit.admin_change_target(method, path) == target


def test_only_known_probes_are_left_out():
    """排除清單只能是「沒有改到東西」的端點。多出一條就要有人看過再加進來。"""
    skipped = set()
    for r in iter_routes(app_main.app):
        if getattr(r, "methods", None) and r.path.startswith("/admin/"):
            for m in r.methods & {"POST", "PUT", "PATCH", "DELETE"}:
                if not access_audit.admin_change_target(m, r.path):
                    skipped.add(r.path)
    assert skipped == {
        "/admin/seal-request/api/simulate", "/admin/office-editor/api/check",
        "/admin/office-editor/api/test", "/admin/upload-scan/api/test",
        "/admin/translation-glossary/preview", "/admin/api/jtlw/test",
        "/admin/api/llm/test-connection", "/admin/api/check-latest-version",
        "/admin/settings-export/preview", "/admin/api/ocr-langs/external/test",
        "/admin/sso/test", "/admin/auth-settings/ldap-test-connection",
        "/admin/auth-settings/ldap-test-login", "/admin/notify/test/{channel}",
        "/admin/api/upload-limit/probe", "/admin/knowledge/api/search",
        "/admin/knowledge/api/embedding/test", "/admin/knowledge/api/embedding/models",
        "/admin/audit/check",                       # 自己寫 `audit_check`
    }


def test_it_also_works_when_login_is_off(auth_off):
    c = TestClient(app_main.app)
    start = _max_id()
    r = c.post("/admin/branding/site-name", json={"name": ""}, follow_redirects=False)
    assert r.status_code < 400, r.text[:300]
    assert _one(_rows(start, "settings_change"))["target"] == "branding"


# ------------------------------------------------------------ 工作區 --

def test_workspace_delete_and_rename_name_the_file(admin_session):
    c, admin, _ = admin_session
    fid = _ws_upload(c, name="報價單.pdf")
    start = _max_id()
    assert c.post("/workspace/rename", data={"file_id": fid, "name": "新報價單"}).status_code == 200
    assert c.post("/workspace/delete", data={"file_id": fid}).status_code == 200
    ren, dele = _one(_rows(start, "workspace_rename")), _one(_rows(start, "workspace_delete", 0))
    assert ren["username"] == admin and ren["target"] == "workspace"
    assert ren["details"]["filename"] == "報價單.pdf"
    assert ren["details"]["new_name"].startswith("新報價單")
    assert dele["details"] == {"file_id": fid, "filename": ren["details"]["new_name"]}


def test_deleting_a_file_that_is_not_there_is_not_recorded(admin_session):
    c, _, _ = admin_session
    start = _max_id()
    assert c.post("/workspace/delete", data={"file_id": "0" * 32}).status_code == 404
    assert _rows(start, "workspace_delete") == []


# ------------------------------------------------------------ 上傳過大 --

def test_an_oversized_upload_is_recorded_with_who_and_how_big(admin_session, monkeypatch):
    from app.core import upload_settings
    c, admin, _ = admin_session
    monkeypatch.setattr(upload_settings, "max_upload_bytes", lambda: 1000)
    start = _max_id()
    r = c.post("/tools/pdf-rotate/analyze", files={"file": ("a.pdf", b"x" * 5000, "application/pdf")})
    assert r.status_code == 413
    row = _one(_rows(start, "access_denied"))
    assert row["username"] == admin and row["target"] == "/tools/pdf-rotate/analyze"
    d = row["details"]
    assert d["reason"] == "upload_too_large" and d["limit_bytes"] == 1000 and d["size_bytes"] > 5000


def test_a_refused_upload_still_gets_its_answer_when_auditing_breaks(admin_session, monkeypatch):
    from app.core import upload_settings
    c, _, _ = admin_session
    monkeypatch.setattr(upload_settings, "max_upload_bytes", lambda: 1000)
    monkeypatch.setattr(access_audit, "log_denied", lambda *a, **k: 1 / 0)
    r = c.post("/tools/pdf-rotate/analyze", files={"file": ("a.pdf", b"x" * 5000, "application/pdf")})
    assert r.status_code == 413 and r.headers["x-jtdt-limit"] == "site"


# ------------------------------------------------------------ 作業失敗 --

def test_a_failed_job_is_recorded_without_the_error_text(admin_session):
    import time
    from app.core.job_manager import job_manager
    from app.core import auth_db

    def boom(job):
        raise RuntimeError("文件裡的機密內容")

    uid = auth_db.conn().execute("SELECT id FROM users WHERE username='jtdt-admin'").fetchone()["id"]
    from app.core import job_manager as JM
    start = _max_id()
    JM.set_current_actor({"user_id": uid, "username": "jtdt-admin", "display_name": "管理者"}, "192.0.2.9")
    try:
        bad = job_manager.submit("pdf-merge", boom)
        good = job_manager.submit("pdf-merge", lambda job: None)
    finally:
        JM.set_current_actor(None)
    end = time.monotonic() + 60
    while time.monotonic() < end and not (bad.status == "error" and good.status == "done"):
        time.sleep(0.05)
    row = _one(_rows(start, "job_failed"))
    assert (row["username"], row["ip"], row["target"]) == ("jtdt-admin", "192.0.2.9", "pdf-merge")
    assert row["details"] == {"job_id": bad.id, "error_type": "RuntimeError"}
    assert "機密" not in json.dumps(row, ensure_ascii=False)


# ------------------------------------------------------------ 服務啟停與清理 --

def test_service_start_and_stop_are_recorded(auth_off):
    start = _max_id()
    with TestClient(app_main.app):
        pass
    begun, ended = _one(_rows(start, "service_start")), _one(_rows(start, "service_stop", 0))
    assert begun["target"] == ended["target"] == app_main.VERSION
    from app.config import settings
    assert begun["details"]["bind"] == f"{settings.host}:{settings.port}"


def test_an_abrupt_end_is_visible_at_the_next_start(auth_off, monkeypatch, tmp_path):
    from app.core import service_state as ST
    monkeypatch.setattr(ST, "_path", lambda: tmp_path / "service_state.json")
    start = _max_id()
    ST.record_start("1.0.0", "127.0.0.1", 8765)
    ST.record_start("1.0.0", "127.0.0.1", 8765)      # 沒有停止紀錄就又啟動了
    ST.record_stop("1.0.0")
    ST.record_start("1.0.0", "127.0.0.1", 8765)
    got = [r["details"].get("previous_stop_recorded") for r in _rows(start, "service_start")]
    assert got == [None, False, True]


def test_scheduled_audit_cleanup_leaves_its_own_record(auth_off, monkeypatch):
    from app.core import retention
    start = _max_id()
    monkeypatch.setattr(retention, "sweep_all", lambda: {"audit": 0, "temp": 5})
    retention._scheduled_sweep()
    assert _rows(start, "retention_sweep") == [], "沒有刪到稽核紀錄就不記"
    monkeypatch.setattr(retention, "sweep_all", lambda: {"audit": 12, "temp": 5})
    retention._scheduled_sweep()
    row = _one(_rows(start, "retention_sweep"))
    assert row["username"] == "system" and row["details"] == {"audit": 12}


def test_an_attempt_without_permission_is_not_a_change(admin_session):
    for c in (_non_admin_client(), TestClient(app_main.app)):      # 沒有權限、沒有登入
        start = _max_id()
        r = c.post("/admin/branding/reset", follow_redirects=False)
        assert r.status_code in (302, 303, 401, 403)
        assert _rows(start, "settings_change") == []


def test_a_file_check_record_does_not_hide_the_change(admin_session, monkeypatch):
    """換標誌時上傳檔案檢查也會寫一筆紀錄：那不是「設定變更已經記過了」。"""
    from io import BytesIO
    from PIL import Image
    from app.core import upload_scan as us
    c, admin, _ = admin_session
    b = BytesIO()
    Image.new("RGB", (64, 64), "white").save(b, "PNG")
    monkeypatch.setattr(us, "enabled_any", lambda cfg=None: True)
    monkeypatch.setattr(us, "check_stream", lambda *a, **k: us.Verdict(unscanned="測試"))
    monkeypatch.setattr(us, "_notify", lambda *a: None)
    start = _max_id()
    r = c.post("/admin/branding/upload", files={"file": ("logo.png", b.getvalue(), "image/png")}, follow_redirects=False)
    assert r.status_code < 400, r.text[:300]
    assert _one(_rows(start, "upload_unscanned"))
    row = _one(_rows(start, "settings_change"))
    assert row["target"] == "branding" and row["username"] == admin
