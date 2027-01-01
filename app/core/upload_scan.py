"""上傳檔案檢查（v1.17.77）：兩層，**全部選用、預設關閉**。

使用者 2026-12-18 的決定（計畫 `docs-share/security-hardening/plan-20261218.md`）：

1. **文件規則（YARA-X）**：預設不開、**也不預設安裝**（`yara-x` 是 `rules` 選用群組，
   管理員要用時 `sudo jtdt rules install`）。內建一小組我們自己寫的文件規則（PDF 內嵌
   JavaScript / 自動執行動作、Office 巨集、文件裡藏執行檔…），管理員可以另放規則目錄。
   **命中只警告**（寫稽核、通知管理員），不擋檔案：正常的公文也可能帶巨集或表單的
   JavaScript。這一層**不是防毒**，文件與畫面不可以稱作「掃毒」。
2. **病毒碼掃描**：Linux / macOS 用 ClamAV（clamd 的 INSTREAM），Windows 用系統內建的
   Microsoft Defender（`MpCmdRun.exe`）。**判定有惡意程式就拒收**；掃毒服務連不上、逾時或
   檔案超過大小上限時**放行並警告**（稽核標「未掃描」、通知管理員，有節流）。

掛在哪裡：`main.py` 把 `guard_uploads` 掛成全站的 FastAPI 相依 —— FastAPI 在呼叫相依之前
就把 multipart 表單解析好並快取在 `request._form`，這裡只掃那份快取，不自己讀請求內容
（自己讀會把串流讀掉，讓讀原始內容的端點壞掉）。不是從表單進來的外部檔案（MCP 傳檔、MCP 直接帶內容、
從事務機與檔案分享取件）走 `check_upload_path()` / `check_upload_bytes()`：同一套判斷、同樣寫稽核。
新增這類入口時，存檔與解析之前要先呼叫。網頁 Office 伺服器存檔（WOPI PutFile）的內容來自 Office 伺服器、不是使用者
上傳，不在範圍內。
"""
from __future__ import annotations

import asyncio
import contextlib
import errno
import importlib.machinery
import importlib.util
import json
import os
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Callable, Optional

from fastapi import Request

from . import atomic_json, upload_rules
from ..logging_setup import get_logger

logger = get_logger(__name__)

_LOCK = threading.RLock()

_DEFAULTS: dict[str, Any] = {
    "rules": {"enabled": False, "extra_dir": ""},
    "av": {"enabled": False, "engine": "auto", "clamd": "", "max_mb": 100, "timeout_s": 60},
}
ENGINES = ("auto", "clamav", "defender", "amsi")

#: AMSI 不提供病毒碼名稱，由主機上註冊的防毒軟體判定
AMSI_LABEL = "主機的防毒軟體（AMSI）"
AMSI_POLICY = "主機防毒軟體的管理原則（AMSI）"

#: clamd 常見的本機 socket（Debian / Ubuntu、RHEL 系、Homebrew）
CLAMD_SOCKETS = ("/var/run/clamav/clamd.ctl", "/run/clamav/clamd.ctl", "/run/clamd.scan/clamd.sock",
                 "/var/run/clamd.scan/clamd.sock", "/opt/homebrew/var/run/clamav/clamd.sock",
                 "/usr/local/var/run/clamav/clamd.sock")


def _path() -> Path:
    from ..config import settings
    return Path(settings.data_dir) / "upload_scan.json"


# --------------------------------------------------------------------------------- 設定

def get() -> dict:
    out = json.loads(json.dumps(_DEFAULTS))
    try:
        d = json.loads(_path().read_text(encoding="utf-8"))
        if not isinstance(d, dict):
            raise ValueError("not an object")
    except FileNotFoundError:
        return out
    except (OSError, ValueError) as exc:
        # 檔案在、但讀不出來：不可以當成「沒有啟用」安靜放行。有上次讀到的就繼續用
        logger.error("上傳檔案檢查的設定檔讀不出來（%s）", type(exc).__name__)
        good = _last_good.get(str(_path()))
        return json.loads(good) if good else {**out, "broken": True}
    for sec in ("rules", "av"):
        if isinstance(d.get(sec), dict):
            out[sec].update({k: v for k, v in d[sec].items() if k in out[sec]})
    _last_good[str(_path())] = json.dumps(out)
    return out


_last_good: dict[str, str] = {}


#: 設定錯誤的固定說明（以代碼對照，回給畫面的是這裡的字，不是例外物件 —— CodeQL #240）
SETTINGS_ERRORS = {
    "clamd_path": "clamd 的 socket 路徑不正確",
    "clamd_addr": "clamd 位址要寫成 /路徑/clamd.ctl 或 tcp://主機:埠（例如 tcp://127.0.0.1:3310）",
    "extra_dir": "自訂規則目錄要是這台主機上存在的絕對路徑",
    "engine": "掃描引擎只能是 auto、clamav、defender 或 amsi",
    "max_mb": "掃描上限要是 1～2048 的整數（MB）",
    "timeout_s": "逾時要是 5～600 的整數（秒）",
}


class SettingsError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code

    def __str__(self) -> str:
        return SETTINGS_ERRORS.get(self.code, "設定內容不正確")


_CLAMD_TCP = re.compile(r"^tcp://([A-Za-z0-9.\-]+|\[[0-9A-Fa-f:]+\]):(\d{1,5})$")


def _check_clamd(addr: str) -> str:
    addr = (addr or "").strip()
    if not addr:
        return ""
    if addr.startswith("unix:"):
        addr = addr[5:]
    if addr.startswith("/"):
        if any(c in addr for c in "\0\r\n") or len(addr) > 200:
            raise SettingsError("clamd_path")
        return addr
    m = _CLAMD_TCP.match(addr)
    if not m or not (0 < int(m.group(2)) < 65536):
        raise SettingsError("clamd_addr")
    return addr


