# 安裝指南

三個平台的詳細安裝說明 + 必要工具 + 一行安裝指令。安裝過程會：

1. 偵測 / 自動安裝 OxOffice 或 LibreOffice（沒裝會自動補）
2. 下載獨立的 Python 環境（不影響系統 Python）
3. 從 GitHub 取得程式碼
4. 註冊為系統服務（systemd / launchd / Windows Service）
5. 開機自動啟動

> 三平台都需要**系統管理員權限**。

> ### ⚠ 安全提醒：不建議直接對「公開網際網路」開放
>
> 同仁多半會用它處理公司**內部 / 機密文件**（合約、報價、個資、統編資料等）。放在公開網路上，任何人都能試著登入、上傳特製的檔案，帳號或網址一旦外流就有**資料外洩風險**；放在內網，連得到的只有同仁，而且都要先登入。
> - **首選：只在內網 / VPN 使用**（預設就只綁 `127.0.0.1`，安裝完直接本機用最安全）。
> - 內網多人用：一律走 **nginx / Caddy 反向代理 + HTTPS**，並啟用認證 + 強制 2FA。
> - **若因業務必須對外**屬「風險自負」，除上述外還要加 **WAF / 速率限制**、限縮上傳大小、持續更新相依套件。詳見 [OPS.md](OPS.md)。

## Linux（Ubuntu / Debian / Fedora 等）

### 必要工具（沒裝請先補）

桌面版的 Ubuntu / Debian / Fedora 通常都已內建 `curl` / `git`，但**伺服器版或 LXC / Docker 容器**通常是精簡安裝，需要先補：

```bash
# Ubuntu / Debian
sudo apt-get update && sudo apt-get install -y curl git ca-certificates
```

```bash
# Fedora / RHEL / Rocky
sudo dnf install -y curl git ca-certificates
```

> 不需要預先安裝 Python — 安裝腳本會用 `uv` 下載一份獨立的 Python 3.12，不會影響系統。

### 一行安裝

```bash
curl -fsSL https://raw.githubusercontent.com/jasoncheng7115/jt-doc-tools/main/install.sh | sudo bash
```

## macOS

### 必要工具

macOS 內建 `curl`，<b>`git` 在第一次跑會自動觸發 Xcode Command Line Tools 安裝精靈</b>（會跳一個 GUI 視窗，按「安裝」即可，約 5-10 分鐘）。如果想預先裝：

```bash
xcode-select --install
```

> 不需要預先安裝 Python 或 Homebrew — 安裝腳本會用 `uv` 下載獨立 Python。
> OxOffice / LibreOffice 沒裝的話腳本會自動下載安裝（OxOffice 從 GitHub release，失敗時 fallback Homebrew LibreOffice — 此時需 brew）。

### 一行安裝

```bash
curl -fsSL https://raw.githubusercontent.com/jasoncheng7115/jt-doc-tools/main/install.sh | sudo bash
```

## Windows 10 / 11

### 必要工具

Windows 10 1803+ / 11 內建 `curl`，但 <b>`git` 不在預設清單</b>。建議先用 winget 補：

```powershell
winget install --id Git.Git -e --accept-package-agreements --accept-source-agreements
```

> 沒裝 git 也行 — 安裝腳本會 fallback 用 zip tarball 下載。但有 git 之後 `jtdt update` 才能用。
> 不需要預先安裝 Python — 由 uv 處理。
> Office 引擎優先 OxOffice MSI（GitHub release），失敗時 fallback `winget install LibreOffice`。

### Windows Server：沒有內建 winget

**Windows Server 2019 / 2022 不內建 winget**（它隨「App Installer」提供，
而 App Installer 不在 Server 版；**Server 2025 起才內建**，Server Core 一律
沒有）。上面的 `winget install` 在這些機器上會直接找不到指令。

安裝腳本已經處理：偵測不到 winget 時**自動改抓 Git for Windows 官方安裝檔**
以無互動方式安裝，所以 `jtdt update` 照樣能用。若要事先手動裝，到
<https://git-scm.com/download/win> 下載安裝即可。

> **裝完不需要重新開機。** 剛裝好 git 時，新的 PATH 只寫進登錄檔 ——
> 已經開著的 PowerShell / Windows Terminal（**包括新開的分頁**）看到的
> 仍是舊的，所以「重新開啟終端機」不一定有用。`jtdt update` 因此**不靠
> PATH 找 git**：直接查登錄檔與標準安裝位置（`C:\Program Files\Git`），
> 裝完直接再跑一次就好。只有把 git 裝到非標準路徑時，才需要讓 PATH
> 生效（重開終端機或重新開機）。

同理，OCR 引擎（Tesseract）與 LibreOffice 的 winget 安裝在 Server 上也會
跳過 —— 這兩個是**選用**元件，缺了只影響對應功能（OCR 文字辨識、
Office 格式轉換），主體仍可運作。要用的話手動安裝後重新啟動服務即可，
`/admin/sys-deps` 頁會顯示目前偵測到什麼。

### 方式一：按兩下安裝程式（建議）

