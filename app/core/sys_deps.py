"""System dependency inventory for the admin status page.

Each entry describes ONE external (non-Python-pkg) dependency the app uses,
its current presence + version on this machine, why it matters, and how to
install it on each platform.

Add new entries here when introducing any new system dependency. The
``jtdt update`` flow's ``_print_system_deps_summary`` and the admin
``/admin/sys-deps`` page both render from this single source of truth.
"""
from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
from pathlib import Path
from typing import Optional


def _is_linux() -> bool:
    return platform.system() == "Linux"


def _is_macos() -> bool:
    return platform.system() == "Darwin"


def _is_windows() -> bool:
    return platform.system() == "Windows"


def _platform_key() -> str:
    if _is_linux():
        return "linux"
    if _is_macos():
        return "macos"
    if _is_windows():
        return "windows"
    return "unknown"


def _run_capture(args: list[str], timeout: float = 5.0) -> tuple[int, str, str]:
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or ""), (p.stderr or "")
    except Exception:
        return -1, "", ""


# ---- per-dep probes ---------------------------------------------------------

def _find_tesseract_binary() -> str:
    """Find tesseract executable. Tries PATH first, then standard install
    locations on Windows / macOS — handles the very common case where the
    user has installed Tesseract but not added it to PATH (GitHub issue #4).
    Returns absolute path or empty string."""
    binary = shutil.which("tesseract")
    if binary:
        return binary
    # Common Windows install locations (UB-Mannheim installer + winget)
    if _is_windows():
        candidates = [
            r"C:\Program Files\Tesseract-OCR\tesseract.exe",
            r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\Programs\Tesseract-OCR\tesseract.exe"),
            os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages\UB-Mannheim.TesseractOCR_Microsoft.Winget.Source_8wekyb3d8bbwe\tesseract.exe"),
        ]
    elif _is_macos():
        candidates = [
            "/opt/homebrew/bin/tesseract",
            "/usr/local/bin/tesseract",
            "/opt/local/bin/tesseract",  # MacPorts
        ]
    else:  # Linux
        candidates = [
            "/usr/bin/tesseract",
            "/usr/local/bin/tesseract",
        ]
    for c in candidates:
        if c and os.path.isfile(c) and os.access(c, os.X_OK if not _is_windows() else os.R_OK):
            return c
    return ""


def configure_pytesseract() -> str:
    """Set pytesseract.tesseract_cmd to the resolved binary path so OCR
    works even when the user hasn't added Tesseract to PATH. Idempotent;
    safe to call repeatedly. Returns the path used (or empty if none)."""
    path = _find_tesseract_binary()
    if not path:
        return ""
    try:
        import pytesseract
        pytesseract.pytesseract.tesseract_cmd = path
    except Exception:
        pass
    return path


#: PyTorch（EasyOCR 的底層）要的 Visual C++ 執行階段最低版本。
VC_RUNTIME_MIN = (14, 40)
_VC_RUNTIME_FILES = ("msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll")


def vc_runtime_file_version() -> Optional[tuple]:
    """Windows：System32 裡**實際的** VC++ 執行階段版本（三個檔案裡最舊的那個）。

    **不可以只看登錄檔。** OxOffice 11.0.5 的 MSI 內含 14.29 的執行階段，安裝模式是
    `REINSTALLMODE=dmus`（版本「不同」就覆蓋，連舊版也蓋上去）—— 裝完之後 System32 的
    檔案變成 14.29，登錄檔卻還寫著 14.44。PyTorch 的 `c10.dll` 初始化失敗（WinError 1114），
    EasyOCR 整個不能用、OCR 一律退回 Tesseract（Win10 實機踩到）。
    已經在跑的服務不受影響（DLL 早就載入了），**下一次重啟才壞** —— 所以很難聯想到安裝 Office。

    非 Windows 回 ``None``；缺檔或讀不到回 ``(0,)``。
    """
    if os.name != "nt":
        return None
    from .office_convert import _win_product_version
    root = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32"
    worst: Optional[tuple] = None
    for name in _VC_RUNTIME_FILES:
        f = root / name
        v = _win_product_version(str(f)) if f.exists() else ""
        try:
            t = tuple(int(x) for x in v.split(".")) if v else (0,)
        except ValueError:
            t = (0,)
        if worst is None or t < worst:
            worst = t
    return worst or (0,)


def vc_runtime_too_old() -> Optional[str]:
    """System32 的執行階段比 PyTorch 要的舊時回傳人看得懂的版本字串，否則 ``None``。"""
    v = vc_runtime_file_version()
    if v is None or v[:2] >= VC_RUNTIME_MIN:
        return None
    return ".".join(str(x) for x in v) if v != (0,) else "（缺檔）"


def _probe_easyocr() -> dict:
    r = _probe_python_pkg("easyocr", heavy=True)
    old = vc_runtime_too_old() if r.get("installed") else None
    if old:
        r = dict(r, ok=False,
                 extra=(f"系統的 Visual C++ 執行階段是 {old}，PyTorch 需要 14.40 以上"
                        "（常見原因：別的軟體的安裝程式把它換成舊版，例如 OxOffice 11.0.5）。"
                        "OCR 會退回 Tesseract；執行 jtdt update 會自動修復。"))
    return r


_cpu_simd_cache: Optional[dict] = None


def _windows_avx2_present() -> Optional[bool]:
    """Windows best-effort：用 kernel32.IsProcessorFeaturePresent 查 AVX2。
    回 True/False，查不到回 None（視為無法判定）。"""
    try:
        import ctypes
        PF_AVX2_INSTRUCTIONS_AVAILABLE = 40  # winnt.h
        return bool(ctypes.windll.kernel32.IsProcessorFeaturePresent(
            PF_AVX2_INSTRUCTIONS_AVAILABLE))
    except Exception:
        return None


