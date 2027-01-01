"""Token 撤銷之後，它先前發出的東西都不可以再用（v1.17.90）：MCP 傳檔票證、待確認的 AI 用印；
MCP 直接帶內容的上傳也要經過病毒碼掃描；存取記錄不寫祕密。
"""
from __future__ import annotations

import threading

import pytest

from app.core import log_redact, upload_scan as us
from tests.conftest import _make_pdf
from tests.test_ai_stamp import _api, _set_ai, env  # noqa: F401
from tests.test_ai_stamp_hardening import _session
from tests.test_mcp_server import _call, _upload_inline, _upload_ticket, mcp  # noqa: F401
from tests.test_upload_scan import clamd  # noqa: F401


def _send(c, t, data):
    return c.post("/mcp/files/upload", headers={"X-JTDT-Ticket": t}, files={"file": ("a.pdf", data, "application/pdf")})


def _dl_ticket(c, tok, fid):
    err, res = _call(c, tok, "workspace_download_url", {"file_id": fid})
    assert not err, res
    return res["header"].split(": ", 1)[1]


@pytest.mark.parametrize("how", ["revoke", "mcp_off", "mcp_off_on", "disable", "expire"])
def test_ticket_dies_with_its_token(mcp, how):  # noqa: F811
    from app.core import api_tokens as at
    c, tok = mcp
    data = _make_pdf(1)
    fid = _upload_inline(c, tok, data, "x.pdf")
    up, dl = _upload_ticket(c, tok, "a.pdf", data), _dl_ticket(c, tok, fid)
    if how == "revoke":
        at.api_tokens.revoke(tok)
    elif how.startswith("mcp_off"):
        at.api_tokens.set_mcp(tok, False)
        if how == "mcp_off_on":
            at.api_tokens.set_mcp(tok, True)         # 又打開：舊票證不可以復活
    else:
        d = at.api_tokens._read()
        for t in d["tokens"]:
            if at._matches(t, tok):
                t.update({"enabled": False} if how == "disable" else {"expires_at": 1.0})
        at.api_tokens._write(d)
    assert _send(c, up, data).status_code == 403
    assert c.get("/mcp/files/download", headers={"X-JTDT-Ticket": dl}).status_code == 403


def test_a_ticket_without_a_token_reference_is_invalid(mcp):  # noqa: F811
    """升級前發出的票證沒有記是哪張 Token：當成無效（最多 15 分鐘的事）。"""
    from app.mcp import tickets
    c, tok = mcp
    data = _make_pdf(1)
    t = _upload_ticket(c, tok, "a.pdf", data)
    tickets._db().execute("UPDATE tickets SET token_ref=''")
    assert _send(c, t, data).status_code == 403


def test_revoked_while_the_file_was_arriving(mcp, monkeypatch):  # noqa: F811
    from app.core import api_tokens as at, workspace as ws
    c, tok = mcp
    data = _make_pdf(1)
    t = _upload_ticket(c, tok, "a.pdf", data)
    monkeypatch.setattr(us, "check_upload_path", lambda *a, **k: at.api_tokens.revoke(tok) and None or us.Verdict())
    monkeypatch.setattr(ws, "save_file_for_key", lambda *a, **k: pytest.fail("Token 已撤銷還是存進去了"))
    assert _send(c, t, data).status_code == 403


def test_download_count_is_atomic(mcp):  # noqa: F811
    from app.mcp import tickets
    c, tok = mcp
    t = _dl_ticket(c, tok, _upload_inline(c, tok, _make_pdf(1), "x.pdf"))
    row = tickets.take(t, "download", ip="", bind_ip=False)
    ok, b = [], threading.Barrier(16)

    def one():
        b.wait()
        try:
            tickets.download_used(row)
            ok.append(1)
        except tickets.TicketError:
            pass
    th = [threading.Thread(target=one) for _ in range(16)]
    [x.start() for x in th]
    [x.join(20) for x in th]
    assert len(ok) == tickets.DOWNLOAD_MAX_USES


