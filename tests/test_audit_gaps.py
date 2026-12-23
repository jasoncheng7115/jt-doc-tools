"""稽核缺口補齊（v1.17.88）。

## 由來

整理稽核事件清單時，逐一對照「系統裡可以做的事」與「真的寫進資料庫的事件」，
發現五塊沒有：印章資產、設定匯出匯入、被擋下的存取、主機端操作（更新、改綁定位址、
備份失敗），以及兩步驟驗證記的是使用者編號而不是帳號。

查的時候另外發現一件：**命令列工具寫的稽核從來沒有寫進去**。寫入走背景 daemon
執行緒，命令列程式一結束執行緒就跟著消失，佇列裡的事件全部不見
（`jtdt reset-password`、`jtdt auth disable`、建立稽核員都是）。

## 判準

* 每一種異動各一筆，帳號是登入的人、有來源 IP
* 被擋下的存取：說得出原因；**清單過濾與正常使用不可以誤記**（反向對照）
* 節流：同一來源連續打不可以把資料庫灌滿，但看得出有略過
* Token 本身、匯出入的內容不可以出現在稽核裡
* 命令列的事件要真的用子行程跑一次再讀資料庫，不 mock
"""
from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.main as app_main
from tests.test_asset_image_acl import _non_admin_client
from tests.test_download_and_api_audit import _max_id, _merge_job, _pdf, _rows, _ws_upload

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _fresh():
    from app.core import access_audit
    access_audit.reset()
    yield
    access_audit.reset()


def _one(rows: list[dict]) -> dict:
    assert len(rows) == 1, rows
    return rows[0]


# ---------------------------------------------------------------- 印章資產 --

def _upload_asset(c, png, name="採購章"):
    r = c.post("/admin/assets/upload", data={"name": name, "type": "stamp"},
               files={"file": ("s.png", png, "image/png")}, follow_redirects=False)
    assert r.status_code < 400, r.text[:300]
    from app.core.asset_manager import asset_manager
    return next(a.id for a in asset_manager.list() if a.name == name)


def test_every_asset_change_leaves_a_record(admin_session, stamp_png):
    c, admin, _ = admin_session
    start = _max_id()
    aid = _upload_asset(c, stamp_png)
    assert c.post(f"/admin/assets/{aid}/save", json={"name": "合約章", "type": "stamp"}).status_code == 200
    assert c.post(f"/admin/assets/{aid}/crop", json={"x": 0, "y": 0, "w": 0.5, "h": 0.5}).status_code == 200
    assert c.post(f"/admin/assets/{aid}/match-aspect").status_code == 200
    assert c.post(f"/admin/assets/{aid}/default").status_code == 200
    assert c.post(f"/admin/assets/{aid}/delete").status_code == 200
    rows = _rows(start, "asset_change")
    assert [r["details"]["action"] for r in rows] == [
        "upload", "update", "crop", "match_aspect", "set_default", "delete"]
    assert {r["target"] for r in rows} == {aid}
    assert {r["username"] for r in rows} == {admin} and all(r["ip"] for r in rows)
    assert rows[1]["details"]["old_name"] == "採購章" and rows[1]["details"]["name"] == "合約章"
    assert rows[-1]["details"]["name"] == "合約章", "刪除之後要還看得出刪的是哪一顆"


def test_asset_import_says_how_many_and_which_mode(admin_session, stamp_png):
    c, _, _ = admin_session
    aid = _upload_asset(c, stamp_png, "匯入測試章")
    z = c.get("/admin/assets/export").content
    assert c.post(f"/admin/assets/{aid}/delete").status_code == 200
    start = _max_id()
    r = c.post("/admin/assets/import", data={"mode": "merge"},
               files={"file": ("a.zip", z, "application/zip")})
    assert r.status_code == 200, r.text[:300]
    row = _one(_rows(start, "asset_change"))
    assert row["details"]["action"] == "import" and row["details"]["mode"] == "merge"
    assert "匯入測試章" in row["details"]["names"]
    c.post(f"/admin/assets/{aid}/delete")


def test_a_change_that_did_not_happen_is_not_recorded(admin_session):
    c, _, _ = admin_session
    start = _max_id()
    for what in ("save", "default", "delete"):
        assert c.post(f"/admin/assets/{'0' * 32}/{what}", json={"name": "x"}).status_code == 404
    assert not _rows(start, "asset_change")


# ---------------------------------------------------------------- 設定匯出入 --

