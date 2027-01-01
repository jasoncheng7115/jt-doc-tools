"""重要的動作之前再確認身分，與本機帳號的密碼期限。"""
from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

import app.main as app_main
from app.core import auth_db, auth_settings, doc_outbox as O, doc_outbox_policy as P, passwords, reauth, sessions, totp, user_manager
from app.core.approval.errors import FlowError
from tests.test_doc_outbox import A, B, do, env, new, pack  # noqa: F401

PW = "UserPass1234"
_hash = passwords.hash_password                             # `env` 會把它換成假的


@pytest.fixture(autouse=True)
def _clean():
    reauth._fails.clear()
    reauth._used.clear()
    yield
    auth_settings.save({**auth_settings.get(), "password_max_age_days": 0}) if auth_settings.is_enabled() else None


def sid(client) -> str:
    return sessions._hash(client.cookies.get(sessions.COOKIE_NAME))


def age(client, seconds=3600) -> None:
    """把這個登入工作階段變成很久以前登入的。"""
    c = auth_db.conn()
    c.execute("UPDATE sessions SET created_at=created_at-?, confirmed_at=NULL WHERE token_hash=?", (seconds, sid(client)))
    c.commit()


def set_pw(uid, pw=PW) -> None:
    c = auth_db.conn()
    c.execute("UPDATE users SET password_hash=? WHERE id=?", (_hash(pw), uid))
    c.commit()


@pytest.fixture
def user(admin_session):
    """一個本機帳號與它的登入工作階段（登入很久了）。"""
    uid = user_manager.create_local(f"ra_{time.time_ns()}", "ra", PW)
    tok, _ = sessions.issue(uid, remember=False, ip="127.0.0.1", ua="pytest")
    c = TestClient(app_main.app)
    c.cookies.set(sessions.COOKIE_NAME, tok)
    age(c)
    return uid, c


def answer(c, v, want=200):
    r = c.post("/me/reauth", json={"answer": v})
    assert r.status_code == want, r.text
    return r.json()


# ------------------------------------------------------------------ 確認
def test_a_fresh_login_counts_and_an_old_one_does_not(user):
    _uid, c = user
    assert c.get("/me/reauth").json()["left"] == 0
    assert answer(c, PW)["left"] == 600
    assert c.get("/me/reauth").json()["left"] > 590


def test_wrong_password_and_lock_after_five(user):
    _uid, c = user
    for _ in range(5):
        assert answer(c, "wrong-pass", 400)["code"] == "wrong"
    assert answer(c, PW, 429)["code"] == "locked"          # 對的也不收：不可以繼續猜
    assert c.get("/me/reauth").json()["left"] == 0


@pytest.mark.parametrize("bad", [None, 1, [], {"a": 1}, "", "x" * 5000])
def test_odd_answers_are_just_wrong(user, bad):
    _uid, c = user
    assert c.post("/me/reauth", json={"answer": bad}).status_code in (400, 413)
    assert c.get("/me/reauth").json()["left"] == 0


def test_another_computer_is_not_confirmed(user):
    uid, c = user
    tok, _ = sessions.issue(uid, remember=False, ip="127.0.0.1", ua="other")
    other = TestClient(app_main.app)
    other.cookies.set(sessions.COOKIE_NAME, tok)
    age(other)
    answer(c, PW)
    assert other.get("/me/reauth").json()["left"] == 0


def test_totp_users_need_the_code_and_it_works_once(user):
    import pyotp
    uid, c = user
    secret = pyotp.random_base32()
    db = auth_db.conn()
    db.execute("UPDATE users SET totp_enabled=1, totp_secret=? WHERE id=?", (secret, uid))
    db.commit()
    assert c.get("/me/reauth").json()["method"] == "totp"
    answer(c, PW, 400)                                      # 有兩步驟驗證的人不可以只用密碼
    code = pyotp.TOTP(totp.get_secret(uid)).now()
    answer(c, code)
    age(c)
    answer(c, code, 400)                                    # 同一組驗證碼不可以用第二次