def test_the_reference_does_not_authenticate(mcp):  # noqa: F811
    from app.core import api_tokens as at
    _c, tok = mcp
    row = at.api_tokens.lookup(tok)
    assert row["ref"] and row["ref"] not in tok and at.api_tokens.lookup(row["ref"]) is None
    assert at.api_tokens.by_ref(row["ref"])["label"] == "mcp-test"
    assert at.api_tokens.by_ref("") is None and at.api_tokens.by_ref("0" * 32) is None
    assert all("ref" not in t for t in at.api_tokens.list()) if hasattr(at.api_tokens, "list") else True


# ------------------------------------------------------------------- AI 用印

@pytest.mark.parametrize("how", ["revoke", "stamp_off", "mcp_off", "reassign", "recreate"])
def test_pending_stamp_dies_with_its_token(env, how):  # noqa: F811
    from app.core import ai_stamp, api_tokens as at
    e = env
    _set_ai(e, confirm=True)
    rid = _api(e).json()["request_id"]
    m = at.api_tokens
    if how in ("revoke", "recreate"):
        m.revoke(e["tok"])
        if how == "recreate":                        # 同名、同權限的新 Token 不能替舊的背書
            n = m.create("ai-stamp-token").token
            m.set_mcp(n, True), m.assign_owner(n, e["uid"]), m.set_stamp(n, True)
    elif how == "stamp_off":
        m.set_stamp(e["tok"], False)
    elif how == "mcp_off":
        m.set_mcp(e["tok"], False)
    else:
        m.assign_owner(e["tok"], e["other"])
    try:
        r = _session(e["uid"]).post(f"/ai-stamp/api/{rid}/approve")
        assert r.status_code == 409 and "NO_LONGER_ALLOWED" in r.text, r.text
        assert ai_stamp._row(rid)["status"] == "void" and not (ai_stamp.files_root() / rid).exists()
    finally:
        if how == "recreate":
            m.revoke(n)


@pytest.mark.parametrize("revoked", [False, True])
def test_requests_from_before_the_upgrade(env, revoked):  # noqa: F811
    from app.core import ai_stamp, api_tokens as at
    e = env
    _set_ai(e, confirm=True)
    rid = _api(e).json()["request_id"]
    ai_stamp.conn().execute("UPDATE ai_stamp_requests SET token_ref='' WHERE id=?", (rid,))
    if revoked:
        at.api_tokens.revoke(e["tok"])
    assert _session(e["uid"]).post(f"/ai-stamp/api/{rid}/approve").status_code == (409 if revoked else 200)


def test_migration_keeps_old_rows(tmp_path):
    import sqlite3
    from app.core import ai_stamp
    c = sqlite3.connect(tmp_path / "old.sqlite")
    ai_stamp._m1_initial(c)
    c.execute("INSERT INTO ai_stamp_requests(id, created_at, user_id, tool, status) VALUES ('a',1,1,'pdf-stamp','pending')")
    ai_stamp._m3_token_ref(c)
    ai_stamp._m3_token_ref(c)
    assert c.execute("SELECT id, token_ref FROM ai_stamp_requests").fetchall() == [("a", "")]


# ------------------------------------------------------------------- 掃描

def test_inline_upload_is_scanned_before_it_is_saved(mcp, clamd, monkeypatch):  # noqa: F811
    import base64
    from app.core import workspace as ws
    c, tok = mcp
    old = us.get()
    us.save({"av": {"enabled": True, "engine": "clamav", "clamd": clamd}})
    try:
        _upload_inline(c, tok, _make_pdf(1), "clean.pdf")
        monkeypatch.setattr(ws, "save_bytes_for_key", lambda *a, **k: pytest.fail("有毒的檔案存進去了"))
        seen = []
        monkeypatch.setattr(us, "record", lambda v, **k: seen.append((v.blocked, k["path"])))
        err, res = _call(c, tok, "workspace_upload_inline",
                         {"filename": "bad.txt", "content_base64": base64.b64encode(us.eicar()).decode()})
        assert err and "malware" in res and seen == [(True, "/mcp")]
    finally:
        us.save({"av": {"enabled": old["av"]["enabled"], "clamd": old["av"].get("clamd") or ""}})


