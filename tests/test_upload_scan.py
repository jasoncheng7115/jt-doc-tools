"""上傳檔案檢查（v1.17.77）：病毒碼掃描（ClamAV / Microsoft Defender）＋文件規則（YARA-X）。

使用者 2026-12-18 的決定：兩層都選用、預設關閉；YARA-X 預設不裝；病毒碼判定有毒拒收；
**掃毒服務連不上時放行並警告**（稽核＋通知管理員）；Windows 用 Defender。

判準（全部對真的上傳端點打，不只測函式）：
* 預設關閉：防毒測試字串照樣上傳成功、不寫稽核；
* 開了病毒碼掃描：有毒 → 400 並講原因、寫 `upload_blocked`、端點沒有執行；乾淨的照常；
* clamd 連不上 / 超過上限 → 放行、寫 `upload_unscanned`，通知管理員 30 分鐘內只一次；
* 文件規則命中只寫 `upload_rule_match`，不擋；自訂規則目錄壞掉的檔案跳過並回報；
* Defender：回傳碼 2＝有毒（讀 Threat 那一行）、0＝乾淨、其他＝未掃描；
* 涵蓋範圍（每一條路由、MCP、原始碼不放測試字串）在 test_upload_scan_coverage.py；
  `jtdt rules` / `jtdt av` 在 test_upload_scan_cli.py。
"""
from __future__ import annotations

import re
import json
import os
import socket
import socketserver
import struct
import sys
import threading
import time
from pathlib import Path

import pytest

os.environ.setdefault("JTDT_CSRF_DISABLE", "1")

from app.core import upload_scan as us  # noqa: E402


class _FakeClamd(socketserver.ThreadingTCPServer):
    allow_reuse_address = True


def _clamd_handler(found_marker: bytes):
    class H(socketserver.BaseRequestHandler):
        def handle(self):
            buf = b""
            while not buf.endswith(b"\0"):
                c = self.request.recv(1)
                if not c:
                    return
                buf += c
            cmd = buf.rstrip(b"\0")
            if cmd == b"zPING":
                self.request.sendall(b"PONG\0")
                return
            if cmd == b"zVERSION":
                self.request.sendall(b"ClamAV 1.4.3/27000/test\0")
                return
            data = b""
            while True:
                n = struct.unpack("!I", self._recv(4))[0]
                if n == 0:
                    break
                data += self._recv(n)
            # 跟真的 ClamAV 一樣：EICAR 要在檔案開頭才算（2026-12-18 測試機實測：前面多一行就判定乾淨）
            if data.startswith(found_marker):
                self.request.sendall(b"stream: Eicar-Test-Signature FOUND\0")
            else:
                self.request.sendall(b"stream: OK\0")

        def _recv(self, n):
            out = b""
            while len(out) < n:
                c = self.request.recv(n - len(out))
                if not c:
                    raise ConnectionError
                out += c
            return out
    return H


@pytest.fixture
def clamd():
    srv = _FakeClamd(("127.0.0.1", 0), _clamd_handler(us.eicar()))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"tcp://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def cfg_file(tmp_path, monkeypatch):
    """設定與暫存都放在這支測試自己的目錄；結束時刪掉設定（不影響別的測試）。"""
    monkeypatch.setattr(us, "_path", lambda: tmp_path / "upload_scan.json")
    us._last_notified.clear()
    yield tmp_path
    us._last_notified.clear()


@pytest.fixture
def notified(monkeypatch):
    sent = []
    from app.core import admin_notify
    monkeypatch.setattr(admin_notify, "send", lambda subject, text: sent.append((subject, text)) or 1)
    return sent


def _audit_rows(event: str, since: int, want: int = 1) -> list:
    from app.core import audit_db
    for _ in range(100):
        rows = audit_db.conn().execute(
            "SELECT target, details_json FROM audit_events WHERE event_type=? AND id>? ORDER BY id",
            (event, since)).fetchall()
        if len(rows) >= want:          # 稽核是背景寫入，要等到齊；拿到第一筆就回會少算
            break
        time.sleep(0.05)
    return [(r[0], json.loads(r[1])) for r in rows]


def _max_audit_id() -> int:
    from app.core import audit_db
    time.sleep(0.2)   # 稽核是背景寫入：先讓前面的落地
    return int(audit_db.conn().execute("SELECT COALESCE(MAX(id), 0) FROM audit_events").fetchone()[0])


def _upload(client, data: bytes, name: str = "list.txt"):
    return client.post("/tools/text-list/upload", files={"file": (name, data, "text/plain")},
                       data={"ops": "[]"})


@pytest.fixture
def client(auth_off):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.core import audit_db
    audit_db.init()
    return TestClient(app)


BAD = us.eicar() + b"\n"