def save(new: dict) -> dict:
    cur = get()
    rules, av = dict(cur["rules"]), dict(cur["av"])
    nr, na = (new or {}).get("rules") or {}, (new or {}).get("av") or {}
    if "enabled" in nr:
        rules["enabled"] = bool(nr["enabled"])
    if "extra_dir" in nr:
        d = str(nr["extra_dir"] or "").strip()
        # 沒有改到的舊路徑（搬機後還不存在）不擋，不然其他設定也存不了
        if d and d != rules["extra_dir"] and not (Path(d).is_absolute() and Path(d).is_dir()):
            raise SettingsError("extra_dir")
        rules["extra_dir"] = d
    if "enabled" in na:
        av["enabled"] = bool(na["enabled"])
    if "engine" in na:
        if na["engine"] not in ENGINES:
            raise SettingsError("engine")
        av["engine"] = na["engine"]
    if "clamd" in na:
        av["clamd"] = _check_clamd(str(na["clamd"] or ""))
    for k, lo, hi in (("max_mb", 1, 2048), ("timeout_s", 5, 600)):
        if k in na:
            try:
                v = int(na[k])
            except (TypeError, ValueError):
                raise SettingsError(k) from None
            if not lo <= v <= hi:
                raise SettingsError(k)
            av[k] = v
    out = {"rules": rules, "av": av}
    with _LOCK:
        atomic_json.write_json(_path(), out, mode=0o600)
        _last_good[str(_path())] = json.dumps(out)
    return out


# --------------------------------------------------------------------------------- 結果

@dataclass
class Verdict:
    blocked: bool = False                 # 病毒碼掃描判定有惡意程式 → 拒收
    signature: str = ""                   # 病毒碼名稱
    engine: str = ""                      # clamav / defender / amsi / realtime（寫暫存檔時被即時防護攔下）
    unscanned: str = ""                   # 病毒碼掃描沒有掃到的原因（放行並警告）
    rule_hits: list = field(default_factory=list)   # 文件規則命中（只警告）
    rules_error: str = ""                 # 文件規則沒跑成的原因
    rules_partial: str = ""               # 文件規則跑了，但有一部分內容看不到
    policy: bool = False                  # 防毒軟體依管理原則擋下（不是判定有惡意程式）


class Unavailable(Exception):
    """掃毒服務連不上、逾時、回了看不懂的東西 —— 放行並警告。"""


# --------------------------------------------------------------------------------- 文件規則（YARA-X）

_RULES_CACHE: dict[str, Any] = {"key": None, "rules": None, "inner": None, "errors": []}


def rules_installed() -> bool:
    # `jtdt rules install` 是在服務執行中裝的：清掉匯入快取，不用重啟就找得到
    importlib.invalidate_caches()
    # 直接找磁碟上的套件：`importlib.util.find_spec` 對載入過的模組會回記憶體裡那一份，
    # `jtdt rules remove` 之後服務沒重新啟動，就會一直顯示已安裝
    spec = importlib.machinery.PathFinder.find_spec("yara_x")
    return spec is not None and spec.loader is not None          # 沒有 loader ＝ 移除後留下的空資料夾


def rules_version() -> str:
    try:
        from importlib.metadata import version
        return version("yara-x")
    except Exception:  # noqa: BLE001
        return ""


def _extra_files(extra_dir: str) -> list[Path]:
    if not extra_dir:
        return []
    d = Path(extra_dir)
    if not d.is_dir():
        return []
    return sorted(p for p in d.iterdir() if p.is_file() and p.suffix.lower() in (".yar", ".yara"))[:200]


def _compiled(extra_dir: str):
    """（內建＋自訂, 只有內建, 各檔編譯錯誤）。自訂目錄裡壞掉的檔跳過並回報。"""
    import yara_x
    files = _extra_files(extra_dir)
    key = (extra_dir, tuple((str(p), p.stat().st_mtime_ns, p.stat().st_size) for p in files))

    def build(sources):
        c = yara_x.Compiler()
        upload_rules.define_globals(c)
        for ns, src in sources:
            c.new_namespace(ns)
            c.add_source(src)
        return c.build()

    with _LOCK:
        if _RULES_CACHE["key"] == key and _RULES_CACHE["rules"] is not None:
            return _RULES_CACHE["rules"], _RULES_CACHE["inner"], _RULES_CACHE["errors"]
        errors: list[dict] = []
        builtin = [("builtin", upload_rules.BUILTIN_RULES)]
        good: list[tuple[str, str]] = []
        for p in files:
            try:
                src = p.read_text(encoding="utf-8", errors="replace")
                build([("custom", src)])
                good.append(("custom", src))
            except Exception as exc:  # noqa: BLE001
                errors.append({"file": p.name, "error": str(exc).splitlines()[0][:200]})
        inner = build(builtin)
        rules = build(builtin + good) if good else inner
        _RULES_CACHE.update(key=key, rules=rules, inner=inner, errors=errors)
    if errors:                                       # 規則檔有變動才會重新編譯，所以同一個問題只講一次
        _report_broken_rules(errors)
    return rules, inner, errors


def _report_broken_rules(errors: list[dict]) -> None:
    from . import audit_db
    names = [e["file"] for e in errors][:20]
    audit_db.log_event("upload_rules_broken", target="upload-scan", details={"files": names})
    _notify("rules_broken", "jt-doc-tools 有自訂的文件檢查規則沒有載入",
            ["檔案：" + "、".join(names), "這些規則目前沒有作用，其他規則照常檢查。",
             "原因列在「設定 → 上傳檔案檢查」。"])


#: 同時在解開內容的檔案數。拆一個檔案最多用到一兩百 MB，很多人一起上傳時不可以全部同時拆
_UNPACK = threading.BoundedSemaphore(4)


def _rules_scan(path: Path, *, extra_dir: str, timeout: int) -> tuple[list[dict], str]:
    """（命中的規則, 沒有全部看到的原因）。"""
    rules, inner, _errors = _compiled(extra_dir)
    with _UNPACK, open(path, "rb") as f, upload_rules.mapped(f) as data:
        budget = upload_rules.Budget(max(1, int(timeout)))
        hits = upload_rules.scan(data, rules, inner, timeout=max(1, int(timeout)), path=str(path), budget=budget)
        why = _not_all_seen(data, budget)
    return hits, f"文件規則只檢查了一部分：{_PARTIAL[why][0]}" if why else ""


#: 有內容沒看到的原因 →（文件規則的說明, AMSI 的說明）
_PARTIAL = {
    "locked": ("檔案裡有加密的內容", "檔案裡有加密的內容，AMSI 看不到"),
    "opaque": ("裡面有不支援的壓縮格式", "這種壓縮格式 AMSI 看不到裡面的檔案"),
    "truncated": ("內容太多、層數太深或檔案毀損", "檔案裡的內容太多或層數太深，AMSI 沒有全部掃描"),
}