def test_inline_upload_checks_the_token_again_after_scanning(mcp, monkeypatch):  # noqa: F811
    """掃描期間 Token 被撤銷：檔案不可以存進工作區。"""
    import base64
    from app.core import api_tokens as at, workspace as ws
    c, tok = mcp
    real = us.check_upload_bytes

    def slow(*a, **k):
        at.api_tokens.revoke(tok)
        return real(*a, **k)
    monkeypatch.setattr(us, "check_upload_bytes", slow)
    monkeypatch.setattr(ws, "save_bytes_for_key", lambda *a, **k: pytest.fail("Token 已經撤銷，檔案還是存進去了"))
    err, res = _call(c, tok, "workspace_upload_inline", {"filename": "a.txt", "content_base64": base64.b64encode(b"hi").decode()})
    assert err and "no longer valid" in res


def test_files_fetched_from_a_device_are_scanned(tmp_path, clamd):  # noqa: F811
    from app.core import mfp_box, mfp_scan
    old = us.get()
    us.save({"av": {"enabled": True, "engine": "clamav", "clamd": clamd}})
    try:
        ok, bad = tmp_path / "ok.pdf", tmp_path / "bad.bin"
        ok.write_bytes(_make_pdf(1))
        bad.write_bytes(us.eicar())
        mfp_scan._scan_sources([ok], "a", "j")
        assert ok.exists()
        with pytest.raises(mfp_box.BoxError) as ei:
            mfp_scan._scan_sources([ok, bad], "a", "j")
        assert ei.value.code == "UPLOAD_BLOCKED" and not bad.exists() and "UPLOAD_BLOCKED" in mfp_scan.MESSAGES
    finally:
        us.save({"av": {"enabled": old["av"]["enabled"], "clamd": old["av"].get("clamd") or ""}})


# ------------------------------------------------------------------- 存取記錄

@pytest.mark.parametrize("q", [
    "token=S3CRET", "%74oken=S3CRET", "t%6Fken=S3CRET", "%2574oken=S3CRET", "access%5Ftoken=S3CRET", "TOKEN=S3CRET",
    "refresh_token=S3CRET", "id-token=S3CRET", "client_secret=S3CRET", "SAMLResponse=S3CRET", "x[token]=S3CRET",
    "a=1&token=S3CRET", "a=1;token=S3CRET", "a=1&%zztoken=S3CRET", "a=%zzS3CRET", "+token+=S3CRET",
    "next=%2Fx%3Ftoken%3DS3CRET", "next=%252Fx%253Ftoken%253DS3CRET", "next=/x?token=S3CRET",
    "S3CRETS3CRETS3CRETS3CRETS3CRET", "a=%0AS3CRET", "%FFtoken=S3CRET",
])
def test_secrets_never_reach_the_log(q):
    out = log_redact.redact_path("/x?" + q)
    assert "S3CRET" not in out and "***" in out, out


@pytest.mark.parametrize("q", ["q=hello&page=2", "next=%2Ftools%2Fpdf-merge", "name=%E5%A0%B1%E5%91%8A", "flag",
                               "next=%2Fx%3Fpage%3D2"])
def test_ordinary_queries_are_kept(q):
    assert log_redact.redact_path("/x?" + q) == "/x?" + q


def test_auditor_view_uses_the_same_masking():
    import inspect
    from app.web import deps
    assert "redact_query(" in inspect.getsource(deps._log_auditor_view)
