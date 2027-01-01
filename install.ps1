# 不能用 'Stop' — 會把 native command 寫 stderr 當成 terminating error，
# 整個 install.ps1 會在 winsw / uv / git 任何寫一行 stderr 時就死。
# 我們在 Cmdlet 失敗時用 try/catch 處理，native command 失敗用 $LASTEXITCODE 判斷。
$ErrorActionPreference = 'Continue'
$ProgressPreference    = 'SilentlyContinue'

# Allow $env:JTDT_REPO_URL / $env:JTDT_REPO_BRANCH override — used for
# pre-release testing against a local file:// mirror without polluting GitHub.
# Customer installs run with no env vars set, so default to GitHub.
$RepoUrl     = if ($env:JTDT_REPO_URL)    { $env:JTDT_REPO_URL }    else { 'https://github.com/jasoncheng7115/jt-doc-tools' }
$RepoBranch  = if ($env:JTDT_REPO_BRANCH) { $env:JTDT_REPO_BRANCH } else { 'main' }
$ServiceName = 'jt-doc-tools'

function Log  ($m) { Write-Host "==> $m"  -ForegroundColor Cyan }
function Ok   ($m) { Write-Host "[OK] $m" -ForegroundColor Green }
function Warn ($m) { Write-Host "[!]  $m" -ForegroundColor Yellow }
function Die  ($m) {
    Write-Host "[X]  $m" -ForegroundColor Red
    Write-Host ""
    # 網址跟著 Windows 的顯示語言走（中文系統給中文頁，其餘英文頁）
    $tsUrl = if ((Get-UICulture).Name -like 'zh*') { "https://jasoncheng7115.github.io/jt-doc-tools/troubleshooting.html" } else { "https://jasoncheng7115.github.io/jt-doc-tools/troubleshooting-en.html" }
    Write-Host "Troubleshooting: $tsUrl" -ForegroundColor Yellow
    Write-Host "Install failed. Press Enter to close ..." -ForegroundColor Red
    try { Read-Host | Out-Null } catch { Start-Sleep -Seconds 30 }
    throw $m
}

# Admin check
$ident = [Security.Principal.WindowsIdentity]::GetCurrent()
$prin  = New-Object Security.Principal.WindowsPrincipal($ident)
if (-not $prin.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Die "Administrator privileges required. Please run PowerShell as Administrator and try again."
}

