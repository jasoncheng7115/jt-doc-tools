"""「設定檔裡的密碼加密存放」（v1.17.76，選用、預設不啟用）。

使用者 2026-12-18：LDAP 綁定密碼與遠端 OCR 權杖要能加密存放，但**預設不啟用**（「影響太大」）——
金鑰 `.session_secret` 遺失時兩個欄位會解不開，LDAP / AD 登入與遠端 OCR 停擺。

判準：
* 預設（沒有開關檔）照舊寫明文，升級不動既有設定；
* 打開後檔案裡是 `enc:v1:` 密文、讀出來是明文；關掉時解密寫回；
* 金鑰換掉時讀到空字串、狀態標「解不開」，改別的設定**不可以**把那份密文洗掉；
* 設定備份匯出是明文，匯入照**目標機器**的開關決定加不加密；
* 設定頁的開關只收布林、只給管理員，稽核不含密碼。
"""
from __future__ import annotations

import json
import os

import pytest

os.environ.setdefault("JTDT_CSRF_DISABLE", "1")

PW = "Bind-Pass-Example-7d1"
TOKEN = "tok_example_0123456789abcdef"


@pytest.fixture
def env(tmp_path, monkeypatch):
    from app.config import settings
    from app.core import auth_settings, ocr_remote_settings, secret_storage
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(ocr_remote_settings, "_FILE", tmp_path / "ocr_remote.json")
    monkeypatch.setattr(auth_settings, "_CACHE", None)
    yield tmp_path, auth_settings, ocr_remote_settings, secret_storage
    auth_settings._CACHE = None


def _seed(auth_settings, ocr_remote_settings):
    s = auth_settings.get()
    s["backend"] = "ldap"
    s["ldap"]["service_password"] = PW
    auth_settings.save(s)
    ocr_remote_settings.update(url="http://ocr.example.test:8766", token=TOKEN, enabled=True)


def _disk(tmp):
    a = json.loads((tmp / "auth_settings.json").read_text(encoding="utf-8"))["ldap"]["service_password"]
    o = json.loads((tmp / "ocr_remote.json").read_text(encoding="utf-8"))["token"]
    return a, o


def test_default_off_keeps_plaintext_and_upgrade_does_not_touch(env):
    tmp, a, o, ss = env
    _seed(a, o)
    assert ss.enabled() is False
    assert _disk(tmp) == (PW, TOKEN), "預設不加密：照舊寫明文"
    a._CACHE = None
    assert a.get()["ldap"]["service_password"] == PW and o.get()["token"] == TOKEN
    st = ss.status()
    assert st["enabled"] is False and all(f["set"] and not f["encrypted"] for f in st["fields"])


def test_enable_encrypts_and_disable_decrypts(env):
    tmp, a, o, ss = env
    _seed(a, o)
    st = ss.set_enabled(True)
    disk_pw, disk_tok = _disk(tmp)
    assert disk_pw.startswith("enc:v1:") and PW not in disk_pw
    assert disk_tok.startswith("enc:v1:") and TOKEN not in disk_tok
    assert PW not in (tmp / "auth_settings.json").read_text(encoding="utf-8")
    assert all(f["encrypted"] and not f["unreadable"] for f in st["fields"])
    a._CACHE = None
    assert a.get()["ldap"]["service_password"] == PW, "讀出來一律是明文（auth_ldap 等十幾處不用改）"
    assert o.get()["token"] == TOKEN and o.is_enabled_and_configured()
    # 打開時新存的也加密
    s = a.get(); s["ldap"]["service_password"] = "Changed-Pass-2"; a.save(s)
    assert _disk(tmp)[0].startswith("enc:v1:")
    ss.set_enabled(False)
    assert _disk(tmp) == ("Changed-Pass-2", TOKEN), "關掉時解密寫回"


