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
import io
import json
import os
import socket
import socketserver
import subprocess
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


def _fake_mpcmdrun(monkeypatch, script: Path) -> None:
    """用 Python 腳本假裝 MpCmdRun（不靠 shebang，Windows 上也能跑）。"""
    real = subprocess.run
    monkeypatch.setattr(us, "defender_path", lambda: str(script))
    monkeypatch.setattr(us.subprocess, "run", lambda cmd, **k: real(
        [sys.executable, *cmd] if cmd[0] == str(script) else cmd, **k))


def test_defender_exit_codes(cfg_file, tmp_path, monkeypatch):
    import io
    script = tmp_path / "MpCmdRun.py"
    script.write_text("import sys\nd=open(sys.argv[sys.argv.index('-File')+1],'rb').read()\n"
                      "if b'BAD' in d: print('Threat                  : Virus:DOS/EICAR_Test_File'); sys.exit(2)\n"
                      "if b'ERR' in d: sys.exit(7)\n"
                      # Defender 停用時：一樣回傳 2，但輸出是失敗（win11 測試機實測；中文錯誤訊息是 UTF-8）
                      "if b'OFF' in d: sys.stdout.buffer.write('[Failed][0x80004005] 無法指出的錯誤\\r\\nCmdTool: Failed with hr = 0x80004005.\\r\\n'.encode('utf-8')); sys.exit(2)\n"
                      "sys.exit(0)\n", encoding="utf-8")
    _fake_mpcmdrun(monkeypatch, script)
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


def test_silent_defender_failure_is_not_malware(cfg_file, tmp_path, monkeypatch):
    """服務帳號底下停用的 Defender：每個檔案都回傳 2、沒有任何輸出。不可以把所有上傳都拒收。"""
    import io
    script = tmp_path / "MpCmdRun.py"
    script.write_text("import os,sys\nd=open(sys.argv[sys.argv.index('-File')+1],'rb').read()\n"
                      "sys.exit(2 if os.path.exists(sys.argv[0]+'.off') or b'BAD' in d else 0)\n", encoding="utf-8")
    _fake_mpcmdrun(monkeypatch, script)
    av = {"enabled": True, "engine": "defender", "clamd": "", "max_mb": 10, "timeout_s": 30}
    cfg = {"rules": {"enabled": False, "extra_dir": ""}, "av": av}
    v = us.check_stream(io.BytesIO(b"xx BAD xx"), cfg=cfg)
    assert v.blocked and v.signature == "Microsoft Defender", "引擎正常、只是沒有印威脅名稱時照樣拒收"
    assert us._defender_probe(av)[0]
    (tmp_path / "MpCmdRun.py.off").touch()
    v = us.check_stream(io.BytesIO(b"clean"), cfg=cfg)
    assert not v.blocked and "停用" in v.unscanned
    assert not us._defender_probe(av)[0], "自動模式要能換成 AMSI"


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


# ------------------------------------------------------------------ AMSI（Windows 上的其他防毒軟體）

#: 假的 AMSI：跟實測的 Avast 一樣**只認開頭就是測試字串的內容**，放進壓縮檔就認不出來
_FAKE_AMSI = """
import json, sys
mode = open(sys.argv[0] + ".mode").read().strip()
if mode == "crash": sys.exit(3)
if mode == "hang":
    import time; time.sleep(60)
worst, r, whole = 0, sys.stdin.buffer, False
while True:
    h = r.read(4)
    if len(h) < 4: break
    if h == bytes(4): whole = mode != "cut"; break
    d = r.read(int.from_bytes(h, "big"))
    if mode == "on" and d.startswith(b"X5O!P%@AP"): worst = 32768; break
    if mode == "policy" and b"POLICY" in d: worst = 0x4001
    if mode == "policy" and d.startswith(b"X5O!P%@AP"): worst = 32768
print(json.dumps({"hr": 0x80070005 if mode == "error" else 0, "step": "", "result": None if mode == "error" else worst, "complete": whole}))
"""