def test_settings_export_and_import_are_recorded_without_contents(admin_session):
    c, admin, _ = admin_session
    start = _max_id()
    from app.core.settings_export import CATEGORIES
    r = c.post("/admin/settings-export/download", json={"selected": [CATEGORIES[-1]["id"]]})
    assert r.status_code == 200, r.text[:300]
    row = _one(_rows(start, "settings_export"))
    assert row["username"] == admin and row["target"] == "download"
    assert row["details"]["categories"] and row["details"]["filename"].endswith(".zip")

    token = c.post("/admin/settings-export/preview",
                   files={"file": ("b.zip", r.content, "application/zip")}).json()["token"]
    start = _max_id()
    r = c.post("/admin/settings-export/import", json={"token": token, "selected": None})
    assert r.status_code == 200, r.text[:300]
    row = _one(_rows(start, "settings_import"))
    assert row["username"] == admin and row["details"]["ok"] is True
    assert set(row["details"]) <= {"ok", "categories", "restored", "file_count", "skipped"}, \
        "只記類別與件數，不可以帶出設定內容"


def test_a_failed_import_is_recorded_too(admin_session, monkeypatch):
    from app.core import settings_export
    c, _, _ = admin_session
    z = c.post("/admin/settings-export/download", json={}).content
    token = c.post("/admin/settings-export/preview",
                   files={"file": ("b.zip", z, "application/zip")}).json()["token"]

    def boom(*a, **k):
        raise ValueError("bad zip")
    monkeypatch.setattr(settings_export, "import_from_zip", boom)
    start = _max_id()
    assert c.post("/admin/settings-export/import", json={"token": token}).status_code == 400
    assert _one(_rows(start, "settings_import"))["details"]["ok"] is False


def test_scheduled_export_records_success_and_failure(auth_off, monkeypatch, tmp_path):
    from app.core import scheduled_export as SE

    class Stop:                                    # 跑一輪就停
        def __init__(self): self.n = 0
        def wait(self, _): self.n += 1; return self.n > 1
        def is_set(self): return False
    monkeypatch.setattr(SE, "_due", lambda *a: True)
    monkeypatch.setattr(SE, "_write", lambda *a: None)
    start = _max_id()
    monkeypatch.setattr(SE, "_SCHED_STOP", Stop())
    monkeypatch.setattr(SE, "_do_export", lambda cfg: {"file": "x.zip", "file_count": 3})
    SE._loop()

    def boom(cfg):
        raise PermissionError("/secret/path")
    monkeypatch.setattr(SE, "_SCHED_STOP", Stop())
    monkeypatch.setattr(SE, "_do_export", boom)
    SE._loop()
    rows = _rows(start, "settings_export")
    assert [(r["username"], r["target"], r["details"]["ok"]) for r in rows] == [
        ("system", "schedule", True), ("system", "schedule", False)]


# ---------------------------------------------------------------- 被擋下的存取 --

def test_reading_someone_elses_job_is_recorded(admin_session):
    c, _, _ = admin_session
    jid = _merge_job(c)
    other = _non_admin_client("mallory")
    start = _max_id()
    assert other.get(f"/api/jobs/{jid}/download").status_code == 404
    row = _one(_rows(start, "access_denied"))
    assert row["username"] == "mallory" and row["ip"]
    d = row["details"]
    assert d["reason"] == "not_owner" and d["resource"] == f"job:{jid}" and d["status"] == 404


def test_a_wrong_or_expired_job_id_is_not_an_attack(admin_session):
    c, _, _ = admin_session
    start = _max_id()
    assert c.get("/api/jobs/" + "0" * 32 + "/download").status_code == 404
    assert not _rows(start, "access_denied"), "查無此作業不是「被擋下」"


def test_calling_someone_elses_upload_is_recorded(admin_session):
    from app.core import upload_owner
    from starlette.requests import Request
    from app.core import auth_db
    uid = "a" * 32
    owner = _non_admin_client("owner1")
    ids = {r["username"]: r["id"] for r in auth_db.conn().execute("SELECT id, username FROM users")}
    req = Request({"type": "http", "method": "GET", "path": "/x", "headers": [], "state": {}})
    req.state.user = {"user_id": ids["owner1"], "username": "owner1"}
    upload_owner.record(uid, req)
    assert upload_owner.check(uid, req)
    assert getattr(req.state, "audit_denied", None) is None, "本人不可以被標成擋下"
    _non_admin_client("mallory")
    ids = {r["username"]: r["id"] for r in auth_db.conn().execute("SELECT id, username FROM users")}
    req.state.user = {"user_id": ids["mallory"], "username": "mallory"}
    assert not upload_owner.check(uid, req)
    assert req.state.audit_denied == {"reason": "not_owner", "resource": f"upload:{uid}",
                                      "owner_id": ids["owner1"]}
    del owner


