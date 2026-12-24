"""上傳檔案檢查的命令列（v1.17.77）：`jtdt rules install|remove|status`（YARA-X 選用群組）
與 `jtdt av install|status`（ClamAV；Windows 只檢查 Defender）。

行為本身在 test_upload_scan.py。測試機實裝見 TEST_PLAN §3.5。
"""
from __future__ import annotations

import socketserver
import sys
import threading

import pytest

from app.core import upload_scan as us
from tests.test_upload_scan import _clamd_handler


def test_cli_extras_follow_the_marker(tmp_path):
    from app import cli
    (tmp_path / "pyproject.toml").write_text('[project]\nname="x"\n[project.optional-dependencies]\nrules=["yara-x"]\n',
                                             encoding="utf-8")
    assert cli._extras_args(tmp_path) == []
    cli._write_extras(tmp_path, ["rules", "evil; rm -rf /"])
    assert (tmp_path / ".jtdt-extras").read_text(encoding="utf-8") == "rules\n"
    assert cli._extras_args(tmp_path) == ["--extra", "rules"]
    # 退回舊版（pyproject 沒有這個群組）時不帶，免得 uv sync 失敗
    (tmp_path / "pyproject.toml").write_text('[project]\nname="x"\n', encoding="utf-8")
    assert cli._extras_args(tmp_path) == []
    cli._write_extras(tmp_path, [])
    assert not (tmp_path / ".jtdt-extras").exists()


def test_installers_keep_the_extras():
    from tools.repo_paths import public_root
    sh = (public_root() / "install.sh").read_text(encoding="utf-8")
    assert '.jtdt-extras' in sh and '$UV_EXTRA_ARGS $JTDT_EXTRAS' in sh
    cmd = (public_root() / "setup-python.cmd").read_bytes()
    assert b'--extra rules' in cmd and b'%JTDT_EXTRAS%' in cmd and b"\r\n" in cmd


# ---------------------------------------------------------------------------------------------
# `jtdt av install|status`（v1.17.77；使用者 2026-12-18「ok go」：ClamAV 要有安裝指令）
# ---------------------------------------------------------------------------------------------


def _unix_clamd(path: str):
    class _S(socketserver.ThreadingUnixStreamServer):
        pass
    srv = _S(path, _clamd_handler(us.eicar()))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.mark.skipif(sys.platform.startswith("win"), reason="Unix socket")
def test_av_install_on_debian_waits_for_signatures_and_checks_the_test_string(tmp_path, monkeypatch, capsys):
    from app import cli
    sock = str(tmp_path / "clamd.ctl")
    db = tmp_path / "clamav"
    db.mkdir()
    calls = []
    monkeypatch.setattr(cli, "_is_windows", lambda: False)
    monkeypatch.setattr(cli, "_is_admin", lambda: True)
    monkeypatch.setattr(cli, "_apt_system", lambda: True)
    monkeypatch.setattr(cli, "_service_user", lambda: "")
    monkeypatch.setattr(cli, "CLAMD_SOCKET_DEBIAN", sock)
    monkeypatch.setattr(cli, "CLAMAV_DB", db)
    monkeypatch.setattr(cli, "CLAMD_CONF", tmp_path / "clamd.conf")
    monkeypatch.setattr(cli, "CLAMD_DROPIN", tmp_path / "d" / "jtdt-cpu.conf")
    monkeypatch.setattr(cli, "_av_quiet", lambda cmd: calls.append(cmd) or 0)

    srv = {}

    def fake_call(cmd, **kw):
        calls.append(cmd)
        if cmd[:2] == ["systemctl", "restart"] and "clamav-daemon" in cmd:
            srv["s"] = _unix_clamd(sock)              # clamd「啟動」
        if cmd[:3] == ["systemctl", "enable", "--now"]:
            (db / "main.cvd").write_bytes(b"x")      # freshclam「下載完」
            (db / "daily.cld").write_bytes(b"x")
        return 0
    monkeypatch.setattr(cli.subprocess, "call", fake_call)
    try:
        assert cli.svc_av("install") == 0
    finally:
        if srv.get("s"):
            srv["s"].shutdown()
            srv["s"].server_close()
    out = capsys.readouterr().out
    assert ["apt-get", *cli.APT_WAIT, "install", "-y", "-q", "clamav-daemon"] in calls
    assert "test string detected (Eicar-Test-Signature)" in out
    assert "NOT turned on automatically" in out, "裝好不自動打開掃描（預設關閉的原則）"
    assert not us.get()["av"]["enabled"]


def test_av_install_refuses_without_root_and_explains_other_systems(monkeypatch, capsys):
    from app import cli
    monkeypatch.setattr(cli, "_is_windows", lambda: False)
    monkeypatch.setattr(cli, "_is_admin", lambda: False)
    assert cli.svc_av("install") == 1
    monkeypatch.setattr(cli, "_is_admin", lambda: True)
    monkeypatch.setattr(cli, "_apt_system", lambda: False)
    monkeypatch.setattr(cli, "_is_macos", lambda: True)
    assert cli.svc_av("install") == 1
    out = capsys.readouterr().out
    assert "brew install clamav" in out and "Settings > Upload file checks" in out


def test_av_on_windows_only_checks_defender(monkeypatch, capsys):
    from app import cli
    monkeypatch.setattr(cli, "_is_windows", lambda: True)
    monkeypatch.setattr(us, "_defender_probe", lambda av: (False, "Microsoft Defender 無法掃描（錯誤碼 0x80004005）"))
    assert cli.svc_av("install") == 1
    out = capsys.readouterr().out
    assert "nothing to install" in out and "NOT available" in out and "Windows Security" in out
    assert out.isascii() and "error 0x80004005" in out, "命令列訊息一律英文（中文在 Windows 主控台是亂碼）"


def test_clamd_limits_only_move_in_the_safe_direction():
    from app import cli
    out = cli._clamd_tuned("StreamMaxLength 25M\nMaxThreads 12\nMaxFileSize 0\nMaxScanSize 9G\nUser clamav\n", 100)
    assert out.splitlines() == ["StreamMaxLength 110M", "MaxThreads 4", "MaxFileSize 0", "MaxScanSize 9G", "User clamav"]
    assert cli._clamd_tuned(out, 100) == out
    low = cli._clamd_tuned("MaxThreads 2\n", 100)
    assert "MaxThreads 2" in low and "StreamMaxLength 110M" in low


def test_clamd_tune_keeps_an_edited_cpu_limit(tmp_path, monkeypatch):
    from app import cli
    conf, drop = tmp_path / "clamd.conf", tmp_path / "d" / "jtdt-cpu.conf"
    conf.write_text("StreamMaxLength 25M\n", encoding="utf-8")
    monkeypatch.setattr(cli, "CLAMD_CONF", conf)
    monkeypatch.setattr(cli, "CLAMD_DROPIN", drop)
    monkeypatch.setattr(cli.subprocess, "call", lambda *a, **k: 0)
    cli._clamd_tune(100)
    assert "CPUQuota=" in drop.read_text(encoding="utf-8")
    assert (tmp_path / "clamd.conf.jtdt-orig").read_text(encoding="utf-8") == "StreamMaxLength 25M\n"
    drop.write_text("[Service]\nCPUQuota=50%\n", encoding="utf-8")
    cli._clamd_tune(200)
    assert "CPUQuota=50%" in drop.read_text(encoding="utf-8")
    assert "StreamMaxLength 210M" in conf.read_text(encoding="utf-8")
