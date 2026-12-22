"""站台預設語言（v1.17.86）。

v1.17.84 改成沒選過語言的人看瀏覽器語言，瀏覽器英文優先的人在既有站台升級後，
介面從繁中變成英文。判準：**既有站台升級後，瀏覽器看不出要用哪種語言的人看到的還是繁中**，
瀏覽器是日文 / 泰文的照樣用自己的語言。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.core import ui_locale as L


class _Req:
    def __init__(self, al=None, cookie=None):
        self.cookies = {"jtdt_locale": cookie} if cookie else {}
        self.headers = {"accept-language": al} if al is not None else {}


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    L._site_cache = None
    yield tmp_path
    L._site_cache = None


@pytest.mark.parametrize("db", ["auth.sqlite", "audit.sqlite", "jobs.sqlite"])
def test_an_upgraded_site_stays_in_traditional_chinese(data, db):
    (data / db).write_bytes(b"")
    L.init_site_default()
    assert L.site_default() == L.FOLLOW_BROWSER_ZH
    for al in ("en-US,en;q=0.9", "en-US,en;q=0.9,zh-TW;q=0.8", "zh-TW", "zh-CN", "de-DE"):
        assert L.resolve(_Req(al)) == "zh-Hant", al
    assert L.resolve(_Req("th-TH,th;q=0.9,en;q=0.8")) == "th"
    assert L.resolve(_Req("en-US,ja;q=0.5")) == "ja"
    assert L.resolve(_Req("en-US", cookie="th")) == "th", "自己選過的仍然優先"


def test_a_new_site_follows_the_browser(data):
    L.init_site_default()
    assert L.site_default() == L.FOLLOW_BROWSER
    assert L.resolve(_Req("en-US")) == "en"
    assert L.resolve(_Req("th")) == "th"
    # 第二次啟動時資料庫已經在了，不可以因此改成繁中
    (data / "auth.sqlite").write_bytes(b"")
    L.init_site_default()
    assert L.site_default() == L.FOLLOW_BROWSER


def test_the_admin_choice_survives_a_restart(data):
    (data / "auth.sqlite").write_bytes(b"")
    L.set_site_default("ja")
    L.init_site_default()
    assert L.resolve(_Req("en-US")) == "ja"
    assert L.resolve(_Req()) == L.DEFAULT_LOCALE, "沒有語言標頭（API、命令列）不受影響"


def test_a_broken_file_falls_back_to_the_browser(data):
    p = L._site_default_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\xff\xfe\x00")
    assert L.site_default() == L.FOLLOW_BROWSER
    with pytest.raises(ValueError):
        L.set_site_default("xx")


def test_startup_decides_before_any_database_is_created():
    """分辨既有站台靠「資料庫在不在」，所以一定要排在建資料庫之前。"""
    import inspect
    from app import main
    src = inspect.getsource(main._startup)
    assert 0 < src.index("init_site_default()") < src.index("auth_db.init()")


def test_admin_endpoint(auth_off):
    from app.main import app
    before = L.site_default()
    try:
        with TestClient(app) as c:
            assert c.post("/admin/branding/default-locale", json={"locale": "xx"}).status_code == 400
            assert c.post("/admin/branding/default-locale", json=[]).status_code == 400
            r = c.post("/admin/branding/default-locale", json={"locale": "zh-Hant"})
            assert r.json() == {"ok": True, "default_locale": "zh-Hant"}
            assert c.get("/admin/api/branding").json()["default_locale"] == "zh-Hant"
            en = {"Accept-Language": "en-US"}
            assert 'lang="zh-Hant"' in c.get("/", headers=en).text[:600]
            c.post("/admin/branding/default-locale", json={"locale": "browser"})
            assert 'lang="en"' in c.get("/", headers=en).text[:600]
    finally:
        L.set_site_default(before)