def test_non_admin_opening_an_admin_page_is_recorded(admin_session):
    u = _non_admin_client("mallory")
    start = _max_id()
    assert u.get("/admin/assets", follow_redirects=False).status_code == 403
    row = _one(_rows(start, "access_denied"))
    assert row["username"] == "mallory" and row["target"] == "/admin/assets"
    assert row["details"]["reason"] == "admin_required"


def test_a_bad_api_token_is_recorded_but_never_the_token(admin_session):
    api = TestClient(app_main.app)
    start = _max_id()
    bad = "jtdt_THIS_IS_NOT_A_REAL_TOKEN_123456"
    r = api.post("/tools/pdf-rotate/api/pdf-rotate", headers={"Authorization": f"Bearer {bad}"},
                 files={"file": ("a.pdf", _pdf(), "application/pdf")}, data={"angle": "90"})
    assert r.status_code == 401
    r = api.get(f"/api/jobs/x/download?token={bad}")
    assert r.status_code == 401
    rows = _rows(start, "access_denied")
    assert [x["details"]["reason"] for x in rows] == ["api_token_invalid"] * 2
    assert "NOT_A_REAL_TOKEN" not in json.dumps(rows, ensure_ascii=False)


def test_missing_token_is_recorded_only_when_enforced(admin_session):
    from app.core.api_tokens import api_tokens
    api = TestClient(app_main.app)
    api_tokens.set_enforce(True)
    try:
        start = _max_id()
        assert api.post("/tools/pdf-rotate/api/pdf-rotate").status_code == 401
        assert _one(_rows(start, "access_denied"))["details"]["reason"] == "api_token_missing"
    finally:
        api_tokens.set_enforce(False)


def test_csrf_rejection_is_recorded(admin_session, monkeypatch):
    monkeypatch.setenv("JTDT_CSRF_DISABLE", "0")
    monkeypatch.delenv("JTDT_CSRF_DISABLE")
    c, admin, _ = admin_session
    start = _max_id()
    assert c.post("/admin/assets/upload", data={"name": "x"},
                  files={"file": ("a.png", b"x", "image/png")}).status_code == 403
    row = _one(_rows(start, "access_denied"))
    assert row["details"]["reason"] == "csrf" and row["username"] == admin


def test_an_unlabelled_403_is_still_recorded(admin_session):
    """之後新加的拒絕不用另外接：沒有說明原因的 403 記成 `forbidden`。"""
    from starlette.requests import Request
    from starlette.responses import Response
    from app.core import access_audit as aa
    req = Request({"type": "http", "method": "GET", "path": "/tools/x", "headers": [],
                   "query_string": b"", "client": ("192.0.2.9", 1), "state": {}})
    start = _max_id()
    aa.after_response(req, Response(status_code=403))
    aa.after_response(req, Response(status_code=404))          # 沒標原因的 404：不記
    aa.after_response(req, Response(status_code=500))
    assert _one(_rows(start, "access_denied"))["details"]["reason"] == "forbidden"


def test_a_normal_user_browsing_around_makes_no_noise(admin_session):
    """一般使用者正常逛：首頁、每一支工具、我的作業、工作區。一筆都不可以有。"""
    u = _non_admin_client("normaluser")
    jid = _merge_job(u)
    fid = _ws_upload(u)
    start = _max_id()
    paths = ["/", "/my-jobs", "/workspace", f"/api/jobs/{jid}", f"/api/jobs/{jid}/download",
             f"/workspace/file/{fid}?dl=1", "/healthz"]
    from app.core import permissions, auth_db
    uid = auth_db.conn().execute("SELECT id FROM users WHERE username='normaluser'").fetchone()["id"]
    tools = sorted(permissions.effective_tools(uid))
    assert len(tools) > 10
    paths += [f"/tools/{t}/" for t in tools]
    bad = [(p, s) for p in paths if (s := u.get(p, follow_redirects=False).status_code) in (401, 403)]
    assert not bad, bad
    assert not _rows(start, "access_denied")