@pytest.fixture
def amsi(cfg_file, tmp_path, monkeypatch):
    w = tmp_path / "worker.py"
    w.write_text(_FAKE_AMSI, encoding="utf-8")

    def mode(m: str) -> None:
        Path(str(w) + ".mode").write_text(m, encoding="utf-8")
        us._amsi_ready["at"] = 0.0
        us._auto_windows.update(engine="", at=0.0)
    mode("on")
    monkeypatch.setattr(us, "AMSI_WORKER", w)
    monkeypatch.setattr(us, "is_windows", lambda: True)
    monkeypatch.setattr(us, "defender_path", lambda: "")
    yield mode
    us._amsi_ready["at"] = 0.0
    us._auto_windows.update(engine="", at=0.0)


def _amsi_cfg(engine="amsi", timeout=30, rules=False):
    return {"rules": {"enabled": rules, "extra_dir": ""},
            "av": {"enabled": True, "engine": engine, "clamd": "", "max_mb": 10, "timeout_s": timeout}}


def _zip(files: dict) -> bytes:
    import io
    import zipfile
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
        for k, v in files.items():
            z.writestr(k, v)
    return b.getvalue()


def _check(data: bytes, cfg: dict):
    import io
    return us.check_stream(io.BytesIO(data), size=len(data), cfg=cfg)


def test_amsi_scans_what_is_inside_archives(amsi):
    """防毒軟體透過 AMSI 只看最外層：我們要先解開再交給它（v1.18.4，Avast 實測）。"""
    e = us.eicar()
    for data in (e, _zip({"a/b.txt": e}), _zip({"x.zip": _zip({"y.txt": e})}),
                 _zip({"[Content_Types].xml": "<Types/>", "word/embeddings/a.bin": e})):
        v = _check(data, _amsi_cfg())
        assert v.blocked and v.engine == "amsi" and v.signature == us.AMSI_LABEL, v
    v = _check(b"hello", _amsi_cfg())
    assert not v.blocked and not v.unscanned and v.signature == ""
    amsi("policy")
    v = _check(b"has POLICY word", _amsi_cfg())
    assert v.blocked and v.policy and v.signature == us.AMSI_POLICY, "管理原則封鎖的也拒收"
    assert "管理原則" in us.blocked_message("a.txt", v) and "惡意程式" not in us.blocked_message("a.txt", v)


def test_amsi_never_reports_unseen_content_as_clean(amsi):
    deep = us.eicar()
    for _ in range(5):
        deep = _zip({"a.zip": deep})
    assert "沒有全部掃描" in _check(deep, _amsi_cfg()).unscanned
    locked = bytearray(_zip({"a.txt": "x"}))
    i, j = locked.index(b"PK\x03\x04"), locked.index(b"PK\x01\x02")
    locked[i + 6] |= 1
    locked[j + 8] |= 1
    assert "加密" in _check(bytes(locked), _amsi_cfg()).unscanned
    assert "壓縮格式" in _check(b"7z\xbc\xaf\x27\x1c" + b"x" * 40, _amsi_cfg()).unscanned
    for m, word in (("crash", "異常結束"), ("cut", "沒有收到完整的內容"), ("error", "0x80070005"), ("off", "沒有抓到測試字串")):
        amsi(m)
        v = _check(b"hello", _amsi_cfg())
        assert not v.blocked and word in v.unscanned, (m, v)
    amsi("hang")
    t = time.monotonic()
    assert "逾時" in _check(b"hello", _amsi_cfg(timeout=2)).unscanned and time.monotonic() - t < 20


