"""判斷權限用的來源 IP（v1.17.90）：轉送標頭只有從受信任的代理來的才算，而且從右往左看。

稽核與顯示照舊用 `real_client_ip`（宣稱的位址），兩者不可混用。
"""
from __future__ import annotations

import pytest

from app.core import auth_local, client_ip


class _Req:
    def __init__(self, peer, xff=None):
        from starlette.datastructures import Headers
        self.client = type("C", (), {"host": peer})()
        self.headers = Headers({"x-forwarded-for": xff} if xff is not None else {})


@pytest.fixture
def trust(monkeypatch):
    client_ip.reset_for_tests()
    conf: dict = {"list": [], "auto": frozenset()}
    monkeypatch.setattr(client_ip, "_configured", lambda: conf["list"])
    monkeypatch.setattr(client_ip, "auto_proxies", lambda wait=0.0: conf["auto"])
    yield conf
    client_ip.reset_for_tests()


@pytest.mark.parametrize("peer,xff,want", [
    ("198.51.100.7", None, "198.51.100.7"),
    ("198.51.100.7", "192.0.2.10", "198.51.100.7"),                    # 直接連進來自己帶的：不算
    ("127.0.0.1", "192.0.2.10", "192.0.2.10"),                         # 本機代理
    ("127.0.0.1", "192.0.2.10, 198.51.100.7", "198.51.100.7"),         # 附加模式：最右邊那個才是代理看到的
    ("127.0.0.1", "192.0.2.10, 198.51.100.7, 203.0.113.5", "198.51.100.7"),  # 兩層代理，.5 受信任
    ("203.0.113.5", "198.51.100.7:51234", "198.51.100.7"),             # IIS ARR 帶埠號
    ("::ffff:203.0.113.5", "[2001:db8::7]:443", "2001:db8::7"),
    ("::1", "2001:db8::7", "2001:db8::7"),
    ("127.0.0.1", None, "127.0.0.1"),
    ("127.0.0.1", "garbage", "127.0.0.1"),
    ("127.0.0.1", "192.0.2.10, garbage", "127.0.0.1"),                 # 看不懂就停在那裡，不往左猜
    ("testclient", "192.0.2.10", ""),
])
def test_resolution(trust, peer, xff, want):
    trust["list"] = ["203.0.113.0/29"]
    assert client_ip.trusted_client_ip(_Req(peer, xff)) == want


def test_the_site_address_is_trusted_without_configuration(trust):
    """代理在另一台機器、升級後還沒設定：站台網址解析到的那台就是它。"""
    import ipaddress
    r = _Req("203.0.113.5", "192.0.2.10")
    assert client_ip.trusted_client_ip(r) == "203.0.113.5"
    trust["auto"] = frozenset({ipaddress.ip_address("203.0.113.5")})
    assert client_ip.trusted_client_ip(r) == "192.0.2.10"


def test_auto_proxies_resolves_the_configured_host_once(monkeypatch):
    client_ip.reset_for_tests()
    calls = []
    monkeypatch.setattr(client_ip, "_site_hosts", lambda: ("doc.example.com",))
    monkeypatch.setattr(client_ip.socket, "getaddrinfo",
                        lambda h, *a, **k: calls.append(h) or [(2, 1, 6, "", ("203.0.113.5", 0))])
    assert [str(i) for i in client_ip.auto_proxies(wait=5)] == ["203.0.113.5"]
    client_ip.auto_proxies(wait=5)
    assert calls == ["doc.example.com"]
    monkeypatch.setattr(client_ip, "_AUTO_TTL", -1.0)

    def _down(*a, **k):
        raise OSError("dns down")
    monkeypatch.setattr(client_ip.socket, "getaddrinfo", _down)
    client_ip.auto_proxies(wait=5)
    assert [str(i) for i in client_ip.auto_proxies(wait=5)] == ["203.0.113.5"], "DNS 一時查不到要沿用上一次的"
    client_ip.reset_for_tests()


@pytest.mark.parametrize("bad", ["0.0.0.0/0", "::/0", "0.0.0.0", "abc", "10.0.0.0/99"])
def test_bad_proxy_entries_are_refused(bad):
    with pytest.raises(ValueError):
        client_ip.clean_proxies([bad])
    assert client_ip.clean_proxies("192.0.2.1\n192.0.2.1, 198.51.100.0/24") == ["192.0.2.1", "198.51.100.0/24"]


def test_throttle_keys(trust):
    assert client_ip.throttle_keys(_Req("127.0.0.1", "192.0.2.10")) == ("192.0.2.10",)
    assert client_ip.throttle_keys(_Req("198.51.100.7")) == ("198.51.100.7",)
    assert client_ip.throttle_keys(_Req("198.51.100.7", "192.0.2.10")) == ("198.51.100.7>192.0.2.10", "198.51.100.7")


def _clear():
    from app.core import auth_db, db
    c = auth_db.conn()
    with db.tx(c):
        c.execute("DELETE FROM lockouts")


def test_rotating_a_forged_header_still_gets_locked(admin_session, trust):
    """每次換一個假的來源位址：總量照樣會到頂；被假冒的那個位址不受影響。"""
    from app.core.auth_local import AuthError
    _clear()
    try:
        ith = auth_local._lockout_settings()[2]
        n = 0
        for n in range(ith * auth_local.PEER_FACTOR + 1):
            keys = client_ip.throttle_keys(_Req("198.51.100.7", f"192.0.2.{n % 250}"))
            auth_local.lockout_record_fail(f"nobody{n}", "x", keys)
        with pytest.raises(AuthError):
            auth_local.lockout_precheck("fresh-name", "x", client_ip.throttle_keys(_Req("198.51.100.7", "192.0.2.251")))
        auth_local.lockout_precheck("fresh-name", "x", client_ip.throttle_keys(_Req("127.0.0.1", "192.0.2.1")))
    finally:
        _clear()


def test_success_does_not_wipe_the_total(admin_session, trust):
    from app.core import auth_db
    _clear()
    try:
        keys = client_ip.throttle_keys(_Req("198.51.100.7", "192.0.2.9"))
        auth_local.lockout_record_fail("someone", "x", keys)
        auth_local.lockout_clear("someone", "x", keys)
        left = [r["key"] for r in auth_db.conn().execute("SELECT key FROM lockouts")]
        assert left == ["ip:198.51.100.7"]
    finally:
        _clear()


def test_admin_page_and_api(admin_session):
    from app.core import auth_settings
    c = admin_session[0]
    try:
        assert c.post("/admin/auth-settings/trusted-proxies", json={"trusted_proxies": "0.0.0.0/0"}).status_code == 400
        r = c.post("/admin/auth-settings/trusted-proxies", json={"trusted_proxies": "192.0.2.10\n198.51.100.0/24"})
        assert r.status_code == 200, r.text
        assert auth_settings.get()["trusted_proxies"] == ["192.0.2.10", "198.51.100.0/24"]
        html = c.get("/admin/auth-settings").text
        assert 'id="tpList"' in html and "198.51.100.0/24" in html
        assert "/admin/auth-settings/trusted-proxies" in html, "按鈕要真的接到這支"
    finally:
        c.post("/admin/auth-settings/trusted-proxies", json={"trusted_proxies": ""})