# Network preflight — fail fast if no internet (VPN off, firewall, DNS, etc.).
# Without this, downloads of uv / python / git tarball / OxOffice silently
# stall for a couple of minutes each before timing out.
function Test-Internet {
    $hosts = @('github.com', 'cdn.jsdelivr.net', 'astral.sh')
    foreach ($h in $hosts) {
        try {
            $r = Invoke-WebRequest -Uri "https://$h" -Method Head `
                -UseBasicParsing -TimeoutSec 8 -ErrorAction Stop
            if ($r.StatusCode -ge 200) { return $true }
        } catch { }
    }
    return $false
}
Log "Checking network ..."
if (-not (Test-Internet)) {
    Die @"
Cannot reach the internet (github.com / cdn.jsdelivr.net / astral.sh all unreachable).
Please check:
  1) VPN / proxy connectivity
  2) Firewall outbound rules (port 443)
  3) DNS resolution
Then re-run the installer.
"@
}
Ok "Network reachable"

# Platform
$Arch = if ([Environment]::Is64BitOperatingSystem) { 'x86_64' } else { 'x86' }
if ($Arch -eq 'x86') { Die "32-bit Windows is not supported." }

$ProgFiles  = ${env:ProgramFiles}
$ProgData   = ${env:ProgramData}
$InstallDir = Join-Path $ProgFiles 'jt-doc-tools'
$DataDir    = Join-Path (Join-Path $ProgData 'jt-doc-tools') 'Data'
$LogDir     = Join-Path (Join-Path $ProgData 'jt-doc-tools') 'Logs'
$BinDir     = Join-Path $InstallDir 'bin'
$NssmExe    = Join-Path $BinDir 'nssm.exe'   # legacy, kept for migration detection
$WinswExe   = Join-Path $BinDir 'jtdt-svc.exe'   # WinSW renamed (must match XML basename)
$WinswXml   = Join-Path $BinDir 'jtdt-svc.xml'
$UvExe      = Join-Path $BinDir 'uv.exe'
$CliShim    = Join-Path $InstallDir 'jtdt.cmd'

# Office detection
function Test-Office {
    $paths = @(
        "${env:ProgramFiles}\OxOffice\program\soffice.exe",
        "${env:ProgramFiles}\LibreOffice\program\soffice.exe",
        "${env:ProgramFiles(x86)}\LibreOffice\program\soffice.exe"
    )
    foreach ($p in $paths) { if (Test-Path $p) { return $true } }
    if (Get-Command soffice.exe -ErrorAction SilentlyContinue) { return $true }
    return $false
}

# OxOffice 的 MSI 約 400 MB，而且放在 GitHub 的發行檔案上 —— 有些網路到那裡很慢，
# 單一連線一路下載要四十幾分鐘。慢網路上 Invoke-WebRequest 可能交回一份**不完整**的檔案
# 而不報錯，msiexec 對它回 1625「系統原則禁止這項安裝」（事件記錄 1008：「物件無法被信任」）
# —— 看起來像權限問題，其實是檔案壞了（Win10 實機踩到）。
# 所以下載完要驗：大小要等於 GitHub 回報的大小、簽章不可以是「內容被改過」，
# 不合就重下，最多三次。檢查：tests/test_oxoffice_msi_selection.py
function Save-VerifiedMsi($url, $size, $dst) {
    for ($i = 1; $i -le 3; $i++) {
        Remove-Item $dst -Force -ErrorAction SilentlyContinue
        Log ("Downloading {0} ({1:N0} MB, attempt {2}/3)" -f $url, ($size / 1MB), $i)
        try {
            Invoke-WebRequest -Uri $url -OutFile $dst -UseBasicParsing -ErrorAction Stop
        } catch {
            Warn "Download failed: $_"
            continue
        }
        $got = 0
        if (Test-Path $dst) { $got = (Get-Item $dst).Length }
        if ($size -and $got -ne $size) {
            Warn "Downloaded $got of $size bytes (incomplete), retrying"
            continue
        }
        $sig = Get-AuthenticodeSignature $dst
        if ($sig.Status -eq 'HashMismatch') {
            Warn 'Downloaded MSI is damaged (signature hash mismatch), retrying'
            continue
        }
        return $true
    }
    Remove-Item $dst -Force -ErrorAction SilentlyContinue
    return $false
}

function Install-OxOffice {
    Log "Trying OxOffice from GitHub release ..."
    try {
        $rel = Invoke-RestMethod -Uri 'https://api.github.com/repos/OSSII/OxOffice/releases/latest' -Headers @{ 'User-Agent' = 'jt-doc-tools-installer' }
        # 只收 64 位元的 MSI。OxOffice 的檔名是 `OxOffice_x86_64-11.0.5.msi` 與
        # `OxOffice_x86-11.0.5.msi`（32 位元）。原本比對 `win|Windows|x64`，
        # 兩個都比不到（`x86_64` 裡沒有連續的 `x64`），於是一律退到 winget 裝
        # LibreOffice —— OxOffice 從來沒有被自動裝上過。
        # 檢查：tests/test_oxoffice_msi_selection.py
        $asset = $rel.assets | Where-Object { $_.name -match '\.msi$' -and $_.name -match '(x86_64|x64|amd64|win64)' } | Select-Object -First 1
        if (-not $asset) { Warn "No Windows MSI asset found for OxOffice"; return $false }
        $tmp = Join-Path $env:TEMP "oxoffice-$(Get-Date -Format yyyyMMddHHmmss).msi"
        if (-not (Save-VerifiedMsi $asset.browser_download_url $asset.size $tmp)) {
            Warn 'OxOffice download failed three times'; return $false
        }
        Log "Installing OxOffice (silent) ..."
        $msiLog = Join-Path $env:TEMP 'jtdt-oxoffice-msi.log'
        $proc = Start-Process msiexec.exe -ArgumentList "/i `"$tmp`" /qn /norestart /l*v `"$msiLog`"" -Wait -PassThru
        Remove-Item $tmp -Force -ErrorAction SilentlyContinue
        # 3010 = 裝好了、建議重新開機。soffice 不重開也能用 —— 原本把它當成失敗，
        # 裝好的 OxOffice 被判成失敗、又多裝一套 LibreOffice。
        if ($proc.ExitCode -eq 3010) { Ok 'OxOffice installed (Windows suggests a restart; not needed for conversion)' }
        elseif ($proc.ExitCode -ne 0) { Warn "OxOffice MSI exit code $($proc.ExitCode) (details: $msiLog)"; return $false }
        return Test-Office
    } catch {
        Warn "OxOffice install failed: $_"
        return $false
    }
}

function Install-LibreOffice {
    Log "Falling back to LibreOffice via winget ..."
    try {
        if (Get-Command winget -ErrorAction SilentlyContinue) {
            $proc = Start-Process winget -ArgumentList "install --id TheDocumentFoundation.LibreOffice -e --silent --accept-package-agreements --accept-source-agreements" -Wait -PassThru -NoNewWindow
            if ($proc.ExitCode -eq 0) { return Test-Office }
        }
        Warn "winget not available or install failed"
        return $false
    } catch {
        Warn "LibreOffice install failed: $_"
        return $false
    }
}

function Ensure-Office {
    if (Test-Office) { Ok "Office engine detected"; return }
    Log "No OxOffice / LibreOffice detected"
    if (Install-OxOffice) { Ok "OxOffice installed"; return }
    if (Install-LibreOffice) { Ok "LibreOffice installed"; return }
    Write-Host ""
    Warn "Neither OxOffice nor LibreOffice could be installed automatically."
    Warn "Please install manually and re-run this script:"
    Warn "  - OxOffice:    https://github.com/OSSII/OxOffice/releases"
    Warn "  - LibreOffice: https://www.libreoffice.org/download/"
    Start-Process 'https://github.com/OSSII/OxOffice/releases'
    exit 1
}

# Tesseract OCR — soft optional. Used by pdf-editor to recover real text from
# PDFs whose Identity-H subset font has a missing/identity ToUnicode CMap.
# Any failure here is non-fatal — system runs fine without it, OCR feature
# just degrades to "ask user to retype" message.
function Find-TesseractExe {
    # 1) PATH
    $cmd = Get-Command tesseract -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Path }
    # 2) Standard install locations (winget / UB-Mannheim installer)
    #    issue #4: winget sometimes installs but doesn't add to PATH so
    #    Get-Command misses it.
    $candidates = @(
        "C:\Program Files\Tesseract-OCR\tesseract.exe",
        "C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
        "$env:LOCALAPPDATA\Programs\Tesseract-OCR\tesseract.exe"
    )
    foreach ($c in $candidates) {
        if (Test-Path $c) { return $c }
    }
    return ""
}

function Test-Tesseract {
    $exe = Find-TesseractExe
    if (-not $exe) { return $false }
    $langs = & $exe --list-langs 2>&1 | Out-String
    return ($langs -match 'chi_tra')
}

