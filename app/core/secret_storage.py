"""設定檔裡的連線密碼要不要加密存放（v1.17.76，選用、預設不啟用）。

涵蓋兩個原本以明文（檔案權限 0600）存放的欄位：

* LDAP / AD 服務帳號的綁定密碼（`auth_settings.json` 的 `ldap.service_password`）
* 遠端 GPU OCR 伺服器的存取權杖（`ocr_remote.json` 的 `token`）

**預設不啟用**（使用者 2026-12-18：「影響太大」）。打開之後，加密用的是全站同一把
金鑰 `data/.session_secret`（`secret_box`）；那個檔案遺失或換掉，這兩個欄位就解不開，
LDAP / AD 登入與遠端 OCR 會停擺到管理員重新輸入為止。所以：

* 升級不動既有設定；管理員在「認證設定」頁自己打開。
* 打開時把現有的明文加密寫回；關掉時解密寫回。
* 加密後的值帶 `enc:v1:` 前綴、存在原本的欄位裡 —— 讀取端看前綴決定要不要解密，
  所以開關的狀態跟檔案內容對不上（例如從備份還原、救援指令寫過檔）也照樣讀得到。
* 讀取一律在設定模組裡解密（`auth_settings.get()`、`ocr_remote_settings.get()`），
  其他地方拿到的都是明文，不用改。
* 解不開時回空字串（當成沒設定），設定頁講出來，請管理員重新輸入；不讓整頁壞掉。
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from . import atomic_json, secret_box

PREFIX = "enc:v1:"
_LOCK = threading.RLock()


def _path() -> Path:
    from ..config import settings
    return Path(settings.data_dir) / "secret_storage.json"


def enabled() -> bool:
    try:
        d = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(d, dict) and bool(d.get("encrypt_secrets"))


def is_wrapped(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def unwrap(value: Any, *, label: str = "") -> str:
    """檔案裡的值 → 明文。沒有前綴的就是明文；解不開回空字串。"""
    if not isinstance(value, str) or not value:
        return ""
    if not value.startswith(PREFIX):
        return value
    return secret_box.decrypt(value[len(PREFIX):], label=label)


def wrap(value: Any) -> str:
    """明文 → 要寫進檔案的值。開關關著就原樣寫明文；已經是密文的先解開再依開關決定。"""
    plain = unwrap(value)
    if not plain:
        return ""
    if not enabled():
        return plain
    return PREFIX + secret_box.encrypt(plain)


def readable(value: Any) -> bool:
    """有值而且讀得出來（密文解得開，或本來就是明文）。"""
    if not isinstance(value, str) or not value:
        return False
    return bool(unwrap(value))


# --------------------------------------------------------------------------------- 狀態與套用

def _fields() -> list[tuple[str, str, Any]]:
    """（代號, 名稱, 檔案裡的原始值）。直接讀檔，才看得出現在是明文還是密文。"""
    from ..config import settings
    out: list[tuple[str, str, Any]] = []
    try:
        a = json.loads((Path(settings.data_dir) / "auth_settings.json").read_text(encoding="utf-8"))
        raw = ((a or {}).get("ldap") or {}).get("service_password", "")
    except (OSError, ValueError, AttributeError):
        raw = ""
    out.append(("ldap", "LDAP / AD 服務帳號密碼", raw))
    try:
        from . import ocr_remote_settings
        o = json.loads(ocr_remote_settings._FILE.read_text(encoding="utf-8"))
        raw = (o or {}).get("token", "")
    except (OSError, ValueError, AttributeError):
        raw = ""
    out.append(("ocr_remote", "遠端 OCR 伺服器權杖", raw))
    return out


def status() -> dict:
    fields = []
    for key, name, raw in _fields():
        has = isinstance(raw, str) and bool(raw)
        fields.append({
            "key": key, "name": name, "set": has,
            "encrypted": is_wrapped(raw),
            # 有值卻解不開＝金鑰換過或檔案來自別台：要請管理員重新輸入
            "unreadable": has and not readable(raw),
        })
    return {"enabled": enabled(), "fields": fields}


def apply() -> dict:
    """把兩個欄位照目前的開關重新寫一次（打開＝加密、關掉＝解密）。解不開的不動。"""
    from . import auth_settings, ocr_remote_settings
    with _LOCK:
        auth_settings.resave_secrets()
        ocr_remote_settings.resave_secrets()
    return status()


def set_enabled(on: bool) -> dict:
    with _LOCK:
        atomic_json.write_json(_path(), {"encrypt_secrets": bool(on)}, mode=0o600)
        return apply()
