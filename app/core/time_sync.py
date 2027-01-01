"""這台主機的時間有沒有跟標準時間同步。公文的發文日期、核准時間與稽核記錄都以主機時間為準。

只看作業系統自己的紀錄，不連到外面：Linux 問核心（`adjtimex`，只讀不改），Windows 問時間服務（`w32tm`）。
其他系統、或這個環境不讓問的時候回 `unknown`，不可以說成沒有同步。
"""
from __future__ import annotations

import ctypes
import re
import subprocess
import sys
import threading
import time

KEEP = 600.0
_LOCK = threading.Lock()
_last: tuple[float, str] | None = None


class _Timex(ctypes.Structure):
    _fields_ = [("modes", ctypes.c_uint), ("offset", ctypes.c_long), ("freq", ctypes.c_long), ("maxerror", ctypes.c_long),
                ("esterror", ctypes.c_long), ("status", ctypes.c_int), ("_rest", ctypes.c_byte * 256)]


def _linux() -> str:
    t = _Timex()                                        # modes＝0：只讀
    r = ctypes.CDLL(None, use_errno=True).adjtimex(ctypes.byref(t))
    if r < 0:
        return "unknown"
    return "unsynced" if r == 5 or t.status & 0x0040 else "synced"      # TIME_ERROR、STA_UNSYNC


def _windows() -> str:
    p = subprocess.run(["w32tm", "/query", "/status"], capture_output=True, timeout=10,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return parse_w32tm(p.stdout) if p.returncode == 0 else "unknown"


def parse_w32tm(out: bytes) -> str:
    """第一行是閏秒指示，各語言的文字不同，數字一樣：0～2 正常、3 沒有同步。"""
    m = re.search(rb":\s*(\d)", out.lstrip().split(b"\n", 1)[0])
    return "unknown" if m is None else ("unsynced" if m.group(1) == b"3" else "synced")


def status(*, fresh: bool = False) -> str:
    """`synced`、`unsynced`、`unknown`。結果記 10 分鐘。"""
    global _last
    with _LOCK:
        if not fresh and _last and time.monotonic() - _last[0] < KEEP:
            return _last[1]
        try:
            st = _linux() if sys.platform.startswith("linux") else _windows() if sys.platform == "win32" else "unknown"
        except (OSError, AttributeError, subprocess.SubprocessError, ValueError):
            st = "unknown"
        _last = (time.monotonic(), st)
        return st