def test_auto_engine_on_windows(amsi, monkeypatch):
    """Defender 可以用就用它；不能用才看 AMSI；都不行時維持原本的樣子（放行並記錄）。"""
    av = _amsi_cfg("auto")["av"]
    monkeypatch.setattr(us, "defender_path", lambda: "C:/MpCmdRun.exe")
    probe = {"defender": (True, "Microsoft Defender")}
    monkeypatch.setattr(us, "_defender_probe", lambda cfg: probe["defender"])
    assert us.resolve_engine(av, fresh=True) == "defender"
    probe["defender"] = (False, "停用")
    assert us.resolve_engine(av) == "defender", "十分鐘內不重測"
    assert us.resolve_engine(av, fresh=True) == "amsi" == us.effective_engine(av)
    assert _check(us.eicar(), _amsi_cfg("auto")).engine == "amsi"
    st = us.status()["av"]
    amsi("off")
    assert us.resolve_engine(av, fresh=True) == "defender"
    monkeypatch.setattr(us, "defender_path", lambda: "")
    assert us.resolve_engine(av, fresh=True) == "clamav"
    monkeypatch.setattr(us, "is_windows", lambda: False)
    assert us.effective_engine(av) == us.resolve_engine(av) == "clamav"
    assert "只有 Windows" in _check(b"x", _amsi_cfg("amsi")).unscanned
    assert st["engine"] in ("amsi", "clamav")


def test_temp_file_errors_are_not_blamed_on_defender(amsi, monkeypatch):
    """暫存檔寫不進去：只有「無害的檔案寫得進去」才算即時防護攔的；磁碟滿不可以當成有毒。"""
    import errno
    cfg = _amsi_cfg("defender")
    real = us._materialize

    def blocked_by_content(f, d):
        head = f.read(9)
        f.seek(0)
        if head == b"X5O!P%@AP":
            raise us._WriteRefused(errno.EACCES, "blocked")
        return real(f, d)
    monkeypatch.setattr(us, "_materialize", blocked_by_content)
    v = _check(us.eicar(), cfg)
    assert v.blocked and v.engine == "realtime" and "Defender" not in v.signature

    def full(f, d):
        raise OSError(errno.ENOSPC, "full")
    monkeypatch.setattr(us, "_materialize", full)
    v = _check(b"hello", cfg)
    assert not v.blocked and "暫存檔" in v.unscanned

    def denied(f, d):
        raise PermissionError(errno.EACCES, "denied")
    monkeypatch.setattr(us, "_materialize", denied)
    assert not _check(b"hello", cfg).blocked, "整個目錄都寫不進去是主機的問題，不是檔案有毒"


@needs_yara
def test_rules_that_did_not_run_are_recorded(client, cfg_file, notified):
    """只開文件規則時，檔案太大、規則沒跑成也要留記錄並通知（v1.18.4 之前沒有）。"""
    us.save({"rules": {"enabled": True}, "av": {"enabled": False, "max_mb": 1}})
    since = _max_audit_id()
    _upload(client, b"a" * (2 * 1024 * 1024), "big.txt")
    rows = _audit_rows("upload_unscanned", since)
    assert len(rows) == 1 and rows[0][1]["engine"] == "yara-x" and "1 MB" in rows[0][1]["reason"]


def test_amsi_worker_uses_only_the_standard_library():
    """在獨立子行程用 `-I` 執行：不可以匯入本專案或第三方套件，也不可以在匯入時就碰 Windows 專屬的東西。"""
    import subprocess
    src = Path(us.__file__).with_name("amsi_worker.py")
    r = subprocess.run([sys.executable, "-I", str(src)], input=b"\0\0\0\x01x", capture_output=True, timeout=30)
    out = json.loads(r.stdout)
    if not sys.platform.startswith("win"):
        assert out["result"] is None and out["hr"] != 0, "掃不到不可以回沒有問題"


# ------------------------------------------------------------------ 第三方審查指出的情況（v1.18.4）

def _pdf(extra: bytes = b"") -> bytes:
    return b"%PDF-1.7\n1 0 obj << /OpenAction 2 0 R >> endobj\n2 0 obj << /S /JavaScript /JS (x) >> endobj\n" + extra