def test_sso_users_without_totp_must_log_in_again(user):
    uid, c = user
    db = auth_db.conn()
    db.execute("UPDATE users SET source='oidc', password_hash=NULL WHERE id=?", (uid,))
    db.commit()
    assert c.get("/me/reauth").json()["method"] == "login"
    assert answer(c, "anything", 400)["code"] == "login"


def test_not_logged_in(user):
    assert TestClient(app_main.app).post("/me/reauth", json={"answer": PW}, follow_redirects=False).status_code in (302, 303, 401, 403)


def test_changing_two_step_needs_confirmation(user):
    """拿到別人的登入工作階段，不可以換成自己的驗證碼。"""
    _uid, c = user
    for path in ("/me/2fa/start", "/me/2fa/disable"):
        r = c.post(path, json={}, headers={"Accept": "application/json"})
        assert r.status_code == 403 and r.json()["code"] == "REAUTH_REQUIRED", (path, r.text)
    answer(c, PW)
    assert c.post("/me/2fa/start", json={}).status_code == 200


# ------------------------------------------------------------------ 公文
def test_approve_number_and_package_ask_again(env):
    e = env
    for n in "HMC":
        set_pw(e.ids[n])
    it = do(e, "H", new(e), "submit")                       # 送核不問
    age(e.c["M"]); age(e.c["C"]); age(e.c["H"])
    r = do(e, "M", it, "approve", 403)
    assert r["code"] == "REAUTH_REQUIRED" and r["detail"]["method"] == "password"
    assert O.store.get_case(it["id"])["state"] == "reviewing"
    answer(e.c["M"], PW)
    it = do(e, "M", it, "approve")
    assert do(e, "C", it, "number", 403)["code"] == "REAUTH_REQUIRED"
    answer(e.c["C"], PW)
    it = do(e, "C", it, "number")
    age(e.c["C"])
    assert pack(e, it, want=403)["code"] == "REAUTH_REQUIRED"
    answer(e.c["C"], PW)
    pack(e, it)
    age(e.c["C"])
    assert e.c["C"].get(f"{B}/items/{it['id']}/pdf").status_code in (200, 503)   # 看內容不問


def test_outsiders_learn_nothing_from_the_prompt(env):
    e = env
    it = do(e, "H", new(e), "submit")
    age(e.c["X"])
    assert do(e, "X", it, "approve", 404)["code"] != "REAUTH_REQUIRED"


def test_the_prompt_is_not_recorded_as_denied_access(env, monkeypatch):
    """網頁上接著會問密碼，不是被擋下的存取；真的沒有權限的照記。"""
    from app.core import access_audit
    e, seen = env, []
    monkeypatch.setattr(access_audit, "log_denied", lambda reason, **k: seen.append(reason) or True)
    it = do(e, "H", new(e), "submit")
    age(e.c["M"])
    assert do(e, "M", it, "approve", 403)["code"] == "REAUTH_REQUIRED" and seen == []
    assert e.c["H"].get(f"{A}/state").status_code == 403 and len(seen) == 1


def test_api_tokens_cannot_approve(env):
    from app.core.api_tokens import api_tokens
    e = env
    it = do(e, "H", new(e), "submit")
    tok = api_tokens.create("t")
    try:
        api_tokens.assign_owner(tok.token, e.ids["M"])
        c = TestClient(app_main.app)
        r = c.post(f"{B}/items/{it['id']}/approve", json={"rev": it["rev"]}, headers={"Authorization": f"Bearer {tok.token}"},
                   follow_redirects=False)
        assert r.status_code in (302, 401, 403), r.text
        assert O.store.get_case(it["id"])["state"] == "reviewing"
    finally:
        api_tokens.revoke(tok.token)