def test_off_by_default_nothing_is_scanned(client, cfg_file):
    assert us.get()["av"]["enabled"] is False and us.get()["rules"]["enabled"] is False
    since = _max_audit_id()
    r = _upload(client, BAD)
    assert r.status_code == 200, r.text
    assert not _audit_rows("upload_blocked", since) and not _audit_rows("upload_unscanned", since)


def test_infected_upload_is_rejected_before_the_tool_runs(client, cfg_file, clamd, notified, monkeypatch):
    us.save({"av": {"enabled": True, "engine": "clamav", "clamd": clamd}})
    since = _max_audit_id()
    r = _upload(client, BAD, "名單.txt")
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert "名單.txt" in detail and "惡意程式" in detail and "Eicar-Test-Signature" in detail
    rows = _audit_rows("upload_blocked", since)
    assert rows and rows[0][0] == "/tools/text-list/upload"
    assert rows[0][1]["signature"] == "Eicar-Test-Signature" and rows[0][1]["file"] == "名單.txt"
    time.sleep(0.2)
    assert len(notified) == 1 and "名單.txt" not in notified[0][1], "通知管理員，但不寫檔名"
    # 乾淨的照常
    assert _upload(client, b"apple\nbanana\n").status_code == 200


def test_scanner_unreachable_lets_the_file_through_and_warns_once(client, cfg_file, notified):
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        port = so.getsockname()[1]          # 關掉之後這個埠沒有人聽
    us.save({"av": {"enabled": True, "engine": "clamav", "clamd": f"tcp://127.0.0.1:{port}"}})
    since = _max_audit_id()
    assert _upload(client, BAD).status_code == 200, "掃不到要放行（使用者決定）"
    assert _upload(client, b"x\n").status_code == 200
    rows = _audit_rows("upload_unscanned", since, want=2)
    assert len(rows) >= 2 and "連不上 clamd" in rows[0][1]["reason"]
    time.sleep(0.3)
    assert len(notified) == 1, "同類情況 30 分鐘最多通知一次"


def test_files_over_the_limit_are_not_scanned_but_logged(client, cfg_file, clamd):
    us.save({"av": {"enabled": True, "engine": "clamav", "clamd": clamd, "max_mb": 1}})
    since = _max_audit_id()
    big = BAD + b"a" * (1024 * 1024 + 10)
    assert _upload(client, big).status_code == 200
    rows = _audit_rows("upload_unscanned", since)
    assert rows and "超過掃描上限" in rows[0][1]["reason"]


needs_yara = pytest.mark.skipif(not us.rules_installed(), reason="文件規則測試要裝 YARA-X（開發群組有）")


@needs_yara
def test_rule_match_is_only_a_warning(client, cfg_file, notified):
    us.save({"rules": {"enabled": True}})
    since = _max_audit_id()
    pdf = b"%PDF-1.7\n1 0 obj << /OpenAction 2 0 R >> endobj 2 0 obj << /S /JavaScript /JS (x) >> endobj\n"
    r = _upload(client, pdf, "form.txt")
    assert r.status_code != 400 or "惡意程式" not in r.text, "命中規則不擋檔案"
    rows = _audit_rows("upload_rule_match", since)
    assert rows and {"pdf_javascript", "pdf_auto_action"} <= set(rows[0][1]["rules"])
    assert not _audit_rows("upload_blocked", since)
    v = us.check_stream(__import__("io").BytesIO(b"hello /JavaScript world"), cfg=us.get())
    assert v.rule_hits == [], "不是 PDF 的檔案不算"


def test_clamd_without_the_version_command_is_still_available(cfg_file):
    """Debian 的預設設定關掉 VERSION 指令（回 COMMAND UNAVAILABLE）：PING 得通就算可以用，不顯示那串字。"""
    srv = _FakeClamd(("127.0.0.1", 0), _no_version_handler())
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        av = {"clamd": f"tcp://127.0.0.1:{srv.server_address[1]}", "timeout_s": 10}
        assert us.clamd_version(av) == "ClamAV"
    finally:
        srv.shutdown()
        srv.server_close()


def _no_version_handler():
    class H(socketserver.BaseRequestHandler):
        def handle(self):
            buf = b""
            while not buf.endswith(b"\0"):
                c = self.request.recv(1)
                if not c:
                    return
                buf += c
            self.request.sendall(b"PONG\0" if buf == b"zPING\0" else b"COMMAND UNAVAILABLE\0")
    return H


