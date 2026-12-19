"""`jtdt sandbox install|status|remove` 與安裝 / 升級流程的接線（v1.17.79）。

使用者 2026-12-19 決定：install.sh 與 jtdt update 自動裝 bubblewrap，Ubuntu 23.10 起
另外裝 AppArmor 設定檔（上游 bwrap-userns-restrict 改名）；發行版自己已有就不裝。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from app import cli
from tools.repo_paths import public_root

INSTALL_SH = public_root() / "install.sh"


@pytest.fixture
def env(monkeypatch, tmp_path):
    aa = tmp_path / "apparmor.d"; aa.mkdir()
    sysctl = tmp_path / "restrict"; sysctl.write_text("1\n")
    monkeypatch.setattr(cli, "APPARMOR_DIR", aa)
    monkeypatch.setattr(cli, "BWRAP_PROFILE", aa / "jtdt-bwrap")
    monkeypatch.setattr(cli, "USERNS_SYSCTL", sysctl)
    monkeypatch.setattr(cli, "_is_linux", lambda: True)
    monkeypatch.setattr(cli, "_is_admin", lambda: True)
    monkeypatch.setattr(cli.shutil, "which", lambda n: "/usr/bin/" + n)
    calls = []

    class R:
        returncode = 0
        stdout = stderr = ""
    monkeypatch.setattr(cli.subprocess, "run", lambda cmd, **k: calls.append(cmd) or R())
    monkeypatch.setattr(cli.subprocess, "call", lambda cmd, **k: calls.append(cmd) or 0)
    monkeypatch.setattr(cli, "_sandbox_probe_as_service", lambda: (True, ""))
    return aa, sysctl, calls


def test_restricted_ubuntu_gets_the_profile(env):
    aa, _, calls = env
    assert cli.svc_sandbox("install") == 0
    prof = aa / "jtdt-bwrap"
    assert prof.read_text(encoding="utf-8") == cli.BWRAP_PROFILE_TEXT
    assert ["apparmor_parser", "-r", str(prof)] in calls


def test_profile_keeps_the_children_without_capabilities():
    t = cli.BWRAP_PROFILE_TEXT
    assert "profile jtdt_bwrap /usr/bin/bwrap" in t
    assert "px /** -> jtdt_bwrap//&jtdt_unpriv_bwrap" in t
    unpriv = t[t.index("profile jtdt_unpriv_bwrap"):]
    assert "audit deny capability," in unpriv and "allow capability" not in unpriv
    assert "allow pix /** -> &jtdt_unpriv_bwrap" in unpriv


def test_not_restricted_means_no_profile(env):
    aa, sysctl, _ = env
    sysctl.write_text("0\n")
    assert cli.svc_sandbox("install") == 0
    assert not (aa / "jtdt-bwrap").exists()


def test_distro_profile_wins_and_ours_is_removed(env):
    aa, _, calls = env
    (aa / "jtdt-bwrap").write_text("old")
    (aa / "bwrap-userns-restrict").write_text("profile bwrap /usr/bin/bwrap flags=(x) {\n}\n")
    assert cli.svc_sandbox("install") == 0
    assert not (aa / "jtdt-bwrap").exists()
    assert ["apparmor_parser", "-R", str(aa / "jtdt-bwrap")] in calls


def test_missing_bwrap_on_debian_is_installed(env, monkeypatch):
    seen = []
    monkeypatch.setattr(cli.shutil, "which", lambda n: None if n == "bwrap" else "/usr/bin/" + n)
    monkeypatch.setattr(cli, "_apt_system", lambda: True)
    monkeypatch.setattr(cli, "_av_quiet", lambda cmd, log=None: seen.append((cmd, log)) or 0)
    assert cli.svc_sandbox("install") == 0
    assert seen[0][0] == ["apt-get", *cli.APT_WAIT, "install", "-y", "-q", "bubblewrap"]
    assert seen[0][1] == cli.SANDBOX_LOG


def test_install_fails_when_the_service_account_still_cannot_use_it(env, monkeypatch):
    monkeypatch.setattr(cli, "_sandbox_probe_as_service", lambda: (False, "bwrap: nope"))
    assert cli.svc_sandbox("install") == 1


def test_install_needs_root(env, monkeypatch):
    monkeypatch.setattr(cli, "_is_admin", lambda: False)
    assert cli.svc_sandbox("install") == 1


def test_remove(env):
    aa, _, calls = env
    (aa / "jtdt-bwrap").write_text(cli.BWRAP_PROFILE_TEXT)
    assert cli.svc_sandbox("remove") == 0
    assert not (aa / "jtdt-bwrap").exists()


def test_not_linux_is_a_no_op(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_is_linux", lambda: False)
    assert cli.svc_sandbox("install") == 0
    assert "Linux only" in capsys.readouterr().out


def test_cli_output_is_ascii(env, capsys):
    cli.svc_sandbox("install")
    cli.svc_sandbox("status")
    out = capsys.readouterr()
    assert (out.out + out.err).isascii()


def test_update_and_install_sh_set_it_up():
    import inspect
    assert "_ensure_sandbox()" in inspect.getsource(cli._ensure_system_deps_for_update)
    sh = INSTALL_SH.read_text(encoding="utf-8")
    main = sh[sh.index("\nmain() {"):]
    assert main.index("install_service\n") < main.index("install_sandbox\n") < main.index("health_check\n")
    body = sh[sh.index("install_sandbox() {"):]
    body = body[:body.index("\n}\n")]
    assert "app.cli sandbox install" in body and "return 0" in body


def test_argparse_knows_the_command():
    src = Path(cli.__file__).read_text(encoding="utf-8")
    assert 'sub.add_parser("sandbox"' in src and 'svc_sandbox(args.sandbox_cmd)' in src


def test_every_apt_call_waits_for_the_dpkg_lock():
    """剛開機的主機上 unattended-upgrades 拿著 dpkg 的鎖 —— 乾淨 Ubuntu 24.04 實裝時
    `jtdt sandbox install` 因此直接失敗（v1.17.80 抓到）。所有 apt-get 都要等鎖。"""
    import re
    assert cli.APT_WAIT == ["-o", "DPkg::Lock::Timeout=600"]
    src = Path(cli.__file__).read_text(encoding="utf-8")
    calls = re.findall(r'\["apt-get",[^\]]*', src)
    assert calls, "找不到 apt-get 呼叫（檢查本身壞了）"
    bad = [c for c in calls if "*APT_WAIT" not in c]
    assert not bad, bad
    sh = INSTALL_SH.read_text(encoding="utf-8")
    assert 'command apt-get -o DPkg::Lock::Timeout=600 "$@"' in sh
    # 函式要定義在第一次用到 apt-get 之前
    first_use = min(m.start() for m in re.finditer(r"\bapt-get (install|update|clean)", sh))
    assert sh.index("apt-get() {") < first_use
    office = (public_root() / "install-office.sh").read_text(encoding="utf-8")
    uses = re.findall(r"quiet apt-get [^\n]*", office)
    assert uses and all('"${APT_WAIT[@]}"' in u for u in uses), uses


def test_install_sh_refreshes_the_package_lists_once_before_installing():
    """清單過期時 `apt-get install` 會 404（乾淨 Ubuntu 24.04 快照實裝：X11 函式庫沒裝上、Office 轉檔失敗）。
    install.sh 的 apt-get 包裝要在第一次 install 前 update 一次，之後不再 update。"""
    import subprocess as sp
    sh = INSTALL_SH.read_text(encoding="utf-8")
    fn = sh[sh.index("_APT_REFRESHED=0"):]
    fn = fn[:fn.index("\n}\n") + 3]
    script = "exec 3>&1\n" + fn + 'command() { echo "CALL: $*" >&3; }\napt-get install -y a\napt-get install -y b\n'
    out = sp.run(["bash", "-c", script], capture_output=True, text=True).stdout
    calls = [l for l in out.splitlines() if l.startswith("CALL:")]
    assert calls == ["CALL: apt-get -o DPkg::Lock::Timeout=600 update -q",
                     "CALL: apt-get -o DPkg::Lock::Timeout=600 install -y a",
                     "CALL: apt-get -o DPkg::Lock::Timeout=600 install -y b"], out


def test_jtdt_update_refreshes_the_package_lists_once(monkeypatch):
    import inspect, re
    calls = []
    monkeypatch.setattr(cli, "_apt_refreshed", False)
    monkeypatch.setattr(cli.shutil, "which", lambda n: "/usr/bin/" + n)
    monkeypatch.setattr(cli.subprocess, "call", lambda cmd, **k: calls.append(cmd) or 0)
    cli._apt_refresh_once()
    cli._apt_refresh_once()
    assert calls == [["apt-get", *cli.APT_WAIT, "update", "-q"]]
    # 每一個 jtdt update 補裝系統套件的 apt-get install 前面都要先叫它
    src = inspect.getsource(cli)
    for m in re.finditer(r'subprocess\.call\(\s*\[\s*"apt-get", \*APT_WAIT, "install"', src):
        before = src[max(0, m.start() - 300):m.start()]
        assert "_apt_refresh_once()" in before, src[m.start():m.start() + 120]
