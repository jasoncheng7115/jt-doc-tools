#!/usr/bin/env bash
# ==========================================================================
# Jason Tools 文件工具箱 — 一鍵安裝（Linux / macOS）
#
# 用法：  curl -fsSL https://raw.githubusercontent.com/jasoncheng7115/jt-doc-tools/main/install.sh | sudo bash
#
# 系統需求：
#   • Linux: Ubuntu 22.04+ / Debian 12+ / Fedora 38+ 等較新發行版
#   • macOS: 12+ (Monterey 以後)
#   • 必須以 root / sudo 執行（system-wide 安裝）
# ==========================================================================
set -euo pipefail

REPO_URL="${JTDT_REPO_URL:-https://github.com/jasoncheng7115/jt-doc-tools}"
REPO_BRANCH="${JTDT_REPO_BRANCH:-main}"

# 服務綁定。預設只綁本機（最安全）。
# 三種覆寫方式（優先順序）：CLI flag > env var > 互動詢問 > 預設
BIND_HOST_DEFAULT="127.0.0.1"
BIND_PORT_DEFAULT="8765"
BIND_HOST="${JTDT_HOST:-}"
BIND_PORT="${JTDT_PORT:-}"
NO_PROMPT=0
HOST_FROM_FLAG=0   # 用 flag 指定的就跳過互動詢問

# CLI 參數解析
while [ $# -gt 0 ]; do
    case "$1" in
        --bind|--host)
            [ -z "${2:-}" ] && { echo "$1 後面要接位址，例：$1 0.0.0.0" >&2; exit 2; }
            BIND_HOST="$2"; HOST_FROM_FLAG=1; shift 2 ;;
        --port)
            [ -z "${2:-}" ] && { echo "$1 後面要接 port，例：$1 8080" >&2; exit 2; }
            BIND_PORT="$2"; shift 2 ;;
        --no-prompt|-y|--yes)
            NO_PROMPT=1; shift ;;
        --help|-h)
            cat <<EOF
用法：sudo bash install.sh [選項]

選項：
  --bind <addr>      服務監聽的位址（預設 127.0.0.1，僅本機）
                     常用：0.0.0.0 = 所有介面（內網可連）
  --port <port>      服務監聽的 port（預設 8765）
  --no-prompt, -y    全程不詢問，使用預設值（curl | bash 一行安裝會自動進入此模式）
  --help, -h         顯示這份說明

也可用環境變數：
  JTDT_HOST=0.0.0.0 sudo bash install.sh
  JTDT_PORT=8080    sudo bash install.sh

範例：
  sudo bash install.sh                              # 互動式安裝
  sudo bash install.sh --bind 0.0.0.0 --port 8080   # 內網部署
  curl -fsSL ... | sudo JTDT_HOST=0.0.0.0 bash      # 一行安裝 + 開放區網
EOF
            exit 0 ;;
        *) shift ;;
    esac
done

# 顏色輸出
C_RST='\033[0m'; C_RED='\033[31m'; C_GRN='\033[32m'; C_YEL='\033[33m'; C_CYN='\033[36m'
log()   { printf "${C_CYN}==>${C_RST} %s\n" "$*"; }
ok()    { printf "${C_GRN}✓${C_RST}  %s\n" "$*"; }
warn()  { printf "${C_YEL}⚠${C_RST}  %s\n" "$*" >&2; }
# 失敗時**一定要附上求助網址** —— 使用者看到一行錯誤訊息通常不知道下一步，
# 而多數失敗（缺 git、企業 TLS、磁碟不足、標籤衝突）那一頁都寫了怎麼辦。
# **網址跟著作業系統語言走**：中文系統給中文頁，其餘一律英文頁
#（使用者 2026-09-14：「os 如果是中文版就連中文，非中文的預設連英文」）。
case "${LC_ALL:-${LC_MESSAGES:-${LANG:-}}}" in
  zh*|*zh_TW*|*zh_CN*|*Hant*|*Hans*)
    TROUBLESHOOT_URL="https://jasoncheng7115.github.io/jt-doc-tools/troubleshooting.html" ;;
  *)
    TROUBLESHOOT_URL="https://jasoncheng7115.github.io/jt-doc-tools/troubleshooting-en.html" ;;
esac
die()   { printf "${C_RED}✗${C_RST}  %s\n" "$*" >&2; printf "${C_YEL}→${C_RST}  安裝與升級疑難排解：%s\n" "$TROUBLESHOOT_URL" >&2; exit 1; }
# 這支腳本裡所有的 apt-get 都經過這裡：
# ① 等 dpkg 的鎖（最多 10 分鐘）—— 剛開機的主機上 unattended-upgrades 常常正拿著鎖，apt-get 會直接失敗；
#    舊版 apt 不認得這個設定會忽略。
# ② 第一次 install 之前先更新一次套件清單 —— 清單過期時鏡像站已經沒有舊版的檔案，install 會 404
#    （乾淨 Ubuntu 24.04 快照實裝時 X11 函式庫就這樣沒裝上、Office 轉檔失敗）。更新失敗照樣往下做。
_APT_REFRESHED=0
apt-get() {
    if [ "${_APT_REFRESHED}" = 0 ] && [ "${1:-}" = install ]; then
        _APT_REFRESHED=1
        command apt-get -o DPkg::Lock::Timeout=600 update -q >/dev/null 2>&1 || true
    fi
    command apt-get -o DPkg::Lock::Timeout=600 "$@"
}

# --------------------------------------------------------------------- 平台

OS="$(uname -s)"
case "$OS" in
    Linux)   PLATFORM=linux ;;
    Darwin)  PLATFORM=macos ;;
    *)       die "不支援的作業系統：${OS}（本程式只支援 Linux 與 macOS，Windows 請改用 install.ps1）" ;;
esac

ARCH="$(uname -m)"
case "$ARCH" in
    x86_64|amd64)  ARCH=x86_64 ;;
    arm64|aarch64) ARCH=arm64 ;;
    *)             die "不支援的硬體：$ARCH" ;;
esac

# --------------------------------------------------------------------- 權限

if [ "$(id -u)" -ne 0 ]; then
    die "需要系統管理員權限，請改用：  sudo bash install.sh"
fi

# ----------------------------------------------------------------- 網路檢查
# 沒網路（VPN 沒開、防火牆擋、DNS 壞）就馬上喊，不要等 uv / python / git
# tarball 各自慢慢 timeout 才知道。
# 封閉網路（公司只開放內部 PyPI 代理 / git 鏡像）本來就連不到這三個 host，
# 但**該裝得起來** —— 見 OFFLINE.md 的「走公司代理直接安裝」。
# 設 JTDT_SKIP_NET_CHECK=1 明確略過這道檢查（要自己確保 uv 與套件來源可達）。
if [ "${JTDT_SKIP_NET_CHECK:-0}" = "1" ]; then
    warn "已略過網路預檢（JTDT_SKIP_NET_CHECK=1）—— 請確認 uv 與套件來源可達"
else
log "檢查網路連線 ..."
NET_OK=0
for host in github.com raw.githubusercontent.com astral.sh; do
    if curl -fsS --max-time 8 -o /dev/null -I "https://$host/" 2>/dev/null; then
        NET_OK=1; break
    fi
done
if [ "$NET_OK" -ne 1 ]; then
    die "連不上網路（github.com / raw.githubusercontent.com / astral.sh 都不通）。若這是封閉網路，請看 OFFLINE.md，並以 JTDT_SKIP_NET_CHECK=1 重跑。"
fi
ok "網路 OK"
fi

# --------------------------------------------------------------------- 路徑

if [ "$PLATFORM" = "linux" ]; then
    INSTALL_DIR="${JTDT_INSTALL_DIR:-/opt/jt-doc-tools}"
    # 預設 /var/lib/jt-doc-tools/data；若該位置磁碟 quota / 空間不足，
    # 可在安裝前 export JTDT_DATA_DIR=/path/with/space 覆蓋
    DATA_DIR="${JTDT_DATA_DIR:-/var/lib/jt-doc-tools/data}"
    LOG_DIR=/var/log
    SVC_FILE=/etc/systemd/system/jt-doc-tools.service
    SVC_USER=jtdt
else
    # macOS: 程式裝在 /usr/local，但「服務」是 .app (放 /Applications)。
    # 不用 LaunchAgent — OxOffice/LibreOffice 的 macOS build 只有 AquaSal
    # plugin (沒 svp/headless)，強制需要 WindowServer 連線。LaunchAgent
    # 在 gui/$uid 仍拿不到 WindowServer，subprocess 會 SIGABRT。
    # .app 透過 LaunchServices 啟動，能拿到完整 Aqua context。
    INSTALL_DIR=/usr/local/jt-doc-tools
    REAL_USER="${SUDO_USER:-}"
    # 直接以 root 身分執行（沒走 sudo），也試著找出當前 GUI console user。
    # macOS 的 .app + LaunchServices 必需以該 GUI user 身分擁有，否則
    # AquaSal 抓不到 WindowServer，soffice 子行程會 SIGABRT。
    if [ -z "$REAL_USER" ] || [ "$REAL_USER" = "root" ]; then
        # 從 /dev/console 取得目前登入桌面的使用者
        CONSOLE_USER=$(stat -f "%Su" /dev/console 2>/dev/null || true)
        if [ -n "$CONSOLE_USER" ] && [ "$CONSOLE_USER" != "root" ]; then
            warn "偵測到 root 直接執行，將以桌面登入的 user『${CONSOLE_USER}』做為 .app 擁有者。"
            warn "（建議下次改用：sudo bash install.sh，避免猜測使用者）"
            REAL_USER="$CONSOLE_USER"
        else
            die "macOS 找不到非 root 桌面使用者。請以一般 user + sudo 執行：sudo bash install.sh
   原因：.app 需 GUI user 擁有，否則 OxOffice/LibreOffice 子行程會缺少 Aqua context。"
        fi
    fi
    REAL_HOME=$(eval echo "~$REAL_USER")
    REAL_UID=$(id -u "$REAL_USER")
    DATA_DIR="$REAL_HOME/Library/Application Support/jt-doc-tools/data"
    LOG_DIR="$REAL_HOME/Library/Logs"
    APP_DIR="/Applications/Jason Tools 文件工具箱.app"
    SVC_USER="$REAL_USER"