@pytest.fixture
def recorded(monkeypatch):
    from app.core import audit_db
    got = {"events": [], "mails": []}
    monkeypatch.setattr(audit_db, "log_event", lambda e, **k: got["events"].append((e, k["details"])))
    monkeypatch.setattr(us, "_notify", lambda kind, subject, lines: got["mails"].append((kind, subject, "\n".join(lines))))
    return got


def _record(v):
    us.record(v, name="a.pdf", size=1, username="u", ip="", path="/p")


def test_a_refused_file_gets_one_notice(recorded):
    """同一份檔案不可以同時通知「已拒收」與「已放行」。"""
    hit = {"rule": "pdf_javascript", "desc": "PDF 內嵌 JavaScript", "source": "builtin"}
    _record(us.Verdict(blocked=True, signature="X", engine="clamav", rule_hits=[hit]))
    assert [e for e, _ in recorded["events"]] == ["upload_blocked", "upload_rule_match"]
    assert len(recorded["mails"]) == 1 and recorded["mails"][0][0] == "blocked"
    assert "PDF 內嵌 JavaScript" in recorded["mails"][0][2] and "放行" not in "".join(recorded["mails"][0])
    recorded["mails"].clear()
    _record(us.Verdict(blocked=True, signature=us.AMSI_POLICY, engine="amsi", policy=True))
    assert recorded["mails"][0][0] == "policy" and "惡意程式" not in "".join(recorded["mails"][0])
    assert recorded["events"][-1][1]["policy"] is True
    recorded["mails"].clear()
    _record(us.Verdict(rule_hits=[hit]))
    assert recorded["mails"][0][0] == "rules" and "已放行" in recorded["mails"][0][1]


@needs_yara
def test_partly_read_files_are_not_shown_as_passed(cfg_file, recorded):
    """規則跑了，但有內容看不到：不可以顯示「通過」；命中的照樣留著。"""
    cfg = {"rules": {"enabled": True, "extra_dir": ""}, "av": dict(us.get()["av"], enabled=False)}
    v = _check(_zip({"a.txt": "x"}), cfg)
    assert not v.rules_partial and not us._worth_recording(v)
    v = _check(b"%PDF-1.7\n1 0 obj <</Length 3>> endobj\ntrailer <</Encrypt 5 0 R>>\n", cfg)
    assert "加密" in v.rules_partial and not v.rule_hits
    checks: dict = {}
    us.merge_checks(checks, v, cfg)
    assert checks == {"rules": "partial", "rules_seen": "partial"}
    _record(v)
    assert recorded["events"][0][0] == "upload_unscanned" and not recorded["mails"], "有密碼的文件很常見，只留紀錄不通知"
    v = _check(_pdf(b"trailer <</Encrypt 5 0 R>>\n"), cfg)
    assert v.rule_hits and v.rules_partial
    us.merge_checks(checks := {}, v, cfg)
    assert checks == {"rules": "flagged", "rules_seen": "partial"}
    us.merge_checks(checks, us.Verdict(), cfg)
    assert checks == {"rules": "flagged", "rules_seen": "partial"}, "另一個檔案沒事，不可以蓋掉前一個的結果"


@needs_yara
def test_custom_rules_only_see_the_original_file(cfg_file):
    """升級前寫的自訂規則只比對整個檔案（大小、檔頭）：不可以拿去比拆出來的內容，巨集原始碼也不行。"""
    from tests.test_upload_rules import macro
    d = cfg_file / "yara2"
    d.mkdir()
    (d / "a.yar").write_text('rule tiny { condition: filesize < 200 } rule whole { condition: uint16(0) == 0x4b50 }', encoding="utf-8")
    cfg = {"rules": {"enabled": True, "extra_dir": str(d)}, "av": dict(us.get()["av"], enabled=False)}
    data = macro("Sub AutoOpen()\nEnd Sub")
    assert len(data) > 200
    got = {(h["source"], h["rule"]) for h in _check(data, cfg).rule_hits}
    assert ("custom", "whole") in got and ("custom", "tiny") not in got
    assert any(s == "builtin" for s, _ in got), "內建規則照樣看得到巨集"