def test_admin_changes_ask_and_switching_it_off_too(env):
    e, c = env, env.c["admin"]
    age(c)
    flow = {"name": "x", "enabled": True, "units": [], "applicants": [], "stages": [
        {"name": "決行", "rule": "any", "n": 1, "candidates": [{"type": "user", "key": str(e.ids["M"])}]}]}
    for m, path, body in (("put", f"{A}/settings", {"reauth": False}), ("put", f"{A}/settings", {"retention_days": 1}),
                          ("post", f"{A}/flows", flow), ("put", "/admin/doc-inbox/api/units/" + e.a, {"managers": []}),
                          ("post", "/admin/doc-inbox/api/units", {"name": "新單位"})):
        r = getattr(c, m)(path, json=body)
        assert r.status_code == 403 and r.json()["code"] == "REAUTH_REQUIRED", (path, r.status_code, r.text)
    assert P.reauth_on() is True
    answer(c, "TestAdmin1234", 200) if _real_admin(e) else None
    assert c.put(f"{A}/settings", json={"reauth": "no"}).status_code == 400
    assert c.put(f"{A}/settings", json={"reauth": False}).json()["reauth"] is False
    age(c)
    assert c.post(f"{A}/flows", json=flow).status_code == 200            # 關掉之後不再問


def _real_admin(e) -> bool:
    uid = auth_db.conn().execute("SELECT id FROM users WHERE username='jtdt-admin'").fetchone()["id"]
    set_pw(uid, "TestAdmin1234")
    return True


def test_reauth_stays_on_when_the_settings_are_unreadable_or_old(env):
    P._path().write_text("{broken", encoding="utf-8")
    assert P.reauth_on() is True
    P._path().write_text(json.dumps({"enabled": True}), encoding="utf-8")   # 上一版存的設定檔
    assert P.reauth_on() is True


def test_directory_password_check_is_not_a_login(user, monkeypatch):
    """LDAP / AD 帳號再確認密碼：只驗密碼，不同步帳號、不改上次登入、不多記一筆登入成功。"""
    from app.core import audit_db, auth_ldap
    uid, c = user
    db = auth_db.conn()
    db.execute("UPDATE users SET source='ldap', external_dn='CN=ra,DC=example,DC=com', last_login_at=123 WHERE id=?", (uid,))
    db.commit()
    dn = ["cn=RA,dc=example,dc=com"]

    class Conn:
        bound = True

        def __init__(self, *a, password="", **k):
            self.ok = password == PW

        def open(self, **k):
            pass

        def bind(self, **k):
            if not self.ok:
                raise RuntimeError("invalidCredentials")

        def unbind(self):
            pass
    import ldap3
    monkeypatch.setattr(ldap3, "Connection", Conn)
    monkeypatch.setattr(auth_settings, "get_backend", lambda: "ldap")
    monkeypatch.setattr(auth_ldap, "_resolve_backend_and_cfg", lambda: ("ldap", {}))
    monkeypatch.setattr(auth_ldap, "_build_server", lambda cfg: None)
    monkeypatch.setattr(auth_ldap, "_search_ldap_user", lambda u, cfg: {"user_dn": dn[0]})
    monkeypatch.setattr(auth_ldap, "_sync_directory_user", lambda *a: pytest.fail("不可以同步"))
    seen = []
    monkeypatch.setattr(audit_db, "log_event", lambda event, **k: seen.append(event))
    assert answer(c, "nope", 400)["code"] == "wrong"
    assert answer(c, PW)["left"] == 600
    assert "login_success" not in seen and seen[-1] == "reauth"
    assert db.execute("SELECT last_login_at FROM users WHERE id=?", (uid,)).fetchone()[0] == 123
    def down(self, **k):
        raise LDAPSocketOpenError("no route")
    from ldap3.core.exceptions import LDAPSocketOpenError
    monkeypatch.setattr(Conn, "open", down)                # 目錄連不上：不是打錯密碼，不算次數
    age(c)
    for _ in range(7):
        assert answer(c, PW, 503)["code"] == "unavailable"
    monkeypatch.setattr(Conn, "open", lambda self, **k: None)
    assert answer(c, PW)["left"] == 600
    dn[0] = "CN=someone,DC=example,DC=com"                 # 同名但目錄裡已經是另一個人
    age(c)
    for _ in range(7):                                     # 密碼是對的：不算答錯，不會變成鎖定
        assert answer(c, PW, 400)["code"] == "login"