fi

CLI_LINK=/usr/local/bin/jtdt

# --------------------------------------------------------------------- 互動詢問

# 詢問監聽位址。優先順序：CLI flag > env var > 互動 (TTY) > 預設
ask_bind_host() {
    # 已經透過 flag/env 指定了 → 不問
    [ -n "$BIND_HOST" ] && return 0
    # --no-prompt → 直接用預設
    [ "$NO_PROMPT" -eq 1 ] && { BIND_HOST="$BIND_HOST_DEFAULT"; return 0; }
    # 沒 TTY（curl | bash 走這條）→ 預設並提示
    # 要真的打開一次才算數：`[ -r /dev/tty ]` 只看權限位元（永遠可讀），從 SSH 非互動指令、
    # 排程或自動化工具跑時沒有控制終端，下面的 `read </dev/tty` 打不開，set -e 會中止整個安裝。
    if ! { : </dev/tty; } 2>/dev/null; then
        BIND_HOST="$BIND_HOST_DEFAULT"
        warn "非互動模式，預設只綁 ${BIND_HOST}（僅本機）。要從區網連請改用："
        warn "  curl ... | sudo JTDT_HOST=0.0.0.0 bash"
        return 0
    fi
    # 互動詢問
    printf "\n${C_CYN}==>${C_RST} 服務監聽的網路介面：\n"
    printf "  1) ${C_GRN}127.0.0.1${C_RST}    僅本機（預設，最安全）\n"
    printf "  2) ${C_GRN}0.0.0.0${C_RST}      區網所有介面（內網部署用，要設防火牆）\n"
    printf "  3) 自訂位址\n"
    local ans
    printf "請選擇 [1/2/3] (預設 1)： "
    read -r ans </dev/tty
    case "${ans:-1}" in
        1|"")  BIND_HOST="127.0.0.1" ;;
        2)     BIND_HOST="0.0.0.0" ;;
        3)     printf "請輸入位址： "; read -r BIND_HOST </dev/tty
               [ -z "$BIND_HOST" ] && BIND_HOST="$BIND_HOST_DEFAULT" ;;
        *)     warn "未識別的選項「${ans}」，使用預設 ${BIND_HOST_DEFAULT}"
               BIND_HOST="$BIND_HOST_DEFAULT" ;;
    esac
}

ask_bind_host
[ -z "$BIND_PORT" ] && BIND_PORT="$BIND_PORT_DEFAULT"

# 給後面 templates 用的「對外可顯示」URL：
# - 0.0.0.0 顯示給人看會誤導（它是 listen address，不是可連的 URL），
#   改顯示機器的主要 IP 或回 127.0.0.1
ADVERTISED_HOST="$BIND_HOST"
if [ "$BIND_HOST" = "0.0.0.0" ]; then
    # 拿一個對外可用的 IP。`hostname -I` 是 Linux only（macOS 沒這個 flag，且
    # 配上 set -e + pipefail 會讓整個 install abort）。所以平台分流：
    if [ "$PLATFORM" = "macos" ]; then
        ADVERTISED_HOST="$(ipconfig getifaddr en0 2>/dev/null || true)"
        [ -z "$ADVERTISED_HOST" ] && ADVERTISED_HOST="$(ipconfig getifaddr en1 2>/dev/null || true)"
    else
        ADVERTISED_HOST="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
    fi
    [ -z "$ADVERTISED_HOST" ] && ADVERTISED_HOST="127.0.0.1"
    warn "已綁 0.0.0.0：服務將對區網開放。請務必：①放在 nginx/Caddy 反向代理 + HTTPS 後面"
    warn "  ②啟用認證 + 強密碼 + 2FA ③設防火牆只放需要的來源。"
    warn "  ⚠ 不建議直接對『公開網際網路』開放：同仁會用它處理公司內部 / 機密文件，"
    warn "     對外開放等於把這些文件與後台一併暴露，有資料外洩風險（本工具也會解析上傳"
    warn "     檔案，屬高風險攻擊面）。首選只在內網 / VPN 使用。詳見 OPS.md。"
fi

# --------------------------------------------------------------------- 工具

require() {
    command -v "$1" >/dev/null 2>&1 || die "缺少必要指令：$1，請先安裝。"
}

require curl
require uname
require id

# git 不是強制必要（沒有就用 tarball），但有的話比較好
HAS_GIT=0
if command -v git >/dev/null 2>&1; then HAS_GIT=1; fi

# uv TLS 的環境變數在 uv 裝好之後才設（見 set_uv_tls_env）—— 要先問 uv 自己認得哪一個。
# 程式執行時的 Python HTTPS（下載 tessdata 等）也吃企業 CA：自動把 SSL_CERT_FILE
# 指到 OS 系統 CA bundle（企業 CA 通常已在裡面，apt/curl 能動即代表有）。這樣完全
# 不用客戶手動設定，照原本 install/update 跑就能在 TLS 替換環境下載成功。
if [ -z "${SSL_CERT_FILE:-}" ]; then
    for _ca in /etc/ssl/certs/ca-certificates.crt \
               /etc/pki/tls/certs/ca-bundle.crt \
               /etc/ssl/ca-bundle.pem /etc/ssl/cert.pem; do
        if [ -r "$_ca" ]; then export SSL_CERT_FILE="$_ca"; break; fi
    done
fi
# 最後手段（企業 CA 不在 OS 信任庫時）：JTDT_TLS_INSECURE=1 停用憑證驗證。
# 有 MITM 風險，僅在你信任的內網環境使用。正解仍是把企業 CA 裝進 OS 信任庫。
CURL_TLS_OPT=""
if [ "${JTDT_TLS_INSECURE:-0}" = "1" ]; then
    warn "JTDT_TLS_INSECURE=1：已停用 TLS 憑證驗證（uv + curl）。僅限信任的內網/企業環境，有 MITM 風險。"
    export UV_INSECURE_HOST="${UV_INSECURE_HOST:-pypi.org files.pythonhosted.org github.com objects.githubusercontent.com astral.sh}"
    CURL_TLS_OPT="-k"
fi

# --------------------------------------------------------------------- Office

detect_office() {
    # 優先順序：OxOffice (台灣 OSSII fork) > LibreOffice。
    # 注意 OxOffice 的 `soffice --version` 字串仍會顯示 "LibreOffice X.Y.Z"
    # （fork 沒改）— 所以判斷一個 binary 是不是 OxOffice 不能看 --version，
    # 要看路徑（/opt/oxoffice/, /Applications/OxOffice.app）或專屬 binary
    # `oxoffice`。
    DETECTED_OFFICE=""

    # OxOffice 優先
    if [ -d "/Applications/OxOffice.app" ]; then
        DETECTED_OFFICE="OxOffice"
        local v
        v="$(defaults read /Applications/OxOffice.app/Contents/Info.plist CFBundleShortVersionString 2>/dev/null)"
        [ -n "$v" ] && DETECTED_OFFICE="OxOffice $v"
        return 0
    fi
    if command -v oxoffice >/dev/null 2>&1; then
        local v
        v="$(oxoffice --version 2>/dev/null | head -1)"
        DETECTED_OFFICE="${v:-OxOffice}"
        return 0
    fi
    if [ -x "/opt/oxoffice/program/soffice" ]; then
        local v
        v="$(/opt/oxoffice/program/soffice --version 2>/dev/null | head -1 | sed 's/LibreOffice/OxOffice/')"
        DETECTED_OFFICE="${v:-OxOffice}"
        return 0
    fi

    # LibreOffice
    if [ -d "/Applications/LibreOffice.app" ]; then
        DETECTED_OFFICE="LibreOffice"
        local v
        v="$(defaults read /Applications/LibreOffice.app/Contents/Info.plist CFBundleShortVersionString 2>/dev/null)"
        [ -n "$v" ] && DETECTED_OFFICE="LibreOffice $v"
        return 0
    fi
    local bin
    for bin in soffice libreoffice; do
        if command -v "$bin" >/dev/null 2>&1; then
            local v
            v="$("$bin" --version 2>/dev/null | head -1)"
            DETECTED_OFFICE="${v:-$bin}"
            return 0
        fi
    done
    [ -x "/usr/bin/soffice" ] && { DETECTED_OFFICE="$(/usr/bin/soffice --version 2>/dev/null | head -1 || echo soffice)"; return 0; }
    [ -x "/usr/local/bin/soffice" ] && { DETECTED_OFFICE="$(/usr/local/bin/soffice --version 2>/dev/null | head -1 || echo soffice)"; return 0; }
    return 1
}