def _not_all_seen(data, budget: upload_rules.Budget) -> str:
    if budget.locked:
        return "locked"
    if budget.opaque or data.startswith(upload_rules.OTHER_ARCHIVES):
        return "opaque"
    return "truncated" if budget.truncated else ""


def discard(p: Path) -> None:
    """刪掃描用的暫存檔。防毒軟體可能還開著它（Windows 刪不掉）：記一筆就好，不可以蓋掉掃描結果。"""
    try:
        Path(p).unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("掃描用的暫存檔刪不掉：%s（%s）", Path(p).name, type(exc).__name__)


# --------------------------------------------------------------------------------- 病毒碼掃描

def is_windows() -> bool:
    return sys.platform.startswith("win")


def defender_path() -> str:
    """Microsoft Defender 的命令列掃描程式（找不到回空字串）。"""
    if not is_windows():
        return ""
    cands = []
    pd = os.environ.get("ProgramData", r"C:\ProgramData")
    plat = Path(pd) / "Microsoft" / "Windows Defender" / "Platform"
    try:
        cands += sorted(plat.glob("*/MpCmdRun.exe"), reverse=True)   # 新版放在這裡（版本號資料夾）
    except OSError:
        pass
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    cands.append(Path(pf) / "Windows Defender" / "MpCmdRun.exe")
    for c in cands:
        if Path(c).is_file():
            return str(c)
    return ""


#: 自動選擇時的結果：Windows 上 Defender 不能用（多半是裝了別套防毒）就看 AMSI 能不能用
_AUTO_TTL = 10 * 60
_auto_windows: dict[str, Any] = {"engine": "", "at": 0.0, "probe": None}
_AUTO_LOCK = threading.Lock()


def effective_engine(cfg_av: dict) -> str:
    """目前用哪一個引擎。**不會實際測試**，自動模式回上次測試的結果（`resolve_engine` 才會測）。"""
    eng = cfg_av.get("engine") or "auto"
    if eng != "auto":
        return eng
    if not is_windows():
        return "clamav"
    return _auto_windows["engine"] or ("defender" if defender_path() else "clamav")


def resolve_engine(cfg_av: dict, *, fresh: bool = False) -> str:
    """同 `effective_engine`，但自動模式每 10 分鐘實際測一次：防毒軟體可能中途裝上、停用或移除。
    會花幾秒，不可以在事件迴圈裡直接呼叫。"""
    if (cfg_av.get("engine") or "auto") != "auto" or not is_windows():
        return effective_engine(cfg_av)
    return _auto_probe(cfg_av, fresh=fresh)[0]


def _auto_probe(cfg_av: dict, *, fresh: bool = False) -> tuple[str, Optional[tuple[bool, str]]]:
    """（引擎, 測試結果）。有人正在測的時候，其他上傳先沿用上一次的引擎，不排隊等。"""
    def current():
        return _auto_windows["engine"], _auto_windows["probe"]

    def stale():
        return not _auto_windows["engine"] or time.monotonic() - _auto_windows["at"] > _AUTO_TTL
    if not fresh and not stale():
        return current()
    if not _AUTO_LOCK.acquire(blocking=fresh or not _auto_windows["engine"]):
        return current()
    try:
        if fresh or stale():
            eng, got = "defender" if defender_path() else "clamav", None
            if eng == "defender":
                got = _defender_probe(cfg_av)
            if not (got and got[0]):
                amsi = _amsi_probe(cfg_av)
                if amsi[0]:
                    eng, got = "amsi", amsi
            _auto_windows.update(engine=eng, probe=got, at=time.monotonic())
        return current()
    finally:
        _AUTO_LOCK.release()


def clamd_address(cfg_av: dict) -> str:
    if cfg_av.get("clamd"):
        return cfg_av["clamd"]
    for s in CLAMD_SOCKETS:
        if os.path.exists(s):
            return s
    return ""


def _clamd_connect(addr: str, timeout: float) -> socket.socket:
    if not addr:
        raise Unavailable("找不到 clamd：沒有設定位址，本機常見的 socket 位置也沒有")
    try:
        if addr.startswith("/"):
            if not hasattr(socket, "AF_UNIX"):
                raise Unavailable("這個平台不支援 Unix socket，請改用 tcp://主機:埠")
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(timeout)
            s.connect(addr)
            return s
        m = _CLAMD_TCP.match(addr)
        if not m:
            raise Unavailable("clamd 位址不正確")
        host = m.group(1).strip("[]")
        return socket.create_connection((host, int(m.group(2))), timeout=timeout)
    except Unavailable:
        raise
    except OSError as exc:
        raise Unavailable(f"連不上 clamd（{type(exc).__name__}）") from None


def _clamd_reply(s: socket.socket) -> str:
    buf = b""
    while not buf.endswith(b"\0"):
        chunk = s.recv(4096)
        if not chunk:
            break
        buf += chunk
        if len(buf) > 65536:
            break
    return buf.rstrip(b"\0").decode("utf-8", "replace").strip()


def _clamd_command(cfg_av: dict, cmd: bytes, timeout: float) -> str:
    s = _clamd_connect(clamd_address(cfg_av), timeout)
    try:
        s.sendall(b"z" + cmd + b"\0")
        return _clamd_reply(s)[:200]
    except OSError as exc:
        raise Unavailable(f"clamd 沒有回應（{type(exc).__name__}）") from None
    finally:
        s.close()


def clamd_version(cfg_av: dict, timeout: float = 30) -> str:
    """clamd 可以用就回版本（查不到版本時回 "ClamAV"）；連不上 → Unavailable。
    先 PING：Debian 的預設設定關掉了 VERSION 指令（EnableVersionCommand false，回 COMMAND UNAVAILABLE；
    2026-12-18 測試機實測）。systemd socket 啟動時第一次連線要等 clamd 載入病毒碼，可能要二三十秒。"""
    if _clamd_command(cfg_av, b"PING", timeout) != "PONG":
        raise Unavailable("clamd 回應不正確")
    try:
        ver = _clamd_command(cfg_av, b"VERSION", timeout)
    except Unavailable:
        ver = ""
    return ver if ver.startswith("ClamAV") else "ClamAV"