function Ensure-TesseractChiTra {
    # winget UB-Mannheim 的 silent install 預設元件不一定含 chi_tra；
    # 直接把 traineddata 從官方 tessdata GitHub repo 下載到 tessdata 目錄
    # 是最穩的補救（檔案 ~12MB，比 reinstall 整個 Tesseract 快也乾淨）。
    $exe = Find-TesseractExe
    if (-not $exe) { return }
    $langs = & $exe --list-langs 2>&1 | Out-String
    if ($langs -match 'chi_tra') { return }  # already there
    $tessdataDir = Join-Path (Split-Path -Parent $exe) 'tessdata'
    if (-not (Test-Path $tessdataDir)) {
        Warn "tessdata dir not found: $tessdataDir (tesseract install layout 不標準，跳過 chi_tra 下載)"
        return
    }
    # tessdata_fast/chi_tra.traineddata ~12MB, 快版（精度略低速度快），對 OCR
    # 補捉 PDF 字夠用。要更精準可改抓 tessdata_best 但檔案大很多 (~50MB)。
    $url = 'https://github.com/tesseract-ocr/tessdata_fast/raw/main/chi_tra.traineddata'
    $dst = Join-Path $tessdataDir 'chi_tra.traineddata'
    Log "Downloading chi_tra.traineddata (~2.4 MB) for Chinese OCR..."
    try {
        Invoke-WebRequest -Uri $url -OutFile $dst -UseBasicParsing -TimeoutSec 60 -ErrorAction Stop
        if (Test-Path $dst) {
            $sz = (Get-Item $dst).Length
            if ($sz -gt 1000000) {
                Ok "chi_tra.traineddata downloaded ($([math]::Round($sz/1MB,1)) MB)"
            } else {
                Warn "chi_tra download incomplete (only $sz bytes), removed"
                Remove-Item $dst -Force -ErrorAction SilentlyContinue
            }
        }
    } catch {
        Warn "chi_tra download failed: $_  (Chinese OCR 不可用，可手動下載 https://github.com/tesseract-ocr/tessdata_fast 放到 $tessdataDir)"
    }
}

function Add-TesseractToPath {
    # 加到 SYSTEM PATH 讓所有 process（包括 jt-doc-tools service）看得到。
    # 即使我們的 app 程式碼會 fallback 抓標準路徑，加進 PATH 仍是好習慣 —
    # CLI 用法、其它工具呼叫 tesseract 都能 work。issue #4 客戶踩雷。
    $exe = Find-TesseractExe
    if (-not $exe) { return }
    $dir = Split-Path -Parent $exe
    $cur = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $parts = $cur -split ';' | Where-Object { $_ -ne '' }
    if ($parts -contains $dir) { return }  # already there
    Log "Adding Tesseract to system PATH: $dir"
    try {
        $new = ($parts + $dir) -join ';'
        [Environment]::SetEnvironmentVariable("Path", $new, "Machine")
        # Also patch current session so the subsequent --list-langs probe works
        $env:Path = "$env:Path;$dir"
        Ok "Tesseract added to system PATH (existing shells need restart)"
    } catch {
        Warn "Could not modify system PATH (need admin?): $_"
    }
}

function Install-Tesseract {
    $exe = Find-TesseractExe
    if ($exe) {
        # 已裝（透過 winget / installer / 之前的 install.ps1），補強檢查 chi_tra
        Add-TesseractToPath
        Ensure-TesseractChiTra
        if (Test-Tesseract) { Ok "tesseract + chi_tra already installed"; return }
    }
    Log "Installing tesseract OCR (soft optional; pdf-editor text recovery)..."
    try {
        if (Get-Command winget -ErrorAction SilentlyContinue) {
            # UB-Mannheim 套件 silent install 可能不含 chi_tra，下面 Ensure 會補
            $proc = Start-Process winget -ArgumentList "install --id UB-Mannheim.TesseractOCR -e --silent --accept-package-agreements --accept-source-agreements" -Wait -PassThru -NoNewWindow -ErrorAction SilentlyContinue
            if ($proc.ExitCode -eq 0) {
                Add-TesseractToPath
                Ensure-TesseractChiTra  # 不論結果，都嘗試補 chi_tra
                if (Test-Tesseract) {
                    Ok "tesseract installed via winget"
                    return
                }
            }
        }
        Warn "tesseract auto-install failed - pdf-editor OCR feature will be disabled"
        Warn "  To enable later: download from https://github.com/UB-Mannheim/tesseract/wiki"
    } catch {
        Warn "tesseract install error: $_  (continuing - OCR is optional)"
    }
}