install_oxoffice_x11_runtime_libs_linux() {
    # OxOffice / LibreOffice oosplash + cairo + GTK 啟動時 dlopen 整套 lib，
    # 即使是 --headless 模式也會。Debian / Ubuntu minimal / server 安裝缺很多，
    # apt 預設又被 --no-install-recommends 削減，會導致 office-to-pdf 一執行就掛
    # （錯誤訊息類似「libX11-xcb.so.1: cannot open shared object file」）。
    # 一次裝齊比客戶踩一個補一個好；列表須跟 app/core/sys_deps.py:_OXOFFICE_X11_LIBS
    # 同步維護。
    [ "$PLATFORM" = "linux" ] || return 0
    local pkgs="libxinerama1 libxrandr2 libxcursor1 libxi6 libxtst6 \
                libsm6 libxext6 libxrender1 \
                libx11-xcb1 libxcomposite1 libxdamage1 libxfixes3 \
                libxkbcommon0 \
                libdbus-1-3 libcups2 \
                libfontconfig1 libfreetype6 libcairo2 \
                libpango-1.0-0 libpangocairo-1.0-0 libgdk-pixbuf-2.0-0 \
                libnss3 \
                default-jre-headless"
    log "安裝 OxOffice / LibreOffice 執行時依賴 (X11 / 字型 / Java JRE) ..."
    if command -v apt-get >/dev/null 2>&1; then
        # shellcheck disable=SC2086
        DEBIAN_FRONTEND=noninteractive apt-get install -y $pkgs \
            || warn "OxOffice 執行時依賴部分安裝失敗（office-to-pdf 可能無法啟動）"
    elif command -v dnf >/dev/null 2>&1; then
        dnf install -y \
            libXinerama libXrandr libXcursor libXi libXtst \
            libSM libXext libXrender \
            libX11-xcb libXcomposite libXdamage libXfixes \
            libxkbcommon \
            dbus-libs cups-libs \
            fontconfig freetype cairo \
            pango gdk-pixbuf2 nss \
            java-21-openjdk-headless 2>/dev/null \
            || dnf install -y \
                libXinerama libXrandr libXcursor libXi libXtst \
                libSM libXext libXrender \
                libX11-xcb libXcomposite libXdamage libXfixes \
                libxkbcommon \
                dbus-libs cups-libs \
                fontconfig freetype cairo \
                pango gdk-pixbuf2 nss \
                java-17-openjdk-headless \
            || warn "OxOffice 執行時依賴部分安裝失敗（office-to-pdf 可能無法啟動）"
    fi
}

install_oxoffice_linux() {
    log "嘗試從 GitHub 下載並安裝 OxOffice ..."
    local tmp; tmp="$(mktemp -d)"
    local api="https://api.github.com/repos/OSSII/OxOffice/releases/latest"

    # OSSII 把 Linux 套件做成 zip 打包（裡面有 ~30 個 .deb / .rpm），
    # asset 名長相是 `OxOffice-11.0.4-deb.zip` / `OxOffice-11.0.4-rpm.zip`。
    # 我們先抓 asset list 找對的 zip，下載後解壓，再用該 distro 的套件管理器
    # 把資料夾裡所有 .deb / .rpm 一次裝上。
    local pkg_kind=""
    local installer=""
    if command -v apt-get >/dev/null 2>&1; then
        pkg_kind="deb"
        installer="apt-get"
    elif command -v dnf >/dev/null 2>&1; then
        pkg_kind="rpm"
        installer="dnf"
    else
        warn "未偵測到 apt 或 dnf，無法自動安裝 OxOffice"
        return 1
    fi

    local url
    url="$(curl -fsSL "$api" \
        | grep browser_download_url \
        | grep -iE "OxOffice[^\"]*-${pkg_kind}\\.zip" \
        | head -1 | sed -E 's/.*"(https[^"]+)".*/\1/')"
    if [ -z "$url" ]; then
        warn "OxOffice latest release 找不到 ${pkg_kind} zip asset"
        return 1
    fi
    log "下載 ${url}（約 350-400MB，請稍候）"
    curl -fLo "$tmp/oxoffice-pack.zip" "$url" || return 1

    log "解壓套件 ..."
    if ! command -v unzip >/dev/null 2>&1; then
        log "  安裝 unzip ..."
        if [ "$installer" = "apt-get" ]; then
            DEBIAN_FRONTEND=noninteractive apt-get install -y unzip || return 1
        else
            dnf install -y unzip || return 1
        fi
    fi
    unzip -q -o "$tmp/oxoffice-pack.zip" -d "$tmp/oxoffice/" || return 1

    log "安裝 ${pkg_kind} 套件（一次性裝 30+ 個套件，需要一兩分鐘）..."
    # 各釋出可能直接放在 root，也可能在子目錄；都搜一下
    local pkgs
    pkgs="$(find "$tmp/oxoffice/" -name "*.${pkg_kind}" -type f)"
    if [ -z "$pkgs" ]; then
        warn "解壓後找不到 .${pkg_kind} 檔"
        return 1
    fi
    # shellcheck disable=SC2086
    if [ "$installer" = "apt-get" ]; then
        DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends $pkgs || return 1
    else
        dnf install -y $pkgs || return 1
    fi
    rm -rf "$tmp"
    return 0
}

install_libreoffice_linux() {
    log "改用 LibreOffice ..."
    # 顯式列出 impress：有些發行版 / 精簡安裝的 libreoffice 這個 meta 套件不含
    # Impress 模組，而「PDF 轉簡報檔」少了它就不能用 —— 且缺模組時 soffice 只回
    # 一句 "source file could not be loaded"，訊息完全看不出是缺元件。
    if command -v apt-get >/dev/null 2>&1; then
        DEBIAN_FRONTEND=noninteractive apt-get install -y libreoffice libreoffice-impress fonts-noto-cjk
    elif command -v dnf >/dev/null 2>&1; then
        dnf install -y libreoffice libreoffice-impress google-noto-cjk-fonts
    else
        return 1
    fi
}

