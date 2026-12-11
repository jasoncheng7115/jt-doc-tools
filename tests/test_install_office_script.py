"""網頁 Office 伺服器一行安裝（`install-office.sh`，v1.17.64；使用者 2026-12-11「最好是我們寫的一行安裝 script」）。

實際安裝在 Ubuntu 24.04 容器裡跑過 COOL 與 OxOOL（套件裝得起來、設定檔改對：alias_groups 只放本站、
REST 只收本機、憑證驗證開、設定檔註解保留）；容器沒有 systemd，服務啟動那一段要在真的主機上驗。
這裡驗不用網路的部分：語法、參數檢查（`--jtdt` 只收 scheme://host[:port]，那個值會寫進伺服器設定）、
設定頁給的指令跟檔名一致。
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from tools.repo_paths import public_root

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = public_root() / "install-office.sh"


def _run(*args):
    return subprocess.run(["bash", str(SCRIPT), *args, "--dry-run"], capture_output=True, text=True, timeout=60)


def test_syntax_and_shellcheck():
    assert subprocess.run(["bash", "-n", str(SCRIPT)]).returncode == 0
    if shutil.which("shellcheck"):
        r = subprocess.run(["shellcheck", "-S", "warning", str(SCRIPT)], capture_output=True, text=True)
        assert r.returncode == 0, r.stdout


@pytest.mark.parametrize("args, msg", [
    (["--kind", "onlyoffice", "--jtdt", "https://doc.example.com"], "--kind must be cool or oxool"),
    (["--kind", "cool"], "--jtdt"),
    (["--kind", "cool", "--jtdt", "https://doc.example.com/x"], "only scheme://host[:port]"),
    (["--kind", "cool", "--jtdt", "https://u:p@doc.example.com"], "only scheme://host[:port]"),
    (["--kind", "cool", "--jtdt", "ftp://doc.example.com"], "must start with https://"),
    (["--kind", "cool", "--jtdt", "https://doc.example.com;rm"], "invalid host name"),
    (["--kind", "cool", "--jtdt", "https://doc.example.com", "--server-name", "a b"], "invalid host name"),
])
def test_bad_arguments_are_refused(args, msg):
    r = _run(*args)
    assert r.returncode != 0 and msg in r.stderr, (r.returncode, r.stderr)


def test_settings_page_points_at_this_script():
    tpl = (ROOT / "app/admin/templates/admin_office_editor.html").read_text(encoding="utf-8")
    assert "jt-doc-tools@main/install-office.sh" in tpl
    assert "--kind cool --jtdt" in tpl and "--kind oxool --jtdt" in tpl


def test_known_traps_are_handled():
    """jt-ipam 實裝時踩過的兩個雷：Collabora 文件寫的金鑰網址會 500、OSSII 的網址要跟隨轉址。"""
    src = SCRIPT.read_text(encoding="utf-8")
    assert "https://pkgs.collaboraoffice.com/downloads/gpg/collaboraonline-release-keyring.gpg" in src
    assert "curl -fsSL -o /etc/apt/keyrings/OSSII.asc https://www.oxoffice.com.tw/deb/OSSII.key" in src
    assert 'ag.set("mode", "groups")' in src, "只放本站（mode=first 重啟後會鎖到第一個連進來的主機）"


def test_plaintext_default_admin_password_is_cleared():
    """OxOOL 出廠的 admin_console/password 是明文 admin（帳號 admin）；set-admin-password 只寫雜湊那一欄，
    明文那欄不清掉的話預設密碼照樣能用（2026-12-11 在乾淨的 Ubuntu 24.04 VM 實裝 OxOOL 才發現；COOL 出廠是空的）。"""
    src = SCRIPT.read_text(encoding="utf-8")
    assert 'pw = ac.find("password")' in src and 'pw.text = ""' in src
    assert src.index("set-admin-password") < src.index('pw.text = ""'), "先寫好雜湊密碼才清明文"