# System32 裡**實際的** VC++ 執行階段版本（三個檔案裡最舊的那個）。**不可以只看登錄檔**：
# OxOffice 11.0.5 的 MSI 內含 14.29 的執行階段、安裝模式是 REINSTALLMODE=dmus（版本「不同」
# 就覆蓋，連舊版也蓋上去）—— 裝完 System32 的檔案變成 14.29，登錄檔卻還寫 14.44。
# PyTorch 的 c10.dll 初始化失敗（WinError 1114），EasyOCR 整個不能用（Win10 實機踩到）。
# 這時 vc_redist /install 回 0 卻什麼都不做（它認為已經裝了），要用 /repair 才會把檔案換回來。
# 檢查：tests/test_vc_runtime_repair_after_downgrade.py
function Get-VCRuntimeFileVersion {
    $dir = Join-Path $env:SystemRoot 'System32'
    if ([Environment]::Is64BitOperatingSystem -and -not [Environment]::Is64BitProcess) {
        $dir = Join-Path $env:SystemRoot 'Sysnative'
    }
    $worst = $null
    foreach ($n in 'msvcp140.dll', 'vcruntime140.dll', 'vcruntime140_1.dll') {
        $f = Join-Path $dir $n
        $v = [version]'0.0'
        if (Test-Path $f) {
            $pv = (Get-Item $f).VersionInfo.ProductVersion
            if ($pv -match '^(\d+\.\d+(\.\d+){0,2})') { try { $v = [version]$Matches[1] } catch {} }
        }
        if ($null -eq $worst -or $v -lt $worst) { $worst = $v }
    }
    return $worst
}
# 直接修復已安裝的 VC++ 執行階段 MSI（Minimum / Additional Runtime）。**不經過 vc_redist 的 Burn 外殼**：
# 同一次開機裡 Burn 已經回過 3010 時它不肯再動（記錄寫 0x8007015e），直接對 MSI 做 /fomus 則照樣換得回來
# （Win10 實機驗過：3010、檔案回 14.44、不必重開機）。也不用重新下載 25 MB。
function Repair-VCRuntimeMsi {
    $keys = @('HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall',
              'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall')
    $done = 0
    foreach ($k in $keys) {
        Get-ChildItem $k -ErrorAction SilentlyContinue | ForEach-Object {
            $p = Get-ItemProperty $_.PsPath -ErrorAction SilentlyContinue
            if ($_.PSChildName -match '^\{[0-9A-Fa-f-]+\}$' -and $p.DisplayName -match 'Visual C\+\+ 20\d\d X64 (Minimum|Additional) Runtime') {
                $proc = Start-Process msiexec.exe -ArgumentList "/fomus $($_.PSChildName) /qn /norestart" -Wait -PassThru
                Log "Repaired $($p.DisplayName) (exit $($proc.ExitCode))"
                $done++
            }
        }
    }
    return $done
}
function Ensure-VCRedist {
    Log 'Checking Visual C++ Redistributable (PyTorch dep) ...'
    $current = ''
    foreach ($k in @('HKLM:\SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\X64',
                     'HKLM:\SOFTWARE\WOW6432Node\Microsoft\VisualStudio\14.0\VC\Runtimes\X64')) {
        if (Test-Path $k) {
            try { $v = (Get-ItemProperty $k).Version; if ($v) { $current = $v; break } } catch {}
        }
    }
    $min = [version]'14.40'
    $regOk = $false
    if ($current -match '^v?(\d+)\.(\d+)') { $regOk = ([version]"$($Matches[1]).$($Matches[2])") -ge $min }
    $files = Get-VCRuntimeFileVersion
    if ($regOk -and $files -ge $min) { Ok "Visual C++ Redistributable already current ($current; System32 $files)"; return }
    $code = 0
    if ($regOk) {
        Warn "System32 runtime files are $files although $current is registered (replaced by another installer); repairing"
        $null = Repair-VCRuntimeMsi
    } elseif ($current) { Log "Visual C++ Redistributable is old ($current); upgrading" }
    else { Log 'Visual C++ Redistributable not found; installing' }
    if ((Get-VCRuntimeFileVersion) -lt $min) {
        $vc = Join-Path $env:TEMP 'jtdt-vc_redist.x64.exe'
        if (Test-Path $vc) { Remove-Item $vc -Force -ErrorAction SilentlyContinue }
        try {
            Log 'Downloading Microsoft Visual C++ Redistributable (~25 MB) ...'
            Invoke-WebRequest -Uri 'https://aka.ms/vs/17/release/vc_redist.x64.exe' -OutFile $vc -UseBasicParsing -TimeoutSec 60 -ErrorAction Stop
            $action = if ($regOk) { '/repair' } else { '/install' }
            $proc = Start-Process -FilePath $vc -ArgumentList $action,'/quiet','/norestart' -Wait -PassThru -ErrorAction Stop
            $code = $proc.ExitCode
            # /install 在同版本已登記時回 0 卻不動作；Burn 在同一次開機回過 3010 後也不肯再動 ——
            # 這兩種情況直接修 MSI 都修得回來
            if ((Get-VCRuntimeFileVersion) -lt $min) { $null = Repair-VCRuntimeMsi }
        } catch { Warn "vc_redist download/install failed: $_ (OCR falls back to tesseract)" }
    }
    $after = Get-VCRuntimeFileVersion
    if ($after -ge $min) { Ok "Visual C++ Redistributable ready (System32 $after)" }
    # 3010 但檔案還是舊的：檔案被占用、要重開機才換得掉
    elseif ($code -eq 3010) { Warn "System32 runtime is still $($after): restart Windows, then run 'jtdt update' to repair it (until then OCR uses tesseract)" }
    else { Warn "vc_redist exit $code, System32 runtime still $after - EasyOCR may fall back to tesseract" }
}

# uv
function Install-Uv {
    if (Test-Path $UvExe) { Ok "uv already present"; return }
    Log "Downloading uv ..."
    New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
    $env:UV_INSTALL_DIR = $BinDir
    $env:UV_NO_MODIFY_PATH = '1'
    # Note: astral.sh/uv/install.ps1 serves application/octet-stream;
    # PS 5.1 iwr.Content returns byte[] which iex cannot consume.
    # irm (Invoke-RestMethod) auto-decodes UTF-8 to string.
    Invoke-Expression (Invoke-RestMethod -Uri 'https://astral.sh/uv/install.ps1')
    if (-not (Test-Path $UvExe)) { Die "uv install failed" }
    Ok "uv installed at $UvExe"
}

# WinSW (Windows Service Wrapper) — v1.4.44 起取代 NSSM
#
# 為什麼換掉 NSSM？
#   - NSSM 2.24 是 2014 年最後一版，10 年無更新
#   - GitHub issues #1 / #3 反映 nssm.cc 不時 503 / 404
#   - 部分企業 AV 把 NSSM 標 PUA
#
# WinSW 優勢：
#   - GitHub 託管下載（穩定）+ 活躍維護（v2.12 是 2024 年版本）
#   - MIT 授權清楚
#   - Jenkins 等大型專案使用，AV 信任度高
#   - 配置由 XML 檔（更直觀）
#
# 安全保證跟 NSSM 一樣：
#   1. SHA256 寫死在 $WinswBundledSha256，被改過拒絕使用
#   2. 萬一 bundled 不見 / hash 不符 / AV 隔離，退到 GitHub Release 網路下載
#
# WinSW 命名規則：service exe 與 XML 設定檔須同名（去掉副檔名）。
# 所以 winsw.exe 重命名為 jtdt-svc.exe，配 jtdt-svc.xml 一起放在 bin/。
$WinswBundledSha256 = 'b5066b7bbdfba1293e5d15cda3caaea88fbeab35bd5b38c41c913d492aadfc4f'
$WinswReleaseUrl = 'https://github.com/winsw/winsw/releases/download/v2.12.0/WinSW.NET461.exe'