def _clamd_scan(f: IO[bytes], cfg_av: dict) -> tuple[bool, str]:
    """（有毒？, 病毒碼名稱）。連不上、逾時、回應看不懂 → Unavailable。"""
    timeout = float(cfg_av.get("timeout_s") or 60)
    s = _clamd_connect(clamd_address(cfg_av), timeout)
    try:
        s.sendall(b"zINSTREAM\0")
        while True:
            chunk = f.read(64 * 1024)
            if not chunk:
                break
            s.sendall(struct.pack("!I", len(chunk)) + chunk)
        s.sendall(struct.pack("!I", 0))
        reply = _clamd_reply(s)
    except OSError as exc:
        # 超過 clamd 自己的上限時它先回一句再斷線，我們這邊看到的是 BrokenPipe —— 把那一句讀出來
        try:
            reply = _clamd_reply(s)
        except OSError:
            reply = ""
        if "size limit exceeded" not in reply.lower():
            raise Unavailable(f"clamd 掃描中斷（{type(exc).__name__}）") from None
    finally:
        s.close()
    if reply.endswith("OK") and "FOUND" not in reply:
        return False, ""
    if reply.endswith("FOUND"):
        sig = reply.split(":", 1)[-1].rsplit("FOUND", 1)[0].strip()
        return True, sig[:200] or "unknown"
    if "size limit exceeded" in reply.lower():
        raise Unavailable("檔案超過 clamd 的大小上限（clamd.conf 的 StreamMaxLength）；"
                          "在主機上執行 sudo jtdt av install 會自動調整")
    raise Unavailable(f"clamd 回應：{reply[:120]}")


_THREAT_RE = re.compile(r"Threat\s*:\s*(.+)", re.I)
_HARMLESS = b"jt-doc-tools scanner probe\n"
_MP_FAILED = re.compile(r"Failed with hr\s*=\s*(0x[0-9A-Fa-f]+)|\[Failed\]\[(0x[0-9A-Fa-f]+)\]")


def _defender_scan(path: Path, cfg_av: dict) -> tuple[bool, str]:
    """MpCmdRun：回傳 0＝沒有威脅；2＝找到威脅**或掃描失敗** —— Defender 停用時也是 2
    （輸出「[Failed][0x80004005]」「CmdTool: Failed with hr = 0x80004005」，2026-12-18 win11 測試機實測：
    只看回傳碼的話乾淨的檔案全部被當成有毒）。所以先認失敗的字樣，再判定有毒。
    以 Windows 服務的帳號（LocalSystem）執行時，停用的 Defender 回傳 2 而且**完全沒有輸出**（2027-01-01 實測），
    沒有威脅名稱可以佐證時就再掃一個無害的檔案對照。
    輸出是 UTF-8（中文系統的錯誤訊息也是），不用 text=True（會用系統預設的 cp950 解碼而失敗）。"""
    started, timeout = time.monotonic(), float(cfg_av.get("timeout_s") or 60)
    rc, sig = _defender_run(path, cfg_av)
    if rc == 0:
        return False, ""
    if not sig:
        name = ""
        try:
            fd, name = tempfile.mkstemp(prefix="probe-", suffix=".txt", dir=str(path.parent))
            with os.fdopen(fd, "wb") as f:
                f.write(_HARMLESS)
            left = timeout - (time.monotonic() - started)      # 兩次合起來不超過設定的逾時
            if left <= 0:
                raise Unavailable("Microsoft Defender 掃描逾時")
            if _defender_run(Path(name), dict(cfg_av, timeout_s=left))[0] != 0:
                raise Unavailable("Microsoft Defender 無法掃描（錯誤碼 2）（Defender 可能已停用，或由其他防毒軟體取代）")
        except OSError as exc:
            raise Unavailable(f"無法建立測試檔（{type(exc).__name__}）") from None
        finally:
            if name:
                discard(Path(name))
    return True, sig or "Microsoft Defender"