install_oxoffice_macos() {
    log "嘗試從 GitHub 下載並安裝 OxOffice ..."
    local tmp; tmp="$(mktemp -d)"
    local api="https://api.github.com/repos/OSSII/OxOffice/releases/latest"
    local arch_tag="x86_64"
    [ "$ARCH" = "arm64" ] && arch_tag="arm64\|aarch64"
    local url
    url="$(curl -fsSL "$api" | grep browser_download_url | grep -iE '\.dmg' | grep -iE "macos|darwin" | head -1 | sed -E 's/.*"(https[^"]+)".*/\1/')"
    [ -n "$url" ] || return 1
    log "下載 $url"
    curl -fLo "$tmp/oxoffice.dmg" "$url" || return 1
    local mnt
    mnt="$(hdiutil attach "$tmp/oxoffice.dmg" -nobrowse -noverify -noautoopen | tail -1 | awk '{print $3}')"
    [ -d "$mnt" ] || return 1
    if [ -d "$mnt/OxOffice.app" ]; then
        cp -R "$mnt/OxOffice.app" /Applications/
    fi
    hdiutil detach "$mnt" -quiet || true
    [ -d "/Applications/OxOffice.app" ] || return 1
    return 0
}

install_libreoffice_macos() {
    log "改用 LibreOffice ..."
    if command -v brew >/dev/null 2>&1; then
        brew install --cask libreoffice
    else
        warn "未安裝 Homebrew，無法自動安裝 LibreOffice"
        return 1
    fi
}

ensure_office() {
    # OxOffice 優先策略：
    #   - 已裝 OxOffice → 直接用
    #   - 已裝 LibreOffice 但沒 OxOffice → 試裝 OxOffice（OSSII 台灣 fork，
    #     CJK 支援更好），失敗就保留現有 LibreOffice
    #   - 兩者都沒裝 → OxOffice → LibreOffice
    detect_office && local PRE="$DETECTED_OFFICE" || local PRE=""

    if [ -n "$PRE" ] && echo "$PRE" | grep -qi "OxOffice"; then
        ok "已偵測到 Office 引擎：$PRE"
        return 0
    fi

    if [ -n "$PRE" ]; then
        log "已偵測到 ${PRE}，但 OxOffice (OSSII 台灣 fork) CJK 支援更好，嘗試補裝 ..."
    else
        log "未偵測到任何 Office 引擎"
    fi

    local ox_ok=0
    if [ "$PLATFORM" = "linux" ]; then
        install_oxoffice_linux && ox_ok=1
    else
        install_oxoffice_macos && ox_ok=1
    fi

    if [ $ox_ok -eq 1 ] && detect_office; then
        ok "OxOffice 安裝完成：$DETECTED_OFFICE"
        return 0
    fi

    # OxOffice 失敗
    if [ -n "$PRE" ]; then
        warn "OxOffice 安裝失敗，繼續用既有的 $PRE"
        return 0
    fi

    log "OxOffice 安裝失敗，改用 LibreOffice ..."
    if [ "$PLATFORM" = "linux" ]; then
        install_libreoffice_linux
    else
        install_libreoffice_macos
    fi

    if ! detect_office; then
        echo
        warn "OxOffice 與 LibreOffice 都自動安裝失敗（常見於 LXC / 精簡容器 / 無 X11 環境）。"
        warn "繼續安裝；本工具 37 個工具中有 26 個不需要 Office 引擎，仍可正常運作。"
        warn "若需要 Office 轉檔 / PDF 轉文書檔等 19 個工具，請手動安裝後重啟服務："
        warn "  • OxOffice：    https://github.com/OSSII/OxOffice/releases"
        warn "  • LibreOffice： https://www.libreoffice.org/download/"
        return 0
    fi
    ok "Office 引擎安裝完成：$DETECTED_OFFICE"
}

# --------------------------------------------------------------------- tesseract

# Tesseract OCR — 軟依賴。pdf-editor 在原 PDF 字型缺/壞 ToUnicode CMap 時
# 用 OCR 從 bbox 影像重建文字（例：登入系統 → 翕⊕ㄱ → OCR → 登入系統）。
# 沒裝就退到「請使用者手動重打」訊息，本體運作不受影響 — 因此這個函式
# 任何錯誤都只 warn 不 die，絕不阻擋安裝流程。
install_tesseract() {
    # `sudo` 的 PATH 只有 /usr/bin:/bin:/usr/sbin:/sbin，看不到 Homebrew 裝的 tesseract：
    # 已經裝好也會每次重跑 brew install，裝完還誤報「偵測不到 chi_tra」。ARM 的 brew 排前面。
    if [ "$PLATFORM" = "macos" ]; then
        local d
        for d in /opt/homebrew/bin /usr/local/bin; do
            [ -d "$d" ] || continue
            case ":$PATH:" in *":$d:"*) ;; *) PATH="$PATH:$d" ;; esac
        done
    fi
    if command -v tesseract >/dev/null 2>&1; then
        local langs
        langs="$(tesseract --list-langs 2>/dev/null | tail -n +2 | tr '\n' ' ')"
        if echo "$langs" | grep -q "chi_tra"; then
            ok "tesseract 已存在，繁中訓練檔已就緒"
            return 0
        fi
        log "tesseract 已存在但缺繁中訓練檔，補裝 chi_tra ..."
    else
        log "安裝 tesseract OCR（pdf-editor 文字辨識；不安裝也可運作但失去 OCR 能力）..."
    fi
    if [ "$PLATFORM" = "linux" ]; then
        if command -v apt-get >/dev/null 2>&1; then
            DEBIAN_FRONTEND=noninteractive apt-get install -y \
                tesseract-ocr tesseract-ocr-chi-tra tesseract-ocr-eng \
                || { warn "tesseract 自動安裝失敗 — pdf-editor OCR 功能會停用，其餘功能正常"; return 0; }
        elif command -v dnf >/dev/null 2>&1; then
            dnf install -y tesseract tesseract-langpack-chi_tra tesseract-langpack-eng \
                || { warn "tesseract 自動安裝失敗 — pdf-editor OCR 功能會停用，其餘功能正常"; return 0; }
        else
            warn "未支援的 Linux 發行版，請手動裝 tesseract + chi_tra"
            return 0
        fi
    elif [ "$PLATFORM" = "macos" ]; then
        # brew 拒絕在 root 下執行，掉到 console user 身分跑
        # Apple Silicon Mac 優先用 ARM brew (/opt/homebrew/bin/brew)，避免裝出 x86_64 dylib
        # ARM Python venv 載不起來。Intel Mac 走 /usr/local。
        if [ "$ARCH" = "arm64" ] && [ -x /opt/homebrew/bin/brew ]; then
            BREW_BIN=/opt/homebrew/bin/brew
        elif [ -x /usr/local/bin/brew ]; then
            BREW_BIN=/usr/local/bin/brew
        elif command -v brew >/dev/null 2>&1; then
            BREW_BIN="$(command -v brew)"
        else
            BREW_BIN=""
        fi
        BREW_AS_USER="$BREW_BIN"
        if [ -n "$BREW_BIN" ] && [ "$(id -u)" -eq 0 ] && [ -n "${REAL_USER:-}" ] && [ "${REAL_USER}" != "root" ]; then
            BREW_AS_USER="sudo -u ${REAL_USER} $BREW_BIN"
        fi
        if [ -n "$BREW_BIN" ]; then
            $BREW_AS_USER install tesseract tesseract-lang \
                || { warn "tesseract 自動安裝失敗 — pdf-editor OCR 功能會停用，其餘功能正常"; return 0; }
        else
            warn "未安裝 Homebrew，請手動 brew install tesseract tesseract-lang"
            return 0
        fi
    fi
    if command -v tesseract >/dev/null 2>&1 \
       && tesseract --list-langs 2>/dev/null | grep -q "chi_tra"; then
        ok "tesseract + 繁中訓練檔安裝完成"
    else
        warn "tesseract 安裝後仍偵測不到 chi_tra — pdf-editor OCR 功能將停用"
    fi
    return 0
}

# --------------------------------------------------------------------- zbar

# CJK 字型 — PDF 文字插入 / 浮水印 / 用印 / 報告 需要正確中文 glyph 渲染。
# OxOffice .deb 套件不會帶 fonts-noto-cjk 進來（裝 LibreOffice 走 apt 路徑時才會
# 順帶帶到），所以這裡獨立一步補裝，確保兩種 Office 安裝路徑下都有字型。
install_cjk_fonts() {
    [ "$PLATFORM" != "linux" ] && return 0
    if dpkg -l fonts-noto-cjk 2>/dev/null | grep -q "^ii"; then
        ok "CJK 字型已存在（fonts-noto-cjk）"
        return 0
    fi
    if ! command -v apt-get >/dev/null 2>&1; then
        warn "非 apt 系統，請手動安裝 CJK 字型（PDF 中文 / 用印 / 浮水印需要）"
        return 0
    fi
    log "安裝 CJK 字型（fonts-noto-cjk）..."
    if DEBIAN_FRONTEND=noninteractive apt-get install -y fonts-noto-cjk 2>/dev/null; then
        ok "CJK 字型安裝完成"
    else
        warn "fonts-noto-cjk 安裝失敗。PDF 中文渲染會缺字方框，可手動補裝："
        warn "  sudo apt install fonts-noto-cjk"
    fi
}

# zbar shared lib — pyzbar (einvoice-scan QR code 解析) 的 native 依賴。
# Windows pyzbar wheel 內建 DLL 不需安裝；Linux/macOS 必須額外裝。
# 缺則 einvoice-scan QR 掃描功能會在啟動時 503，其餘工具不受影響。
install_zbar() {
    if [ "$PLATFORM" = "linux" ]; then
        if ldconfig -p 2>/dev/null | grep -q libzbar; then
            ok "zbar 已安裝 (einvoice-scan QR 解析)"
            return 0
        fi
        log "安裝 zbar (einvoice-scan QR code 解析)..."
        if command -v apt-get >/dev/null 2>&1; then
            DEBIAN_FRONTEND=noninteractive apt-get install -y libzbar0 \
                || { warn "zbar 自動安裝失敗 — einvoice-scan QR 掃描功能會停用"; return 0; }
        elif command -v dnf >/dev/null 2>&1; then
            dnf install -y zbar \
                || { warn "zbar 自動安裝失敗 — einvoice-scan QR 掃描功能會停用"; return 0; }
        else
            warn "未支援的 Linux 發行版，請手動裝 zbar (libzbar0)"
            return 0
        fi
        ok "zbar 安裝完成"
    elif [ "$PLATFORM" = "macos" ]; then
        if [ -e /opt/homebrew/lib/libzbar.dylib ] || [ -e /usr/local/lib/libzbar.dylib ]; then
            ok "zbar 已安裝 (einvoice-scan QR 解析)"
            return 0
        fi
        log "安裝 zbar (einvoice-scan QR code 解析)..."
        # Apple Silicon Mac 優先用 ARM brew (/opt/homebrew/bin/brew)，避免裝出 x86_64 dylib
        # ARM Python venv 載不起來。Intel Mac 走 /usr/local。
        if [ "$ARCH" = "arm64" ] && [ -x /opt/homebrew/bin/brew ]; then
            BREW_BIN=/opt/homebrew/bin/brew
        elif [ -x /usr/local/bin/brew ]; then
            BREW_BIN=/usr/local/bin/brew
        elif command -v brew >/dev/null 2>&1; then
            BREW_BIN="$(command -v brew)"
        else
            BREW_BIN=""
        fi
        BREW_AS_USER="$BREW_BIN"
        if [ -n "$BREW_BIN" ] && [ "$(id -u)" -eq 0 ] && [ -n "${REAL_USER:-}" ] && [ "${REAL_USER}" != "root" ]; then
            BREW_AS_USER="sudo -u ${REAL_USER} $BREW_BIN"
        fi
        if [ -n "$BREW_BIN" ]; then
            $BREW_AS_USER install zbar \
                || { warn "zbar 自動安裝失敗 — einvoice-scan QR 掃描功能會停用"; return 0; }
            ok "zbar 安裝完成"
        else
            warn "未安裝 Homebrew，請手動 brew install zbar"
        fi
    fi
    return 0
}

# --------------------------------------------------------------------- uv