function Install-Winsw {
    if (Test-Path $WinswExe) { Ok "WinSW already present at $WinswExe"; return }
    New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
    $bundled = Join-Path $InstallDir 'packaging\windows\winsw.exe'
    if (Test-Path $bundled) {
        $actualHash = (Get-FileHash -Path $bundled -Algorithm SHA256).Hash.ToLower()
        if ($actualHash -ne $WinswBundledSha256) {
            Warn "Bundled winsw.exe SHA256 mismatch - expected $WinswBundledSha256 got $actualHash"
            Warn "Possibly tampered repo or AV quarantine; falling back to network download"
        } else {
            Log "Using bundled winsw.exe ($([int]((Get-Item $bundled).Length / 1KB)) KB, SHA256 verified)"
            Copy-Item -Path $bundled -Destination $WinswExe -Force
            Ok "WinSW installed at $WinswExe (bundled, signature verified)"
            return
        }
    }
    Warn "Bundled winsw.exe not found at $bundled - falling back to GitHub Release"
    Log "Downloading WinSW (Windows Service wrapper) from $WinswReleaseUrl ..."
    for ($i = 0; $i -lt 3; $i++) {
        try {
            Invoke-WebRequest -Uri $WinswReleaseUrl -OutFile $WinswExe `
                -UseBasicParsing -TimeoutSec 20 -ErrorAction Stop
            $actualHash = (Get-FileHash -Path $WinswExe -Algorithm SHA256).Hash.ToLower()
            if ($actualHash -ne $WinswBundledSha256) {
                Remove-Item $WinswExe -Force -ErrorAction SilentlyContinue
                throw "Downloaded winsw.exe SHA256 mismatch (expected $WinswBundledSha256, got $actualHash)"
            }
            Ok "WinSW downloaded and SHA256 verified"
            return
        } catch {
            Warn "  Attempt $($i+1) failed: $($_.Exception.Message.Split([Environment]::NewLine)[0])"
            Start-Sleep -Seconds 3
        }
    }
    $msg = "WinSW download failed (GitHub unreachable + bundled copy missing).`n" +
           "Please install manually:`n" +
           "  1. Download from $WinswReleaseUrl`n" +
           "  2. Save as $WinswExe`n" +
           "  3. Re-run this installer."
    Die $msg
    Ok "nssm installed at $NssmExe (from network)"
}

# Source code
function Install-GitDirect {
    # 從 Git for Windows 的官方 GitHub Release 抓 64 位元安裝檔，靜默安裝。
    # 給沒有 winget 的機器用（Windows Server 2019 / 2022、Server Core）。
    # 一律 Invoke-WebRequest + -TimeoutSec：Net.WebClient 沒有預設 timeout，
    # 網路不通會默默卡好幾分鐘（本專案踩過）。
    try {
        $api = "https://api.github.com/repos/git-for-windows/git/releases/latest"
        $rel = Invoke-RestMethod -Uri $api -UseBasicParsing -TimeoutSec 20 `
            -Headers @{ "User-Agent" = "jt-doc-tools-installer" } -ErrorAction Stop
        $asset = $rel.assets | Where-Object {
            $_.name -like "Git-*-64-bit.exe"
        } | Select-Object -First 1
        if (-not $asset) { Warn "No 64-bit Git installer asset found"; return $false }
        $tmp = Join-Path $env:TEMP $asset.name
        Log "Downloading $($asset.name) ..."
        Invoke-WebRequest -Uri $asset.browser_download_url -OutFile $tmp `
            -UseBasicParsing -TimeoutSec 600 -ErrorAction Stop
        Log "Installing Git for Windows (silent) ..."
        # /VERYSILENT + /NORESTART：Inno Setup 的靜默安裝
        $proc = Start-Process $tmp -ArgumentList `
            "/VERYSILENT /NORESTART /NOCANCEL /SP- /CLOSEAPPLICATIONS /COMPONENTS=""icons,ext\reg\shellhere,assoc,assoc_sh""" `
            -Wait -PassThru
        Remove-Item $tmp -Force -ErrorAction SilentlyContinue
        if ($proc.ExitCode -ne 0) { Warn "Git installer exit code $($proc.ExitCode)"; return $false }
        # 重新載入 PATH —— 安裝程式寫進系統 PATH，但這個 shell 還沒看到
        $env:Path = [System.Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' +
                    [System.Environment]::GetEnvironmentVariable('Path', 'User')
        if (Get-Command git -ErrorAction SilentlyContinue) {
            Ok "git installed (direct download)"
            return $true
        }
        Warn "Git installed but 'git' still not on PATH"
        return $false
    } catch {
        Warn "Direct git install failed: $_"
        return $false
    }
}

function Install-Git {
    # Try to install Git if missing — git mode is required for `jtdt update`
    # to work later. Falling through to tarball mode leaves customers stuck
    # ("not a git repo, can't git pull") and they have to manually install
    # git + re-run the installer. Better to install upfront.
    # Soft-fail: if winget can't install git, fall through to tarball mode.
    if (Get-Command git -ErrorAction SilentlyContinue) {
        Ok "git already installed"
        return
    }
    Log "git not found; installing (required for jtdt update)..."
    # **Windows Server 2019 / 2022 沒有內建 winget**（App Installer 不在
    # Server 版；Server 2025 才開始內建，Server Core 一律沒有）。git 缺席
    # 時直接叫使用者「用 winget 裝 git」是循環死結 —— 那台正好也沒有
    # winget。所以 winget 只是其中一條路，缺了就直接抓官方安裝檔。
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        Warn "winget not available (typical on Windows Server) - downloading Git for Windows directly"
        if (Install-GitDirect) { return }
        Warn "Direct git install failed; jtdt update will not work until git is installed"
        Warn "  Manual: https://git-scm.com/download/win  then re-run this installer"
        return
    }
    try {
        $proc = Start-Process winget `
            -ArgumentList "install --id Git.Git -e --silent --accept-package-agreements --accept-source-agreements" `
            -Wait -PassThru -NoNewWindow -ErrorAction SilentlyContinue
        if ($proc.ExitCode -eq 0) {
            # Refresh PATH so git is visible in this session (winget added
            # it to system PATH but current shell hasn't reloaded).
            $env:Path = [System.Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' +
                        [System.Environment]::GetEnvironmentVariable('Path', 'User')
            if (Get-Command git -ErrorAction SilentlyContinue) {
                Ok "git installed via winget"
                return
            }
        }
        Warn "git winget install completed but git command still not found"
    } catch {
        Warn "git install via winget failed: $_"
    }
    if (Install-GitDirect) { return }
    Warn "Falling through — installer will use tarball mode; jtdt update will not work until git is manually installed"
}


function Fetch-Code {
    if (Test-Path (Join-Path $InstallDir '.git')) {
        Log "Existing install detected, updating via git ..."
        Push-Location $InstallDir
        try {
            git fetch --depth=1 origin $RepoBranch
            if ($LASTEXITCODE -ne 0) { Die "git fetch failed" }
            git reset --hard "origin/$RepoBranch"
            if ($LASTEXITCODE -ne 0) { Die "git reset failed" }
        } finally { Pop-Location }
        return
    }
    # InstallDir may already exist because Install-Uv / Install-Winsw just put
    # bin/ in there. We keep bin/ (uv + winsw + legacy nssm) and wipe everything else, then
    # clone into a temp dir and copy contents in. We can't clone directly
    # into $InstallDir because git refuses non-empty destinations.
    New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
    # IMPORTANT: stop the service first if it's running. Otherwise
    # `.venv\Scripts\python.exe` is held open by the running process and
    # `Remove-Item` silently fails (we use SilentlyContinue), leaving a
    # corrupted `.venv` that uv sync won't recreate. End result is no real
    # venv, no ldap3, jt-doc-tools registers as old version. v1.1.66~v1.1.69 bug.
    $svc = Get-Service jt-doc-tools -ErrorAction SilentlyContinue
    if ($svc -and $svc.Status -eq 'Running') {
        Log "Stopping running service before refreshing files ..."
        Stop-Service jt-doc-tools -Force -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 2
    }
    # .jtdt-extras records the optional packages (`jtdt rules install`); setup-python.cmd reads it, so
    # wiping it here would silently uninstall them on a re-run.
    Warn "$InstallDir is not a git repo; cleaning non-bin files (keeping bin/uv.exe, bin/jtdt-svc.exe, and bin/nssm.exe if present) ..."
    Get-ChildItem $InstallDir -Force |
        Where-Object { $_.Name -notin @('bin', '.jtdt-extras') } |
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
    # Verify .venv actually went away — if not, the service stop above didn't
    # release file handles in time, and uv sync will see "broken venv" and
    # never regenerate it. Fail loud instead of silently producing a half-baked install.
    if (Test-Path "$InstallDir\.venv") {
        Warn ".venv still present after cleanup; force-removing again ..."
        Start-Sleep -Seconds 2
        Remove-Item "$InstallDir\.venv" -Recurse -Force -ErrorAction SilentlyContinue
        if (Test-Path "$InstallDir\.venv") {
            Die ".venv could not be removed (file locked). Run: Stop-Service jt-doc-tools -Force; then re-run installer."
        }
    }

    $tmpSrc = Join-Path $env:TEMP "jtdt-src-$(Get-Date -Format yyyyMMddHHmmss)"
    if (Test-Path $tmpSrc) {
        Remove-Item $tmpSrc -Recurse -Force -ErrorAction SilentlyContinue
    }

    if (Get-Command git -ErrorAction SilentlyContinue) {
        Log "Cloning code from $RepoUrl to temporary directory ..."
        git clone --depth=1 --branch $RepoBranch $RepoUrl $tmpSrc
        if ($LASTEXITCODE -ne 0) { Die "git clone failed" }
        Log "Copying source code to $InstallDir ..."
        Get-ChildItem $tmpSrc -Force |
            Copy-Item -Destination $InstallDir -Recurse -Force
        Remove-Item $tmpSrc -Recurse -Force -ErrorAction SilentlyContinue
    } else {
        Log "git not installed, falling back to tarball download ..."
        $tmp = Join-Path $env:TEMP "jtdt-src.zip"
        $extractDir = Join-Path $env:TEMP "jtdt-extract"
        if (Test-Path $tmp)        { Remove-Item $tmp        -Force         -ErrorAction SilentlyContinue }
        if (Test-Path $extractDir) { Remove-Item $extractDir -Recurse -Force -ErrorAction SilentlyContinue }
        Invoke-WebRequest -Uri "$RepoUrl/archive/refs/heads/$RepoBranch.zip" -OutFile $tmp
        Expand-Archive -Path $tmp -DestinationPath $extractDir -Force
        $first = Get-ChildItem $extractDir -Directory | Select-Object -First 1
        Copy-Item "$($first.FullName)\*" $InstallDir -Recurse -Force
        Remove-Item $tmp, $extractDir -Recurse -Force -ErrorAction SilentlyContinue
    }

    if (-not (Test-Path (Join-Path $InstallDir 'pyproject.toml'))) {
        Die "Source fetch failed: pyproject.toml not found in $InstallDir"
    }
    Ok "Source code ready"
}

function Setup-Python {
    Log "Setting up isolated Python environment (uv sync) ..."
    # Force uv to use its own managed Python; avoid Microsoft Store python.exe stub
    # (the Store stub is not a real Python, it pops the Store and uv crashes).
    $env:UV_PYTHON_PREFERENCE = 'only-managed'
    # 完全跳脫 PowerShell：把 venv 建立 / uv sync / smoke test 全寫成純
    # cmd 批次檔（github/setup-python.cmd），這裡只負責 cmd /c 呼叫它。
    # PowerShell 的 native-command 處理在 elevated session + *>&1 redirect
    # 環境下有太多怪行為（Args 自動變數、Out-Host 吞輸出、Stop 把 stderr
    # 當 fatal 等等），不如直接交給 cmd 跑。
    # 明確走 script scope 取 InstallDir（function scope 在某些路徑下取不到）
    $myInstallDir = $Script:InstallDir
    if (-not $myInstallDir) { $myInstallDir = $InstallDir }
    Write-Output "[debug] InstallDir=$myInstallDir"
    $setupBat = Join-Path $myInstallDir 'setup-python.cmd'
    Write-Output "[debug] setupBat=$setupBat"
    if (-not (Test-Path $setupBat)) {
        Die "setup-python.cmd not found at $setupBat (run install.sh / install.ps1 again to fetch latest source)"
    }
    # 防 LF-only 行尾：客戶機器若無 git（winget 來源壞掉等），安裝程式會走
    # tarball 下載原始碼，tarball 保留 repo 的 LF 行尾。cmd.exe 執行 LF-only
    # 批次檔會逐 token 噴「不是內部或外部命令」錯誤（setup-python.cmd 跑不起來，
    # Python 環境裝不成）。git clone 路徑因 autocrlf 會轉成 CRLF 所以正常 —
    # 這裡執行前一律強制正規化成 CRLF，無論來源是 git clone 或 tarball 都保證可跑。
    try {
        $rawCmd = [System.IO.File]::ReadAllText($setupBat)
        $crlfCmd = ($rawCmd -replace "`r`n", "`n") -replace "`n", "`r`n"
        if ($crlfCmd -ne $rawCmd) {
            [System.IO.File]::WriteAllText($setupBat, $crlfCmd, (New-Object System.Text.UTF8Encoding($false)))
            Write-Output "[debug] normalized setup-python.cmd line endings to CRLF (tarball-mode safe)"
        }
    } catch {
        Warn "Could not normalize setup-python.cmd line endings: $_"
    }
    cmd /c "`"$setupBat`" `"$myInstallDir`" 2>&1" | ForEach-Object { Write-Output $_ }
    $rc = $LASTEXITCODE
    if ($rc -ne 0) {
        switch ($rc) {
            2 { Die "uv venv failed" }
            3 { Die "uv sync failed" }
            4 { Die "Critical import smoke test failed - install incomplete (deps not actually installed)" }
            default { Die "Setup-Python failed (exit $rc)" }
        }
    }
    Ok "Python environment ready: $myInstallDir\.venv"

    # PDF.js vendor completeness (pdf-ocr embedded viewer) — shipped via git;
    # missing here implies git clone glitch
    $pdfjsMissing = @()
    foreach ($f in @('build\pdf.mjs','build\pdf.worker.mjs','web\viewer.html','web\viewer.mjs')) {
        $p = Join-Path $myInstallDir "static\vendor\pdfjs\$f"
        if (-not (Test-Path $p)) { $pdfjsMissing += $f }
    }
    if ($pdfjsMissing.Count -gt 0) {
        Warn "PDF.js vendor incomplete (pdf-ocr embedded viewer wont load; download still works)"
        foreach ($m in $pdfjsMissing) { Warn "  missing: $m" }
        Warn "  Usually a git clone glitch; re-clone fixes it"
    } else {
        Ok "PDF.js vendor OK (pdf-ocr embedded viewer)"
    }
}

# Data
function Prepare-Data {
    Log "Preparing data directory $DataDir ..."
    New-Item -ItemType Directory -Force -Path $DataDir | Out-Null
    New-Item -ItemType Directory -Force -Path $LogDir  | Out-Null
    $seed = Join-Path $InstallDir 'data'
    if ((Test-Path $seed) -and (-not (Get-ChildItem $DataDir -Force -ErrorAction SilentlyContinue))) {
        Copy-Item "$seed\*" $DataDir -Recurse -Force
    }
}

function Write-WinswXml {
    # NB: parameter name MUST NOT be $Host — that's a PowerShell automatic
    # variable (read-only) and reassigning it triggers VariableNotWritable.
    param(
        [string]$BindHost = '127.0.0.1',
        [int]$Port = 8765
    )
    $py = Join-Path $InstallDir '.venv\Scripts\python.exe'
    # XML 安全：所有路徑用變數插值；不含使用者輸入。Description / id 不允許特殊字元
    $xml = @'
<service>
  <id>{0}</id>
  <name>Jason Tools Document Toolbox</name>
  <description>Jason Tools Document Toolbox - PDF / Office processing</description>
  <executable>{1}</executable>
  <arguments>-m app.main</arguments>
  <workingdirectory>{2}</workingdirectory>
  <log mode="roll-by-size">
    <sizeThreshold>5120</sizeThreshold>
    <keepFiles>5</keepFiles>
  </log>
  <logpath>{3}</logpath>
  <env name="JTDT_DATA_DIR" value="{4}"/>
  <env name="JTDT_HOST" value="{5}"/>
  <env name="JTDT_PORT" value="{6}"/>
  <onfailure action="restart" delay="10 sec"/>
  <onfailure action="restart" delay="20 sec"/>
  <onfailure action="restart" delay="60 sec"/>
  <resetfailure>1 hour</resetfailure>
  <startmode>Automatic</startmode>
</service>
'@ -f $ServiceName, $py, $InstallDir, $LogDir, $DataDir, $BindHost, $Port
    Set-Content -Path $WinswXml -Value $xml -Encoding UTF8
}

# Service
function Install-Service {
    Log "Installing Windows Service (via WinSW) ..."
    # Detect & remove pre-existing service. Could be:
    #   (a) old NSSM-wrapped install — use nssm.exe to remove
    #   (b) old WinSW install — use winsw uninstall (sc.exe delete works too)
    #   (c) sc.exe-only install (legacy) — sc.exe delete
    # All three respond to `sc.exe stop` for stop, and `sc.exe delete` cleans up
    # the SCM record. NSSM-specific cleanup also drops registry params.
    $existing = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
    if ($existing) {
        Log "  Existing service detected, stopping & removing ..."
        & sc.exe stop $ServiceName 2>&1 | Out-Null
        Start-Sleep -Seconds 2
        if (Test-Path $NssmExe) {
            # Old NSSM install — use proper remove (cleans up registry env vars)
            Log "  Removing old NSSM-wrapped service ..."
            & $NssmExe remove $ServiceName confirm 2>&1 | Out-Null
        } else {
            & sc.exe delete $ServiceName 2>&1 | Out-Null
        }
        Start-Sleep -Seconds 1
    }
    # Old NSSM binary cleanup — keep nssm.exe ONLY if user might still need it
    # for diagnosis; we'll remove it after WinSW is verified working.
    if (Test-Path $NssmExe) {
        Log "  Old nssm.exe present at $NssmExe - will remove after WinSW verified"
    }
    Write-WinswXml -BindHost '127.0.0.1' -Port 8765
    Log "  Generated WinSW XML config: $WinswXml"
    & $WinswExe install 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Die "WinSW install failed (exit $LASTEXITCODE). Check $LogDir for details."
    }
    & $WinswExe start 2>&1 | Out-Null
    Start-Sleep -Seconds 2
    $svc = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
    if (-not $svc -or $svc.Status -ne 'Running') {
        Die "WinSW start failed - service not in Running state. Check $LogDir\$ServiceName.wrapper.log."
    }
    # Now safe to remove old nssm.exe
    if (Test-Path $NssmExe) {
        try {
            Remove-Item $NssmExe -Force -ErrorAction Stop
            Log "  Cleaned up old nssm.exe"
        } catch {
            Warn "  Failed to remove $NssmExe (in use?): $($_.Exception.Message)"
        }
    }
    Ok "Windows Service '$ServiceName' installed and started via WinSW, autostart enabled"
}

# jtdt CLI shim
function Install-Cli {
    Log "Creating jtdt command ..."
    $py = Join-Path $InstallDir '.venv\Scripts\python.exe'
    $content = @"
@echo off
"$py" -m app.cli %*
"@
    Set-Content -Path $CliShim -Value $content -Encoding ASCII
    # Add to system PATH (machine scope, requires admin)
    $sysPath = [Environment]::GetEnvironmentVariable('Path','Machine')
    if ($sysPath -notmatch [regex]::Escape($InstallDir)) {
        [Environment]::SetEnvironmentVariable('Path', "$sysPath;$InstallDir", 'Machine')
        Ok "Added to system PATH (open a new terminal for it to take effect)"
    }
    Ok "jtdt command: $CliShim"
}

# Health check
function Health-Check {
    Log "Waiting for service to come up ..."
    for ($i = 0; $i -lt 30; $i++) {
        try {
            $r = Invoke-WebRequest -Uri 'http://127.0.0.1:8765/healthz' -UseBasicParsing -TimeoutSec 2
            if ($r.StatusCode -eq 200) {
                Ok "Service online: http://127.0.0.1:8765/"
                return
            }
        } catch {}
        Start-Sleep -Seconds 1
    }
    Warn "Health check did not pass within 30s. Run: jtdt logs"
}

# Main
Write-Host ""
Log "Jason Tools Document Toolbox - Windows installer"
Log "Platform: Windows ($Arch)"
Log "Program:  $InstallDir"
Log "Data:     $DataDir"
Write-Host ""

Ensure-Office
Install-Tesseract
Install-Git
Install-Uv
Fetch-Code
# IMPORTANT: Install-Winsw 必須在 Fetch-Code 之後 — 我們把 winsw.exe bundle 在 repo
# 內 (github/packaging/windows/winsw.exe)，所以 git clone 完才有 binary 可用。
# 不再依賴 nssm.cc 之類不穩定的下載源；fallback 也走 GitHub Release。
Install-Winsw
# v1.7.2: PyTorch (EasyOCR 主依賴) 需要新版 Visual C++ Redistributable，
# 必須在 Setup-Python (uv sync) 之前裝好，不然 uv 雖會把 torch wheel 下載
# 安裝，但執行時 c10.dll 會 fail to load。
Ensure-VCRedist
Setup-Python
Prepare-Data
Install-Service
Install-Cli
Health-Check

Write-Host ""
Ok "Install complete!"
Write-Host ""
Write-Host "  Web UI:    http://127.0.0.1:8765/"
Write-Host "  Status:    jtdt status"
Write-Host "  Logs:      jtdt logs -f"
Write-Host "  Update:    jtdt update     (run PowerShell as Administrator)"
Write-Host "  Uninstall: jtdt uninstall  (--purge to also remove user data)"
Write-Host ""

# Auto-open browser to UI
try {
    Start-Process 'http://127.0.0.1:8765/'
    Ok "Browser opened automatically"
} catch {
    Warn "Could not open browser automatically. Visit: http://127.0.0.1:8765/"
}

# Keep window open
Write-Host ""
Write-Host "==================================================" -ForegroundColor Cyan
Write-Host "  Press Enter to close this window"                  -ForegroundColor Cyan
Write-Host "==================================================" -ForegroundColor Cyan
try { Read-Host | Out-Null } catch { Start-Sleep -Seconds 30 }
Write-Host ""
