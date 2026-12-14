"""通知信的 SMTP 加密與憑證（v1.17.72，原始碼掃描「Insecure Transport: Mail Transmission」；使用者決定的作法）。

* 「外部 SMTP 帳號」與「內部轉送主機」：STARTTLS / SSL 預設**驗證憑證**（`ssl.create_default_context()`）；
  勾「不驗證憑證（自簽憑證用）」（`smtp_insecure_tls`）才不驗證。
* 升級時**既有的郵件設定自動勾上**不驗證（已經填了 SMTP 主機、設定檔裡沒有這個欄位）—— 行為不變、不會突然寄不出；
  新設定預設不勾。
* 加密選「不加密」又填了帳號：要勾「我了解帳密會以明文傳送」（`smtp_allow_plain_auth`）才存得了（400）、寄得出
  （寄信時拒絕、不送帳密）。升級時既有的這種設定自動勾上；不填帳密的內部轉送不受影響。
* 「直接投遞」（自己查 MX）維持機會性 TLS、不驗證（收件方事先不知道，硬性要求會寄不出），不在這兩個選項的範圍。
"""
from __future__ import annotations

import json
import ssl

import pytest

from app.core import notify_channels as nc, notify_settings as ns


@pytest.fixture(autouse=True)
def _data_dir(tmp_path, monkeypatch):
    d = tmp_path / "data"
    d.mkdir()
    monkeypatch.setattr("app.config.settings.data_dir", d)
    ns.invalidate_cache()
    yield d
    ns.invalidate_cache()


def _write_legacy(d, email: dict):
    (d / "notify_settings.json").write_text(json.dumps({"enabled": True, "channels": {"email": email}}),
                                            encoding="utf-8")
    ns.invalidate_cache()


# ---------------- 升級：既有設定自動勾上，行為不變 ----------------

def test_new_installs_verify_certificates_by_default():
    em = ns.get()["channels"]["email"]
    assert em["smtp_insecure_tls"] is False and em["smtp_allow_plain_auth"] is False


def test_existing_mail_settings_keep_working_after_upgrade(_data_dir):
    _write_legacy(_data_dir, {"enabled": True, "smtp_mode": "auth", "smtp_host": "mail.example.com",
                              "smtp_port": 587, "smtp_tls": "starttls", "smtp_username": "bot"})
    em = ns.get()["channels"]["email"]
    assert em["smtp_insecure_tls"] is True, "升級前沒有驗證憑證：自動勾上，不會突然寄不出"
    assert em["smtp_allow_plain_auth"] is False, "有加密就不需要明文同意"


def test_existing_plaintext_auth_keeps_working_after_upgrade(_data_dir):
    _write_legacy(_data_dir, {"enabled": True, "smtp_mode": "auth", "smtp_host": "mail.example.com",
                              "smtp_port": 25, "smtp_tls": "none", "smtp_username": "bot"})
    em = ns.get()["channels"]["email"]
    assert em["smtp_allow_plain_auth"] is True and em["smtp_insecure_tls"] is True


def test_upgrade_does_not_touch_unconfigured_or_already_decided_settings(_data_dir):
    _write_legacy(_data_dir, {"enabled": False, "smtp_host": "", "smtp_tls": "none", "smtp_username": ""})
    em = ns.get()["channels"]["email"]
    assert em["smtp_insecure_tls"] is False and em["smtp_allow_plain_auth"] is False, "沒設定過郵件的不算既有"
    _write_legacy(_data_dir, {"smtp_host": "mail.example.com", "smtp_insecure_tls": False,
                              "smtp_tls": "none", "smtp_username": "bot", "smtp_allow_plain_auth": False})
    em = ns.get()["channels"]["email"]
    assert em["smtp_insecure_tls"] is False and em["smtp_allow_plain_auth"] is False, "已經有欄位＝管理員決定過，不改"


def test_relay_without_account_is_not_affected(_data_dir):
    _write_legacy(_data_dir, {"smtp_mode": "relay", "smtp_host": "relay.example.com", "smtp_tls": "none",
                              "smtp_username": ""})
    assert ns.get()["channels"]["email"]["smtp_allow_plain_auth"] is False


# ---------------- 存檔：不加密又填帳號要明確同意 ----------------

def test_plaintext_auth_needs_explicit_consent_to_save():
    base = {"enabled": True, "smtp_mode": "auth", "smtp_host": "mail.example.com", "smtp_tls": "none",
            "smtp_username": "bot", "smtp_password": "pw"}
    with pytest.raises(ns.NotifySettingsError):
        ns.save({"channels": {"email": base}})
    assert ns.get()["channels"]["email"]["smtp_host"] == "", "被拒絕的設定不可以存進去"
    ns.save({"channels": {"email": {**base, "smtp_allow_plain_auth": True}}})
    assert ns.get()["channels"]["email"]["smtp_allow_plain_auth"] is True
    # 不填帳號的內部轉送、或有加密：不需要同意
    ns.save({"channels": {"email": {**base, "smtp_mode": "relay", "smtp_username": "", "smtp_allow_plain_auth": False}}})
    ns.save({"channels": {"email": {**base, "smtp_tls": "starttls", "smtp_username": "bot", "smtp_allow_plain_auth": False}}})