@needs_yara
def test_a_large_file_is_not_read_into_memory(cfg_file, tmp_path):
    """300 MB 的檔案：Python 這一端不可以整份讀進來。"""
    import tracemalloc
    p = tmp_path / "big.bin"
    with open(p, "wb") as f:
        f.write(b"%PDF-1.7\n")
        f.truncate(300 * 1024 * 1024)
    us._compiled("")
    tracemalloc.start()
    try:
        us._rules_scan(p, extra_dir="", timeout=120)
        assert tracemalloc.get_traced_memory()[1] < 60 * 1024 * 1024
    finally:
        tracemalloc.stop()
    p.unlink()


def test_io_errors_are_not_malware(amsi, monkeypatch):
    """Windows 上讀來源失敗、暫存檔建不起來、只被擋一次，都不是「有毒」；同樣的內容一再被擋才是。"""
    import errno
    import io
    cfg = _amsi_cfg("defender")

    class Broken(io.BytesIO):
        def read(self, *a):
            raise OSError(errno.EIO, "disk")
    v = us.check_stream(Broken(b"abc"), size=3, cfg=cfg)
    assert not v.blocked and v.unscanned

    real = us._refused
    state = {"left": 0, "err": errno.EACCES, "win": None}

    def patched(target):
        import contextlib

        @contextlib.contextmanager
        def cm():
            with real():
                if state["left"] and target["on"]:
                    state["left"] -= 1
                    e = OSError(state["err"], "x")
                    if state["win"]:
                        e.winerror = state["win"]
                    raise e
                yield
        return cm
    target = {"on": True}
    monkeypatch.setattr(us, "_refused", patched(target))
    good = us._can_write_temp

    def can_write():
        target["on"] = False
        try:
            return good()
        finally:
            target["on"] = True
    monkeypatch.setattr(us, "_can_write_temp", can_write)
    for left, err, win, bad in ((1, errno.EACCES, None, False), (99, errno.EACCES, None, True), (99, errno.EIO, None, False),
                                (99, errno.ENOSPC, None, False), (1, errno.EINVAL, 225, True)):
        state.update(left=left, err=err, win=win)
        v = us.check_stream(io.BytesIO(b"abc"), size=3, cfg=cfg)
        assert v.blocked is bad and bool(v.unscanned) is not bad, (left, err, win, v)
        assert v.engine == "realtime" or not bad


def test_temp_file_trouble_never_breaks_the_upload(amsi, tmp_path, monkeypatch):
    import io
    import tempfile
    real = Path.unlink

    def busy(self, *a, **k):
        if self.name.startswith(("scan-", "probe-")):
            raise PermissionError(13, "in use")
        return real(self, *a, **k)
    script = tmp_path / "Mp.py"
    script.write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
    _fake_mpcmdrun(monkeypatch, script)
    monkeypatch.setattr(Path, "unlink", busy)
    v = us.check_stream(io.BytesIO(b"abc"), size=3, cfg=_amsi_cfg("defender"))
    assert not v.blocked and not v.unscanned, "刪不掉暫存檔不影響結果"
    monkeypatch.setattr(Path, "unlink", real)

    def no_temp(*a, **k):
        raise PermissionError(13, "no temp")
    for name in ("TemporaryFile", "mkstemp"):
        monkeypatch.setattr(tempfile, name, no_temp)
    for engine in ("amsi", "defender", "auto"):
        us._auto_windows.update(engine="", at=0.0)
        v = _check(b"abc", _amsi_cfg(engine))
        assert not v.blocked and v.unscanned, engine
    assert us.status()["av"]["available"] is False