def test_throttling_caps_the_rows_and_says_so(admin_session):
    from app.core import access_audit as aa
    start, t0 = _max_id(), 5_000_000.0
    for i in range(50):
        aa.log_denied("api_token_invalid", ip="192.0.2.1", path="/x", now=t0 + i * 0.1)
    assert aa.log_denied("api_token_invalid", ip="192.0.2.2", path="/x", now=t0 + 6), "別的來源不受影響"
    assert aa.log_denied("api_token_invalid", ip="192.0.2.1", path="/x", now=t0 + aa.DENIED_WINDOW + 1)
    rows = [r for r in _rows(start, "access_denied") if r["ip"] == "192.0.2.1"]
    assert len(rows) == aa.DENIED_PER_KEY + 1
    assert rows[aa.DENIED_PER_KEY - 1]["details"]["throttled"] is True
    assert rows[-1]["details"]["suppressed"] == 50 - aa.DENIED_PER_KEY


def test_forged_source_addresses_cannot_flood_the_database(admin_session):
    """來源位址可以偽造：每一筆都換一個 IP 也要有全站上限。"""
    from app.core import access_audit as aa
    t0 = 6_000_000.0
    wrote = sum(aa.log_denied("csrf", ip=f"198.51.100.{i % 250}-{i}", path="/x", now=t0) for i in range(2000))
    assert wrote == aa.DENIED_TOTAL


# ---------------------------------------------------------------- 兩步驟驗證 --

def test_two_factor_events_carry_the_account_name(admin_session):
    import pyotp
    from app.core import totp, user_manager
    pw = "Pass12345678"
    uid = user_manager.create_local("tfa-user", "tfa-user", pw)
    totp.set_required(uid, True)
    c = TestClient(app_main.app, follow_redirects=False)
    c.post("/login", data={"username": "tfa-user", "password": pw})
    c.get("/2fa-verify")
    start = _max_id()
    c.post("/2fa-verify", data={"code": "000000"})
    assert c.post("/2fa-verify", data={"code": pyotp.TOTP(totp.get_secret(uid)).now()}).status_code == 302
    for ev in ("2fa_fail", "2fa_success"):
        row = _one(_rows(start, ev))
        assert row["username"] == "tfa-user" and row["details"]["user_id"] == uid, ev


# ---------------------------------------------------------------- 主機端 --

def test_start_after_an_update_or_a_bind_change_is_recorded(auth_off, monkeypatch, tmp_path):
    from app.core import service_state as ST
    monkeypatch.setattr(ST, "_path", lambda: tmp_path / "service_state.json")
    start = _max_id()
    assert ST.record_start("1.0.0", "127.0.0.1", 8765) == ["service_start"], "第一次啟動沒有東西可以比"
    assert ST.record_start("1.0.0", "127.0.0.1", 8765) == ["service_start"], "單純重新啟動只記啟動"
    assert ST.record_start("1.0.1", "0.0.0.0", 8765) == [
        "service_start", "system_update", "service_bind_change"]
    assert ST.record_start("1.0.1", "0.0.0.0", 8765) == ["service_start"]
    up, bd = _one(_rows(start, "system_update")), _one(_rows(start, "service_bind_change", 0))
    assert (up["username"], up["details"]) == ("system", {"from": "1.0.0", "to": "1.0.1"})
    assert bd["details"] == {"from": "127.0.0.1:8765", "to": "0.0.0.0:8765"}
    (tmp_path / "service_state.json").write_text("[broken", encoding="utf-8")
    assert ST.record_start("1.0.2", "0.0.0.0", 8765) == ["service_start"], "檔案壞掉不可以讓服務起不來"


def test_the_service_really_compares_at_startup(auth_off):
    from app.config import settings
    with TestClient(app_main.app):
        pass
    st = json.loads((settings.data_dir / "service_state.json").read_text(encoding="utf-8"))
    assert st == {"version": app_main.VERSION, "host": settings.host, "port": settings.port,
                  "stopped": True}, "正常停止要留下標記"


def test_a_failed_backup_is_recorded_and_reported(auth_off, monkeypatch, tmp_path):
    from app.core import db_health as H
    good, bad = tmp_path / "auth.sqlite", tmp_path / "mfp.sqlite"
    conn = sqlite3.connect(good); conn.execute("CREATE TABLE t(a)"); conn.commit(); conn.close()
    bad.write_bytes(b"not a database" * 200)
    monkeypatch.setattr(H, "_data_dir", lambda: tmp_path)
    monkeypatch.setattr(H, "backup_one", lambda src: None)     # 磁碟滿、沒有寫入權限
    start = _max_id()
    rep = H.backup_all()
    assert rep["failed"] == ["auth.sqlite"] and [s["file"] for s in rep["skipped"]] == ["mfp.sqlite"]
    # 啟動後的背景清理可能同時在備份別的資料庫，只看這裡的兩個
    rows = {r["target"]: r["details"]["reason"] for r in _rows(start, "db_backup_failed")}
    assert {"auth.sqlite", "mfp.sqlite"} <= set(rows) and rows["mfp.sqlite"].startswith("damaged")