install_uv() {
    if [ -x "$INSTALL_DIR/bin/uv" ]; then
        ok "uv 已存在於 $INSTALL_DIR/bin/uv"
        return 0
    fi
    # 封閉網路裝不到 astral.sh —— 但公司環境常常已經用別的方式裝好 uv
    # （apt / 內部套件庫 / 手動複製 binary）。系統上有就直接用，
    # 複製一份到 bin/ 讓後續流程（含 `jtdt update`）都找得到。
    # 沒有這一段的話，OFFLINE.md 的「走公司代理直接安裝」在第一步就卡住。
    SYS_UV="${JTDT_UV_PATH:-$(command -v uv 2>/dev/null || true)}"
    if [ -n "$SYS_UV" ] && [ -x "$SYS_UV" ]; then
        mkdir -p "$INSTALL_DIR/bin"
        cp "$SYS_UV" "$INSTALL_DIR/bin/uv" && chmod +x "$INSTALL_DIR/bin/uv"
        ok "沿用系統既有的 uv（${SYS_UV}）"
        return 0
    fi
    log "下載 uv (Astral Python 工具鏈) ..."
    mkdir -p "$INSTALL_DIR/bin"
    # uv 官方安裝腳本，限定安裝路徑避免污染使用者環境
    curl -LsSf $CURL_TLS_OPT https://astral.sh/uv/install.sh | \
        env UV_INSTALL_DIR="$INSTALL_DIR/bin" UV_NO_MODIFY_PATH=1 sh >/dev/null
    [ -x "$INSTALL_DIR/bin/uv" ] || die "uv 安裝失敗"
    ok "uv 安裝在 $INSTALL_DIR/bin/uv"
}

# uv TLS：企業 TLS 檢查設備（MITM proxy / 防火牆）會把 HTTPS 憑證換成自家 CA。
# uv 預設用內建 webpki 根憑證、不認那個 CA → 下載 Python / 套件失敗（但 curl /
# apt 用作業系統信任庫、企業 CA 通常已裝進去所以能動）。預設讓 uv 改用 OS 信任庫。
#
# **只設這支 uv 認得的那一個**：新版旗標是 --system-certs（UV_SYSTEM_CERTS），
# 舊版是 --native-tls（UV_NATIVE_TLS）。原本兩個都設，但新版 uv 看到舊的那個會
# 每次印一行棄用警告，讀起來像安裝出了錯。問不到就退回舊的（舊版一定認得）。
# 要關閉：UV_SYSTEM_CERTS=false（舊版 uv 用 UV_NATIVE_TLS=false）跑安裝。
set_uv_tls_env() {
    if [ -n "${UV_NATIVE_TLS:-}" ] || [ -n "${UV_SYSTEM_CERTS:-}" ]; then
        return 0
    fi
    if "$INSTALL_DIR/bin/uv" sync --help 2>/dev/null | grep -q -- '--system-certs'; then
        export UV_SYSTEM_CERTS=true
    else
        export UV_NATIVE_TLS=true
    fi
}

# --------------------------------------------------------------------- 程式碼

# git 對「自更新」很重要：沒有 .git 的 tarball 安裝無法 jtdt update（使用者用
# 網站一行安裝、機器剛好沒裝 git 時就會踩到）。安裝前若缺 git，盡力用系統套件
# 管理員裝起來，讓安裝走 git；裝不起來仍 fallback tarball，不中斷安裝。
ensure_git() {
    if [ $HAS_GIT -eq 1 ]; then
        return 0
    fi
    log "未偵測到 git — 嘗試安裝（讓安裝走 git 以支援後續 jtdt update）..."
    if [ "$PLATFORM" = "linux" ]; then
        if command -v apt-get >/dev/null 2>&1; then
            DEBIAN_FRONTEND=noninteractive apt-get install -y git >/dev/null 2>&1 || true
        elif command -v dnf >/dev/null 2>&1; then
            dnf install -y git >/dev/null 2>&1 || true
        elif command -v yum >/dev/null 2>&1; then
            yum install -y git >/dev/null 2>&1 || true
        elif command -v zypper >/dev/null 2>&1; then
            zypper --non-interactive install git >/dev/null 2>&1 || true
        elif command -v pacman >/dev/null 2>&1; then
            pacman -Sy --noconfirm git >/dev/null 2>&1 || true
        fi
    elif [ "$PLATFORM" = "macos" ] && command -v brew >/dev/null 2>&1; then
        brew install git >/dev/null 2>&1 || true
    fi
    if command -v git >/dev/null 2>&1; then
        HAS_GIT=1
        ok "git 已安裝（安裝將走 git，支援 jtdt update）"
    else
        warn "git 安裝失敗 — 改用 tarball 安裝（仍可運作；jtdt update 會自動用 tarball/重收編更新）"
    fi
}

fetch_code() {
    if [ -d "$INSTALL_DIR/.git" ]; then
        log "已存在安裝，更新 git 內容 ..."
        # 安裝後 install dir chown 給 SVC_USER (jtdt)，root 跑 git 會撞
        # 「dubious ownership in repository」(git 2.35.2+ 安全機制)。
        # 把 install dir 加進系統級 safe.directory 白名單，永久解決，
        # 後續 `sudo jtdt update` 即使是舊版 cli.py 也能正常 git pull。
        if [ $HAS_GIT -eq 1 ]; then
            git config --system --add safe.directory "$INSTALL_DIR" 2>/dev/null \
                || git config --global --add safe.directory "$INSTALL_DIR" 2>/dev/null \
                || true
        fi
        (cd "$INSTALL_DIR" && git fetch --depth=1 origin "$REPO_BRANCH" && git reset --hard "origin/$REPO_BRANCH")
        return 0
    fi
    if [ -d "$INSTALL_DIR" ] && [ -n "$(ls -A "$INSTALL_DIR" 2>/dev/null)" ]; then
        # 既有安裝但沒有 .git（早期無 git → 走 tarball 安裝的常見情況）。
        # 不再直接 die；改原地「收編」成 git repo 或用 tarball 覆蓋更新，
        # 這樣 tarball 安裝也能後續 update。資料夾在別處（DATA_DIR），不受影響。
        if [ $HAS_GIT -eq 1 ]; then
            log "$INSTALL_DIR 已存在但非 git repo — 原地轉成 git repo 並更新 ..."
            git config --system --add safe.directory "$INSTALL_DIR" 2>/dev/null \
                || git config --global --add safe.directory "$INSTALL_DIR" 2>/dev/null \
                || true
            ( cd "$INSTALL_DIR" \
              && git init -q \
              && { git remote remove origin 2>/dev/null; git remote add origin "$REPO_URL"; } \
              && git fetch --depth=1 origin "$REPO_BRANCH" \
              && git reset --hard "origin/$REPO_BRANCH" ) \
              || die "原地轉 git repo 失敗，請手動移除 ${INSTALL_DIR}（資料在 $DATA_DIR 不受影響）後重跑"
            return 0
        fi
        log "$INSTALL_DIR 已存在但非 git repo 且無 git — 用 tarball 原地覆蓋更新 ..."
        local tmp2; tmp2="$(mktemp -d)"
        curl -fL "$REPO_URL/archive/refs/heads/${REPO_BRANCH}.tar.gz" -o "$tmp2/src.tgz" \
            || { rm -rf "$tmp2"; die "tarball 下載失敗"; }
        tar -xzf "$tmp2/src.tgz" -C "$tmp2"
        local extracted2; extracted2="$(ls -d "$tmp2"/*/ | head -1)"
        cp -a "$extracted2." "$INSTALL_DIR/"
        rm -rf "$tmp2"
        return 0
    fi
    mkdir -p "$INSTALL_DIR"
    if [ $HAS_GIT -eq 1 ]; then
        log "從 $REPO_URL clone 程式碼 ..."
        # 預先設 safe.directory，新 install 下次 sudo jtdt update 也能用
        git config --system --add safe.directory "$INSTALL_DIR" 2>/dev/null \
            || git config --global --add safe.directory "$INSTALL_DIR" 2>/dev/null \
            || true
        git clone --depth=1 --branch "$REPO_BRANCH" "$REPO_URL" "$INSTALL_DIR"
    else
        log "git 未安裝，改用 tarball 下載 ..."
        local tmp; tmp="$(mktemp -d)"
        curl -fL "$REPO_URL/archive/refs/heads/${REPO_BRANCH}.tar.gz" -o "$tmp/src.tgz"
        tar -xzf "$tmp/src.tgz" -C "$tmp"
        # 把第一層解出來的內容搬進 INSTALL_DIR
        local extracted
        extracted="$(ls -d "$tmp"/*/ | head -1)"
        cp -a "$extracted." "$INSTALL_DIR/"
        rm -rf "$tmp"
    fi
}