def test_status_probes_once_and_uploads_do_not_queue_behind_it(amsi, monkeypatch):
    import threading
    av = _amsi_cfg("auto")["av"]
    us.save({"av": {"engine": "auto"}})
    monkeypatch.setattr(us, "defender_path", lambda: "C:/MpCmdRun.exe")
    calls, gate, inside = [], threading.Event(), threading.Event()
    monkeypatch.setattr(us, "_defender_probe", lambda cfg: (calls.append(1), (True, "Microsoft Defender"))[1])
    assert us.status()["av"]["available"] is True and len(calls) == 1

    def slow(cfg):
        inside.set()
        gate.wait(20)
        return True, "Microsoft Defender"
    monkeypatch.setattr(us, "_defender_probe", slow)
    th = threading.Thread(target=us.status)
    th.start()
    try:
        assert inside.wait(10)
        us._auto_windows["at"] = -1e9                      # 過期了，而且正好有人在測
        t = time.monotonic()
        assert us.resolve_engine(av) == "defender" and time.monotonic() - t < 2
    finally:
        gate.set()
        th.join()


def test_files_with_reserved_names_inside_an_archive_are_scanned(amsi):
    """壓縮檔裡的檔案剛好叫程式內部用的名字（names、raw…）：不可以因此漏送。"""
    for name in ("names", "pdf-hidden-names", "raw", "VBA"):
        assert _check(_zip({name: us.eicar()}), _amsi_cfg()).blocked, name


def test_amsi_worker_keeps_the_most_serious_result(tmp_path):
    """管理原則封鎖（0x4000–0x4FFF）不可以被數值更大、但不算有毒的結果蓋掉；中途斷掉要看得出來。"""
    import io
    from app.core import amsi_worker as w
    assert max([0, 0x4001, 0x6000], key=w.rank) == 0x4001 and max([0x4001, 32768, 1], key=w.rank) == 32768
    def feed(raw):
        st = {"complete": False}
        return list(w.blocks(io.BytesIO(raw), st)), st["complete"]
    assert feed(b"\0\0\0\2ab\0\0\0\0") == ([b"ab"], True)
    assert feed(b"\0\0\0\2ab") == ([b"ab"], False)
    assert feed(b"\0\0\0\5ab") == ([], False)


def test_an_unreadable_settings_file_does_not_switch_the_checks_off(cfg_file, clamd, recorded, caplog):
    us.save({"av": {"enabled": True, "engine": "clamav", "clamd": clamd}})
    assert us.get()["av"]["enabled"]
    us._path().write_text("{broken", encoding="utf-8")
    assert us.get()["av"]["enabled"] and "broken" not in us.get(), "上次讀到的設定繼續用"
    us._last_good.clear()                                    # 重新啟動之後
    cfg = us.get()
    assert cfg["broken"] and us.enabled_any(cfg)
    v = us.check_upload_bytes(b"x", name="a")
    assert not v.blocked and "設定檔" in v.unscanned and recorded["events"][0][0] == "upload_unscanned"
    us.save({"av": {"enabled": False}})
    assert "broken" not in us.get() and not us.enabled_any()


def test_rules_switched_on_but_not_installed_leaves_a_record(admin_session, cfg_file, recorded, monkeypatch):
    c, _, _ = admin_session
    us.save({"rules": {"enabled": True}})
    monkeypatch.setattr(us, "rules_installed", lambda: False)
    v = us.check_upload_bytes(b"x", name="a")
    assert "沒有安裝" in v.rules_error and recorded["events"][0][0] == "upload_unscanned"
    us.merge_checks(checks := {}, v, us.get())
    assert checks["rules"] == "skipped"
    # 搬機後缺套件：其他設定還是要存得起來，也關得掉
    assert c.put("/admin/upload-scan/api/settings", json={"rules": {"enabled": True}, "av": {"max_mb": 50}}).status_code == 200
    assert c.put("/admin/upload-scan/api/settings", json={"rules": {"enabled": False}}).status_code == 200
    assert c.put("/admin/upload-scan/api/settings", json={"rules": {"enabled": True}}).status_code == 400