@needs_yara
def test_custom_rules_dir_and_broken_files(cfg_file):
    d = cfg_file / "yara"
    d.mkdir()
    (d / "ok.yar").write_text('rule corp_secret { meta: desc = "內部機密標記" strings: $a = "CORP-SECRET-7" condition: $a }',
                              encoding="utf-8")
    (d / "bad.yara").write_text("rule broken { condition: nope }", encoding="utf-8")
    us.save({"rules": {"enabled": True, "extra_dir": str(d)}})
    st = us.status()["rules"]
    assert st["extra_files"] == ["bad.yara", "ok.yar"] and [e["file"] for e in st["errors"]] == ["bad.yara"]
    import io
    v = us.check_stream(io.BytesIO(b"... CORP-SECRET-7 ..."), cfg=us.get())
    assert [(h["rule"], h["source"]) for h in v.rule_hits] == [("corp_secret", "custom")]
    with pytest.raises(us.SettingsError):
        us.save({"rules": {"extra_dir": "relative/dir"}})


def test_defender_exit_codes(cfg_file, tmp_path, monkeypatch):
    import io
    script = tmp_path / "MpCmdRun.py"
    script.write_text("import sys\nd=open(sys.argv[sys.argv.index('-File')+1],'rb').read()\n"
                      "if b'BAD' in d: print('Threat                  : Virus:DOS/EICAR_Test_File'); sys.exit(2)\n"
                      "if b'ERR' in d: sys.exit(7)\n"
                      # Defender 停用時：一樣回傳 2，但輸出是失敗（win11 測試機實測；中文錯誤訊息是 UTF-8）
                      "if b'OFF' in d: sys.stdout.buffer.write('[Failed][0x80004005] 無法指出的錯誤\\r\\nCmdTool: Failed with hr = 0x80004005.\\r\\n'.encode('utf-8')); sys.exit(2)\n"
                      "sys.exit(0)\n", encoding="utf-8")
    wrapper = tmp_path / "mp"
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {script} \"$@\"\n", encoding="utf-8")
    wrapper.chmod(0o755)
    monkeypatch.setattr(us, "defender_path", lambda: str(wrapper))
    cfg = {"rules": {"enabled": False, "extra_dir": ""},
           "av": {"enabled": True, "engine": "defender", "clamd": "", "max_mb": 10, "timeout_s": 30}}
    v = us.check_stream(io.BytesIO(b"xx BAD xx"), cfg=cfg)
    assert v.blocked and v.signature == "Virus:DOS/EICAR_Test_File" and v.engine == "defender"
    assert not us.check_stream(io.BytesIO(b"fine"), cfg=cfg).blocked
    v = us.check_stream(io.BytesIO(b"ERR"), cfg=cfg)
    assert not v.blocked and "回傳 7" in v.unscanned
    v = us.check_stream(io.BytesIO(b"clean but defender is OFF"), cfg=cfg)
    assert not v.blocked, "Defender 停用時回傳 2 不可以當成有毒（乾淨的檔案會全部被拒收）"
    assert "0x80004005" in v.unscanned and "停用" in v.unscanned
    assert us._defender_probe(cfg["av"]) == (True, "Microsoft Defender")
    monkeypatch.setattr(us, "defender_path", lambda: "")
    assert us._defender_probe(cfg["av"]) == (False, "找不到 MpCmdRun.exe")
    v = us.check_stream(io.BytesIO(b"x"), cfg=cfg)
    assert not v.blocked and "找不到 Microsoft Defender" in v.unscanned
    assert not list((Path(__import__("app.config", fromlist=["settings"]).settings.temp_dir) / "upload-scan").glob("scan-*")), \
        "掃描用的暫存檔要刪掉"


def test_settings_validation_and_admin_api(admin_session, cfg_file, clamd, monkeypatch):
    c, _, _ = admin_session
    assert c.put("/admin/upload-scan/api/settings", json={"av": {"engine": "norton"}}).status_code == 400
    assert c.put("/admin/upload-scan/api/settings", json={"av": {"clamd": "http://x"}}).status_code == 400
    assert c.put("/admin/upload-scan/api/settings", json={"av": {"max_mb": 0}}).status_code == 400
    monkeypatch.setattr(us, "rules_installed", lambda: False)
    r = c.put("/admin/upload-scan/api/settings", json={"rules": {"enabled": True}})
    assert r.status_code == 400 and "jtdt rules install" in r.json()["detail"]
    r = c.put("/admin/upload-scan/api/settings", json={"av": {"enabled": True, "engine": "clamav", "clamd": clamd}})
    assert r.status_code == 200 and r.json()["settings"]["av"]["clamd"] == clamd
    st = c.get("/admin/upload-scan/api/status").json()
    assert st["av"]["available"] is True and "ClamAV" in st["av"]["detail"] and st["rules"]["installed"] is False
    t = c.post("/admin/upload-scan/api/test").json()
    assert t["av"]["detected"] is True and t["av"]["signature"] == "Eicar-Test-Signature"
    page = c.get("/admin/upload-scan").text
    shown = re.sub(r"<[^>]+>", "", page)          # 指令有語法上色，去掉標籤才是使用者看到、複製到的字
    assert "上傳檔案檢查" in page and "pdf_javascript" in page and "jtdt rules install" in shown