# 既有的 venv 還能用嗎：Python 在、而且版本跟建的時候一樣（pyvenv.cfg 的 version_info）
venv_ok() {
    local py="$INSTALL_DIR/.venv/bin/python" cfg="$INSTALL_DIR/.venv/pyvenv.cfg" want got
    [ -x "$py" ] && [ -f "$cfg" ] || return 1
    want="$(sed -n 's/^version_info *= *\([0-9]*\.[0-9]*\).*/\1/p' "$cfg" | head -1)"
    [ -n "$want" ] || want="$(sed -n 's/^version *= *\([0-9]*\.[0-9]*\).*/\1/p' "$cfg" | head -1)"
    got="$("$py" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null)" || return 1
    [ -z "$want" ] || [ "$want" = "$got" ] || return 1
    # 比 3.11 舊的 Python 拿不到安全性修正（Pillow 13 要 3.11+）：用安裝目錄裡的 Python 3.12 重建一次
    case "$got" in
        2.*|3.[0-9]|3.10) return 1 ;;
    esac
    # Python 在某個人的家目錄裡（root 跑得動、服務帳號讀不到）也算壞的
    case "$(sed -n 's/^home *= *//p' "$cfg" | head -1)" in
        /root/*|/home/*) return 1 ;;
    esac
    return 0
}

setup_python() {
    log "建立獨立 Python 環境並安裝依賴 (uv sync) ..."
    cd "$INSTALL_DIR"
    # macOS Apple Silicon 上若有兩套 brew（/opt/homebrew + /usr/local），uv 預設會
    # 抓 PATH 上第一個 python。如果 Intel brew 在前，uv 會用 Intel python（在 ARM
    # Mac 上跑 Rosetta，sys.platform 報 macosx_x86_64），torch 等 ARM-only wheel
    # 對不上 → uv sync 失敗。強制 prefer ARM brew python。
    UV_EXTRA_ARGS=""
    if [ "$PLATFORM" = "macos" ] && [ "$ARCH" = "arm64" ]; then
        # Prefer 3.12 first（PyTorch / EasyOCR 測試最穩 + macOS SDK metadata 完整）。
        # Python 3.14 在某些 brew 安裝下 platform.mac_ver() 回空 tuple，uv 視為「broken
        # Python」直接拒收（GitHub issue #19）。所以優先順序由 stable 排到 newest，
        # 並對每個候選做可用性 probe（mac_ver 必須非空）才採用。
        for py in /opt/homebrew/opt/python@3.12/bin/python3.12 \
                  /opt/homebrew/opt/python@3.13/bin/python3.13 \
                  /opt/homebrew/opt/python@3.11/bin/python3.11 \
                  /opt/homebrew/opt/python@3.14/bin/python3.14 \
                  /opt/homebrew/bin/python3; do
            if [ -x "$py" ] \
               && "$py" -c 'import platform,sys; v,_,_ = platform.mac_ver(); sys.exit(0 if v else 1)' 2>/dev/null; then
                log "  Apple Silicon 用 ARM brew python: $py"
                UV_EXTRA_ARGS="--python $py"
                break
            elif [ -x "$py" ]; then
                warn "  跳過 broken Python（platform.mac_ver() 回空）：$py"
            fi
        done
        if [ -z "$UV_EXTRA_ARGS" ]; then
            log "  沒有可用的 ARM brew Python，由 uv 自己挑（裝不起來時：brew install python@3.12 再重跑 install.sh）"
        fi
    fi
    # Linux：venv 底下那一個 Python 放在安裝目錄裡（$INSTALL_DIR/python），不跟系統共用。
    # 建在系統 Python 上的話，作業系統升級換掉 /usr/bin/python3（例如 3.10 → 3.12）之後
    # 套件全部看不到、服務起不來。已經好好的環境不動它（重建要重新下載所有相依）；
    # 全新安裝或環境已經壞掉時才用安裝目錄裡的 Python 建。
    if [ "$PLATFORM" = "linux" ]; then
        export UV_PYTHON_INSTALL_DIR="$INSTALL_DIR/python"
        if venv_ok; then
            export UV_PYTHON_PREFERENCE=managed
        else
            export UV_PYTHON_PREFERENCE=only-managed
            UV_EXTRA_ARGS="--python 3.12"
            log "  Python：用安裝目錄裡自己的 Python 3.12（$INSTALL_DIR/python）"
        fi
    fi
    # 注意：絕不能用 --frozen — 那會盲信 uv.lock，若 lockfile 漏了某個 dep
    # （v1.1.66 之前的 uv.lock 漏 ldap3 就是這樣），uv 會「成功」回傳但實際
    # 少裝套件，最後使用者啟認證後 ldap3 import 失敗無法登入。
    # 一律走完整 reconcile，與 pyproject.toml 比對後實際補裝。
    # --no-dev：開發用的套件群組（pytest、bandit…）只有跑測試才要，客戶機不裝
    # 選用群組（`jtdt rules install` 記在 .jtdt-extras）：重跑安裝也要帶上，不然 uv sync 會把它當成多餘套件移除
    JTDT_EXTRAS=""
    if [ -f "$INSTALL_DIR/.jtdt-extras" ]; then
        while IFS= read -r x; do
            case "${x}" in rules) JTDT_EXTRAS="${JTDT_EXTRAS} --extra ${x}" ;; esac
        done < "$INSTALL_DIR/.jtdt-extras"
    fi
    "$INSTALL_DIR/bin/uv" sync --no-dev $UV_EXTRA_ARGS $JTDT_EXTRAS || die "uv sync 失敗"
    [ -x "$INSTALL_DIR/.venv/bin/python" ] || die "Python venv 建立失敗"
    log "驗證關鍵依賴可正常 import ..."
    "$INSTALL_DIR/.venv/bin/python" -c \
        "import fastapi, fitz, ldap3, PIL, pillow_heif, pdfplumber, docx, odf, openpyxl, pyzipper, httpx, psutil, pyotp, qrcode, pdf2docx, rapidfuzz, fontTools, numpy, cv2, lxml, pymupdf4llm, markdown_it, pygments, jwt, onelogin.saml2.auth, xmlsec, truststore, dns.resolver, defusedxml.ElementTree, pypinyin, pythainlp, smb.SMBConnection" \
        || die "依賴 import 失敗 — 安裝不完整，請查看上方錯誤"
    # easyocr 是 v1.7.2 新加的主 OCR 引擎；deps 重（PyTorch ~700MB），import
    # 失敗不致命（會自動 fallback tesseract）— warn 不 die
    if ! "$INSTALL_DIR/.venv/bin/python" -c "import easyocr" 2>/dev/null; then
        warn "EasyOCR 未裝成（OCR 會自動 fallback tesseract，識別率較弱）"
        warn "  可手動補裝: $INSTALL_DIR/bin/uv sync --no-dev  或  $INSTALL_DIR/.venv/bin/pip install easyocr"
    fi
    # pyzbar import 需要 zbar shared lib（已在 install_zbar 階段裝）
    # 失敗 = einvoice-scan QR 掃描在 _probe 階段拒絕；不致命
    # 走 qr_decoder shim 讓 macOS Apple Silicon 的 find_library patch 先生效，
    # 避免 ARM Python 直接 import pyzbar 找不到 /opt/homebrew/lib/libzbar 的 false negative
    if ! ( cd "$INSTALL_DIR" && "$INSTALL_DIR/.venv/bin/python" -c \
        "from app.tools.einvoice_scan.qr_decoder import is_qr_backend_available; raise SystemExit(0 if is_qr_backend_available() else 1)" \
        2>/dev/null ); then
        warn "pyzbar import 失敗（zbar shared lib 缺）— einvoice-scan QR 掃描會停用"
        warn "  Linux 補裝: sudo apt install libzbar0"
        warn "  macOS Intel: brew install zbar"
        warn "  macOS Apple Silicon: /opt/homebrew/bin/brew install zbar"
    fi
    # PDF.js vendor 完整性（pdf-ocr 內嵌 viewer 用）— 隨 git 來，缺檔 = git clone 異常
    pdfjs_missing=""
    for f in build/pdf.mjs build/pdf.worker.mjs web/viewer.html web/viewer.mjs; do
        [ -f "$INSTALL_DIR/static/vendor/pdfjs/$f" ] || pdfjs_missing="$pdfjs_missing $f"
    done
    if [ -n "$pdfjs_missing" ]; then
        warn "PDF.js vendor 不完整 (pdf-ocr 內嵌 viewer 會載不到，下載仍可)"
        warn "  缺檔:$pdfjs_missing"
        warn "  通常是 git clone 中斷；re-clone 即可"
    fi
    ok "Python 環境就緒：$INSTALL_DIR/.venv"
}

# --------------------------------------------------------------------- 清理快取
#
# 把安裝過程留下的暫存釋放掉。重點是 LXC / 容器資源緊的環境（apt cache 容易
# 留下 ~1GB 的 .deb、uv 快取也容易留 ~1GB 的 wheel）。完成後常駐約 ~3GB。
cleanup_caches() {
    log "清理安裝暫存快取 ..."
    if command -v apt-get >/dev/null 2>&1; then
        apt-get clean 2>/dev/null || true
    fi
    if [ -x "$INSTALL_DIR/bin/uv" ]; then
        "$INSTALL_DIR/bin/uv" cache clean 2>/dev/null || true
    fi
    ok "暫存快取已清理"
}

# --------------------------------------------------------------------- 資料

prepare_data() {
    log "準備資料目錄 $DATA_DIR ..."
    # 建 data dir 失敗（常見原因：磁碟 quota 用滿、唯讀檔系、權限不足）。
    # 不能直接 die — 這時雖然服務跑不起來，但 CLI 還是要裝好讓使用者能 debug。
    if ! mkdir -p "$DATA_DIR" 2>/dev/null; then
        local err
        err="$(mkdir -p "$DATA_DIR" 2>&1 || true)"
        warn "無法建立資料目錄 ${DATA_DIR}：$err"
        warn "常見原因："
        warn "  • LXC / 容器磁碟 quota 用滿 → 增加 quota 或清出空間"
        warn "  • 路徑唯讀 / 沒寫入權限"
        warn "可指定其他位置重跑安裝："
        warn "  JTDT_DATA_DIR=/path/with/space curl -fsSL ... | sudo -E bash"
        warn "本次跳過資料目錄與服務設定，jtdt CLI 仍會安裝供你 debug。"
        DATA_DIR_OK=0
        return 0
    fi
    DATA_DIR_OK=1
    mkdir -p "$LOG_DIR" 2>/dev/null || true
    # 把 repo 裡的種子 data 複製過去（只在 DATA_DIR 不存在或為空時）
    if [ -d "$INSTALL_DIR/data" ] && [ -z "$(ls -A "$DATA_DIR" 2>/dev/null)" ]; then
        cp -a "$INSTALL_DIR/data/." "$DATA_DIR/"
    fi
    if [ "$PLATFORM" = "linux" ]; then
        id "$SVC_USER" >/dev/null 2>&1 || useradd -r -s /usr/sbin/nologin -d "$DATA_DIR" "$SVC_USER"
        chown -R "$SVC_USER:$SVC_USER" "$DATA_DIR" "$INSTALL_DIR"
    else
        # macOS: data + log 是該 user 的，要 chown 給他（不是 root）
        # 還有 LaunchAgents 目錄
        mkdir -p "$REAL_HOME/Library/LaunchAgents"
        chown "$REAL_USER" "$REAL_HOME/Library/LaunchAgents"
        chown -R "$REAL_USER" "$DATA_DIR" "$LOG_DIR"
        # 上層的 "Application Support/jt-doc-tools/" 也要他擁有
        chown "$REAL_USER" "$(dirname "$DATA_DIR")"
    fi
}

# --------------------------------------------------------------------- 服務

install_service_linux() {
    # 資料目錄沒建起來（quota / 唯讀）→ 服務跑不起來，跳過。
    if [ "${DATA_DIR_OK:-1}" -eq 0 ]; then
        warn "資料目錄缺失，跳過 systemd 服務安裝。"
        return 0
    fi
    # systemd 偵測：/run/systemd/system 是 systemd 啟動時建的；
    # 不存在 → 此環境沒跑 systemd（多半是 unprivileged LXC / chroot / Docker）。
    # 此時不裝 unit、不執行 systemctl，避免 install 整個 abort。
    if [ ! -d /run/systemd/system ]; then
        warn "未偵測到 systemd（容器 / LXC / chroot 環境？）跳過服務安裝。"
        warn "請手動啟動：sudo -u $SVC_USER $INSTALL_DIR/.venv/bin/python -m app.main"
        warn "或自行配置 supervisord / openrc / runit 等 init 系統。"
        return 0
    fi
    log "安裝 systemd 服務 $SVC_FILE ..."
    cat > "$SVC_FILE" <<EOF
[Unit]
Description=Jason Tools 文件工具箱
After=network.target

[Service]
Type=simple
User=$SVC_USER
WorkingDirectory=$INSTALL_DIR
Environment=JTDT_DATA_DIR=$DATA_DIR
Environment=JTDT_HOST=$BIND_HOST
Environment=JTDT_PORT=$BIND_PORT
# 強制 UTF-8 — 客戶若 host 沒裝 zh_TW.UTF-8 / 用 LANG=C 跑，
# 上傳中文檔名字型 / 處理中文檔名 PDF 會踩 ascii encoding 雷。
# C.UTF-8 是 glibc 內建（Debian 11+/RHEL 8+/Ubuntu 18+），不需另裝中文 locale。
Environment=LANG=C.UTF-8
Environment=LC_ALL=C.UTF-8
Environment=PYTHONIOENCODING=utf-8
Environment=PYTHONUTF8=1
ExecStart=$INSTALL_DIR/.venv/bin/python -m app.main
Restart=on-failure
RestartSec=5
StandardOutput=journal
StandardError=journal

# 安全強化 —— 與 packaging/jt-doc-tools.service 同一組設定。
# 原本這份產生出來的 unit **只有 User=**，而附帶的範本有這五項：
# 「附了一份硬化範本」不等於「一行安裝裝出來的服務有受到保護」（外部稽核 F02）。
# 檢查 tests/test_service_unit_hardening.py 比對兩邊的指令集合。
#
# 解析器（PDF / Office / 圖片）萬一被攻破時，這幾項限制它能做什麼：
#   NoNewPrivileges — 不能再取得更高權限
#   PrivateTmp      — 看不到別人的 /tmp，也不會被別人看到
#   ProtectSystem=strict — 整個檔案系統唯讀，只有下面列出的路徑可寫
#   ProtectHome     — 看不到 /home 與 /root（本服務的家目錄是資料目錄，不受影響）
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
# **可寫路徑只有資料目錄。** 若管理員在「設定備份」或「排程匯出」指定了
# 資料目錄**以外**的路徑（例如 /mnt/backup、NAS 掛載點），要自己加一行：
#   ReadWritePaths=/mnt/backup
# 然後 systemctl daemon-reload && systemctl restart jt-doc-tools。
# 不加的話寫入會被 systemd 擋掉（錯誤訊息是 Read-only file system）。
ReadWritePaths=$DATA_DIR

[Install]
WantedBy=multi-user.target
EOF
    systemctl daemon-reload
    systemctl enable jt-doc-tools
    systemctl restart jt-doc-tools
}

disable_office_restore_dialog() {
    # 防止 OxOffice / LibreOffice 在背景跑時跳「上次未正常關閉，要重開視窗？」
    # 這 dialog 會卡住 osascript do-shell-script，導致轉檔超時。
    log "停用 OxOffice / LibreOffice 的「視窗復原」對話框 ..."
    for bid in tw.com.oxoffice org.libreoffice.script; do
        sudo -u "$REAL_USER" defaults write "$bid" ApplePersistenceIgnoreState -bool YES 2>/dev/null || true
        sudo -u "$REAL_USER" defaults write "$bid" NSQuitAlwaysKeepsWindows -bool NO 2>/dev/null || true
    done
    # 清掉前次殘留的 saved state
    sudo -u "$REAL_USER" rm -rf \
        "$REAL_HOME/Library/Saved Application State/tw.com.oxoffice.savedState" \
        "$REAL_HOME/Library/Saved Application State/org.libreoffice.script.savedState" \
        2>/dev/null || true
}

stop_running_service_macos() {
    # 重跑安裝（原地升級）時舊版服務還在跑：`open -a` 看到 App 已經開著只會把它叫到前面，
    # 不會重新啟動 —— 新程式放好了卻沒有換上去，而健康檢查打到的是舊服務，照樣印「服務已上線」
    # （Mac 測試機 2026-12-04：檔案 1.17.60、網頁還是 1.17.56）。
    # 認法跟 `jtdt` 指令一樣：誰在聽本服務的埠（新設定的與舊 App 寫的那個），而且是 `-m app.main`。
    local ports="$BIND_PORT" old pid i
    # 第一次安裝沒有舊 App：sed 讀不到檔會回非 0，在 pipefail 下不可以讓整個安裝停掉
    old="$(sed -n 's/.*JTDT_PORT=\([0-9][0-9]*\).*/\1/p' "$APP_DIR/Contents/MacOS/launcher" 2>/dev/null | head -1 || true)"
    if [ -n "$old" ] && [ "$old" != "$BIND_PORT" ]; then
        ports="$ports $old"
    fi
    for p in $ports; do
        for pid in $(lsof -tiTCP:"$p" -sTCP:LISTEN 2>/dev/null); do
            ps -o command= -p "$pid" 2>/dev/null | grep -q -- "-m app.main" || continue
            log "停止執行中的舊版服務（PID ${pid}）..."
            kill -TERM "$pid" 2>/dev/null || true
            for i in $(seq 1 15); do
                kill -0 "$pid" 2>/dev/null || break
                sleep 1
            done
            if kill -0 "$pid" 2>/dev/null; then
                kill -KILL "$pid" 2>/dev/null || true
            fi
        done
    done
}