@needs_yara
def test_broken_custom_rules_are_reported_once(cfg_file, recorded):
    d = cfg_file / "yara3"
    d.mkdir()
    (d / "bad.yar").write_text("rule x { condition: nope }", encoding="utf-8")
    cfg = {"rules": {"enabled": True, "extra_dir": str(d)}, "av": dict(us.get()["av"], enabled=False)}
    _check(b"a", cfg)
    _check(b"b", cfg)
    assert [e for e, _ in recorded["events"]] == ["upload_rules_broken"] and "bad.yar" in recorded["mails"][0][2]


def test_policy_block_is_not_a_successful_self_test(cfg_file, monkeypatch):
    monkeypatch.setattr(us, "check_stream", lambda *a, **k: us.Verdict(blocked=True, policy=True, signature=us.AMSI_POLICY))
    monkeypatch.setattr(us, "rules_installed", lambda: False)
    av = us.self_test()["av"]
    assert not av["detected"] and "管理原則" in av["unscanned"]


def test_left_over_scan_files_are_cleaned_one_by_one(cfg_file):
    from app.config import settings
    from app.core import retention
    d = Path(settings.temp_dir) / "upload-scan"
    d.mkdir(parents=True, exist_ok=True)
    old, new = d / "scan-old.bin", d / "scan-new.bin"
    old.write_bytes(b"x")
    os.utime(old, (1, 1))
    new.write_bytes(b"x")                                    # 目錄的時間因此是新的
    retention._sweep_temp_dir(3600, 3600)
    assert not old.exists() and new.exists()
    new.unlink()


def test_the_fallback_settings_are_the_saved_ones(cfg_file):
    us.save({"av": {"max_mb": 100}})
    us.save({"av": {"max_mb": 250}})
    us._path().write_text("{broken", encoding="utf-8")
    assert us.get()["av"]["max_mb"] == 250


def test_an_old_rules_folder_does_not_block_other_settings(cfg_file):
    """設定搬到另一台：自訂規則目錄還不存在，改別的設定要存得起來；改成另一個不存在的照樣擋。"""
    gone = cfg_file / "gone"
    gone.mkdir()
    us.save({"rules": {"extra_dir": str(gone)}})
    gone.rmdir()
    assert us.save({"rules": {"extra_dir": str(gone)}, "av": {"max_mb": 60}})["av"]["max_mb"] == 60
    with pytest.raises(us.SettingsError):
        us.save({"rules": {"extra_dir": str(cfg_file / "nope")}})


def test_defender_control_scan_stays_within_the_timeout(cfg_file, tmp_path, monkeypatch):
    f = tmp_path / "a.bin"
    f.write_bytes(b"x")
    given, now = [], [0.0]
    monkeypatch.setattr(us.time, "monotonic", lambda: now[0])

    def run(path, cfg):
        given.append(cfg["timeout_s"])
        now[0] += 4
        return 2, ""
    monkeypatch.setattr(us, "_defender_run", run)
    with pytest.raises(us.Unavailable):
        us._defender_scan(f, {"timeout_s": 5})
    assert given == [5, 1.0]
    given.clear()
    with pytest.raises(us.Unavailable, match="逾時"):
        us._defender_scan(f, {"timeout_s": 3})
    assert given == [3]


@needs_yara
def test_removed_rules_show_as_not_installed_without_a_restart(monkeypatch, tmp_path):
    """服務載入過 YARA-X 之後才移除：看磁碟上還有沒有，不看記憶體裡那一份。"""
    import sys
    import yara_x  # noqa: F401  —— 先載入，跟執行中的服務一樣
    assert us.rules_installed() and "yara_x" in sys.modules
    monkeypatch.setattr(sys, "path", [str(tmp_path)])
    assert not us.rules_installed()
    (tmp_path / "yara_x" / "__pycache__").mkdir(parents=True)          # 移除後常留下空資料夾
    assert not us.rules_installed()
    assert us.check_stream(io.BytesIO(b"x"), cfg={**us.get(), "rules": {**us.get()["rules"], "enabled": True}}).rules_error
