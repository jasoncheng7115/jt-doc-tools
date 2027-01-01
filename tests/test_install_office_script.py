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
    assert "jt-doc-tools/main/install-office.sh" in tpl
    assert "--kind cool --jtdt" in tpl and "--kind oxool --jtdt" in tpl and "--kind ncods --jtdt" in tpl


def test_known_traps_are_handled():
    """jt-ipam 實裝時踩過的兩個雷：Collabora 文件寫的金鑰網址會 500、OSSII 的網址要跟隨轉址。"""
    src = SCRIPT.read_text(encoding="utf-8")
    assert "https://pkgs.collaboraoffice.com/downloads/gpg/collaboraonline-release-keyring.gpg" in src
    assert "VENDOR_KEY_URL=https://www.oxoffice.com.tw/deb/OSSII.key" in src
    assert 'KEY=/etc/apt/keyrings/OSSII.asc' in src and 'run curl -fsSL -o "${KEY}" "${VENDOR_KEY_URL}"' in src
    assert 'ag.set("mode", "groups")' in src, "只放本站（mode=first 重啟後會鎖到第一個連進來的主機）"


def test_plaintext_default_admin_password_is_cleared():
    """OxOOL 出廠的 admin_console/password 是明文 admin（帳號 admin）；set-admin-password 只寫雜湊那一欄，
    明文那欄不清掉的話預設密碼照樣能用（2026-12-11 在乾淨的 Ubuntu 24.04 VM 實裝 OxOOL 才發現；COOL 出廠是空的）。"""
    src = SCRIPT.read_text(encoding="utf-8")
    assert 'pw = ac.find("password")' in src and 'pw.text = ""' in src
    assert src.index("set-admin-password") < src.index('pw.text = ""'), "先寫好雜湊密碼才清明文"


def test_admin_password_is_also_kept_in_a_root_only_file():
    """管理後台的隨機密碼只在安裝結束印一次，客戶漏看就進不去（2026-12-14 客戶回報「admin 帳號進不去」）：
    另外寫進只有 root 能讀的檔案（一建立就是 0600，用 umask，不是先建再改權限）、結尾提示檔案位置與重設指令；
    密碼沒設成功時不寫檔。"""
    src = SCRIPT.read_text(encoding="utf-8")
    assert 'ADMIN_FILE="/root/${KIND}-admin-password.txt"' in src
    i = src.index('> "${ADMIN_FILE}"')
    assert "umask 077" in src[src.rindex("(", 0, i) - 40:i], "檔案建立時就要是 0600"
    assert src.index("ADMIN_OK=1") < i and 'if [ "${ADMIN_OK}" = 1 ]' in src, "只有密碼真的設好才寫檔"
    assert "readable by root only" in src and "set-admin-password && sudo systemctl restart" in src


def test_waiting_for_the_service_does_not_print_connection_errors():
    """重啟後服務要幾秒才開始聽 9980，等待迴圈的頭幾次探測本來就會失敗：curl 的錯誤不可以印出來
    （2026-12-15 客戶把「curl: (7) Failed to connect to 127.0.0.1 port 9980」當成安裝失敗回報）。
    真的等不到時照樣中止並給查詢指令。"""
    import re
    src = SCRIPT.read_text(encoding="utf-8")
    loops = re.findall(r"for _ in \$\(seq 1 \d+\); do\n(.*?)\n    done", src, re.S)
    assert len(loops) >= 2, "COOL / OxOOL 與 NCODS 各有一個等待迴圈"
    for body in loops:
        for line in [l for l in body.splitlines() if "curl " in l and "9980" in l]:
            assert "2>/dev/null" in line, f"等待迴圈裡的 curl 要安靜：{line.strip()}"
    assert "did not answer on http://127.0.0.1:9980/hosting/discovery within 2 minutes (journalctl -u" in src