def test_lost_key_reads_empty_and_keeps_the_ciphertext(env):
    tmp, a, o, ss = env
    _seed(a, o)
    ss.set_enabled(True)
    before = _disk(tmp)
    (tmp / ".session_secret").write_bytes(os.urandom(32))   # 金鑰換掉（只搬設定檔、沒搬金鑰）
    a._CACHE = None
    assert a.get()["ldap"]["service_password"] == "" and o.get()["token"] == ""
    st = ss.status()
    assert all(f["unreadable"] for f in st["fields"]), st
    # 改別的設定、或重新套用開關，都不可以把解不開的密文洗掉（金鑰找回來還能用）
    s = a.get(); s["lockout_threshold"] = 7; a.save(s)
    o.update(timeout_s=60)
    ss.apply()
    ss.set_enabled(False)
    assert _disk(tmp) == before
    # 管理員重新輸入就恢復
    s = a.get(); s["ldap"]["service_password"] = "Re-Entered-3"; a.save(s)
    a._CACHE = None
    assert a.get()["ldap"]["service_password"] == "Re-Entered-3"


def test_settings_backup_exports_plaintext_and_import_follows_target_toggle(env):
    tmp, a, o, ss = env
    from app.core import settings_export as se
    _seed(a, o)
    ss.set_enabled(True)
    for name, plain, path in (("auth_settings.json", PW, ("ldap", "service_password")),
                              ("ocr_remote.json", TOKEN, ("token",))):
        blob = json.loads(se._rekey_export_blob(name))
        v = blob
        for k in path:
            v = v[k]
        assert v == plain, f"{name}：備份裡要是明文（別台的金鑰解不開密文）"
        # 匯入到「開關打開」的機器：加密
        target = tmp / name
        target.write_text(json.dumps(blob), encoding="utf-8")
        se._rekey_after_import(target)
        v = json.loads(target.read_text(encoding="utf-8"))
        for k in path:
            v = v[k]
        assert v.startswith("enc:v1:")
    # 匯入到「開關關著」的機器：明文
    ss.set_enabled(False)
    blob = se._rekey_export_blob("ocr_remote.json")
    target = tmp / "ocr_remote.json"
    target.write_text(blob, encoding="utf-8")
    se._rekey_after_import(target)
    assert json.loads(target.read_text(encoding="utf-8"))["token"] == TOKEN
    # 開關本身跟著「認證設定」分類備份
    assert "secret_storage.json" in next(c for c in se.CATEGORIES if c["id"] == "auth")["items"]


def test_admin_toggle_endpoint(admin_session):
    from app.core import audit_db, secret_storage
    c, _, _ = admin_session
    try:
        assert c.post("/admin/auth-settings/secret-storage", json={"enabled": "yes"}).status_code == 400
        r = c.post("/admin/auth-settings/secret-storage", json={"enabled": True})
        assert r.status_code == 200 and r.json()["enabled"] is True and secret_storage.enabled()
        page = c.get("/admin/auth-settings").text
        assert 'id="ssEnabled" checked' in page and "設定檔裡的密碼加密存放" in page
        import time
        row = None
        for _ in range(100):      # 稽核是背景寫入：等那一筆出現
            row = audit_db.conn().execute(
                "SELECT details_json FROM audit_events WHERE event_type='settings_change' "
                "AND target='secret_storage' ORDER BY id DESC LIMIT 1").fetchone()
            if row:
                break
            time.sleep(0.1)
        assert row, "開關要寫稽核"
        details = json.loads(row[0])
        assert details["encrypt_secrets"] is True and set(details["fields"]) == {"ldap", "ocr_remote"}
    finally:
        c.post("/admin/auth-settings/secret-storage", json={"enabled": False})
    assert secret_storage.enabled() is False


def test_toggle_is_admin_only(admin_session):
    from fastapi.testclient import TestClient
    from app.main import app
    anon = TestClient(app)
    r = anon.post("/admin/auth-settings/secret-storage", json={"enabled": True}, follow_redirects=False)
    assert r.status_code in (302, 303, 401, 403)
    from app.core import secret_storage
    assert secret_storage.enabled() is False
