"""用主機金鑰幫紀錄與檔案的雜湊簽章，查得出有沒有被改過。

只存雜湊的話，改得到檔案又改得到資料庫的人可以兩邊一起改；簽過之後還要拿得到金鑰才改得像。
金鑰是 `data/.integrity_key`（32 個位元組、0600）。**跟資料在同一台主機上**：擋得住只拿到資料庫、
備份或檔案寫入權的人，擋不住已經拿到主機管理權限的人 —— 那種情況要靠轉送到外部的稽核記錄。

* 檔案不存在才會建新的；**存在但內容不對一律報錯，不會自己換一把**（換了之後以前簽的全部對不起來）。
* 簽章寫成 `<金鑰代號>:<HMAC-SHA256>`。代號不同代表是別把金鑰簽的（例如從備份還原時漏了金鑰檔），
  跟「內容被改過」分得開。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

KEY_SIZE = 32


class IntegrityKeyError(RuntimeError):
    """金鑰檔在，但讀不到或內容不對。"""


def key_path() -> Path:
    from ..config import settings
    return settings.data_dir / ".integrity_key"


def _create(p: Path) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(secrets.token_bytes(KEY_SIZE))
        f.flush()
        os.fsync(f.fileno())
    if hasattr(os, "geteuid") and os.geteuid() == 0:    # 用 root 跑命令列建的：交給服務帳號，不然服務讀不到
        st = p.parent.stat()
        os.chown(p, st.st_uid, st.st_gid)
    protect()


def protect() -> None:
    """只准服務帳號與管理員讀金鑰。建立時與每次啟動都做：從備份還原回來的檔案權限會不一樣。

    Windows 沒有 0600，新檔案會繼承資料夾的權限（一般使用者讀得到），要另外設：
    SYSTEM、Administrators、檔案擁有者。用 SID，各語言的 Windows 名稱不同。
    """
    p = key_path()
    if not p.exists():
        return
    try:
        if sys.platform != "win32":
            p.chmod(0o600)
            return
        r = subprocess.run(["icacls", str(p), "/inheritance:r", "/grant:r", "*S-1-5-18:F", "*S-1-5-32-544:F", "*S-1-3-4:F"],
                           capture_output=True, timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if r.returncode:
            log.error("簽章金鑰的權限設不了（icacls %s）", r.returncode)
    except (OSError, subprocess.SubprocessError) as e:
        log.error("簽章金鑰的權限設不了：%s", type(e).__name__)


def _key() -> bytes:
    p = key_path()
    for i in range(20):
        try:
            data = p.read_bytes()
        except FileNotFoundError:
            try:
                _create(p)
            except FileExistsError:                     # 另一個行程剛好也在建
                pass
            continue
        except OSError as e:
            raise IntegrityKeyError(f"cannot read {p.name}: {type(e).__name__}") from e
        if len(data) == KEY_SIZE:
            return data
        if len(data) > KEY_SIZE or i == 19:
            break
        time.sleep(0.05)                                # 另一個行程正在寫
    raise IntegrityKeyError(f"{p.name} is damaged")


def canonical(value: Any) -> bytes:
    """同樣的內容永遠得到同樣的位元組。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


class Signer:
    """金鑰讀一次、重複用（一次檢查幾十萬筆時用這個；平常用下面三個函式就好）。"""

    def __init__(self) -> None:
        self._k = _key()
        self.kid = hashlib.sha256(b"jtdt-integrity-id\0" + self._k).hexdigest()[:8]
        self._sub: dict[str, bytes] = {}

    def sign(self, purpose: str, value: Any) -> str:
        sub = self._sub.get(purpose)
        if sub is None:
            sub = self._sub[purpose] = hmac.new(self._k, b"jtdt-integrity\0" + purpose.encode("ascii"),
                                                hashlib.sha256).digest()
        return f"{self.kid}:{hmac.new(sub, canonical(value), hashlib.sha256).hexdigest()}"

    def check(self, purpose: str, value: Any, tag: Any) -> str:
        if not isinstance(tag, str) or not tag:
            return "unsigned"
        want = self.sign(purpose, value)
        if hmac.compare_digest(want.encode(), tag.encode("utf-8", "replace")):
            return "ok"
        return "changed" if tag.split(":", 1)[0] == self.kid else "other_key"


def key_id() -> str:
    return Signer().kid


def sign(purpose: str, value: Any) -> str:
    """`purpose` 分開用途：某一處的簽章拿到別處不會通過。"""
    return Signer().sign(purpose, value)


def check(purpose: str, value: Any, tag: Any) -> str:
    """`ok` 沒有變、`changed` 內容或簽章被改過、`other_key` 是別把金鑰簽的、`unsigned` 沒有簽章。"""
    return Signer().check(purpose, value, tag)


def status(purpose: str, value: Any, tag: Any) -> str:
    """同 `check`，金鑰讀不到時回 `no_key` 而不是丟例外（給要照常顯示資料的地方用）。"""
    try:
        return check(purpose, value, tag)
    except IntegrityKeyError:
        return "no_key"


# ------------------------------------------------------------------ 發現異常時

NOTIFY_EVERY = 1800.0
_notified: dict[str, float] = {}
_LOCK = threading.Lock()


def alert(kind: str, subject: str, lines: list[str]) -> None:
    """通知管理員（同一類 30 分鐘最多一次）。稽核由呼叫端記。"""
    now = time.time()
    with _LOCK:
        if now - _notified.get(kind, 0) < NOTIFY_EVERY:
            return
        _notified[kind] = now
    from . import admin_notify
    threading.Thread(target=admin_notify.send, args=(subject, "\n".join(lines)), daemon=True,
                     name="integrity-notify").start()


def report(area: str, target: str, why: str, *, username: str = "", ip: str = "", **details: Any) -> None:
    """有人打開或使用一份內容對不起來的公文：記稽核、通知管理員。"""
    from . import audit_db
    audit_db.log_event("integrity_failed", username=username, ip=ip, target=target,
                       details={"area": area, "status": why, **details})
    alert(f"content-{area}", f"jt-doc-tools 有{area}的內容沒有通過完整性檢查", [
        f"編號：{target}", "存在主機上的內容跟當時的紀錄對不起來，已經停止使用這一件。",
        "詳細內容見稽核記錄（integrity_failed）。"])