def test_save_route_returns_400_without_consent(admin_session):
    admin, *_ = admin_session
    r = admin.post("/admin/notify/save", json={"channels": {"email": {
        "enabled": True, "smtp_mode": "auth", "smtp_host": "mail.example.com", "smtp_tls": "none",
        "smtp_username": "bot", "smtp_password": "pw", "smtp_allow_plain_auth": False}}})
    assert r.status_code == 400, r.text
    assert "明文" in r.text


# ---------------- 寄信：憑證驗證與明文帳密 ----------------

class _Rec:
    def __init__(self):
        self.calls = []


def _fake_smtp(rec, *, ssl_mode=False):
    class Fake:
        def __init__(self, host, port, timeout=None, local_hostname=None, context=None):
            rec.calls.append(("connect", "ssl" if ssl_mode else "plain", context))

        def ehlo(self):
            pass

        def starttls(self, context=None, **kw):
            rec.calls.append(("starttls", context))

        def login(self, u, p):
            rec.calls.append(("login", u))

        def send_message(self, msg, *a, **k):
            rec.calls.append(("send",))

        def has_extn(self, name):
            return False

        def quit(self):
            pass
    return Fake


def _cfg(**kw):
    c = {"smtp_mode": "auth", "smtp_host": "mail.example.com", "smtp_port": 587, "smtp_tls": "starttls",
         "smtp_username": "bot", "smtp_password": "pw", "smtp_from": "bot@example.com", "email_to": "x@example.com",
         "smtp_insecure_tls": False, "smtp_allow_plain_auth": False}
    c.update(kw)
    return c


def _verifying(ctx) -> bool:
    return isinstance(ctx, ssl.SSLContext) and ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname


def test_starttls_verifies_the_server_certificate_by_default(monkeypatch):
    import smtplib
    rec = _Rec()
    monkeypatch.setattr(smtplib, "SMTP", _fake_smtp(rec))
    nc.send_email(_cfg(), "s", "t")
    st = [c for c in rec.calls if c[0] == "starttls"]
    assert st and _verifying(st[0][1]), rec.calls


def test_ssl_mode_verifies_the_server_certificate_by_default(monkeypatch):
    import smtplib
    rec = _Rec()
    monkeypatch.setattr(smtplib, "SMTP_SSL", _fake_smtp(rec, ssl_mode=True))
    nc.send_email(_cfg(smtp_tls="ssl", smtp_port=465), "s", "t")
    conn = [c for c in rec.calls if c[0] == "connect"]
    assert conn and _verifying(conn[0][2]), rec.calls


def test_insecure_option_skips_verification(monkeypatch):
    import smtplib
    rec = _Rec()
    monkeypatch.setattr(smtplib, "SMTP", _fake_smtp(rec))
    nc.send_email(_cfg(smtp_insecure_tls=True), "s", "t")
    ctx = [c for c in rec.calls if c[0] == "starttls"][0][1]
    assert isinstance(ctx, ssl.SSLContext) and ctx.verify_mode == ssl.CERT_NONE and not ctx.check_hostname


def test_plaintext_login_is_refused_without_consent(monkeypatch):
    import smtplib
    rec = _Rec()
    monkeypatch.setattr(smtplib, "SMTP", _fake_smtp(rec))
    with pytest.raises(RuntimeError) as ei:
        nc.send_email(_cfg(smtp_tls="none", smtp_port=25), "s", "t")
    assert "明文" in str(ei.value)
    assert not [c for c in rec.calls if c[0] == "login"], "沒同意就不可以送出帳密"
    rec.calls.clear()
    nc.send_email(_cfg(smtp_tls="none", smtp_port=25, smtp_allow_plain_auth=True), "s", "t")
    assert [c for c in rec.calls if c[0] == "login"] and [c for c in rec.calls if c[0] == "send"]


def test_relay_without_account_still_sends_in_plaintext(monkeypatch):
    import smtplib
    rec = _Rec()
    monkeypatch.setattr(smtplib, "SMTP", _fake_smtp(rec))
    nc.send_email(_cfg(smtp_mode="relay", smtp_tls="none", smtp_username="", smtp_password="", smtp_port=25), "s", "t")
    assert [c for c in rec.calls if c[0] == "send"] and not [c for c in rec.calls if c[0] == "login"]