def test_network_check_does_not_print_curl_errors():
    """網路預檢只要拿到任何 HTTP 回應（403 也算）就是連得到；curl 的錯誤不可以印到畫面上
    （2026-12-15 實裝測試：COOL 的套件站首頁回 403，`curl -fsS` 印出「curl: (22) … 403」，看起來像安裝失敗）。
    連不上（000）照樣中止。"""
    import re
    src = SCRIPT.read_text(encoding="utf-8")
    block = src[src.index('info "checking network"'):src.index("export DEBIAN_FRONTEND")]
    for line in [l for l in block.splitlines() if re.search(r"\bcurl ", l)]:
        assert "2>/dev/null" in line and not re.search(r"\s-\w*S", line), f"預檢的 curl 要安靜：{line.strip()}"
    assert "[2345]??" in block and 'die "cannot reach' in block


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


def _theme_block(tmp_path) -> Path:
    """把「jtdt 佈景主題」那一段抽出來，主題目錄換到暫存目錄再跑。"""
    text = SCRIPT.read_text(encoding="utf-8")
    start = text.index("THEME_DIR=/usr/share/oxool/browser/dist/jtdt")
    end = text.index("\nfi\n", start) + 4
    blk = text[start:end].replace("THEME_DIR=/usr/share/oxool/browser/dist/jtdt", f"THEME_DIR={tmp_path}/jtdt", 1)
    p = tmp_path / "blk.sh"
    p.write_text(blk, encoding="utf-8")
    return p