def _defender_run(path: Path, cfg_av: dict) -> tuple[int, str]:
    """執行一次 MpCmdRun，回（0 或 2, 威脅名稱）；其他結果都是 `Unavailable`。"""
    exe = defender_path()
    if not exe:
        raise Unavailable("找不到 Microsoft Defender（MpCmdRun.exe）")
    try:
        r = subprocess.run([exe, "-Scan", "-ScanType", "3", "-File", str(path), "-DisableRemediation"],
                           capture_output=True, timeout=float(cfg_av.get("timeout_s") or 60),
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        raise Unavailable("Microsoft Defender 掃描逾時") from None
    except OSError as exc:
        raise Unavailable(f"無法執行 Microsoft Defender（{type(exc).__name__}）") from None
    out = (r.stdout or b"").decode("utf-8", "replace") + "\n" + (r.stderr or b"").decode("utf-8", "replace")
    failed = _MP_FAILED.search(out)
    if failed:
        code = failed.group(1) or failed.group(2)
        hint = "（Defender 可能已停用，或由其他防毒軟體取代）" if code.lower() == "0x80004005" else ""
        raise Unavailable(f"Microsoft Defender 無法掃描（錯誤碼 {code}）{hint}")
    if r.returncode == 0:
        return 0, ""
    if r.returncode == 2:
        m = _THREAT_RE.search(out)
        return 2, (m.group(1).strip()[:200] if m else "")
    raise Unavailable(f"Microsoft Defender 回傳 {r.returncode}")


# --------------------------------------------------------------------------------- AMSI（Windows 上的其他防毒）

#: AmsiResultIsMalware；管理原則封鎖是 0x4000–0x4FFF，一樣拒收
_AMSI_MALWARE = 32768
_AMSI_ADMIN = range(0x4000, 0x5000)
AMSI_WORKER = Path(__file__).with_name("amsi_worker.py")
_amsi_ready: dict[str, float] = {"at": 0.0}


def _amsi_run(blocks, timeout: float) -> int:
    """在子行程裡把一段一段的內容交給 AMSI，回最嚴重的結果碼。任何失敗都是 `Unavailable`，不可以當成沒有問題。"""
    if not is_windows():
        raise Unavailable("AMSI 只有 Windows 才有")
    try:
        out = tempfile.TemporaryFile()               # noqa: SIM115 — 下面的 with 會關
    except OSError as exc:
        raise Unavailable(f"無法建立掃描用的暫存檔（{type(exc).__name__}）") from None
    with out:
        try:
            proc = subprocess.Popen([sys.executable, "-I", str(AMSI_WORKER)],
                                    stdin=subprocess.PIPE, stdout=out, stderr=subprocess.DEVNULL,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as exc:
            raise Unavailable(f"無法執行 AMSI 掃描（{type(exc).__name__}）") from None
        timer = threading.Timer(timeout, proc.kill)
        timer.start()
        started = time.monotonic()
        try:
            try:
                for b in blocks:
                    if len(b):
                        proc.stdin.write(struct.pack("!I", len(b)))
                        proc.stdin.write(b)
                proc.stdin.write(struct.pack("!I", 0))
            except OSError:
                pass                                     # 子行程先結束了（抓到就停），下面看輸出
            try:
                proc.stdin.close()
            except OSError:
                pass
            proc.wait()
        finally:
            timer.cancel()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        out.seek(0)
        text = out.read(4096).decode("utf-8", "replace")
    try:
        d = json.loads(text)
        hr, result = int(d["hr"]), d["result"]
    except (ValueError, KeyError, TypeError):
        if time.monotonic() - started >= timeout:
            raise Unavailable("AMSI 掃描逾時") from None
        raise Unavailable(f"AMSI 掃描程式異常結束（{proc.returncode}）") from None
    if hr != 0 or result is None:
        raise Unavailable(f"AMSI 無法掃描（錯誤碼 0x{hr & 0xFFFFFFFF:08x}）")
    if int(result) < _AMSI_MALWARE and int(result) not in _AMSI_ADMIN and d.get("complete") is not True:
        raise Unavailable("AMSI 掃描程式沒有收到完整的內容")
    return int(result)


def _amsi_scan(f: IO[bytes], cfg_av: dict) -> tuple[bool, str]:
    """（拒收？, 名稱）；名稱是 `AMSI_POLICY` 時是管理原則擋下的，不是有毒。
    沒有防毒軟體註冊時 AMSI 照樣回「沒有發現」，所以要先確定它抓得到測試字串。"""
    if time.monotonic() - _amsi_ready["at"] > _AUTO_TTL or not _amsi_ready["at"]:
        ok, why = _amsi_probe(cfg_av)
        if not ok:
            raise Unavailable(why)
    timeout = float(cfg_av.get("timeout_s") or 60)
    # 防毒軟體透過 AMSI 只看最外層（實測 Avast：測試字串放進 ZIP、Word、PDF 就抓不到），所以自己先解開
    # 小檔還在記憶體裡（`SpooledTemporaryFile`），問它的 fileno 會讓它寫到磁碟：那種直接讀
    spooled = getattr(f, "_rolled", True) is False
    with _UNPACK, (contextlib.nullcontext(f.read()) if spooled else upload_rules.mapped(f)) as data:
        budget = upload_rules.Budget(timeout, total=512 * 1024 * 1024, part=128 * 1024 * 1024, pictures=True)
        parts = (p.data for p in upload_rules.expand(data, budget=budget) if p.part not in ("names", "pdf-hidden-names"))
        result = _amsi_run(parts, timeout)
        why = _not_all_seen(data, budget)
    if result >= _AMSI_MALWARE:
        return True, AMSI_LABEL
    if result in _AMSI_ADMIN:
        return True, AMSI_POLICY
    if why:
        raise Unavailable(_PARTIAL[why][1])
    return False, ""


def _amsi_probe(cfg_av: dict) -> tuple[bool, str]:
    """用測試字串實際掃一次：抓得到才算可以用。"""
    try:
        got = _amsi_run([eicar()], min(float(cfg_av.get("timeout_s") or 60), 30))
    except Unavailable as exc:
        _amsi_ready["at"] = 0.0
        return False, str(exc)
    if got < _AMSI_MALWARE:
        _amsi_ready["at"] = 0.0
        return False, "AMSI 沒有抓到測試字串：這台主機沒有支援 AMSI 的防毒軟體，或已停用"
    _amsi_ready["at"] = time.monotonic()
    return True, AMSI_LABEL


# --------------------------------------------------------------------------------- 主流程

def enabled_any(cfg: Optional[dict] = None) -> bool:
    cfg = cfg or get()
    # 規則啟用了但主機上沒有 YARA-X 也算：要留下「沒有檢查」的紀錄
    return bool(cfg["av"]["enabled"] or cfg["rules"]["enabled"] or cfg.get("broken"))


class _WriteRefused(OSError):
    """把內容寫進暫存檔時失敗（不是讀來源失敗，也不是目錄或檔案建不起來）。"""


def _materialize(f: IO[bytes], tmpdir: Path) -> Path:
    """把上傳的內容複製成暫存檔（Defender 與 YARA-X 要路徑）。"""
    tmpdir.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="scan-", suffix=".bin", dir=str(tmpdir))
    try:
        out = os.fdopen(fd, "wb")
        try:
            while chunk := f.read(1024 * 1024):
                with _refused():
                    out.write(chunk)
            with _refused():
                out.flush()
        finally:
            with _refused():
                out.close()
    except BaseException:
        discard(Path(name))
        raise
    return Path(name)


@contextlib.contextmanager
def _refused():
    try:
        yield
    except OSError as exc:
        e = _WriteRefused(exc.errno, exc.strerror)
        e.code = getattr(exc, "winerror", None)
        raise e from exc


#: Windows 的 ERROR_VIRUS_INFECTED、ERROR_VIRUS_DELETED
_WIN_VIRUS = (225, 226)


def _stopped_by_antivirus(f: IO[bytes], exc: OSError, tmpdir: Path) -> bool:
    """寫暫存檔失敗是不是即時防護攔下這個檔案的內容（不一定是 Defender，別套防毒也會）。

    系統明講的才直接算；只說「存取被拒」的要再寫一次同樣的內容還是被拒、而且無害的內容寫得進去。
    讀來源失敗、磁碟滿、目錄權限不對都不可以當成有毒。"""
    if not isinstance(exc, _WriteRefused):
        return False
    if getattr(exc, "code", None) in _WIN_VIRUS:
        return True
    if exc.errno not in (errno.EACCES, errno.EPERM) or not _can_write_temp():
        return False
    try:
        f.seek(0)
        discard(_materialize(f, tmpdir))
    except _WriteRefused as again:
        return again.errno in (errno.EACCES, errno.EPERM)
    except OSError:
        pass
    return False


def _can_write_temp() -> bool:
    import io
    from ..config import settings
    try:
        discard(_materialize(io.BytesIO(_HARMLESS), Path(settings.temp_dir) / "upload-scan"))
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------------- 進度

#: 瀏覽器產生的上傳編號（標頭 `X-Upload-Scan-Id`）
PROGRESS_HEADER = "x-upload-scan-id"
PROGRESS_ID = re.compile(r"^[0-9a-f]{32}\Z")
_PROGRESS_MAX = 2000
_PROGRESS_TTL = 30 * 60
_progress: dict[tuple, dict] = {}


def progress_set(owner: Any, progress_id: str, stage: str, *, engine: str = "", index: int = 0, total: int = 0,
                 checks: Optional[dict] = None) -> None:
    """記下這次上傳掃到哪裡：`av`（病毒碼）/ `rules`（文件規則）/ `done`。只放記憶體；`seq` 每變一次加一。"""
    now = time.monotonic()
    key = (owner, progress_id)
    with _LOCK:
        old = _progress.pop(key, None)              # 拿掉再放：最近更新的排在最後，太多時從最舊的丟
        _progress[key] = {"seq": (old["seq"] if old else 0) + 1, "stage": stage, "engine": engine,
                          "index": index, "total": total, "checks": dict(checks or {}), "at": now}
        while _progress:
            k = next(iter(_progress))
            if len(_progress) <= _PROGRESS_MAX and now - _progress[k]["at"] < _PROGRESS_TTL:
                break
            del _progress[k]


#: 同一次上傳有好幾個檔時，結果取最需要講的那一個（右邊蓋過左邊）
_CHECK_ORDER = ("passed", "partial", "skipped", "flagged", "blocked")


def merge_checks(checks: dict, v: Verdict, cfg: dict) -> None:
    """把一個檔案的結果併進 `checks`，給使用者看「通過了哪些檢查」。**沒掃到就是 `skipped`，不可以算通過**；
    `flagged`：文件規則有命中（只記錄、不擋）；`partial`：沒有命中，但有一部分內容看不到。
    `rules_seen` 只說有沒有全部看到：有檔案命中時，另一個檔案沒檢查完整也看得出來。不含命中哪一條與原因，那些只給管理員看。"""
    got = {}
    if cfg["av"]["enabled"]:
        got["av"] = "blocked" if v.blocked else "skipped" if v.unscanned else "passed"
    if cfg["rules"]["enabled"]:
        # 暫存檔建不起來時整份都沒檢查（unscanned），規則也沒跑
        ran = not v.rules_error and not (v.unscanned and not v.engine)
        got["rules_seen"] = "skipped" if not ran else "partial" if v.rules_partial else "passed"
        got["rules"] = "flagged" if v.rule_hits else got["rules_seen"]
    for k, status in got.items():
        if _CHECK_ORDER.index(status) >= _CHECK_ORDER.index(checks.get(k, "passed")):
            checks[k] = status


def progress_get(owner: Any, progress_id: str) -> Optional[dict]:
    with _LOCK:
        p = _progress.get((owner, progress_id))
        return {k: v for k, v in p.items() if k != "at"} if p else None


def check_stream(f: IO[bytes], *, size: Optional[int] = None, cfg: Optional[dict] = None,
                 on_stage: Optional[Callable[[str, str], None]] = None) -> Verdict:
    """掃一個上傳檔（檔案物件，讀完會倒回開頭）。沒有啟用任何一層時直接回空的結果。
    `on_stage(階段, 引擎)`：開始掃病毒碼（`av`）、開始檢查文件規則（`rules`）之前各呼叫一次。"""
    from ..config import settings
    cfg = cfg or get()
    v = Verdict()
    use_rules = bool(cfg["rules"]["enabled"]) and rules_installed()
    use_av = bool(cfg["av"]["enabled"])
    if cfg.get("broken"):
        v.unscanned = "上傳檔案檢查的設定檔讀不出來，請到設定頁重新儲存"
        return v
    if cfg["rules"]["enabled"] and not use_rules:
        v.rules_error = "主機上沒有安裝 YARA-X（jtdt rules install）"
    if not (use_rules or use_av):
        return v
    av = cfg["av"]
    if size is None:
        try:
            pos = f.tell()
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(pos)
        except (OSError, ValueError):
            size = None
    too_big = size is not None and size > int(av.get("max_mb") or 100) * 1024 * 1024
    engine = (effective_engine(av) if too_big else resolve_engine(av)) if use_av else ""
    need_path = use_rules or engine == "defender"
    path: Optional[Path] = None
    stage = on_stage if on_stage and not too_big else (lambda *_a: None)
    try:
        f.seek(0)
        stage("av" if use_av else "rules", engine if use_av else "yara-x")
        if need_path and not too_big:
            try:
                path = _materialize(f, Path(settings.temp_dir) / "upload-scan")
            except OSError as exc:
                if is_windows() and use_av and _stopped_by_antivirus(f, exc, Path(settings.temp_dir) / "upload-scan"):
                    v.blocked, v.engine, v.signature = True, "realtime", "防毒軟體的即時防護"
                    return v
                raise Unavailable(f"無法建立掃描用的暫存檔（{type(exc.__cause__ or exc).__name__}）") from None
        if use_av:
            v.engine = engine
            if too_big:
                v.unscanned = f"檔案超過掃描上限 {av.get('max_mb')} MB"
            else:
                try:
                    if engine == "defender":
                        bad, sig = _defender_scan(path, av)
                    elif engine == "amsi":
                        f.seek(0)
                        bad, sig = _amsi_scan(f, av)
                    else:
                        f.seek(0)
                        bad, sig = _clamd_scan(f, av)
                    v.blocked, v.signature = bad, sig if bad else ""
                    v.policy = bad and sig == AMSI_POLICY
                except Unavailable as exc:
                    v.unscanned = str(exc)
        if use_rules:
            if too_big:
                v.rules_error = f"檔案超過檢查上限 {av.get('max_mb')} MB"
            else:
                try:
                    if use_av:
                        stage("rules", "yara-x")
                    v.rule_hits, v.rules_partial = _rules_scan(path, extra_dir=cfg["rules"]["extra_dir"],
                                                               timeout=int(av.get("timeout_s") or 60))
                except Exception as exc:  # noqa: BLE001 — 規則沒跑成只記錄，不擋
                    v.rules_error = f"文件規則檢查失敗（{type(exc).__name__}）"
        return v
    except Unavailable as exc:
        v.unscanned = str(exc)
        return v
    finally:
        if path is not None:
            discard(path)
        try:
            f.seek(0)
        except (OSError, ValueError):
            pass


def check_path(path: Path, *, cfg: Optional[dict] = None,
               on_stage: Optional[Callable[[str, str], None]] = None) -> Verdict:
    with open(path, "rb") as f:
        return check_stream(f, size=Path(path).stat().st_size, cfg=cfg, on_stage=on_stage)


def _worth_recording(v: Verdict) -> bool:
    return bool(v.blocked or v.unscanned or v.rule_hits or v.rules_error or v.rules_partial)


def _check_and_record(v: Verdict, *, name: str, size: int, username: str, ip: str, path: str) -> Verdict:
    if _worth_recording(v):
        record(v, name=name, size=size, username=username, ip=ip, path=path)
    return v


def check_upload_path(p: Path, *, name: str, username: str = "", ip: str = "", path: str = "",
                      on_stage: Optional[Callable[[str, str], None]] = None) -> Verdict:
    """外部來的檔案（路徑）：掃描＋寫稽核。`blocked` 由呼叫端拒收。沒有啟用時不讀檔、直接放行。"""
    cfg = get()
    if not enabled_any(cfg):
        return Verdict()
    return _check_and_record(check_path(p, cfg=cfg, on_stage=on_stage), name=name, size=Path(p).stat().st_size,
                             username=username, ip=ip, path=path)


def check_upload_bytes(data: bytes, *, name: str, username: str = "", ip: str = "", path: str = "") -> Verdict:
    """外部來的檔案（記憶體裡的內容），規則同 `check_upload_path`。"""
    cfg = get()
    if not enabled_any(cfg):
        return Verdict()
    import io
    return _check_and_record(check_stream(io.BytesIO(data), size=len(data), cfg=cfg), name=name, size=len(data),
                             username=username, ip=ip, path=path)


# --------------------------------------------------------------------------------- 紀錄與通知

_NOTIFY_EVERY = 30 * 60
_last_notified: dict[str, float] = {}


def _notify(kind: str, subject: str, lines: list[str]) -> None:
    """通知管理員（同一類 30 分鐘最多一次；不寫檔名，站外通知預設不帶檔名）。"""
    now = time.time()
    with _LOCK:
        if now - _last_notified.get(kind, 0) < _NOTIFY_EVERY:
            return
        _last_notified[kind] = now
    from . import admin_notify
    threading.Thread(target=admin_notify.send, args=(subject, "\n".join(lines)),
                     daemon=True, name="upload-scan-notify").start()


def record(v: Verdict, *, name: str, size: Optional[int], username: str, ip: str, path: str) -> None:
    """依結果寫稽核、通知管理員。不記檔案內容；稽核記檔名與大小（管理員追查用）。"""
    from . import audit_db
    base = {"file": (name or "")[:200], "size": size, "engine": v.engine}
    if v.blocked:
        audit_db.log_event("upload_blocked", username=username, ip=ip, target=path[:200],
                           details={**base, "signature": v.signature, **({"policy": True} if v.policy else {})})
        # 被拒收的檔案只發這一則：符合哪些文件規則也寫在這裡，不另外發「已放行」的通知
        _notify("policy" if v.policy else "blocked",
                "jt-doc-tools 拒收了一個被防毒軟體的管理原則擋下的上傳檔" if v.policy
                else "jt-doc-tools 拒收了一個判定有惡意程式的上傳檔",
                [f"使用者：{username or '（未登入）'}", f"位置：{path}", f"掃描引擎：{v.engine}",
                 f"{'原因' if v.policy else '病毒碼'}：{v.signature}",
                 *([_rule_line(v)] if v.rule_hits else []), "詳細內容見稽核記錄（upload_blocked）。"])
    if v.unscanned:
        audit_db.log_event("upload_unscanned", username=username, ip=ip, target=path[:200],
                           details={**base, "reason": v.unscanned})
        _notify("unscanned", "jt-doc-tools 有上傳檔沒有經過病毒碼掃描（已放行）",
                [f"原因：{v.unscanned}", f"掃描引擎：{v.engine}",
                 "請檢查掃毒服務；30 分鐘內同類情況不再重複通知，每一筆都在稽核記錄（upload_unscanned）。"])
    elif v.rules_error and not v.blocked:
        # 兩層都沒檢查到（例如檔案太大）時上面那一筆就夠了；只有文件規則沒檢查到才另外記
        audit_db.log_event("upload_unscanned", username=username, ip=ip, target=path[:200],
                           details={**base, "engine": "yara-x", "reason": v.rules_error})
        _notify("rules_unscanned", "jt-doc-tools 有上傳檔沒有經過文件規則檢查（已放行）",
                [f"原因：{v.rules_error}",
                 "30 分鐘內同類情況不再重複通知，每一筆都在稽核記錄（upload_unscanned）。"])
    elif v.rules_partial and not v.blocked:
        # 有密碼的文件很常見：只留紀錄，不通知
        audit_db.log_event("upload_unscanned", username=username, ip=ip, target=path[:200],
                           details={**base, "engine": "yara-x", "reason": v.rules_partial})
    if v.rule_hits:
        audit_db.log_event("upload_rule_match", username=username, ip=ip, target=path[:200],
                           details={**base, "rules": [h["rule"] for h in v.rule_hits]})
    if v.rule_hits and not v.blocked:
        _notify("rules", "jt-doc-tools 有上傳檔符合文件檢查規則（已放行）",
                [f"使用者：{username or '（未登入）'}", f"位置：{path}",
                 _rule_line(v),
                 "30 分鐘內同類情況不再重複通知，每一筆都在稽核記錄（upload_rule_match）。"])


def _rule_line(v: Verdict) -> str:
    return "規則：" + "、".join(h["desc"] or h["rule"] for h in v.rule_hits[:5])


def blocked_message(name: str, v: Verdict) -> str:
    if v.policy:
        return f"「{name}」被這台主機的防毒軟體依管理原則擋下，已拒收。請洽系統管理員。"
    return (f"「{name}」被病毒碼掃描判定含有惡意程式（{v.signature}），已拒收。"
            "如果確定是誤判，請洽系統管理員。")


async def guard_uploads(request: Request) -> None:
    """全站的 FastAPI 相依：掃 FastAPI 已經解析好的上傳檔。病毒碼判定有毒 → 400 拒收。"""
    form = getattr(request, "_form", None)
    if form is None:
        return
    cfg = get()
    if not enabled_any(cfg):
        return
    files = [val for _key, val in form.multi_items()
             if getattr(val, "file", None) is not None and hasattr(val, "filename")]
    if not files:
        return
    pid = request.headers.get(PROGRESS_HEADER, "")
    if not PROGRESS_ID.match(pid):
        await _guard_files(request, files, cfg, None)
        return
    from .upload_owner import current_user_id
    owner = current_user_id(request)

    checks: dict = {}

    def report(stage: str, engine: str = "", index: int = 0) -> None:
        progress_set(owner, pid, stage, engine=engine, index=index, total=len(files), checks=checks)

    try:
        await _guard_files(request, files, cfg, report, checks)
    finally:
        report("done", effective_engine(cfg["av"]) if cfg["av"]["enabled"] else "", len(files))


async def _guard_files(request: Request, files: list, cfg: dict, report: Optional[Callable],
                       checks: Optional[dict] = None) -> None:
    from fastapi import HTTPException
    from .client_ip import real_client_ip
    from .sessions import user_label
    for n, val in enumerate(files, 1):
        name = val.filename or ""
        size = getattr(val, "size", None)
        on_stage = (lambda stage, engine, n=n: report(stage, engine, n)) if report else None
        v = await asyncio.to_thread(check_stream, val.file, size=size, cfg=cfg, on_stage=on_stage)
        if checks is not None:
            merge_checks(checks, v, cfg)
        if not _worth_recording(v):
            continue
        user = getattr(request.state, "user", None)
        try:
            label = user_label(user) if user else ""
        except Exception:  # noqa: BLE001
            label = ""
        record(v, name=name, size=size, username=label, ip=real_client_ip(request),
               path=str(request.scope.get("path") or ""))
        if v.blocked:
            raise HTTPException(400, blocked_message(name, v))


# --------------------------------------------------------------------------------- 狀態與測試

def eicar() -> bytes:
    """標準的防毒測試字串（不是病毒）。**不可以原樣寫進原始碼**：開發機的檔案監控與 Windows 的
    即時防護會把這支檔案當成病毒處理，所以拼起來。"""
    parts = ["X5O!P%@AP[4\\PZX54(P^)7CC)7}$", "EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"]
    return "".join(parts).encode("ascii")


def _defender_probe(cfg_av: dict) -> tuple[bool, str]:
    """實際掃一個無害的小檔案：Defender 停用時 MpCmdRun 還在、只是每次都失敗（只看檔案在不在會誤報可用）。"""
    from ..config import settings
    p = defender_path()
    if not p:
        return False, "找不到 MpCmdRun.exe"
    d = Path(settings.temp_dir) / "upload-scan"
    try:
        d.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix="probe-", suffix=".txt", dir=str(d))
        with os.fdopen(fd, "wb") as f:
            f.write(_HARMLESS)
    except OSError as exc:
        return False, f"無法建立測試檔（{type(exc).__name__}）"
    try:
        bad, _sig = _defender_scan(Path(name), dict(cfg_av, timeout_s=min(int(cfg_av.get("timeout_s") or 60), 30)))
        if bad:
            return False, "Microsoft Defender 無法掃描（錯誤碼 2）（Defender 可能已停用，或由其他防毒軟體取代）"
        return True, "Microsoft Defender"
    except Unavailable as exc:
        return False, str(exc)
    finally:
        discard(Path(name))


