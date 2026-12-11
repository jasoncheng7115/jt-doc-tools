"""存取記錄不寫權杖（v1.17.66）。

網頁 Office 伺服器回連 `/wopi/files/…?access_token=…`，權杖只能放在網址上；uvicorn 的存取記錄
原本照樣寫整條網址，等於把能讀寫那份文件的權杖寫進服務記錄（1.17.64～65）。
"""
from __future__ import annotations

import logging

from app.core import log_redact


def _record(path: str) -> logging.LogRecord:
    return logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                             ("192.0.2.10:5000", "GET", path, "1.1", 200), None)


def test_wopi_query_is_dropped():
    r = _record("/wopi/files/u3-" + "a" * 32 + "/contents?access_token=eyJsecret.sig&access_token_ttl=0")
    log_redact.AccessLogRedactor().filter(r)
    msg = r.getMessage()
    assert "eyJsecret" not in msg and "access_token" not in msg
    assert "/wopi/files/u3-" + "a" * 32 + "/contents?…" in msg


def test_secret_parameters_are_masked_elsewhere():
    assert log_redact.redact_path("/x?token=abc&page=2") == "/x?token=***&page=2"
    assert log_redact.redact_path("/x?Access_Token=abc") == "/x?Access_Token=***"
    assert log_redact.redact_path("/tools/a?q=hello") == "/tools/a?q=hello"
    assert log_redact.redact_path("/plain") == "/plain"


def test_installed_on_the_uvicorn_access_logger():
    import app.main  # noqa: F401 —— 匯入時就要掛上
    lg = logging.getLogger("uvicorn.access")
    assert sum(isinstance(f, log_redact.AccessLogRedactor) for f in lg.filters) == 1
    log_redact.install()
    assert sum(isinstance(f, log_redact.AccessLogRedactor) for f in lg.filters) == 1, "重複匯入不可以掛兩次"


def test_real_uvicorn_access_log_has_no_token(tmp_path):
    """實際起一個 uvicorn 打 /wopi/，讀它寫出的存取記錄（不是只測過濾器本身）。"""
    import socket
    import subprocess
    import sys
    import time
    import urllib.error
    import urllib.request

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    env = {**__import__("os").environ, "JTDT_DATA_DIR": str(tmp_path / "data")}
    log = tmp_path / "out.log"
    with open(log, "w") as fh:
        p = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
                              "--port", str(port)], stdout=fh, stderr=subprocess.STDOUT, env=env)
    try:
        for _ in range(120):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1)
                break
            except Exception:
                time.sleep(0.5)
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/wopi/files/u1-{'b' * 32}?access_token=SECRETTOKEN123&access_token_ttl=0",
                                   timeout=10)
        except urllib.error.HTTPError:
            pass
        time.sleep(1)
    finally:
        p.terminate()
        p.wait(timeout=30)
    text = log.read_text(encoding="utf-8", errors="replace")
    assert f"/wopi/files/u1-{'b' * 32}" in text, text[-2000:]
    assert "SECRETTOKEN123" not in text
