"""Linux 處理程序隔離：用 bubblewrap（`bwrap`）包住解析不信任檔案的子行程。

## 包住哪些

解析使用者上傳檔案的外部程式：Office 轉檔（soffice）、PDF 壓縮
（Ghostscript）、隔離解析 PDF 的子行程（`pdf_isolate`）。這些程式的解析器
一旦被惡意檔案打中，攻擊者拿到的是「服務帳號能做的事」—— 讀資料目錄裡的
設定與別人的檔案、連到內網。隔離之後被打中的那個行程：

* **沒有網路**（自己的 network namespace，只有 loopback）；
* **看不到資料目錄、/home、/root、/tmp 裡的其他東西**（蓋上空的 tmpfs）；
* **系統目錄唯讀**，只有這一次的工作目錄可寫、來源檔唯讀；
* **看不到其他行程**（自己的 PID namespace），環境變數只留語系與路徑；
* 父行程（服務）結束或逾時被殺時一起結束。

## 沒有 bwrap 時

**照舊執行、不擋功能**：隔離是防護，不是功能本身。相依套件頁會顯示
「沒有使用」與原因。Windows / macOS 沒有對應的機制，維持原本的做法
（拋棄式設定檔、關巨集、獨立行程、逾時終止）。

## Ubuntu 23.10 起的 AppArmor

`kernel.apparmor_restrict_unprivileged_userns=1` 時一般帳號建不了 user
namespace，bwrap 會失敗（`setting up uid map: Permission denied` 或
`loopback: Failed RTM_NEWADDR`）。上游 AppArmor 的做法是給 `/usr/bin/bwrap`
一份設定檔：bwrap 本身可以建 namespace，**它啟動的程式一律拿不到任何
capability**（`jtdt sandbox install` 會裝，見 `cli.py`）。

## 判準

用不用是**實際跑一次**決定的（`probe()`，同一組參數跑 `/bin/true`），
不是看有沒有 bwrap 這個檔案 —— 有檔案、被 AppArmor 擋住的情況正是最常見的。
結果快取 10 分鐘；真的執行時 bwrap 自己報錯（`bwrap:` 開頭）就作廢快取，
下一次重新判斷。

`JTDT_SANDBOX=off` 可以整個關掉（排除問題用）。
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Iterable, Optional

logger = logging.getLogger(__name__)

PROBE_TTL = 600.0
PROBE_TIMEOUT = 10.0

#: bwrap 自己啟動失敗時最多試幾次。它把整個根目錄唯讀掛進去時會逐一處理底下的掛載點，
#: 這中間剛好有掛載點消失（Docker 容器結束就會）便失敗，再跑一次就好。
ATTEMPTS = 4
RETRY_WAIT = 0.15

#: 子行程保留的環境變數（其餘一律清掉 —— 服務的環境變數可能帶設定或權杖）
KEEP_ENV = ("PATH", "LANG", "LANGUAGE", "TZ", "PYTHONPATH", "PYTHONIOENCODING",
            "JTDT_ISOLATED")
KEEP_ENV_PREFIX = ("LC_", "SAL_")

#: 一律蓋掉的目錄（存在才蓋）。資料目錄另外加（`_hidden_dirs`）。
HIDE = ("/tmp", "/var/tmp", "/home", "/root", "/run", "/mnt", "/media", "/srv")

_lock = threading.Lock()
_state: dict = {"at": 0.0, "ok": False, "reason": "", "checked": False}


def _is_linux() -> bool:
    return sys.platform.startswith("linux")


def disabled_by_env() -> bool:
    return (os.environ.get("JTDT_SANDBOX") or "").strip().lower() in (
        "0", "off", "false", "no", "disable", "disabled")


def bwrap_path() -> Optional[str]:
    return shutil.which("bwrap")


def _data_dirs() -> list[Path]:
    """服務自己的資料目錄（與家目錄）—— 一定要蓋掉。"""
    out: list[Path] = []
    try:
        from ..config import settings
        out.append(Path(settings.data_dir))
    except Exception:                                    # noqa: BLE001
        pass
    home = os.environ.get("HOME")
    if home and home not in ("/", ""):
        out.append(Path(home))
    seen, res = set(), []
    for p in out:
        try:
            r = p.resolve()
        except OSError:
            continue
        if str(r) not in seen and str(r) != "/":
            seen.add(str(r))
            res.append(r)
    return res


def _isdir(p: Path) -> bool:
    """`Path.is_dir()` 遇到沒有權限會丟例外（systemd 的 ProtectHome 讓 /home 底下
    一律 EACCES —— 測試機在服務同等限制下實測到）；看不到就當不存在。"""
    try:
        return p.is_dir()
    except OSError:
        return False


def _font_dirs(hidden: Iterable[Path]) -> list[Path]:
    """被蓋掉的目錄裡、soffice 原本看得到的個人字型目錄 —— 唯讀放回去，
    不要因為隔離讓轉檔的字型跟以前不一樣。"""
    out = []
    for h in hidden:
        for sub in (".fonts", ".local/share/fonts"):
            p = h / sub
            if _isdir(p):
                out.append(p)
    return out


def _hidden_dirs() -> list[Path]:
    res: list[Path] = []
    for d in HIDE:
        p = Path(d)
        if _isdir(p) and not p.is_symlink():
            res.append(p.resolve())
    for p in _data_dirs():
        if p not in res:
            res.append(p)
    return res


def _keep_env() -> list[str]:
    args: list[str] = []
    for k, v in sorted(os.environ.items()):
        if k in KEEP_ENV or k.startswith(KEEP_ENV_PREFIX):
            args += ["--setenv", k, v]
    return args


def _is_within(p: Path, base: Path) -> bool:
    try:
        p.relative_to(base)
        return True
    except ValueError:
        return False


def _under_any(p: Path, dirs: Iterable[Path]) -> bool:
    return any(_is_within(p, d) for d in dirs)


def _keep_dirs(extra: Iterable[os.PathLike | str] = ()) -> list[Path]:
    """被包的程式要跑得起來一定得看得到的目錄：安裝目錄、目前的 Python 環境、呼叫端另外指定的。"""
    cand = [Path(__file__).resolve().parents[2], Path(sys.prefix), Path(sys.base_prefix), *map(Path, extra)]
    out: list[Path] = []
    for c in cand:
        try:
            r = c.resolve(strict=True)
        except OSError:
            continue
        if r != Path("/") and r not in out:
            out.append(r)
    return out


def build_args(writable: Iterable[os.PathLike | str] = (),
               readable: Iterable[os.PathLike | str] = (),
               *, chdir: Optional[os.PathLike | str] = None,
               keep: Iterable[os.PathLike | str] = ()) -> list[str]:
    """bwrap 的參數（不含 bwrap 本身與要執行的指令）。

    **順序有意義**：先整個根目錄唯讀、再蓋掉要藏的目錄、最後才把這一次
    要用的路徑放回來 —— 反過來的話放回來的路徑會被後面的 tmpfs 蓋掉。
    不存在的路徑直接丟 `FileNotFoundError`（呼叫端給錯路徑，不要默默略過）。
    """
    w = [Path(p).resolve(strict=True) for p in writable]
    r = [Path(p).resolve(strict=True) for p in readable]
    hidden = _hidden_dirs()
    data = _data_dirs()
    args = ["--die-with-parent", "--new-session", "--unshare-all",
            "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
    for h in hidden:
        args += ["--tmpfs", str(h)]
    # 程式本身（安裝目錄、Python 環境、要執行的程式所在目錄）在被蓋掉的目錄底下時
    # 唯讀放回去 —— 例如裝在 /home 底下（CI 的工作目錄就是），不然被包的程式根本跑不起來
    kept = [k for k in _keep_dirs(keep) if _under_any(k, hidden)]
    for k in kept:
        args += ["--ro-bind", str(k), str(k)]
    # 放回去的目錄裡如果包著資料目錄（資料目錄放在安裝目錄底下的安裝），再蓋一次
    for d in data:
        if any(_is_within(d, k) for k in kept):
            args += ["--tmpfs", str(d)]
    for f in _font_dirs(hidden):
        args += ["--ro-bind", str(f), str(f)]
    for p in r:
        args += ["--ro-bind", str(p), str(p)]
    for p in w:
        args += ["--bind", str(p), str(p)]
    args += ["--clearenv"] + _keep_env()
    home = str(w[0]) if w else "/tmp"
    args += ["--setenv", "HOME", home, "--setenv", "TMPDIR", home]
    if chdir is not None:
        args += ["--chdir", str(Path(chdir))]
    elif w:
        args += ["--chdir", home]
    return args


def _reason_from(stderr: str, rc: Optional[int]) -> str:
    line = (stderr or "").strip().splitlines()
    msg = line[0][:200] if line else f"bwrap exit {rc}"
    try:
        restricted = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns").read_text().strip() == "1"
    except OSError:
        restricted = False
    if restricted:
        return ("AppArmor 限制一般帳號建立 user namespace（Ubuntu 23.10 起的預設）；"
                f"執行 sudo jtdt sandbox install 可以修正。bwrap：{msg}")
    return f"bwrap 無法建立隔離環境：{msg}"


def probe(force: bool = False) -> tuple[bool, str]:
    """實際跑一次，看這台機器、這個服務帳號能不能用 bwrap。"""
    if not _is_linux():
        return False, "只有 Linux 支援"
    if disabled_by_env():
        return False, "已用環境變數 JTDT_SANDBOX=off 關閉"
    with _lock:
        now = time.monotonic()
        if not force and _state["checked"] and now - _state["at"] < PROBE_TTL:
            return _state["ok"], _state["reason"]
        exe = bwrap_path()
        if not exe:
            ok, reason = False, "沒有安裝 bubblewrap（sudo jtdt sandbox install）"
        else:
            import tempfile
            try:
                # 要重試：碰巧失敗一次就記成「不能用」的話，接下來 10 分鐘都不隔離
                for left in range(ATTEMPTS - 1, -1, -1):
                    with tempfile.TemporaryDirectory() as td:
                        p = subprocess.run([exe, *build_args([td]), "--", "/bin/true"],
                                           capture_output=True, text=True,
                                           timeout=PROBE_TIMEOUT)
                    if p.returncode == 0 or not left:
                        break
                    time.sleep(RETRY_WAIT)
                ok = p.returncode == 0
                reason = "" if ok else _reason_from(p.stderr, p.returncode)
            except subprocess.TimeoutExpired:
                ok, reason = False, f"bwrap 超過 {PROBE_TIMEOUT:.0f} 秒沒有回應"
            except OSError as e:
                ok, reason = False, f"bwrap 無法執行：{e.__class__.__name__}"
        if not ok and (not _state["checked"] or _state["ok"]):
            logger.warning("處理程序隔離沒有使用：%s", reason)
        _state.update(at=now, ok=ok, reason=reason, checked=True)
        return ok, reason


def usable() -> bool:
    return probe()[0]


def invalidate(reason: str) -> None:
    """真的執行時 bwrap 自己失敗了 —— 下一次重新判斷。"""
    with _lock:
        _state.update(checked=False)
    logger.warning("處理程序隔離執行失敗，下次重新檢查：%s", (reason or "")[:200])


def note_stderr(stderr: bytes | str | None) -> None:
    """子行程結束後呼叫：輸出是 bwrap 自己的錯誤（不是被包住的程式）就作廢快取。"""
    if not stderr:
        return
    s = stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else stderr
    if s.lstrip().startswith("bwrap:"):
        invalidate(s.strip().splitlines()[0])


def should_retry(argv: list[str], rc: Optional[int], stderr: bytes | str | None, attempt: int) -> bool:
    """這次失敗是不是 bwrap 自己沒啟動成功（被包的程式根本沒跑），可以原樣再跑一次。

    `attempt` 從 0 起算。回 True 之前會先等一下；**重跑的仍是包好的指令**，不會退回不隔離。
    """
    if not rc or attempt >= ATTEMPTS - 1 or not is_wrapped(argv):
        return False
    s = stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else (stderr or "")
    if not s.lstrip().startswith("bwrap:"):
        return False
    time.sleep(RETRY_WAIT)
    return True


def wrap(argv: list[str], *, writable: Iterable[os.PathLike | str] = (),
         readable: Iterable[os.PathLike | str] = (),
         chdir: Optional[os.PathLike | str] = None,
         keep: Iterable[os.PathLike | str] = ()) -> list[str]:
    """能隔離就回包好的指令，不能就原樣回傳。"""
    if not usable():
        return list(argv)
    exe = bwrap_path()
    if not exe:
        return list(argv)
    keep = list(keep)
    prog = argv[0] if argv else ""
    if prog and os.path.isabs(prog):
        keep.append(Path(prog).parent)                 # 路徑本身（可能是捷徑）所在的目錄
        real = _hidden_program_dir(prog)
        if real is not None:
            keep.append(real)                          # 實際檔案所在的目錄
    return [exe, *build_args(writable, readable, chdir=chdir, keep=keep), "--", *argv]


def _hidden_program_dir(prog: str) -> Optional[Path]:
    """要執行的程式本身放在會被蓋掉的目錄裡（例如裝在 /home 底下的 Office、
    測試用的假程式在 /tmp）—— 把它所在的目錄唯讀放回去，不然隔離環境裡找不到。"""
    if not prog or not os.path.isabs(prog):
        return None
    try:
        real = Path(prog).resolve(strict=True)
    except OSError:
        return None
    for h in _hidden_dirs():
        try:
            real.relative_to(h)
        except ValueError:
            continue
        return real.parent
    return None


def is_wrapped(argv: list[str]) -> bool:
    return bool(argv) and Path(argv[0]).name == "bwrap" and "--" in argv


def status(force: bool = False) -> dict:
    ok, reason = probe(force=force)
    exe = bwrap_path() if _is_linux() else None
    version = ""
    if exe:
        try:
            version = subprocess.run([exe, "--version"], capture_output=True, text=True,
                                     timeout=5).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    return {"supported": _is_linux(), "installed": bool(exe), "path": exe or "",
            "version": version, "active": ok, "reason": reason,
            "disabled": disabled_by_env()}