def status() -> dict:
    cfg = get()
    out: dict[str, Any] = {"settings": cfg}
    r = {"installed": rules_installed(), "version": rules_version(), "builtin": len(upload_rules.builtin_rules()),
         "extra_files": [p.name for p in _extra_files(cfg["rules"]["extra_dir"])], "errors": []}
    if r["installed"]:
        try:
            _rules, _inner, errs = _compiled(cfg["rules"]["extra_dir"])
            r["errors"] = errs
        except Exception as exc:  # noqa: BLE001
            r["errors"] = [{"file": "(內建)", "error": f"{type(exc).__name__}"}]
    out["rules"] = r
    av = cfg["av"]
    eng, got = effective_engine(av), None
    if is_windows() and (av.get("engine") or "auto") == "auto":
        eng, got = _auto_probe(av, fresh=True)           # 剛測過，下面不用再測一次
    a: dict[str, Any] = {"engine": eng, "available": False, "detail": ""}
    if got and eng != "clamav":
        a["available"], a["detail"] = got
    elif eng == "defender":
        a["available"], a["detail"] = _defender_probe(av)
    elif eng == "amsi":
        a["available"], a["detail"] = _amsi_probe(av)
    else:
        try:
            a["detail"] = clamd_version(av)
            a["available"] = True
        except Unavailable as exc:
            a["detail"] = str(exc)
        a["address"] = clamd_address(av)
    out["av"] = a
    return out


