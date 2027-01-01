"""上傳檔案檢查的進度與結果（v1.17.94）：伺服器端。"""
from __future__ import annotations

import io
import threading
import time
from pathlib import Path

import pytest

from tests.test_upload_scan import BAD, cfg_file, clamd, client, notified  # noqa: F401
from app.core import upload_scan as us

PID = "0123456789abcdef" * 2
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _clean():
    us._progress.clear()
    yield
    us._progress.clear()


def _on(clamd, rules=False):  # noqa: F811
    us.save({"av": {"enabled": True, "engine": "clamav", "clamd": clamd, "max_mb": 1, "timeout_s": 10},
             "rules": {"enabled": rules, "extra_dir": ""}})


def _post(client, *files, pid=PID):  # noqa: F811
    return client.post("/tools/text-list/upload", files=[("file", f) for f in files], data={"ops": "[]"},
                       headers={"X-Upload-Scan-Id": pid})


def _get(client, pid=PID, **q):  # noqa: F811
    return client.get(f"/upload-scan/progress/{pid}", params={"wait": "false", **q})


def test_stages_are_reported_in_order_and_the_result_lists_what_passed(client, cfg_file, clamd, monkeypatch):  # noqa: F811
    monkeypatch.setattr(us, "rules_installed", lambda: True)
    monkeypatch.setattr(us, "_rules_scan", lambda *a, **k: ([], ""))
    _on(clamd, rules=True)
    seen = []
    real = us.progress_set
    monkeypatch.setattr(us, "progress_set", lambda o, p, stage, **k: (seen.append((stage, k["engine"], k["index"], k["total"])),
                                                                      real(o, p, stage, **k)))
    assert _post(client, ("a.txt", b"hello\n", "text/plain")).status_code == 200
    assert seen == [("av", "clamav", 1, 1), ("rules", "yara-x", 1, 1), ("done", "clamav", 1, 1)]
    d = _get(client).json()
    assert d["stage"] == "done" and d["seq"] == 3 and d["checks"] == {"av": "passed", "rules": "passed", "rules_seen": "passed"}


def test_unscanned_is_never_reported_as_passed(client, cfg_file, clamd, notified):  # noqa: F811
    _on(clamd)
    _post(client, ("big.txt", b"x\n" * 700_000, "text/plain"))      # 超過掃描上限 1 MB（工具自己也會回 413，不影響）
    assert _get(client).json()["checks"] == {"av": "skipped"}
    us.save({"av": {"enabled": True, "engine": "clamav", "clamd": "tcp://127.0.0.1:1", "max_mb": 1, "timeout_s": 5},
             "rules": {"enabled": False, "extra_dir": ""}})
    other = "f" * 32
    assert _post(client, ("a.txt", b"hello\n", "text/plain"), pid=other).status_code == 200    # 連不上
    assert _get(client, other).json()["checks"] == {"av": "skipped"}


def test_blocked_upload_ends_as_blocked(client, cfg_file, clamd, notified):  # noqa: F811
    _on(clamd)
    assert _post(client, ("bad.txt", BAD, "text/plain")).status_code == 400
    d = _get(client).json()
    assert d["stage"] == "done" and d["checks"] == {"av": "blocked"}


def test_the_worst_result_of_several_files_wins():
    cfg = {"av": {"enabled": True}, "rules": {"enabled": False}}
    checks: dict = {}
    for v in (us.Verdict(engine="clamav"), us.Verdict(engine="clamav", unscanned="逾時"), us.Verdict(engine="clamav")):
        us.merge_checks(checks, v, cfg)
    assert checks == {"av": "skipped"}


@pytest.mark.parametrize("v,want", [
    (us.Verdict(rule_hits=[{"rule": "x", "desc": ""}]), "flagged"),
    (us.Verdict(rules_error="文件規則檢查失敗"), "skipped"),
    (us.Verdict(unscanned="無法建立掃描用的暫存檔"), "skipped"),
    (us.Verdict(), "passed"),
])
def test_rule_results(v, want, monkeypatch):
    monkeypatch.setattr(us, "rules_installed", lambda: True)
    checks: dict = {}
    us.merge_checks(checks, v, {"av": {"enabled": False}, "rules": {"enabled": True}})
    assert checks["rules"] == want