def test_the_backup_button_does_not_claim_success_when_it_failed(admin_session, monkeypatch):
    from app.core import db_health as H
    c, _, _ = admin_session
    monkeypatch.setattr(H, "backup_all", lambda *a, **k: {
        "created": [], "skipped": [], "failed": ["auth.sqlite"], "removed": 0})
    d = c.post("/admin/system-status/databases/backup").json()
    assert d["ok"] is False and d["report"]["failed"] == ["auth.sqlite"]


def test_switching_the_login_backend_on_the_web_is_its_own_event(admin_session):
    c, admin, _ = admin_session
    start = _max_id()
    body = {"ldap": {"server_url": "ldap://192.0.2.5"}}
    assert c.post("/admin/auth-settings/ldap-save", json=body).status_code == 200
    assert not _rows(start, "auth_backend_change"), "只改欄位、沒有切換，不記"
    assert c.post("/admin/auth-settings/ldap-save", json={**body, "backend": "ldap"}).status_code == 200
    row = _one(_rows(start, "auth_backend_change"))
    assert row["username"] == admin
    assert row["details"] == {"from": "local", "to": "ldap", "via": "web"}


# ---------------------------------------------------------------- 命令列 --

def _events(data: Path) -> list[tuple]:
    conn = sqlite3.connect(data / "audit.sqlite")
    try:
        return [(r[0], r[1], r[2], json.loads(r[3] or "{}")) for r in conn.execute(
            "SELECT event_type, username, target, details_json FROM audit_events ORDER BY id")]
    finally:
        conn.close()


def test_events_logged_right_before_exit_are_not_lost(tmp_path):
    """寫完就結束的程式：每一筆都要在資料庫裡（原本 6 筆丟 6 筆）。"""
    code = ("from app.core import audit_db\n"
            "for i in range(20): audit_db.log_event('t_exit', username='cli', target=str(i))\n")
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120,
                       env={**os.environ, "JTDT_DATA_DIR": str(tmp_path)})
    assert r.returncode == 0, r.stderr[-400:]
    assert [e[2] for e in _events(tmp_path)] == [str(i) for i in range(20)]


@pytest.fixture
def install(tmp_path_factory):
    """命令列會找安裝目錄的 `.venv/bin/python`；CI 用 pip 裝、沒有 `.venv`，所以自己搭一個。"""
    if os.name == "nt":
        pytest.skip("用 shell 轉呼叫目前的 Python")
    root = tmp_path_factory.mktemp("install")
    (root / "app").symlink_to(ROOT / "app", target_is_directory=True)
    py = root / ".venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    py.chmod(0o755)
    return root


def test_cli_login_changes_really_reach_the_audit_log(tmp_path, monkeypatch, capfd, install):
    from app import cli
    monkeypatch.setenv("JTDT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "_is_admin", lambda: True)
    monkeypatch.setattr(cli, "_install_root", lambda: install)
    (tmp_path / "auth_settings.json").write_text(json.dumps({"backend": "ldap"}), encoding="utf-8")
    assert cli.svc_auth_set_local() == 0, capfd.readouterr()
    assert cli.svc_auth_set_local() == 0                    # 已經是 local：不重複記
    evs = [e for e in _events(tmp_path) if e[0] == "auth_backend_change"]
    assert evs == [("auth_backend_change", "cli", "local",
                    {"from": "ldap", "to": "local", "via": "jtdt auth set-local"})]


def test_cli_database_restore_is_recorded(tmp_path, monkeypatch, capfd, install):
    from app import cli
    monkeypatch.setenv("JTDT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "_is_admin", lambda: True)
    monkeypatch.setattr(cli, "_install_root", lambda: install)
    conn = sqlite3.connect(tmp_path / "mfp.sqlite")
    conn.execute("CREATE TABLE t(a)"); conn.commit(); conn.close()
    assert cli.svc_db_backup() == 0, capfd.readouterr()
    assert cli.svc_db_restore("mfp.sqlite") == 0, capfd.readouterr()
    evs = [e for e in _events(tmp_path) if e[0] == "db_restore"]
    assert len(evs) == 1 and evs[0][1:3] == ("cli", "mfp.sqlite")
    assert "/" not in evs[0][3]["restored_from"], "只記檔名"