def test_admin_unlock_clears_the_confirmation_lock(user, admin_session):
    uid, c = user
    name = auth_db.conn().execute("SELECT username FROM users WHERE id=?", (uid,)).fetchone()[0]
    for url, body in ((f"/admin/users/{uid}/unlock", None), ("/admin/auth-settings/unlock-all", None),
                      ("/admin/auth-settings/unlock-key", {"key": f"user:{name.lower()}"})):
        for _ in range(5):
            reauth._fails.setdefault(uid, []).append(time.time())
        assert answer(c, PW, 429)["code"] == "locked"
        assert admin_session[0].post(url, json=body).status_code == 200
        assert answer(c, PW)["left"] == 600


@pytest.mark.parametrize("which", ["outbox", "inbox"])
def test_settings_are_saved_together_or_not_at_all(env, which):
    from app.core import doc_inbox_policy
    mod = P if which == "outbox" else doc_inbox_policy
    before = (mod.retention_days(), mod.is_enabled())
    for bad in ({"retention_days": 180, "enabled": "true"}, {"retention_days": -1, "enabled": False},
                {"retention_days": True}):
        with pytest.raises(FlowError):
            mod.save_settings(bad)
        assert (mod.retention_days(), mod.is_enabled()) == before
    assert mod.save_settings({"retention_days": 180}) == {"retention_days": [before[0], 180]}
    assert mod.save_settings({}) == {} and mod.retention_days() == 180


# ------------------------------------------------------------------ 密碼期限
def old_password(uid, days) -> None:
    c = auth_db.conn()
    c.execute("UPDATE users SET password_changed_at=? WHERE id=?", (time.time() - days * 86400, uid))
    c.commit()


def limit(days) -> None:
    auth_settings.save({**auth_settings.get(), "password_max_age_days": days})


def test_no_limit_by_default(user):
    uid, c = user
    old_password(uid, 4000)
    assert c.get("/", follow_redirects=False).status_code == 200


def test_expired_password_only_allows_changing_it(user):
    uid, c = user
    old_password(uid, 181)
    limit(180)
    r = c.get("/", headers={"Accept": "text/html,*/*;q=0.8"}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/password-expired"
    for call in (c.get("/doc-outbox/api/items", follow_redirects=False), c.post("/me/2fa/start", follow_redirects=False)):
        assert call.status_code == 403 and call.json()["code"] == "PASSWORD_EXPIRED"     # fetch 不可以收到換密碼頁
    r = c.get("/me/reauth", headers={"Accept": "application/json", "X-Requested-With": "fetch"}, follow_redirects=False)
    assert r.status_code in (302, 403)
    page = c.get("/password-expired")
    assert page.status_code == 200 and "/change-password" in page.text
    r = c.post("/change-password", json={"old_password": PW, "new_password": "Another-Pass-99", "new_password_confirm": "Another-Pass-99"})
    if r.status_code == 422:
        r = c.post("/change-password", data={"old_password": PW, "new_password": "Another-Pass-99", "new_password_confirm": "Another-Pass-99"})
    assert r.status_code in (200, 302, 303), r.text
    at = auth_db.conn().execute("SELECT password_changed_at FROM users WHERE id=?", (uid,)).fetchone()[0]
    assert time.time() - at < 60


def test_limit_does_not_touch_directory_accounts_or_recent_passwords(user):
    uid, c = user
    limit(180)
    old_password(uid, 179)
    assert c.get("/", follow_redirects=False).status_code == 200
    old_password(uid, 400)
    db = auth_db.conn()
    db.execute("UPDATE users SET source='oidc' WHERE id=?", (uid,))
    db.commit()
    assert c.get("/", follow_redirects=False).status_code == 200


def test_any_password_change_resets_the_clock(user):
    uid, _c = user
    old_password(uid, 400)
    set_pw(uid, "Whatever-Pass-1")                           # 不管是哪一支程式改的，觸發程序都會記
    at = auth_db.conn().execute("SELECT password_changed_at FROM users WHERE id=?", (uid,)).fetchone()[0]
    assert time.time() - at < 60