install_service_macos() {
    disable_office_restore_dialog
    stop_running_service_macos
    log "建立 macOS 應用程式 $APP_DIR ..."
    rm -rf "$APP_DIR"
    mkdir -p "$APP_DIR/Contents/MacOS" "$APP_DIR/Contents/Resources"

    # 從 app/main.py 動態讀版本號（單一真相：main.py:VERSION），避免 plist
    # 寫死後常忘記改。
    local APP_VERSION
    APP_VERSION="$(awk -F'"' '/^VERSION = /{print $2; exit}' "$INSTALL_DIR/app/main.py" 2>/dev/null)"
    [ -z "$APP_VERSION" ] && APP_VERSION="1.0.0"

    # Info.plist
    cat > "$APP_DIR/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleExecutable</key><string>launcher</string>
  <key>CFBundleIdentifier</key><string>com.jasontools.doctools</string>
  <key>CFBundleName</key><string>Jason Tools 文件工具箱</string>
  <key>CFBundleDisplayName</key><string>Jason Tools 文件工具箱</string>
  <key>CFBundleShortVersionString</key><string>$APP_VERSION</string>
  <key>CFBundleVersion</key><string>$APP_VERSION</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleSignature</key><string>????</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>LSMinimumSystemVersion</key><string>12.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <!-- LSUIElement=true → 不在 Dock 顯示 icon。launcher exec python 後
       這個 .app process 會持續執行（=就是 FastAPI 服務），不需要 dock entry。
       注意：不能用 LSBackgroundOnly，那會讓子行程拿不到 WindowServer 連線，
       導致 soffice 無法啟動 (AquaSal 必須有 GUI session)。 -->
  <key>LSUIElement</key><true/>
  <!-- 執行檔是 shell 腳本、不是 arm64 程式：Apple Silicon 的 LaunchServices 會當成 Intel 程式
       要用 Rosetta 開，沒裝 Rosetta 時 open 回 -10669、服務起不來。明寫先用 arm64。 -->
  <key>LSArchitecturePriority</key><array><string>arm64</string><string>x86_64</string></array>
</dict>
</plist>
EOF
    # 重跑安裝時 LaunchServices 可能還記著舊的 Info.plist，重新登記一次才會用新的設定。
    /System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister \
        -f "$APP_DIR" >/dev/null 2>&1 || true

    # Launcher script: ensure service running + open browser.
    #
    # CRITICAL: We do NOT background/nohup/disown the python process — instead
    # we exec it as the .app's foreground process. Reason: child processes of
    # this .app spawn soffice via osascript, which requires a full Aqua/
    # WindowServer bootstrap inherited from the parent. nohup+disown reparents
    # python to launchd PID 1 and severs that bootstrap chain → grandchild
    # soffice gets a degraded GUI context and crashes inside NSApplicationMain
    # (AquaSal). With LSUIElement=true, "foreground" doesn't mean a Dock icon.
    cat > "$APP_DIR/Contents/MacOS/launcher" <<EOF
#!/bin/sh
INSTALL_DIR=$INSTALL_DIR
DATA_DIR="$DATA_DIR"
LOG_DIR="$LOG_DIR"
# Browser URL always uses 127.0.0.1 (we're on the same Mac as the service);
# BIND_HOST may be 0.0.0.0 but localhost still routes there.
URL="http://127.0.0.1:$BIND_PORT/"

mkdir -p "\$LOG_DIR"

# Service already up — just open the browser and exit.
if /usr/bin/curl -s -f "\${URL}healthz" >/dev/null 2>&1; then
    /usr/bin/open "\$URL"
    exit 0
fi

# Wait for the (about-to-be-exec'd) service to come up, then open browser.
# Runs in a backgrounded subshell so the curl loop doesn't block the exec
# below. This subshell is short-lived (≤60s) and inherits our env, which
# is fine — it never spawns soffice.
(
    for i in \$(seq 1 60); do
        /bin/sleep 1
        if /usr/bin/curl -s -f "\${URL}healthz" >/dev/null 2>&1; then
            /usr/bin/open "\$URL"
            exit 0
        fi
    done
) &

# Replace this shell with python so the .app process IS the FastAPI service.
# Aqua bootstrap chain stays intact for any subprocess.Popen(soffice/osascript)
# we make later.
exec env JTDT_DATA_DIR="\$DATA_DIR" JTDT_HOST=$BIND_HOST JTDT_PORT=$BIND_PORT \\
    "\$INSTALL_DIR/.venv/bin/python" -m app.main \\
    >> "\$LOG_DIR/jt-doc-tools.log" 2>> "\$LOG_DIR/jt-doc-tools.err"
EOF
    chmod +x "$APP_DIR/Contents/MacOS/launcher"

    # 把 logo 複製成 icon（簡單的 PNG，macOS 也接受 .icns 但 PNG fallback OK）
    if [ -f "$INSTALL_DIR/static/images/logo-on-light.png" ]; then
        cp "$INSTALL_DIR/static/images/logo-on-light.png" "$APP_DIR/Contents/Resources/AppIcon.png" 2>/dev/null || true
    fi

    chown -R "$REAL_USER" "$APP_DIR"

    # 註冊為登入項目，讓使用者下次登入自動啟動。
    # `make login item` 回傳新建立的 reference，會印到 stdout (舊 macOS 印
    # 完整描述、新 macOS 會印 "login item UNKNOWN")。我們不在乎這個輸出，
    # 一律丟掉避免雜訊。
    log "加入登入項目（自動啟動）..."
    sudo -u "$REAL_USER" osascript >/dev/null 2>&1 <<EOF || warn "登入項目註冊失敗（可能需要在「系統設定 → 一般 → 登入項目」手動加入）"
tell application "System Events"
    if not (exists login item "Jason Tools 文件工具箱") then
        make login item at end with properties {path:"$APP_DIR", hidden:true}
    end if
end tell
EOF

    # 立刻啟動一次（透過 open 走 LaunchServices，建立 Aqua context）
    log "啟動 .app（透過 LaunchServices 取得 GUI session）..."
    sudo -u "$REAL_USER" /usr/bin/open -a "$APP_DIR" 2>&1 || true
}