@pytest.mark.parametrize("kind", ["oxool", "cool"])
def test_oxool_gets_the_jtdt_theme(tmp_path, kind):
    """OxOOL 共編時別人的名字標籤 3 秒就收起、字只有 9px（使用者 2026-12-13）：一行安裝放一個 jtdt 佈景主題，
    jtdt 開編輯器時送 theme=jtdt 才會用到。每個檔先匯入預設那一份，desktop / tablet 再加名字標籤的規則；
    少了 branding.css 那一份，伺服器會去主題目錄找、404，預設的配色就不見了（測試機實測抓到）。"""
    blk = _theme_block(tmp_path)
    r = subprocess.run(["bash", "-c", f"set -euo pipefail; KIND={kind}; DRY=0; info(){{ :; }}; . {blk}"],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    d = tmp_path / "jtdt"
    if kind != "oxool":
        assert not d.exists(), "只有 OxOOL 放主題"
        return
    files = {p.name: p.read_text(encoding="utf-8") for p in d.glob("*.css")}
    assert set(files) == {"branding.css", "branding-desktop.css", "branding-tablet.css", "branding-mobile.css"}
    for name, body in files.items():
        assert f'@import url("../{name}");' in body, f"{name} 要先匯入預設那一份"
    rule = ".leaflet-cursor-header{visibility:visible !important"
    assert rule in files["branding-desktop.css"] and rule in files["branding-tablet.css"]
    assert rule not in files["branding-mobile.css"] and rule not in files["branding.css"], "手機畫面太小，不常駐"
    assert "font-size:13px !important" in files["branding-desktop.css"]


def test_oxool_hint_mentions_the_theme():
    # 不跑模擬安裝：裝了 OxOffice 桌面版的機器（例如開發機）會被「不可同一台」那道擋下，這是正確的
    text = SCRIPT.read_text(encoding="utf-8")
    assert "[dry-run] write ${THEME_DIR}/branding.css" in text
    assert "Theme (optional): jtdt" in text and "${THEME_HINT}" in text


def test_package_installs_go_to_a_log_not_the_screen():
    """apt 的上百行輸出與原廠套件在全新安裝時印的「Failed to stop oxool.service」都寫進記錄檔，畫面只印進度
    （2026-12-15 實裝測試抓到：客戶會把這種行當成安裝失敗）；失敗時要印記錄檔最後幾行並中止。"""
    import re
    src = SCRIPT.read_text(encoding="utf-8")
    assert not re.search(r"^\s*run apt-get ", src, re.M), "apt-get 一律走 quiet"
    # 線上與離線共用 apt_update / apt_install（都走 quiet）；直接呼叫 apt-get 的只剩做離線包那兩行，也走 quiet
    assert 'apt_update()  { quiet apt-get "${APT_WAIT[@]}" "${APT_OPTS[@]}" update -q; }' in src
    assert 'apt_install() { quiet apt-get "${APT_WAIT[@]}" "${APT_OPTS[@]}" install -y -q "$@"; }' in src
    bare = [l for l in src.splitlines() if re.match(r"^\s*apt-get ", l)]
    assert not bare, bare
    assert len(re.findall(r"^\s*apt_(update|install)\b", src, re.M)) >= 5
    q = src[src.index("quiet() {"):src.index("\n}\n", src.index("quiet() {"))]
    assert '>> "${LOG}" 2>&1' in q and 'tail -n 40 "${LOG}"' in q and "exit 1" in q
    assert "LOG=/var/log/jtdt-install-office.log" in src


# ---------------------------------------------------------------------------------------------
# 離線安裝（v1.17.75；使用者 2026-12-15「請做」：辦公文件編輯器的網頁 Office 伺服器要能離線部署）
# 實裝驗證在 TEST_PLAN §0.35（測試機擋掉對外連線後只用離線包安裝），這裡守寫法。
# ---------------------------------------------------------------------------------------------

def _block(src: str, start: str, end: str) -> str:
    i = src.index(start)
    return src[i:src.index(end, i)]


def test_offline_options_are_documented_and_exclusive():
    import subprocess
    src = SCRIPT.read_text(encoding="utf-8")
    head = src[:src.index("set -euo pipefail")]
    assert "--make-bundle DIR" in head and "--bundle DIR" in head
    r = subprocess.run(["bash", str(SCRIPT), "--kind", "cool", "--make-bundle", "a", "--bundle", "b"],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 1 and "not both" in r.stderr
    r = subprocess.run(["bash", str(SCRIPT), "--kind", "cool", "--bundle", "b"], capture_output=True, text=True, timeout=30)
    assert r.returncode == 1 and "--jtdt" in r.stderr, "離線安裝一樣要 --jtdt"
    r = subprocess.run(["bash", str(SCRIPT), "--help"], capture_output=True, text=True, timeout=30)
    assert "--make-bundle" in r.stdout and "set -euo" not in r.stdout


def test_bundle_install_reads_only_the_bundle():
    """離線安裝：先核對 SHA256SUMS、種類與發行版；apt 只讀離線包（自己的來源清單與清單目錄，不動這台的
    套件來源）；不做網路檢查、不加原廠套件庫。"""
    src = SCRIPT.read_text(encoding="utf-8")
    b = _block(src, 'if [ -n "${BUNDLE}" ]; then\n  [ -d "${BUNDLE}" ]', "apt_update()")
    assert "sha256sum -c --quiet SHA256SUMS" in b and "checksum mismatch" in b
    assert '[ "${b_kind}" = "${KIND}" ]' in b and '[ "${b_os}" = "${OS}" ]' in b
    assert 'echo "deb [trusted=yes] file:${BUNDLE}/debs ./"' in b
    for opt in ("Dir::Etc::SourceList=", "Dir::Etc::SourceParts=", "Dir::State::Lists="):
        assert opt in b, opt
    assert b.index("sha256sum -c") < b.index("trusted=yes"), "先核對才用"
    assert 'if [ -z "${BUNDLE}" ]; then\ninfo "checking network"' in src
    cool_oxool = src[src.index('VENDOR_NAME="OxOffice Online (OSSII)"'):]
    assert 'if [ -z "${BUNDLE}" ]; then\n  apt_install curl ca-certificates python3' in cool_oxool, "原廠套件庫只在線上安裝時加"


def test_make_bundle_leaves_that_host_unchanged_and_resolves_everything():
    """做包：空的 dpkg 狀態（所有相依都下載）、暫存的來源 / 清單 / 快取，不寫 /etc/apt；
    SHA256SUMS 寫在包外再搬進去（寫在包裡會把寫到一半的自己列進清單，2026-12-15 實裝抓到）。"""
    src = SCRIPT.read_text(encoding="utf-8")
    m = _block(src, 'if [ -n "${MAKE_BUNDLE}" ]; then\n  OUT=', "\n  exit 0\nfi\n")
    assert ': > "${MT}/status"' in m and '"Dir::State::status=${MT}/status"' in m
    for opt in ("Dir::Etc::SourceList=${MT}", "Dir::Etc::SourceParts=${MT}", "Dir::State::Lists=${MT}",
                "Dir::Cache::archives=${MT}"):
        assert opt in m, opt
    assert "--download-only" in m
    assert "/etc/apt/sources.list.d/${" not in m and "/etc/apt/keyrings" not in m, "做包不可以改這台的套件來源"
    assert '> "${MT}/SHA256SUMS"' in m and '"${OUT}/SHA256SUMS.tmp"' not in m
    assert "apt-ftparchive packages ." in m
    assert 'cp "$0" "${OUT}/install-office.sh"' in m, "腳本本身要一起帶走"


def test_ncods_offline_image_is_the_pinned_one():
    """NCODS 離線：docker load 之後核對映像是鎖定的那一版（containerd 儲存回報 amd64 manifest、舊式儲存回報設定檔、
    剛 pull 的回報索引，三個摘要是同一個映像，2026-12-15 對過 ghcr.io）；compose 不 pull。"""
    src = SCRIPT.read_text(encoding="utf-8")
    pinned = src.split("documentserver:v9.3.8@", 1)[1].split("}", 1)[0]
    ids = src.split('NCODS_IMAGE_IDS="${NCODS_IMAGE_IDS:-', 1)[1].split("}", 1)[0].split()
    assert pinned in ids and len(ids) == 3 and all(i.startswith("sha256:") and len(i) == 71 for i in ids)
    load = _block(src, 'info "loading the NCODS image from the bundle', "\n  fi\n")
    assert "docker load" in load and "ncods_image_ok ||" in load
    assert 'if [ -n "${BUNDLE}" ]; then echo "    pull_policy: never"; fi' in src
    assert "docker run --rm --pull never" in src


@pytest.mark.parametrize("jtdt, host", [
    ("https://doc.example.com", "https://doc.example.com:443"), ("http://doc.example.com:8765", "http://doc.example.com:8765"),
    ("https://[2001:db8::5]", "https://[2001:db8::5]:443"), ("http://[2001:db8::5]:8765", "http://[2001:db8::5]:8765")])
def test_the_allowed_host_keeps_ipv6_brackets(tmp_path, jtdt, host):
    """只跑參數那一段：寫進伺服器設定的允許來源，IPv6 要有方括號、沒寫連接埠的補預設值。"""
    src = SCRIPT.read_text(encoding="utf-8")
    part = src[src.index('JTDT="${JTDT%/}"'):src.index('if [ -n "${SERVER_NAME}" ]; then')]
    r = subprocess.run(["bash", "-c", f'die() {{ echo "$*" >&2; exit 1; }}; JTDT="$1"; {part} echo "$WOPI_HOST $JTDT_NAME"', "x", jtdt],
                       capture_output=True, text=True, timeout=30)
    name = "2001:db8::5" if "[" in jtdt else "doc.example.com"
    assert r.stdout.split() == [host, name], r.stderr


@pytest.mark.parametrize("bad", ["https://2001:db8::5", "https://[doc.example.com]", "https://[2001:db8::5", "https://[2001:db8::5]:x"])
def test_ipv6_without_brackets_is_refused(bad):
    r = _run("--kind", "cool", "--jtdt", bad)
    assert r.returncode != 0 and "needs brackets" in r.stderr