def probe_cpu_simd() -> dict:
    """偵測 x86 CPU 的 SIMD 指令集，給 EasyOCR / PyTorch 相容性檢查用。

    EasyOCR 底層 PyTorch 在缺 AVX2 的 CPU（如 PVE VM 用 `x86-64-v2` CPU model）
    上會執行非法指令（SIGILL）讓整個服務 core dump。**絕不 import torch**（壞 CPU
    上 import 即可能 SIGILL），只讀 CPU flags 判定。

    回 dict：{arch, system, avx, avx2, fma, ok, undetermined, missing, note}
      ok           = EasyOCR 可安全執行（需 AVX2；非 x86 / 無法判定時保守視為 True）
      undetermined = 無法取得 CPU flags（不誤判為壞）
      missing      = 缺少且 EasyOCR 需要的指令集清單（如 ['AVX', 'AVX2', 'FMA']）
    """
    global _cpu_simd_cache
    if _cpu_simd_cache is not None:
        return _cpu_simd_cache
    import platform
    arch = platform.machine().lower()
    system = platform.system()
    res = {"arch": arch, "system": system, "avx": False, "avx2": False,
           "fma": False, "ok": True, "undetermined": False,
           "missing": [], "note": ""}
    # 非 x86（ARM Apple Silicon / ARM 伺服器等）不適用 AVX；torch 走 ARM wheel
    if arch not in ("x86_64", "amd64", "x64", "i386", "i686", "x86"):
        res["note"] = "非 x86 架構（ARM 等），不受 AVX2 限制"
        _cpu_simd_cache = res
        return res
    flags: set = set()
    try:
        if system == "Linux":
            with open("/proc/cpuinfo", "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if line.startswith("flags") or line.startswith("Features"):
                        flags = set(line.split(":", 1)[1].split())
                        break
        elif system == "Darwin":
            import subprocess
            out = subprocess.run(
                ["sysctl", "-n", "machdep.cpu.features",
                 "machdep.cpu.leaf7_features"],
                capture_output=True, text=True, timeout=5).stdout.lower()
            flags = set(out.replace("\n", " ").split())
    except Exception:
        flags = set()

    if flags:
        res["avx"] = "avx" in flags
        res["avx2"] = "avx2" in flags
        res["fma"] = ("fma" in flags) or ("fma3" in flags)
    elif system == "Windows":
        w = _windows_avx2_present()
        if w is None:
            res["undetermined"] = True
        else:
            res["avx2"] = w
            res["avx"] = w   # AVX2 蘊含 AVX；無法單獨查 AVX 就同值
            res["fma"] = w
    else:
        res["undetermined"] = True

    if res["undetermined"]:
        res["ok"] = True   # 測不到不誤判為壞（保守）
        res["note"] = "無法判定 CPU 指令集；若 OCR 會讓服務崩潰，請參考下方指引"
        _cpu_simd_cache = res
        return res

    res["ok"] = bool(res["avx2"])
    if not res["avx2"]:
        miss = []
        if not res["avx"]:
            miss.append("AVX")
        miss.append("AVX2")          # 一定缺（判定門檻）
        if not res["fma"]:
            miss.append("FMA")
        res["missing"] = miss
    _cpu_simd_cache = res
    return res


def _probe_tesseract() -> dict:
    binary = _find_tesseract_binary()
    if not binary:
        return {
            "installed": False,
            "version": "",
            "extra": "",
            "binary": "",
        }
    rc, out, err = _run_capture([binary, "--version"], timeout=3)
    blob = (out or err or "").splitlines()
    version = ""
    if blob:
        first = blob[0].strip()
        # "tesseract 4.1.1" or "tesseract v5.3.0"
        parts = first.split()
        if len(parts) >= 2:
            version = parts[1].lstrip("v")
    rc2, langs_out, _ = _run_capture([binary, "--list-langs"], timeout=3)
    langs = []
    if rc2 == 0:
        for line in (langs_out or "").splitlines()[1:]:
            line = line.strip()
            if line:
                langs.append(line)
    has_chi_tra = "chi_tra" in langs
    has_eng = "eng" in langs
    return {
        "installed": True,
        "version": version,
        "extra": ("缺繁中訓練檔 chi_tra" if not has_chi_tra
                  else ("缺英文訓練檔 eng" if not has_eng
                        else "完整可用")),
        "binary": binary,
        "ok": has_chi_tra and has_eng,
        "langs": langs,
    }


def _probe_office() -> dict:
    candidates = []
    if _is_linux():
        candidates = [
            "/opt/oxoffice/program/soffice",
            "/usr/bin/soffice",
            "/usr/bin/libreoffice",
        ]
    elif _is_macos():
        candidates = [
            "/Applications/OxOffice.app/Contents/MacOS/soffice",
            "/Applications/LibreOffice.app/Contents/MacOS/soffice",
        ]
    elif _is_windows():
        prog = os.environ.get("ProgramFiles", r"C:\Program Files")
        prog86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        candidates = [
            rf"{prog}\OxOffice\program\soffice.exe",
            rf"{prog}\LibreOffice\program\soffice.exe",
            rf"{prog86}\LibreOffice\program\soffice.exe",
        ]
    binary = next((c for c in candidates if Path(c).exists()), "")
    if not binary:
        binary = shutil.which("soffice") or shutil.which("libreoffice") or ""
    if not binary:
        return {"installed": False, "version": "", "extra": "", "binary": "", "ok": False}
    flavor = "OxOffice" if "oxoffice" in binary.lower() or "OxOffice" in binary else "LibreOffice"
    # 走 office_convert.soffice_version：Windows 上**不可以**執行
    # `soffice --version`（服務身分下不會結束，每開一次這頁就留下 soffice.bin）。
    # 建置雜湊也在那裡去掉了（"OxOffice 11.0.4.1 855623c6…" → "OxOffice 11.0.4.1"）。
    from .office_convert import soffice_version
    version = soffice_version(binary, timeout=5)
    # Impress 模組是「PDF 轉簡報」的必要條件，而且**缺它時的錯誤訊息極度誤導**：
    # soffice 只會回一句 "source file could not be loaded"，連正常的 .odp 都載不進來，
    # 看起來像我們產出的檔案壞掉（開發時在這上面卡了很久）→ 在相依檢查明確列出。
    has_impress = _office_has_impress(binary)
    extra = f"類型：{flavor}"
    extra_i18n, extra_args = "類型：{0}", [flavor]
    if not has_impress:
        extra += "；「缺 Impress 模組」（PDF 轉簡報不可用，請安裝 " + (
            "oxoffice-impress" if flavor == "OxOffice" else "libreoffice-impress") + "）"
    return {
        "installed": True,
        "version": version,
        "extra": extra,
        # 有 Impress 時 extra 只有「類型：X」這一段，可以整段翻；缺 Impress 時
        # 後面接了一長串安裝說明，那一段另外有自己的鍵，這裡就不給 i18n 版。
        "extra_i18n": extra_i18n if has_impress else "",
        "extra_args": extra_args,
        "binary": binary,
        "ok": True,
        "flavor": flavor,
        "impress": has_impress,
    }


def _office_has_impress(binary: str) -> bool:
    """office 套件是否含 Impress 模組（純檔案系統判定，不啟動 soffice）。"""
    try:
        prog = Path(binary).resolve().parent
    except Exception:  # noqa: BLE001
        return False
    # Impress 的實作在 libsdlo（Linux/macOS）/ sdlo.dll（Windows）；
    # 另有 simpress 相關資源檔。任一存在即視為已安裝。
    for pat in ("libsdlo.so", "libsdlo.dylib", "sdlo.dll", "sdlo.so"):
        if (prog / pat).exists():
            return True
    for base in (prog, prog.parent):
        try:
            if any(base.rglob("libsdlo.*")) or any(base.rglob("sdlo.dll")):
                return True
        except OSError:
            continue
    return False


def _probe_python_pkg(import_name: str, heavy: bool = False, dist_name: str = "") -> dict:
    """探 Python package 是否已裝。

    heavy=True：絕不 __import__（如 easyocr → 觸發 PyTorch 載入 ~700MB ~5-15 sec
    讓 admin /sys-deps 整段卡到 fetch timeout，issue #17 客戶踩到）。改用
    importlib.util.find_spec 純檔案系統判定，再用 importlib.metadata.version
    讀 distribution metadata 取版本（不執行 module）。

    dist_name：當 import name 跟 distribution name 不同時指定（如 PIL → Pillow）。
    """
    if heavy:
        import importlib.util as _iu
        try:
            spec = _iu.find_spec(import_name)
            if spec is None:
                return {"installed": False, "version": "", "extra": "未安裝", "ok": False}
            version = ""
            try:
                from importlib.metadata import version as _meta_version, PackageNotFoundError
                try:
                    version = _meta_version(dist_name or import_name)
                except PackageNotFoundError:
                    version = ""
            except Exception:
                pass
            return {"installed": True, "version": str(version), "extra": "", "ok": True}
        except Exception as e:
            return {"installed": False, "version": "", "extra": str(e), "ok": False}
    try:
        mod = __import__(import_name)
        version = getattr(mod, "__version__", "")
        if not version:
            # 有些套件（python3-saml / PyJWT / odfpy 等）模組沒有 __version__，
            # 改從 distribution metadata 取版本。
            try:
                from importlib.metadata import version as _meta_version, PackageNotFoundError
                try:
                    version = _meta_version(dist_name or import_name.split(".")[0])
                except PackageNotFoundError:
                    version = ""
            except Exception:
                version = ""
        return {"installed": True, "version": str(version), "extra": "", "ok": True}
    except Exception as e:
        return {"installed": False, "version": "", "extra": str(e), "ok": False}


def _probe_office_editor() -> dict:
    """辦公文件編輯器的網頁 Office 伺服器（選用）：沒設定＝沒裝；有設定就逐台讀 discovery，回幾台連得上。"""
    from . import office_editor as oe
    st = oe.get()
    servers = [x for x in st["servers"] if x.get("enabled", True)]
    if not st["enabled"] or not servers:
        return {"installed": False, "ok": False, "version": "",
                "extra": "選用：設定 → 辦公文件編輯器設定", "extra_i18n": "選用：設定 → 辦公文件編輯器設定"}
    marks, ok = [], 0
    for srv in servers:
        try:
            oe.fetch_discovery(srv)
            caps = oe.capabilities(srv)
            oe.mark_health(srv["id"], True)
            ok += 1
            prod = f"{caps.get('productName', '')} {caps.get('productVersion', '')}".strip()
            marks.append(f"✓ {srv['name']}" + (f"：{prod}" if prod else ""))
        except Exception:                           # noqa: BLE001 —— 連不上只是這台的狀態，不可以讓整頁的檢查失敗
            oe.mark_health(srv["id"], False)
            marks.append(f"✗ {srv['name']}")
    return {"installed": True, "ok": ok > 0, "version": f"{ok} / {len(servers)}",
            "version_i18n": "{0} 台中 {1} 台連得上", "version_args": [len(servers), ok],
            "extra": "；".join(marks), "extra_lines": marks}


def _probe_upload_av() -> dict:
    """上傳檔案檢查的病毒碼掃描（選用，v1.17.77）：沒啟用＝沒裝；啟用時看 ClamAV / Defender 連不連得上。"""
    from . import upload_scan as us
    if not us.get()["av"]["enabled"]:
        return {"installed": False, "ok": False, "version": "",
                "extra": "選用：設定 → 上傳檔案檢查", "extra_i18n": "選用：設定 → 上傳檔案檢查"}
    a = us.status()["av"]
    name = {"defender": "Microsoft Defender", "amsi": "AMSI"}.get(a["engine"], "ClamAV")
    return {"installed": True, "ok": bool(a["available"]), "version": name, "extra": str(a.get("detail") or "")[:200]}


def _probe_upload_rules() -> dict:
    """上傳檔案檢查的文件規則（YARA-X，選用、預設不裝，v1.17.77）。"""
    from . import upload_scan as us
    if not us.rules_installed():
        return {"installed": False, "ok": False, "version": "",
                "extra": "選用：sudo jtdt rules install", "extra_i18n": "選用：sudo jtdt rules install"}
    on = bool(us.get()["rules"]["enabled"])
    return {"installed": True, "ok": True, "version": us.rules_version(),
            "extra": "已啟用" if on else "已安裝、未啟用", "extra_i18n": "已啟用" if on else "已安裝、未啟用"}


def _probe_sandbox() -> dict:
    """處理程序隔離（bubblewrap，v1.17.79）：Linux 實際跑一次看能不能用。"""
    import sys as _sys
    if not _sys.platform.startswith("linux"):
        return {"installed": False, "ok": False, "version": "",
                "extra": "只有 Linux 使用", "extra_i18n": "只有 Linux 使用"}
    from . import sandbox
    st = sandbox.status(force=True)
    if st["active"]:
        return {"installed": True, "ok": True, "version": st["version"],
                "extra": "使用中", "extra_i18n": "使用中"}
    return {"installed": st["installed"], "ok": False, "version": st["version"],
            "extra": st["reason"][:300]}


def _probe_pdfjs_vendor() -> dict:
    """Check static/vendor/pdfjs/ has the files we need for the embedded viewer.

    The vendor blob is part of the git repo, so the only failure modes are
    accidental deletion or someone shrinking it in a future cleanup.
    """
    from pathlib import Path
    try:
        from .config import settings  # type: ignore
        root = Path(settings.base_dir if hasattr(settings, "base_dir") else ".")
    except Exception:
        # Fallback — sys_deps is called pre-config in some CLI paths
        root = Path(__file__).resolve().parent.parent.parent
    base = root / "static" / "vendor" / "pdfjs"
    required = [
        base / "build" / "pdf.mjs",
        base / "build" / "pdf.worker.mjs",
        base / "web" / "viewer.html",
        base / "web" / "viewer.mjs",
    ]
    optional_cjk = base / "web" / "cmaps"
    optional_fonts = base / "web" / "standard_fonts"
    missing = [p.name for p in required if not p.exists()]
    if missing:
        return {"installed": False, "version": "", "ok": False,
                "extra": "缺檔：" + ", ".join(missing)}
    # Try to read version hint from pdf.mjs banner (PDF.js writes "// pdf.js v5.x.x")
    version = ""
    try:
        # PDF.js writes its version into pdf.mjs as `const version = "X.Y.Z"`.
        # The assignment can be deep in the bundle (~line 23k for 5.x), so read
        # whole file. Only invoked on admin/sys-deps view — not hot path.
        head = (base / "build" / "pdf.mjs").read_text(encoding="utf-8", errors="ignore")
        import re as _re
        m = _re.search(r"const\s+version\s*=\s*['\"](\d+\.\d+\.\d+)['\"]", head)
        if m:
            version = m.group(1)
    except Exception:
        pass
    extras = []
    if optional_cjk.exists() and any(optional_cjk.iterdir()):
        extras.append("CJK cmaps OK")
    else:
        extras.append("缺 cmaps（中文 PDF 顯示異常）")
    if optional_fonts.exists() and any(optional_fonts.iterdir()):
        extras.append("標準字型 OK")
    else:
        extras.append("缺 standard_fonts")
    return {"installed": True, "version": version, "ok": True,
            "extra": "；".join(extras)}


# OxOffice / LibreOffice oosplash + cairo + GTK 啟動時 dlopen 的全套 lib。
# 每加一個都是因為某客戶踩到「.so.X: cannot open shared object file」死掉。
# 一次裝齊比客戶踩一個補一個好 — Debian / Ubuntu minimal / server 鏡像
# 經常少裝這些（apt 預設 --no-install-recommends 又會省掉更多）。
# 順序按「漏裝最常見」由上往下排。
_OXOFFICE_X11_LIBS = [
    # (soname, apt-pkg)
    # 核心 X11 client lib — oosplash 必呼叫
    ("libXinerama.so.1", "libxinerama1"),
    ("libXrandr.so.2", "libxrandr2"),
    ("libXcursor.so.1", "libxcursor1"),
    ("libXi.so.6", "libxi6"),
    ("libXtst.so.6", "libxtst6"),
    ("libSM.so.6", "libsm6"),
    ("libXext.so.6", "libxext6"),
    ("libXrender.so.1", "libxrender1"),
    # X11 extensions — OxOffice 11+ 新依賴（客戶 v1.4.39 踩到 libX11-xcb）
    ("libX11-xcb.so.1", "libx11-xcb1"),
    ("libXcomposite.so.1", "libxcomposite1"),
    ("libXdamage.so.1", "libxdamage1"),
    ("libXfixes.so.3", "libxfixes3"),
    # Keyboard input — OxOffice 11 起改用 xkbcommon
    ("libxkbcommon.so.0", "libxkbcommon0"),
    # 系統服務（cups 列印對話、dbus IPC）
    ("libdbus-1.so.3", "libdbus-1-3"),
    ("libcups.so.2", "libcups2"),
    # 字型/圖形（多半已在系統，但 minimal 鏡像有時也缺）
    ("libfontconfig.so.1", "libfontconfig1"),
    ("libfreetype.so.6", "libfreetype6"),
    ("libcairo.so.2", "libcairo2"),
    ("libpango-1.0.so.0", "libpango-1.0-0"),
    ("libpangocairo-1.0.so.0", "libpangocairo-1.0-0"),
    ("libgdk_pixbuf-2.0.so.0", "libgdk-pixbuf-2.0-0"),
    # NSS — OxOffice 加密元件 / 數位簽章用
    ("libnss3.so", "libnss3"),
]


def _probe_oxoffice_x11_libs() -> dict:
    """OxOffice / LibreOffice oosplash dlopens these X11 libs at startup even
    in headless mode. Debian/Ubuntu minimal doesn't preinstall them; missing
    libs cause office-to-pdf / pdf-to-image / doc-diff to die with
    `libXinerama.so.1: cannot open shared object file: No such file or
    directory`."""
    if not _is_linux():
        return {"installed": True, "version": "n/a (Linux only)", "extra": "",
                "ok": True, "binary": ""}
    search_paths = [
        Path("/usr/lib/x86_64-linux-gnu"),
        Path("/usr/lib/aarch64-linux-gnu"),
        Path("/usr/lib64"),
        Path("/usr/lib"),
        Path("/lib/x86_64-linux-gnu"),
        Path("/lib/aarch64-linux-gnu"),
    ]
    rc, ldconfig_out, _ = _run_capture(["ldconfig", "-p"], timeout=3)
    ldconfig_index = ldconfig_out if rc == 0 else ""
    missing: list[tuple[str, str]] = []
    for soname, pkg in _OXOFFICE_X11_LIBS:
        found = any((sp / soname).exists() for sp in search_paths)
        if not found and ldconfig_index:
            found = soname in ldconfig_index
        if not found:
            missing.append((soname, pkg))
    if missing:
        return {
            "installed": False,
            "version": f"missing {len(missing)}/{len(_OXOFFICE_X11_LIBS)}",
            "extra": "缺：" + ", ".join(p for _, p in missing),
            "ok": False,
            "missing_pkgs": [p for _, p in missing],
            "binary": "",
        }
    return {
        "installed": True,
        # 帶數字的句子沒辦法直接當翻譯的鍵。留一份組好的中文給既有 API，
        # 另外附上**鍵 + 參數**，前端才有辦法 `tr(鍵).replace("{0}", 參數)`。
        "version": f"完整（{len(_OXOFFICE_X11_LIBS)} 個）",
        "version_i18n": "完整（{0} 個）",
        "version_args": [str(len(_OXOFFICE_X11_LIBS))],
        "extra": "",
        "ok": True,
        "binary": "",
    }


def _find_java_binary() -> str:
    """跨平台找 java executable。先 PATH，再標準安裝位置。
    Windows winget 裝 Eclipse Temurin / Microsoft OpenJDK / Oracle JDK 後
    PATH 可能要重啟 process 才生效（issue #17 同模式：Java 已裝但 service
    process 用舊 env，shutil.which 找不到）。fallback 直接掃常見位置。"""
    binary = shutil.which("java")
    if binary:
        return binary
    if _is_windows():
        import glob as _glob
        prog = os.environ.get("ProgramFiles", r"C:\Program Files")
        prog86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        # Eclipse Temurin (winget EclipseAdoptium.Temurin.*) 預設位置：
        #   C:\Program Files\Eclipse Adoptium\jdk-21.0.11.10-hotspot\bin\java.exe
        #   C:\Program Files\Eclipse Adoptium\jre-21.0.11.10-hotspot\bin\java.exe
        # 各家發行版命名都不同，用 glob 處理版本號 wildcard。
        patterns = [
            rf"{prog}\Eclipse Adoptium\*\bin\java.exe",
            rf"{prog}\Microsoft\jdk-*\bin\java.exe",
            rf"{prog}\Java\*\bin\java.exe",
            rf"{prog}\Zulu\zulu-*\bin\java.exe",
            rf"{prog}\AdoptOpenJDK\*\bin\java.exe",
            rf"{prog}\BellSoft\LibericaJDK-*\bin\java.exe",
            rf"{prog}\Amazon Corretto\*\bin\java.exe",
            rf"{prog86}\Java\*\bin\java.exe",
        ]
        for pat in patterns:
            matches = _glob.glob(pat)
            if matches:
                # 多個版本就挑路徑字串最新（lexicographic 通常 = 最新版）
                return sorted(matches, reverse=True)[0]
    elif _is_macos():
        # macOS 用 /usr/libexec/java_home 處理多版本，但這需要 java 已被
        # /usr/bin/java shim 識別。直接掃 JavaVirtualMachines。
        candidates = [
            "/usr/bin/java",
            "/Library/Internet Plug-Ins/JavaAppletPlugin.plugin/Contents/Home/bin/java",
        ]
        import glob as _glob
        candidates += sorted(
            _glob.glob("/Library/Java/JavaVirtualMachines/*/Contents/Home/bin/java"),
            reverse=True,
        )
        for c in candidates:
            if os.path.exists(c):
                return c
    elif _is_linux():
        for c in ["/usr/bin/java", "/usr/lib/jvm/default-java/bin/java"]:
            if os.path.exists(c):
                return c
    return ""


def _probe_java_runtime() -> dict:
    """Detect a Java Runtime — needed by OxOffice/LibreOffice for some
    legacy doc/odf operations. Tries `java -version` (writes to stderr)
    and parses the version line."""
    java_bin = _find_java_binary()
    if not java_bin:
        return {
            "installed": False, "version": "", "extra": "找不到 java 執行檔",
            "ok": False, "binary": "",
        }
    try:
        proc = subprocess.run(
            [java_bin, "-version"],
            capture_output=True, text=True, timeout=5,
        )
        # `java -version` writes to STDERR, e.g. `openjdk version "17.0.10" ...`
        out = (proc.stderr or proc.stdout or "").strip().splitlines()
        first = out[0] if out else ""
        m = re.search(r'version\s+"([^"]+)"', first)
        ver = m.group(1) if m else first
        return {
            "installed": True, "version": ver, "extra": "",
            "ok": True, "binary": java_bin,
        }
    except Exception as e:
        return {
            "installed": False, "version": "", "extra": f"java -version 失敗: {e}",
            "ok": False, "binary": java_bin,
        }


def _probe_zbar() -> dict:
    """zbar shared lib — pyzbar (einvoice-scan QR code 解析) 的 native 依賴。
    Windows pyzbar wheel 內建 DLL → 永遠視為已裝。
    macOS 直接看 brew 安裝路徑（避免 sudo / root context import 誤判）。
    Linux 透過 import pyzbar.pyzbar 偵測（ctypes load 失敗會 raise）。"""
    if _is_windows():
        return {
            "installed": True, "version": "(bundled in pyzbar wheel)",
            "extra": "", "ok": True, "binary": "",
        }
    if _is_macos():
        import os as _os
        for p in (
            "/opt/homebrew/lib/libzbar.dylib",
            "/opt/homebrew/lib/libzbar.0.dylib",
            "/usr/local/lib/libzbar.dylib",
            "/usr/local/lib/libzbar.0.dylib",
        ):
            if _os.path.exists(p):
                return {
                    "installed": True, "version": "available",
                    "extra": f"libzbar @ {p}", "ok": True, "binary": p,
                }
        return {
            "installed": False, "version": "",
            "extra": "未在 /opt/homebrew/lib 或 /usr/local/lib 找到 libzbar.dylib（請 brew install zbar）",
            "ok": False, "binary": "",
        }
    try:
        import importlib
        importlib.import_module("pyzbar.pyzbar")
        return {
            "installed": True, "version": "available",
            "extra": "", "ok": True, "binary": "",
        }
    except Exception as e:
        return {
            "installed": False, "version": "",
            "extra": f"pyzbar import failed: {e}", "ok": False, "binary": "",
        }


def _probe_cjk_fonts() -> dict:
    """Look for at least one CJK font file in standard locations."""
    candidates = []
    if _is_linux():
        candidates = [
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc",
        ]
    elif _is_macos():
        candidates = [
            "/System/Library/Fonts/PingFang.ttc",
            "/System/Library/Fonts/STHeiti Medium.ttc",
            "/Library/Fonts/Songti.ttc",
        ]
    elif _is_windows():
        candidates = [
            r"C:\Windows\Fonts\msjh.ttc",  # Microsoft JhengHei
            r"C:\Windows\Fonts\mingliu.ttc",
            r"C:\Windows\Fonts\msyh.ttc",
        ]
    found = [c for c in candidates if Path(c).exists()]
    return {
        "installed": bool(found),
        "version": (f"{len(found)} 個 CJK 字型檔" if found else ""),
        "version_i18n": "{0} 個 CJK 字型檔" if found else "",
        "version_args": [str(len(found))],
        "extra": "" if found else "建議安裝 Noto CJK 或系統內建 CJK 字型",
        "binary": found[0] if found else "",
        "ok": bool(found),
    }


# ---- registry ---------------------------------------------------------------

# Each entry is the single source of truth used by both the admin page and
# `jtdt update` summary. To add a new dep, append here AND add the
# install-time logic in install.sh / install.ps1 / cli._ensure_*.
_DEPS = [
    {
        "key": "tesseract",
        "label": "Tesseract OCR",
        "category": "OCR",
        "impact": "pdf-editor 在原 PDF 字型缺/壞 ToUnicode CMap 時，自動 OCR 辨識既有文字。沒裝就退到「請手動重打」。",
        "impact_en": "pdf-editor uses OCR to recover text when the original PDF font has missing/broken ToUnicode CMap. Without tesseract, falls back to manual retype.",
        "soft": True,
        "probe": _probe_tesseract,
        "install_cmd": {
            "linux": "sudo apt install tesseract-ocr tesseract-ocr-chi-tra tesseract-ocr-eng",
            "macos": "brew install tesseract tesseract-lang",
            "windows": "winget install UB-Mannheim.TesseractOCR  (or download https://github.com/UB-Mannheim/tesseract/wiki)",
        },
    },
    {
        "key": "office",
        "label": "Office engine (OxOffice / LibreOffice)",
        "category": "文書轉檔",
        "impact": "office-to-pdf、pdf-to-office、合併等需要 Office 解析 docx/xlsx/odt 的工具。",
        "impact_en": "Required by office-to-pdf, pdf-to-office, and any tool that needs to parse docx/xlsx/odt.",
        "soft": False,
        "probe": _probe_office,
        "install_cmd": {
            "linux": "sudo apt install libreoffice fonts-noto-cjk  (recommended: install OxOffice from https://github.com/OSSII/OxOffice/releases)",
            "macos": "brew install --cask libreoffice  (recommended: OxOffice)",
            "windows": "winget install TheDocumentFoundation.LibreOffice  (recommended: OxOffice)",
        },
    },
    {
        "key": "oxoffice-x11-libs",
        "label": "OxOffice / LibreOffice X11 函式庫",
        "category": "文書轉檔",
        "impact": "OxOffice 與 LibreOffice 的 oosplash 啟動時會 dlopen libXinerama / libXrandr / libXcursor 等 X11 client lib（即使 --headless 模式也一樣）。Debian / Ubuntu 的 minimal / server 安裝沒有這些 lib，缺的話 office-to-pdf、pdf-to-image、文件差異比對等需轉檔的工具會失敗，錯誤訊息類似「libXinerama.so.1: cannot open shared object file: No such file or directory」。",
        "impact_en": "OxOffice and LibreOffice oosplash dlopens X11 client libs (libXinerama / libXrandr / libXcursor / ...) at startup even in --headless mode. Debian/Ubuntu minimal/server installs lack these libs; missing => office-to-pdf, pdf-to-image, doc-diff fail with 'libXinerama.so.1: cannot open shared object file: No such file or directory'.",
        "soft": False,
        "probe": _probe_oxoffice_x11_libs,
        "install_cmd": {
            "linux": "sudo apt install libxinerama1 libxrandr2 libxcursor1 libxi6 libxtst6 libsm6 libxext6 libxrender1 libx11-xcb1 libxcomposite1 libxdamage1 libxfixes3 libxkbcommon0 libdbus-1-3 libcups2 libfontconfig1 libfreetype6 libcairo2 libpango-1.0-0 libpangocairo-1.0-0 libgdk-pixbuf-2.0-0 libnss3",
            "macos": "n/a (macOS uses Aqua, not X11)",
            "windows": "n/a (Windows uses GDI, not X11)",
        },
    },
    {
        "key": "java-runtime",
        "label": "Java Runtime (OxOffice / LibreOffice 部分匯入需要)",
        "category": "文書轉檔",
        "impact": "OxOffice / LibreOffice 在處理含 macro 的舊 .doc / .xls 或部分 ODF 公式時會呼叫 javaldx 確認 JRE 路徑；找不到 JRE 會直接 abort，office-to-pdf 報「javaldx: Could not find a Java Runtime Environment!」。Debian/Ubuntu minimal 沒預裝 Java。",
        "impact_en": "OxOffice/LibreOffice calls javaldx for legacy .doc/.xls macros and some ODF formulas; missing JRE aborts conversion with 'javaldx: Could not find a Java Runtime Environment!'.",
        "soft": False,
        "probe": lambda: _probe_java_runtime(),
        "install_cmd": {
            "linux": "sudo apt install default-jre-headless",
            "macos": "brew install temurin   (or system Java already present)",
            "windows": "winget install EclipseAdoptium.Temurin.21.JRE",
        },
    },
    {
        "key": "cjk-fonts",
        "label": "CJK fonts",
        "category": "字型",
        "impact": "PDF 文字插入、浮水印、用印需要正確中文 glyph 渲染。沒有 CJK 字型則中文顯示成空白方框 (缺字)。",
        "impact_en": "Needed to render Chinese glyphs in PDF text, watermark, stamp output. Without CJK fonts, Chinese shows as tofu boxes.",
        "soft": True,
        "probe": _probe_cjk_fonts,
        "install_cmd": {
            "linux": "sudo apt install fonts-noto-cjk",
            "macos": "Built-in PingFang on macOS; usually no install needed",
            "windows": "Built-in Microsoft JhengHei on Windows; usually no install needed",
        },
    },
    {
        "key": "opencv-python-headless",
        "label": "OpenCV (影像處理)",
        "category": "文書處理",
        "impact": "「掃描修正」的核心（去除不勻底色、裁出紙張、估歪斜角、"
                  "透視校正）。headless 版沒有 GUI 相依，伺服器上裝得起來。"
                  "缺了它，那支工具會在啟動時被安靜跳過（日誌只留一行錯誤，"
                  "服務照常起來）—— 使用者只會發現工具不見了。"
                  "OCR 引擎（EasyOCR）也會用到它。",
        "impact_en": "The core of Document straightening (evening out the "
                     "background, cropping the sheet, estimating skew, "
                     "perspective correction). The headless build has no GUI "
                     "dependencies. Without it that tool is skipped at "
                     "start-up with only a log line, so it simply disappears "
                     "from the tool list. The OCR engine uses it too.",
        "soft": False,
        "probe": lambda: _probe_python_pkg("cv2",
                                           dist_name="opencv-python-headless"),
        "install_cmd": {
            "linux": "uv sync（或 sudo jtdt update；有預編 wheel，不需編譯）",
            "macos": "uv sync",
            "windows": "jtdt update（以系統管理員身分開啟 PowerShell）",
        },
    },
    {
        "key": "defusedxml",
        "label": "defusedxml (XML 剖析防護)",
        "category": "文書處理",
        "impact": "剖析使用者上傳的 XML（辦公文件、送件檢核、文件翻譯、"
                  "逐句翻譯）。標準函式庫的剖析器會展開實體，一份很小的檔案"
                  "就能吃光記憶體。缺了它，那幾支工具會在啟動時被安靜跳過"
                  "（日誌只留一行錯誤，服務照常起來）—— 使用者只會發現"
                  "工具不見了。",
        "impact_en": "Parses user-supplied XML (office documents, submission "
                     "checks, document and sentence translation). Without it "
                     "those tools are skipped at start-up with only a log "
                     "line, so they simply disappear from the tool list.",
        "soft": False,
        "probe": lambda: _probe_python_pkg("defusedxml", dist_name="defusedxml"),
        "install_cmd": {
            "linux": "uv sync（或 sudo jtdt update；純 Python 套件，不需編譯）",
            "macos": "uv sync",
            "windows": "jtdt update（以系統管理員身分開啟 PowerShell）",
        },
    },
    {
        "key": "pysmb",
        "label": "pysmb (SMB 用戶端)",
        "category": "事務機",
        "impact": "事務機掃描取件的 SMB 取件（Canon Advanced Box、Konica Minolta 公用信箱、"
                  "SHARP NAS，實驗功能）：列出設備上的分享資料夾、列目錄、讀檔。缺了它只有"
                  "SMB 取件不能用，工具本身、掃描與 WebDAV 取件照常。",
        "impact_en": "SMB retrieval in MFP Scan & Fetch (Canon Advanced Box, Konica Minolta "
                     "public boxes, SHARP NAS; experimental): lists the device's shared folders, "
                     "folders and files and reads files. Without it only SMB retrieval is "
                     "unavailable; the tool, scanning and WebDAV retrieval still work.",
        "soft": True,
        "probe": lambda: _probe_python_pkg("smb", dist_name="pysmb"),
        "install_cmd": {
            "linux": "uv sync（或 sudo jtdt update；純 Python 套件，不需編譯）",
            "macos": "uv sync",
            "windows": "jtdt update（以系統管理員身分開啟 PowerShell）",
        },
    },
    {
        "key": "dnspython",
        "label": "dnspython (MX 查詢)",
        "category": "網路",
        "impact": "通知信的「直接投遞」寄送方式要查收件網域的 MX 紀錄 —— "
                  "標準函式庫沒有 MX 查詢。缺了它，通知設定裡選「直接投遞」"
                  "會送不出去；另外兩種寄送方式（外部 SMTP 帳號、內部轉送主機 "
                  "relay）不受影響。",
        "impact_en": "Looks up MX records for the notification e-mail 'direct "
                     "delivery' mode. Without it, direct delivery fails; the "
                     "SMTP-account and internal-relay modes are unaffected.",
        "soft": True,
        "probe": lambda: _probe_python_pkg("dns.resolver", dist_name="dnspython"),
        "install_cmd": {
            "linux": "uv sync（或 sudo jtdt update；純 Python 套件，不需編譯）",
            "macos": "uv sync",
            "windows": "jtdt update（以系統管理員身分開啟 PowerShell）",
        },
    },
    {
        "key": "pypinyin",
        "label": "pypinyin (中文讀音比對)",
        "category": "文書處理",
        "impact": "會議摘要「依會議背景修正逐字稿的專有名詞」用它比對中文的讀音（王曉明 / 王小明這種同音不同字）。缺了它，中文那一半只剩「一模一樣才算」，同音的錯字不會被建議 —— 而且畫面上看不出來；英文的比對與其他功能不受影響。",
        "impact_en": "Compares Chinese pronunciations for the meeting summary's \"fix proper nouns in the transcript from the meeting background\" (same-sounding characters). Without it, Chinese names written with a same-sounding character are not suggested, and nothing on screen says so; English matching and everything else are unaffected.",
        "soft": True,
        "probe": lambda: _probe_python_pkg("pypinyin", dist_name="pypinyin"),
        "install_cmd": {
            "linux": "uv sync（或 sudo jtdt update；純 Python 套件，不需編譯）",
            "macos": "uv sync",
            "windows": "jtdt update（以系統管理員身分開啟 PowerShell）",
        },
    },
    {
        "key": "pillow-heif",
        "label": "pillow-heif (HEIC / HEIF)",
        "category": "影像",
        "impact": "iPhone 拍的 HEIC / HEIF 照片解碼。「Pillow 本身不認這個格式」—— "
                  "缺了它，「圖片轉 PDF」放行 .heic 但解碼時才失敗（GitHub issue #49）。"
                  "其他圖片格式不受影響。",
        "impact_en": "Decodes HEIC/HEIF (iPhone photos). Pillow cannot read them on its "
                     "own; without this, image-to-PDF accepts .heic but fails to decode.",
        "soft": True,
        "probe": lambda: _probe_python_pkg("pillow_heif", dist_name="pillow-heif"),
        "install_cmd": {
            "linux": "uv sync（或 sudo jtdt update；有現成 wheel，不需編譯）",
            "macos": "uv sync",
            "windows": "jtdt update（以系統管理員身分開啟 PowerShell）",
        },
    },
    {
        "key": "pythainlp",
        "label": "PyThaiNLP（泰文斷詞）",
        "category": "文書處理",
        "impact": "泰文詞與詞之間不用空格：浮水印自動換行、文字章、表單填寫等 PDF 輸出裡的泰文要靠它依詞換行。"
                  "缺了會退回以字元群換行（不會把聲調拆開，但可能從詞中間斷開）。其他語言不受影響。",
        "impact_en": "Thai word segmentation: Thai has no spaces between words, so Thai text in PDF output "
                     "(watermark wrapping, text stamps, form filling) is wrapped at word boundaries with it. "
                     "Without it, wrapping falls back to character clusters (marks stay attached, but a line may break "
                     "inside a word). Other languages are not affected.",
        "soft": True,
        "probe": lambda: _probe_python_pkg("pythainlp", dist_name="pythainlp"),
        "install_cmd": {
            "linux": "uv sync（或 sudo jtdt update）",
            "macos": "uv sync",
            "windows": "jtdt update（以系統管理員身分開啟 PowerShell）",
        },
    },
    {
        "key": "pymupdf",
        "label": "PyMuPDF (fitz)",
        "category": "PDF 引擎",
        "impact": "PDF 讀寫 / 渲染 / 文字與圖片抽取 / 註解 / 加解密 / 浮水印 / 用印 / 頁面編輯等的核心引擎，幾乎所有 PDF 工具都依賴它。缺則服務無法啟動。",
        "impact_en": "Core PDF engine (read/write, render, text & image extraction, annotations, encryption, stamping, page editing). Nearly every PDF tool depends on it; the service won't start without it.",
        "soft": False,
        "probe": lambda: _probe_python_pkg("fitz", dist_name="PyMuPDF"),
        "install_cmd": {
            "linux": "uv sync  (normally auto-installed)",
            "macos": "uv sync",
            "windows": "uv sync",
        },
    },
    {
        "key": "pytesseract",
        "label": "pytesseract (Python wrapper)",
        "category": "OCR",
        "impact": "tesseract 的 Python 包裝（fallback OCR 引擎用 + pdf-editor 文字回復）。沒裝且 EasyOCR 也沒時 OCR 完全 disabled。",
        "impact_en": "Thin Python wrapper around tesseract (fallback OCR engine + pdf-editor text recovery).",
        "soft": True,
        "probe": lambda: _probe_python_pkg("pytesseract"),
        "install_cmd": {
            "linux": f"{shutil.which('uv') or 'uv'} pip install pytesseract  (or: pip install pytesseract)",
            "macos": "uv pip install pytesseract",
            "windows": "uv pip install pytesseract",
        },
    },
    {
        "key": "easyocr",
        "label": "EasyOCR (主 OCR 引擎)",
        "category": "OCR",
        "impact": "v1.7.2 起的主 OCR 引擎，中日韓辨識準確度明顯優於 tesseract（per-line bbox + LSTM-based）。沒裝會自動降回 tesseract。重型依賴：pulls in PyTorch (~700MB)。",
        "impact_en": "Primary OCR engine since v1.7.2 (CJK accuracy >> tesseract). Falls back to tesseract if missing.",
        "soft": True,
        "probe": _probe_easyocr,
        "install_cmd": {
            "linux": f"{shutil.which('uv') or 'uv'} pip install easyocr  (auto-installs PyTorch ~700MB)",
            "macos": "uv pip install easyocr",
            "windows": "uv pip install easyocr",
        },
    },
    {
        "key": "PIL",
        "label": "Pillow (PIL)",
        "category": "影像",
        "impact": "PDF→影像、影像處理、OCR 前處理。核心套件；缺則大量功能無法運作。",
        "impact_en": "Imaging core: PDF→image, image processing, OCR preprocessing. Many features break without it.",
        "soft": False,
        "probe": lambda: _probe_python_pkg("PIL"),
        "install_cmd": {
            "linux": "uv sync  (normally auto-installed)",
            "macos": "uv sync",
            "windows": "uv sync",
        },
    },
    {
        "key": "zbar",
        "label": "zbar (libzbar)",
        "category": "QR / 條碼",
        "impact": "einvoice-scan 工具用 pyzbar 解析發票 QR Code 的 native 依賴。Linux/macOS 缺則啟動時 _probe 失敗、QR 掃描功能停用；Windows pyzbar wheel 內建 DLL 不需另裝。",
        "impact_en": "Native dep of pyzbar used by einvoice-scan to decode QR codes. Linux/macOS only — Windows wheel bundles DLL.",
        "soft": True,
        "probe": _probe_zbar,
        "install_cmd": {
            "linux": "sudo apt install libzbar0  (or: sudo dnf install zbar)",
            "macos": "brew install zbar",
            "windows": "(bundled in pyzbar wheel — nothing to do)",
        },
    },
    {
        "key": "office-editor",
        "label": "網頁 Office 伺服器（辦公文件編輯器）",
        "category": "文書處理",
        "impact": "選用。辦公文件編輯器在瀏覽器裡編輯工作區文件時用的 Collabora Online（COOL）/ OxOffice Online（OxOOL）/ Nextcloud Office Document Server（NCODS），裝在另一台 Linux。沒設定只是那支工具不能用，其他功能不受影響。",
        "impact_en": "Optional. The Collabora Online (COOL) / OxOffice Online (OxOOL) / Nextcloud Office Document Server (NCODS) server the Office Editor uses to edit workspace documents in the browser, installed on a separate Linux host. Without it only that tool is unavailable.",
        "soft": True,
        "probe": _probe_office_editor,
        "install_cmd": {
            "linux": "設定 → 辦公文件編輯器設定（安裝說明）",
            "macos": "設定 → 辦公文件編輯器設定（安裝說明；伺服器要另一台 Linux）",
            "windows": "設定 → 辦公文件編輯器設定（安裝說明；伺服器要另一台 Linux）",
        },
    },
    {
        "key": "upload-scan-av",
        "label": "病毒碼掃描（上傳檔案檢查）",
        "category": "資安",
        "impact": "選用、預設關閉。上傳的檔案先用 ClamAV（Linux / macOS）或 Microsoft Defender（Windows）掃描，判定有惡意程式就拒收；掃毒服務連不上時放行並記錄。",
        "impact_en": "Optional, off by default. Uploaded files are scanned with ClamAV (Linux / macOS) or Microsoft Defender (Windows) and rejected when malware is found; if the scanner cannot be reached they are let through and logged.",
        "soft": True,
        "probe": _probe_upload_av,
        "install_cmd": {
            "linux": "sudo jtdt av install（Ubuntu / Debian）；設定 → 上傳檔案檢查",
            "macos": "brew install clamav（並啟動 clamd）；設定 → 上傳檔案檢查",
            "windows": "Microsoft Defender 內建；設定 → 上傳檔案檢查",
        },
    },
    {
        "key": "upload-scan-rules",
        "label": "文件規則（YARA-X，上傳檔案檢查）",
        "category": "資安",
        "impact": "選用、預設不裝。找出值得注意的文件結構（PDF 內嵌 JavaScript、Office 巨集、文件裡藏執行檔等），命中只寫稽核、通知管理員，不擋檔案。不是防毒。",
        "impact_en": "Optional, not installed by default. Flags document structures worth a look (JavaScript in PDFs, Office macros, executables hidden in documents and so on); a match is only logged and reported to administrators, the file is not blocked. Not an antivirus.",
        "soft": True,
        "probe": _probe_upload_rules,
        "install_cmd": {
            "linux": "sudo jtdt rules install",
            "macos": "sudo jtdt rules install",
            "windows": "jtdt rules install（以系統管理員身分執行）",
        },
    },
    {
        "key": "sandbox",
        "label": "處理程序隔離（bubblewrap）",
        "category": "資安",
        "impact": "Linux：Office 轉檔、PDF 壓縮與 PDF 解析子行程在隔離環境裡執行（沒有網路、看不到資料目錄、系統目錄唯讀）。沒有時照常執行，只是少一層防護。Windows / macOS 不適用。",
        "impact_en": "Linux: Office conversions, PDF compression and the PDF parsing subprocess run in an isolated environment (no network, the data directory is hidden, system directories are read-only). Without it they run as before, just without this layer. Not applicable on Windows / macOS.",
        "soft": True,
        "probe": _probe_sandbox,
        "install_cmd": {
            "linux": "sudo jtdt sandbox install",
            "macos": "(Linux only)",
            "windows": "(Linux only)",
        },
    },
    {
        "key": "pdfjs",
        "label": "PDF.js Viewer (vendored)",
        "category": "前端資源",
        "impact": "pdf-ocr 完成後內嵌 PDF viewer 預覽結果（可直接拖選文字驗證）。隨原始碼附帶，不需另外安裝；缺則 viewer iframe 載不到（OCR 結果仍可下載）。",
        "impact_en": "Embedded PDF viewer used by pdf-ocr to preview results (text selection verification). Bundled with source; missing = viewer iframe broken (download still works).",
        "soft": True,
        "probe": _probe_pdfjs_vendor,
        "install_cmd": {
            "linux": "git pull (vendored under static/vendor/pdfjs/)",
            "macos": "git pull (vendored under static/vendor/pdfjs/)",
            "windows": "git pull (vendored under static/vendor/pdfjs/)",
        },
    },
    # ---- 核心框架（缺則服務無法啟動）----
    *[
        {
            "key": _k, "label": _lbl, "category": "核心框架",
            "impact": _imp, "impact_en": _imp_en, "soft": False,
            "probe": (lambda _i=_imp_name, _d=_dist: _probe_python_pkg(_i, dist_name=_d)),
            "install_cmd": {"linux": "uv sync（一般會自動安裝）",
                            "macos": "uv sync", "windows": "uv sync"},
        }
        for (_k, _lbl, _imp_name, _dist, _imp, _imp_en) in [
            ("fastapi", "FastAPI", "fastapi", "fastapi",
             "Web 框架核心 — 全站路由 / API / 中介層。缺則服務無法啟動。",
             "Web framework core (routing / API / middleware)."),
            ("starlette", "Starlette", "starlette", "starlette",
             "FastAPI 底層 ASGI 框架（TemplateResponse / 中介層 / StaticFiles）。缺則無法啟動。",
             "ASGI layer under FastAPI."),
            ("uvicorn", "Uvicorn", "uvicorn", "uvicorn",
             "ASGI 伺服器 — 實際跑起 web 服務的進程。缺則無法啟動。",
             "ASGI server that runs the app."),
            ("jinja2", "Jinja2", "jinja2", "Jinja2",
             "HTML 模板引擎 — 所有頁面渲染。缺則頁面無法產生。",
             "HTML template engine for all pages."),
            ("pydantic", "Pydantic", "pydantic", "pydantic",
             "資料驗證 / 設定模型 — FastAPI 請求與 app 設定。缺則無法啟動。",
             "Data validation / settings models."),
        ]
    ],
    # ---- 文書處理（各轉檔 / 輸出工具）----
    *[
        {
            "key": _k, "label": _lbl, "category": "文書處理",
            "impact": _imp, "impact_en": _imp_en, "soft": True,
            "probe": (lambda _i=_imp_name, _d=_dist: _probe_python_pkg(_i, dist_name=_d)),
            "install_cmd": {"linux": "uv sync（一般會自動安裝）",
                            "macos": "uv sync", "windows": "uv sync"},
        }
        for (_k, _lbl, _imp_name, _dist, _imp, _imp_en) in [
            ("pdfplumber", "pdfplumber", "pdfplumber", "pdfplumber",
             "pdf-to-office 的表格 / 文字座標抽取。缺則 PDF 轉文書檔品質下降或失敗。",
             "Table / text extraction for pdf-to-office."),
            ("pdf2docx", "pdf2docx", "pdf2docx", "pdf2docx",
             "PDF→Word(.docx) 主引擎（pdf-to-office）。缺則該工具無法運作。",
             "Primary PDF→Word engine for pdf-to-office."),
            ("python-docx", "python-docx", "docx", "python-docx",
             "Word(.docx) 輸出 — 擷取文字 / markdown-to-doc / 逐句翻譯匯出。",
             "Word (.docx) output (extract-text / markdown-to-doc / translate)."),
            ("odfpy", "odfpy", "odf", "odfpy",
             "OpenDocument(.odt/.ods) 輸出。缺則 ODF 匯出無法運作。",
             "OpenDocument (.odt/.ods) output."),
            ("openpyxl", "openpyxl", "openpyxl", "openpyxl",
             "Excel(.xlsx) 匯出 — 逐句翻譯 / 清單處理 / 電子發票。",
             "Excel (.xlsx) export (translate / text-list / einvoice)."),
            ("pymupdf4llm", "pymupdf4llm", "pymupdf4llm", "pymupdf4llm",
             "pdf-to-markdown 的版面感知 Markdown 輸出。缺則該工具無法運作。",
             "Layout-aware Markdown output for pdf-to-markdown."),
            ("markdown-it-py", "markdown-it-py", "markdown_it", "markdown-it-py",
             "markdown-to-doc 的 Markdown 解析（CommonMark + GFM）。",
             "Markdown parser for markdown-to-doc."),
            ("Pygments", "Pygments", "pygments", "Pygments",
             "markdown-to-doc 的程式碼語法上色。缺則程式碼區塊不上色，"
             "其餘功能不受影響。",
             "Syntax highlighting for code blocks in markdown-to-doc."),
        ]
    ],
    # ---- 認證 / SSO（依啟用的後端而定）----
    *[
        {
            "key": _k, "label": _lbl, "category": "認證 / SSO",
            "impact": _imp, "impact_en": _imp_en, "soft": _soft,
            "probe": (lambda _i=_imp_name, _d=_dist: _probe_python_pkg(_i, dist_name=_d)),
            "install_cmd": {"linux": "uv sync（一般會自動安裝）",
                            "macos": "uv sync", "windows": "uv sync"},
        }
        for (_k, _lbl, _imp_name, _dist, _soft, _imp, _imp_en) in [
            ("cryptography", "cryptography", "cryptography", "cryptography", False,
             "Session cookie / SSO secret 的 Fernet 加密、OIDC JWT 簽章驗證。缺則登入相關功能異常。",
             "Fernet encryption for sessions / SSO secrets, OIDC JWT verify."),
            ("ldap3", "ldap3", "ldap3", "ldap3", True,
             "LDAP / AD 認證後端。啟用 LDAP/AD 登入時必要；缺則該後端無法用。",
             "LDAP / AD auth backend."),
            ("PyJWT", "PyJWT", "jwt", "PyJWT", True,
             "SSO OIDC 的 id_token（JWKS / RS256）驗證。啟用 OIDC 時必要。",
             "OIDC id_token (JWKS / RS256) verification."),
            ("python3-saml", "python3-saml", "onelogin.saml2.auth", "python3-saml", True,
             "SSO SAML 2.0 SP。啟用 SAML 登入時必要。",
             "SAML 2.0 SP for SSO."),
            ("xmlsec", "xmlsec", "xmlsec", "xmlsec", True,
             "python3-saml 的 XML 簽章驗證底層。SAML 必要相依。",
             "XML signature backend used by python3-saml (SAML)."),
        ]
    ],
    # ---- 其他功能 ----
    *[
        {
            "key": _k, "label": _lbl, "category": _cat,
            "impact": _imp, "impact_en": _imp_en, "soft": True,
            "probe": (lambda _i=_imp_name, _d=_dist, _h=_heavy: _probe_python_pkg(_i, heavy=_h, dist_name=_d)),
            "install_cmd": {"linux": "uv sync（一般會自動安裝）",
                            "macos": "uv sync", "windows": "uv sync"},
        }
        for (_k, _lbl, _imp_name, _dist, _cat, _heavy, _imp, _imp_en) in [
            ("httpx", "httpx", "httpx", "httpx", "監控 / 其他", False,
             "LLM 加值 / 遠端 GPU OCR 伺服器的 HTTP 連線。缺則這些連外功能停用。",
             "HTTP client for LLM features / remote GPU OCR server."),
            ("psutil", "psutil", "psutil", "psutil", "監控 / 其他", False,
             "系統狀態頁 CPU / RAM / 磁碟 / 網路監控。缺則該頁顯示「未安裝」。",
             "System status page metrics (CPU / RAM / disk / net)."),
            ("pyotp", "pyotp", "pyotp", "pyotp", "監控 / 其他", False,
             "TOTP 兩步驟驗證（2FA）。稽核員角色強制啟用；缺則 2FA 無法用。",
             "TOTP 2FA (mandatory for auditor role)."),
            ("qrcode", "qrcode", "qrcode", "qrcode", "監控 / 其他", False,
             "2FA 設定頁產生 QR Code。缺則 2FA 綁定 QR 無法顯示。",
             "QR code generation for 2FA setup."),
            ("pyzbar", "pyzbar", "pyzbar", "pyzbar", "QR / 條碼", True,
             "電子發票 QR Code 解析（einvoice-scan）的 Python wrapper（需系統 zbar）。",
             "Python wrapper to decode invoice QR codes (needs system zbar)."),
        ]
    ],
]


def collect_sys_deps(lang: str = "zh") -> list[dict]:
    """Return current status of all registered system deps for the admin
    page / JSON API. ``lang='en'`` swaps impact text to English (used by the
    CLI summary because Windows console can't always render CJK reliably).
    Never throws even if probe crashes.

    v1.7.47：probes 改用 ThreadPoolExecutor 平行跑，總時間 = max(probe time)
    而非 sum。office (5s) + java (5s) + tesseract (3s) + ... 之前要 13-23s
    （issue #17 客戶 Win11 上 fetch timeout 看到「Failed to fetch」），
    平行後 ~5s。順序維持原 _DEPS 列表順序給 UI 一致。
    """
    plat = _platform_key()
    from concurrent.futures import ThreadPoolExecutor

    def _run_one(dep):
        try:
            return dep["probe"]()
        except Exception as e:
            return {"installed": False, "version": "", "extra": f"probe error: {e}", "ok": False}

    out = []
    # 8 個 worker 對應 ~9 個 deps；I/O bound (subprocess.run / file checks) 走
    # threading 沒 GIL 問題。
    with ThreadPoolExecutor(max_workers=8, thread_name_prefix="sysdep-probe") as ex:
        results = list(ex.map(_run_one, _DEPS))
    for dep, probe in zip(_DEPS, results):
        ok = bool(probe.get("ok", probe.get("installed")))
        impact = dep.get("impact_en") if lang == "en" else dep["impact"]
        out.append({
            "key": dep["key"],
            "label": dep["label"],
            "category": dep["category"],
            "impact": impact or dep["impact"],
            "soft": dep["soft"],
            "installed": bool(probe.get("installed")),
            "ok": ok,
            "version": probe.get("version", ""),
            "extra": probe.get("extra", ""),
            # 帶數字的句子（「完整（22 個）」）不能整句當翻譯的鍵 —— probe 另外
            # 給了含 `{0}` 的鍵與參數，這裡要一起帶出去，前端才翻得到。
            # **漏帶會完全無聲**：畫面照常顯示，只是永遠是中文。
            "version_i18n": probe.get("version_i18n", ""),
            "version_args": probe.get("version_args", []),
            "extra_i18n": probe.get("extra_i18n", ""),
            "extra_args": probe.get("extra_args", []),
            "binary": probe.get("binary", ""),
            "install_cmd": dep["install_cmd"].get(plat, ""),
            "platform": plat,
        })
    return out


def install_cmd_for(key: str) -> str:
    """某個相依項在**目前平台**上的安裝指令；查無回空字串。

    給管理區以外的地方引用（例如工具頁的「缺中文字型」提示要順手給指令）。
    指令只有 `_DEPS` 這一份，別處要用一律從這裡取 —— 抄一份出去就是下一個
    會各自漂掉的清單。
    """
    plat = _platform_key()
    for dep in _DEPS:
        if dep.get("key") == key:
            return (dep.get("install_cmd") or {}).get(plat, "")
    return ""