install_service() {
    if [ "$PLATFORM" = "linux" ]; then
        install_service_linux
    else
        install_service_macos
    fi
    ok "服務已啟用，開機自動啟動"
}

# --------------------------------------------------------------------- jtdt CLI

install_cli() {
    log "建立 $CLI_LINK 指令 ..."
    # Apple Silicon 的 Mac 出廠沒有 /usr/local/bin（Homebrew 裝在 /opt/homebrew），
    # 不先建好，下面寫檔失敗會讓整個安裝停在這一步（服務也沒裝上）。
    # /etc/paths 本來就列著 /usr/local/bin，建好之後新開的終端機就找得到 jtdt。
    mkdir -p "$(dirname "$CLI_LINK")"
    # `cd` 進 install dir 是必要的：`python -m app.cli` 會把 cwd 加進
    # sys.path[0]，如果使用者從別處（例如 /tmp/foo）跑 jtdt 而那裡剛好也有
    # `app/cli.py`，會載到錯的模組，`_install_root()` 也會回到錯的路徑。
    printf '#!/bin/sh\ncd "%s" && exec "%s/.venv/bin/python" -m app.cli "$@"\n' \
        "$INSTALL_DIR" "$INSTALL_DIR" > "$CLI_LINK"
    chmod 755 "$CLI_LINK"
    ok "jtdt 指令安裝在 $CLI_LINK"
}

# --------------------------------------------------------------------- 處理程序隔離

# Linux：裝 bubblewrap，Ubuntu 23.10 起另外裝 AppArmor 設定檔（跟 `jtdt sandbox install`
# 同一段程式）。解析上傳檔案的轉檔程式在隔離環境裡跑：沒有網路、看不到資料目錄。
# 失敗只警告 —— 沒有隔離時工具照常可用。
install_sandbox() {
    [ "$PLATFORM" = "linux" ] || return 0
    log "設定處理程序隔離（bubblewrap）..."
    if (cd "$INSTALL_DIR" && "$INSTALL_DIR/.venv/bin/python" -m app.cli sandbox install); then
        ok "處理程序隔離已可使用"
    else
        warn "處理程序隔離沒有啟用（不影響使用）；稍後可執行：sudo jtdt sandbox status"
    fi
    return 0
}

# --------------------------------------------------------------------- 健康檢查

health_check() {
    # 沒裝服務（缺資料夾 / 容器無 systemd）就沒東西可檢
    # SVC_FILE 只有 Linux 會設；macOS 走到這裡時是未設定，`set -u` 會讓整個安裝以失敗結束。
    if [ "${DATA_DIR_OK:-1}" -eq 0 ] || { [ "$PLATFORM" = "linux" ] && [ ! -f "${SVC_FILE:-}" ]; }; then
        warn "未啟動 systemd 服務，跳過健康檢查。"
        return 0
    fi
    log "等待服務啟動 ..."
    # Always probe via 127.0.0.1 — even if BIND_HOST=0.0.0.0, localhost
    # still routes to the listener.
    local url="http://127.0.0.1:$BIND_PORT/healthz"
    # 最多等 120 秒（跟 `jtdt update` 的 HEALTH_WAIT_S 一樣）：全新安裝第一次啟動要編譯全部套件，
    # Mac 上還要經過 LaunchServices，30 秒常常不夠 —— 服務其實正常，卻印出「未通過健康檢查」嚇到人
    # （Mac 測試機 2026-11-27 全新安裝實際遇到）。每 15 秒說一聲還在等。
    local i=0
    while [ $i -lt 120 ]; do
        if curl -fsS "$url" >/dev/null 2>&1; then
            ok "服務已上線：http://${ADVERTISED_HOST}:$BIND_PORT/"
            return 0
        fi
        i=$((i+1))
        if [ $((i % 15)) -eq 0 ]; then
            log "服務還在啟動中（已等 ${i} 秒；第一次啟動要準備套件，會比較久）..."
        fi
        sleep 1
    done
    warn "120 秒內未通過健康檢查，請執行：jtdt logs"
    return 1
}

# --------------------------------------------------------------------- 主流程

main() {
    echo
    log "Jason Tools 文件工具箱 — 系統安裝"
    log "平台：$PLATFORM ($ARCH)"
    log "程式：$INSTALL_DIR"
    log "資料：$DATA_DIR"
    echo

    install_oxoffice_x11_runtime_libs_linux
    ensure_office
    install_cjk_fonts
    install_tesseract
    install_zbar
    ensure_git
    fetch_code
    install_uv
    set_uv_tls_env
    setup_python
    # 先裝 jtdt CLI — 它只是寫一個 /usr/local/bin/jtdt 包到 venv 的 wrapper，
    # 不需要資料目錄 / 服務 / 健康檢查。先裝好可確保即使後續步驟失敗
    # （磁碟 quota、無 systemd 等），使用者仍能用 `jtdt status` / `jtdt logs` debug。
    install_cli
    cleanup_caches
    prepare_data
    install_service
    install_sandbox
    health_check

    echo
    ok "安裝完成！"
    echo
    echo "  介面：    http://${ADVERTISED_HOST}:${BIND_PORT}/"
    if [ "$BIND_HOST" = "0.0.0.0" ] || [ "$BIND_HOST" = "::" ]; then
        echo "  ⚠  服務開放給所有網路介面，請設好防火牆 / 反向代理"
    fi
    echo "  狀態：    jtdt status"
    echo "  記錄：    jtdt logs -f"
    echo "  升級：    sudo jtdt update"
    echo "  解除：    sudo jtdt uninstall    （加 --purge 連同資料一起刪）"
    echo
}

main "$@"
