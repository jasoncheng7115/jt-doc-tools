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
    (["--kind", "onlyoffice", "--jtdt", "https://doc.example.com"], "--kind must be cool, oxool or ncods"),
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
    assert "--kind cool --jtdt" in tpl and "--kind oxool --jtdt" in tpl and "--kind ncods --jtdt" in tpl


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


def test_ncods_runs_a_pinned_image_that_only_trusts_this_site():
    """NCODS（v1.17.65）：Docker 映像用 digest 固定（新版可能改掉這裡依賴的 WOPI 行為）、WOPI 開、JWT 開、
    管理面板與範例頁關（範例頁沒有存取控制）、私有位址過濾不放寬；ipfilter 只放本站、最後一條全部拒絕。"""
    src = SCRIPT.read_text(encoding="utf-8")
    assert "ghcr.io/euro-office/documentserver:v9.3.8@sha256:" in src and ":latest" not in src
    for env in ('WOPI_ENABLED: \\"true\\"', 'JWT_ENABLED: \\"true\\"', 'ADMINPANEL_ENABLED: \\"false\\"',
                'EXAMPLE_ENABLED: \\"false\\"', 'ALLOW_PRIVATE_IP_ADDRESS: \\"false\\"'):
        assert env in src, env
    assert "ncods:ubuntu-24.04" in src
    # 產生設定的那段 Python 實際跑一次
    block = src.split("NCODS_CFG=$(cat <<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    import json
    out = subprocess.run(["python3", "-c", block, "doc.example.com", ""], capture_output=True, text=True, check=True).stdout
    cfg = json.loads(out)
    rules = cfg["services"]["CoAuthoring"]["ipfilter"]["rules"]
    assert rules == [{"address": "doc.example.com", "allowed": True}, {"address": "*", "allowed": False}]
    assert "wopi" not in cfg
    cfg = json.loads(subprocess.run(["python3", "-c", block, "doc.example.com", "office.example.com"],
                                    capture_output=True, text=True, check=True).stdout)
    assert cfg["wopi"] == {"host": "https://office.example.com"}


def _fake_dpkg(tmp_path, desk: bool, core: str):
    """假的 dpkg-query：模擬這台有沒有 OxOffice 桌面版、oxofficelib-core 是哪一版。"""
    b = tmp_path / "bin"
    b.mkdir()
    q = b / "dpkg-query"
    lines = "echo 'oxoffice-writer install ok installed'" if desk else "true"
    q.write_text("#!/bin/sh\ncase \"$*\" in\n  *oxofficelib-core*) printf '%s' '" + core + "' ;;\n  *) " + lines + " ;;\nesac\n",
                 encoding="utf-8")
    q.chmod(0o755)
    import os
    return {**os.environ, "PATH": f"{b}:{os.environ.get('PATH', '')}"}


@pytest.mark.parametrize("desk, core, refused", [
    (True, "11.0.5-1", True),       # 同一台裝了 OxOffice 桌面版（jt-doc-tools 的一行安裝會裝）
    (False, "11.0.5-1", True),      # 桌面版拿掉了，但共用核心還停在 11
    (False, "10.1.0-1", False),     # OxOOL 自己的核心
    (False, "", False),             # 全新機器
])
def test_oxool_refuses_a_host_with_the_oxoffice_desktop_suite(tmp_path, desk, core, refused):
    """v1.17.66：OxOffice 桌面版跟 OxOOL 共用 oxofficelib，桌面版把核心升到 11 之後 OxOOL 一開試算表就崩潰
    （文書檔照常，很難發現；2026-12-11 在測試機實際發生）。"""
    env = _fake_dpkg(tmp_path, desk, core)
    r = subprocess.run(["bash", str(SCRIPT), "--kind", "oxool", "--jtdt", "https://doc.example.com", "--dry-run"],
                       capture_output=True, text=True, timeout=60, env=env)
    hit = "OxOffice desktop suite" in r.stderr
    assert hit == refused, (r.returncode, r.stderr)
    if refused:
        assert r.returncode != 0
    # COOL 用自己的核心，不受影響
    r = subprocess.run(["bash", str(SCRIPT), "--kind", "cool", "--jtdt", "https://doc.example.com", "--dry-run"],
                       capture_output=True, text=True, timeout=60, env=env)
    assert "OxOffice desktop suite" not in r.stderr