def self_test() -> dict:
    """用防毒測試字串與一份帶 JavaScript 的假 PDF 實際跑一次（設定頁的「測試」）。不寫稽核。"""
    import io
    cfg = get()
    out: dict[str, Any] = {}
    forced = {"rules": dict(cfg["rules"], enabled=True), "av": dict(cfg["av"], enabled=True)}
    v = check_stream(io.BytesIO(eicar()), cfg={"rules": dict(cfg["rules"], enabled=False), "av": forced["av"]})
    out["av"] = {"engine": v.engine, "detected": v.blocked and not v.policy, "signature": v.signature, "unscanned": v.unscanned or (f"被擋下的原因是{v.signature}" if v.policy else "")}
    if rules_installed():
        sample = b"%PDF-1.7\n1 0 obj << /OpenAction 2 0 R >> endobj\n2 0 obj << /S /JavaScript /JS (app.alert(1)) >> endobj\n"
        v = check_stream(io.BytesIO(sample), cfg={"rules": forced["rules"], "av": dict(cfg["av"], enabled=False)})
        out["rules"] = {"hits": [h["rule"] for h in v.rule_hits], "error": v.rules_error}
    else:
        out["rules"] = {"hits": [], "error": "沒有安裝（sudo jtdt rules install）"}
    return out


def builtin_rules() -> list[dict]:
    """內建規則的代號、說明、分類（設定頁列出來；說明要有各語言譯文，見 tests/test_i18n_dynamic_labels.py）。"""
    return upload_rules.builtin_rules()


def rule_groups() -> list[dict]:
    """內建規則依分類排好（設定頁用）。"""
    rules = builtin_rules()
    return [{"name": g, "rules": [r for r in rules if r["group"] == g]} for g in upload_rules.GROUPS]