到 [GitHub Releases](https://github.com/jasoncheng7115/jt-doc-tools/releases/latest) 下載
`jt-doc-tools-x.y.z-setup.exe`，按兩下執行。安裝精靈為繁體中文，會處理權限提升、
服務註冊、防火牆例外與 PATH，並內含解除安裝功能。

> **檔名上的版本比較舊沒有關係。** 這支安裝程式是**引導程式**（約 6 MB），
> 它不含程式碼本身 —— 實際的程式碼是**安裝當下才從 GitHub 抓最新的 main**
> （有 git 就 `git clone --depth=1`，沒有就下載 zip）。所以不論你手上那支 .exe
> 是哪一版，裝起來都會是最新版；安裝程式只有在安裝流程本身要改時才會重新發佈。
>
> 第一次執行可能會看到 SmartScreen 警告（信譽尚在累積）—— 按「更多資訊」→
> 「仍要執行」。點開詳細資訊可以看到 SignPath 的簽章。

### 方式二：一行安裝

以<b>「以系統管理員身分執行」</b>開啟 PowerShell（右鍵 PowerShell 圖示 → 系統管理員），貼：

```powershell
$f="$env:TEMP\jtdt-install.ps1"; try { Invoke-WebRequest 'https://raw.githubusercontent.com/jasoncheng7115/jt-doc-tools/main/install.ps1' -OutFile $f -UseBasicParsing -TimeoutSec 15 -ErrorAction Stop; powershell -NoProfile -ExecutionPolicy Bypass -File $f } catch { Write-Host "[X] 下載安裝腳本失敗：$($_.Exception.Message)" -ForegroundColor Red; Write-Host "請檢查網路（VPN？防火牆？DNS？）後重試。" -ForegroundColor Yellow }; Read-Host '按 Enter 關閉'
```

> **下載網址用 GitHub（raw.githubusercontent.com）**：一行安裝指令與網頁 Office 伺服器的安裝腳本都直接從 GitHub 下載。安裝腳本更新後最久約 5 分鐘生效。早期版本的說明用的是 jsDelivr 網址，jsDelivr 不提供超過 50 MB 的套件，本專案已超過，那個網址會回 403；請改用這裡的指令。
>
> **連線失敗會 15 秒內 fail-fast**：用 `Invoke-WebRequest -TimeoutSec 15`（不像舊版 `Net.WebClient.DownloadFile()` 會卡 2 分鐘），網路不通馬上紅字提示。
>
> 安裝腳本本身已是純 ASCII，不需要任何 BOM 或編碼處理；用**子 PowerShell** 執行（子行程退出不殺父視窗），最後父 shell `Read-Host` 等按 Enter。

## 驗證安裝

安裝完成後，開瀏覽器到 **<http://127.0.0.1:8765/>** 即可使用。

或用 CLI：

```bash
jtdt status
```

## 安裝位置

| OS | 程式 | 資料 | 服務 |
|---|---|---|---|
| Linux   | `/opt/jt-doc-tools/`            | `/var/lib/jt-doc-tools/data/` | systemd `jt-doc-tools.service` |
| macOS   | `/usr/local/jt-doc-tools/`       | `~/Library/Application Support/jt-doc-tools/data/` | `/Applications/Jason Tools 文件工具箱.app`（LaunchServices 啟動，由登入項目自動啟動） |
| Windows | `C:\Program Files\jt-doc-tools\` | `C:\ProgramData\jt-doc-tools\Data\` | Windows Service `jt-doc-tools` (WinSW) |

## 系統需求

| 項目 | 最低 | 建議 |
|------|------|------|
| OS   | Ubuntu 20.04+ / Debian 11+ / macOS 12+ / Windows 10 1809+ | 較新版本 |
| CPU  | x86_64 / arm64（Apple Silicon、Win11 ARM 都支援） | 4 核心+ |
| RAM  | 2 GB（OCR 跑時建議 4 GB+） | 8 GB+ |
| 硬碟 | **3 GB**（含 PyTorch 1.5 GB + OxOffice 1 GB + tesseract 訓練檔 80 MB） | 10 GB+（含使用者資料） |
| Python | 不需預裝（uv 會自動下載獨立 Python 3.12） | — |
| 網路 | 安裝時可連 GitHub / PyPI；之後純內網運作 | — |

### 磁碟用量明細

| 項目 | 大小 | 說明 |
|---|---|---|
| Python 環境（含 PyTorch + EasyOCR） | ~1.5 GB | EasyOCR 是主 OCR 引擎，依賴 PyTorch |
| OxOffice / LibreOffice | ~1 GB | Linux 自動裝；macOS / Windows 提示安裝 |
| tesseract 訓練檔（chi_tra + eng） | ~80 MB | fast + best 雙變體都裝（admin 可切換） |
| EasyOCR 模型（首次 OCR 下載） | ~150 MB | 存 `~/.EasyOCR/model/`，內建中英 |
| 使用者資料（隨用增長） | 起始 < 10 MB | `data/` 含 history、auth db 等 |

> 安裝時長 5-15 分鐘（PyTorch 700 MB 下載是大頭，依網速）。安裝過程可開 `screen` / `tmux` 跑背景避免 ssh 斷線。

## 解除安裝

```bash
# 保留資料
sudo jtdt uninstall

# 連同資料一起刪
sudo jtdt uninstall --purge
```

Windows 沒有 `sudo`，請以「系統管理員身分執行 PowerShell」後跑 `jtdt uninstall`。