def test_only_the_uploader_can_ask(client, cfg_file, monkeypatch):  # noqa: F811
    from app.core import upload_owner
    us.progress_set(7, PID, "av", engine="clamav", index=1, total=1)
    monkeypatch.setattr(upload_owner, "current_user_id", lambda r: 8)
    assert _get(client).json()["stage"] == ""
    monkeypatch.setattr(upload_owner, "current_user_id", lambda r: 7)
    assert _get(client).json()["stage"] == "av"


def test_needs_login_when_auth_is_on(admin_session):
    from fastapi.testclient import TestClient
    from app.main import app
    r = TestClient(app).get(f"/upload-scan/progress/{PID}?wait=false", headers={"Accept": "application/json"},
                            follow_redirects=False)
    assert r.status_code in (302, 401)


@pytest.mark.parametrize("pid", ["x" * 32, "a" * 31, "A" * 32, "a" * 33])
def test_bad_ids_are_refused_and_never_stored(client, cfg_file, clamd, pid):  # noqa: F811
    _on(clamd)
    assert _get(client, pid).status_code == 400
    assert _post(client, ("a.txt", b"hello\n", "text/plain"), pid=pid).status_code == 200
    assert not us._progress


def test_waiting_returns_as_soon_as_the_stage_changes(client, cfg_file):  # noqa: F811
    threading.Timer(0.4, lambda: us.progress_set(None, PID, "av", engine="clamav", index=1, total=1)).start()
    t = time.monotonic()
    d = client.get(f"/upload-scan/progress/{PID}").json()
    assert d["stage"] == "av" and 0.2 < time.monotonic() - t < 5


def test_memory_is_bounded(monkeypatch):
    monkeypatch.setattr(us, "_PROGRESS_MAX", 50)
    for n in range(200):
        us.progress_set(None, f"{n:032x}", "av")
    assert len(us._progress) == 50 and us.progress_get(None, f"{199:032x}")


def test_check_stream_without_a_listener_still_works(cfg_file, clamd):  # noqa: F811
    _on(clamd)
    assert us.check_stream(io.BytesIO(BAD)).blocked


def test_every_page_that_uploads_gets_the_progress_script():
    """進度做在 base.html 載入的共用腳本裡：會上傳檔案的頁面都要是從 base.html 來的。"""
    skip = {"file_upload.html",                 # 元件，不是頁面
            "paper_backup_offline.html"}        # 離線還原頁，檔案不送到伺服器
    bad = []
    for p in sorted((ROOT / "app").rglob("*.html")):
        s = p.read_text(encoding="utf-8")
        if p.name in skip or not ("FormData" in s or 'type="file"' in s):
            continue
        if '{% extends "base.html" %}' not in s and "{% extends 'base.html' %}" not in s:
            bad.append(p.name)
    assert not bad, bad
    base = (ROOT / "app/web/templates/base.html").read_text(encoding="utf-8")
    assert base.index("csrf.js") < base.index("upload_scan_progress.js") < base.index("{% block scripts %}")


def test_mfp_fetch_shows_the_check_as_a_phase(cfg_file, clamd, tmp_path, monkeypatch):  # noqa: F811
    """從事務機取件：檢查期間階段是 check_av，檢查完換回原本的階段。"""
    from app.core import mfp_scan
    _on(clamd)
    f = tmp_path / "a.pdf"
    f.write_bytes(b"%PDF-1.4\n")
    seen = []
    monkeypatch.setitem(mfp_scan._LIVE, "j1", {"phase": "downloading"})
    real = mfp_scan._set
    monkeypatch.setattr(mfp_scan, "_set", lambda j, **k: (seen.append(k.get("phase")), real(j, **k)))
    mfp_scan._scan_sources([f], "a.pdf", "j1")
    assert seen == ["check_av", "downloading"] and mfp_scan._LIVE["j1"]["phase"] == "downloading"
    tpl = (ROOT / "app/tools/mfp_fetch/templates/mfp_fetch.html").read_text(encoding="utf-8")
    assert "check_av: tr(" in tpl and "check_rules: tr(" in tpl
