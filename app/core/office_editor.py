"""辦公文件編輯器（office-editor）：jt-doc-tools 當 WOPI 檔案主機，讓網頁 Office 伺服器
（Collabora Online / OxOOL / NCODS）在瀏覽器裡開工作區的辦公文件。規格 `docs-share/web-office/spec-v1.md`。

這支模組放「設定、伺服器的 discovery、權杖、簽章、鎖」—— 跟 HTTP 無關的部分，好測。
WOPI 端點在 `app/web/wopi_routes.py`，工具頁在 `app/tools/office_editor/`。

## 安全的四道（WOPI 端點每一支都要全部過）

1. **查詢字串只收 `access_token`（＋`access_token_ttl`、`permission`）**，各一次、值不含 `/ ? %`。
   網頁 Office 伺服器用 WOPISrc 推「這是哪一份文件」，多出來的查詢參數可能讓兩份文件撞在一起
   （Euro-Office 9.3.8 就是這樣讓人加入別人的編輯工作階段；我們不接那套，但不留這條路）。
2. **權杖**：HMAC-SHA256，綁使用者、檔案（含擁有者）、模式、伺服器、WOPI 基底網址、到期。
3. **簽章**：`X-WOPI-Proof`（或輪換用的 `X-WOPI-ProofOld`）用伺服器 discovery 的公鑰驗，時間戳 20 分鐘內。
   權杖被偷走也不夠：沒有伺服器的私鑰簽不出來。
4. **來源 IP**：每台伺服器各自的允許清單，只收清單裡的（留空＝這台的讀寫一律拒絕）。

檔案代號 `u<帳號>-<32 位十六進位>` 長度固定，任兩個都不會一個是另一個的開頭 —— NCODS（Euro-Office 9.3.8）
用 WOPISrc 最後一段當文件代號、列印端點又收「開頭相同」的代號，代號互為前綴就可能讀到別人的文件
（jt-zbr-doc 為此在代號後面加結尾符；我們的代號本來就不會互為前綴，見測試）。

失敗一律回同一種錯（401 / 404），原因只記在稽核，不告訴呼叫端。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from . import atomic_json

log = logging.getLogger(__name__)

TOOL_ID = "office-editor"

#: 伺服器類型（顯示用；兩種都是標準 WOPI）
KINDS = {"cool": "Collabora Online (COOL)", "oxool": "OxOffice Online (OxOOL)",
         "ncods": "Nextcloud Office Document Server (NCODS)"}

#: 可以開的副檔名＝工作區收的辦公文件（舊格式 .doc / .xls / .ppt 從 v1.17.65 起工作區也收，判斷在 `cfb`）。
#: 能不能「編輯」由各台伺服器的 discovery 決定（例如 NCODS 對舊格式只給檢視）。
EDIT_EXTS = (".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".doc", ".xls", ".ppt")

#: 簽章時間戳允許的誤差（MS-WOPI 建議 20 分鐘）
PROOF_MAX_AGE = 20 * 60

#: 鎖的時效（MS-WOPI：30 分鐘）
LOCK_TTL = 30 * 60

#: discovery 的快取時間（伺服器換鑰匙時最慢這麼久才讀到新的；簽章驗不過也會立刻重讀一次）
DISCOVERY_TTL = 60 * 60

#: 有多台伺服器時怎麼挑：
#: priority＝依清單順序，第一台能處理這種格式、沒掛、沒滿的；balance＝開著最少文件的那台；
#: by_format＝只用勾了這種格式的伺服器，依清單順序；fixed＝只用勾了「使用」的伺服器，依清單順序（維護時用）。
#: 每一種都會略過掛掉或滿了的，換下一台。
STRATEGIES = ("priority", "balance", "by_format", "fixed")

#: 每台伺服器同時開著的文件上限預設值；一個帳號最多佔四分之一（最多 10 份），一個人塞不滿
DEFAULT_MAX_DOCS = 50

_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    #: [{"id", "name", "kind", "url", "enabled", "allowed_ips", "max_docs", "use", "formats"}]，清單順序＝優先順序；
    #: url 只存 scheme://host[:port]；allowed_ips 必填（空的話這台的讀寫一律拒絕）
    "servers": [],
    "strategy": "priority",
    #: 網頁 Office 伺服器回連 jt-doc-tools 用的網址（scheme://host[:port]）；空＝用站台網址
    "wopi_base": "",
    "token_hours": 10,
    "updated_at": 0.0,
}

_LOCK = threading.Lock()
_cache: Optional[dict[str, Any]] = None


class OfficeEditorError(Exception):
    def __init__(self, code: str, status: int = 400, detail: str = ""):
        super().__init__(code)
        self.code = code
        self.status = status
        self.detail = detail


MESSAGES = {
    "DISABLED": "辦公文件編輯器沒有啟用，請管理員到「設定 → 辦公文件編輯器設定」啟用。",
    "AUTH_REQUIRED": "要先啟用登入（設定 → 認證設定）才能啟用辦公文件編輯器。",
    "NO_SERVER": "還沒有設定網頁 Office 伺服器。",
    "BAD_URL": "網址格式不對（只收 http / https，不可以帶帳號密碼）。",
    "BAD_KIND": "伺服器類型只能是 Collabora Online (COOL)、OxOffice Online (OxOOL) 或 Nextcloud Office Document Server (NCODS)。",
    "BAD_NAME": "名稱不可以空白，最長 40 個字。",
    "BAD_IP": "允許的來源 IP 格式不對（IP 或網段，例如 192.0.2.10 或 192.0.2.0/24）。",
    "BAD_HOURS": "權杖時效要在 1 到 24 小時之間。",
    "NO_WOPI_BASE": "不知道網頁 Office 伺服器要用哪個網址連回本站：請填「本站給網頁 Office 伺服器的網址」或通知設定的站台網址。",
    "DISCOVERY_FAILED": "讀不到網頁 Office 伺服器的設定（/hosting/discovery）。",
    "UNSUPPORTED_EXT": "這種檔案不能用辦公文件編輯器開。",
    "SERVER_CANNOT": "網頁 Office 伺服器沒有提供這種檔案的編輯。",
    "SERVER_ORIGIN": "網頁 Office 伺服器回報的編輯網址跟設定的伺服器網址不同（COOL / OxOOL 檢查 server_name 與 ssl.termination，NCODS 檢查 wopi.host），為了不把權杖送到別處，不開啟。",
    "NOT_FOUND": "檔案不存在。",
    "BAD_MODE": "模式只能是 edit 或 view。",
    "BAD_MAX_DOCS": "同時開檔上限要在 1 到 10000 之間。",
    "BAD_THEME": "佈景主題只能用英文字母、數字、底線、連字號（最多 32 個字）。",
    "BAD_STRATEGY": "策略只能是優先順序、平均分配、依格式或固定。",
    "NO_AVAILABLE_SERVER": "目前沒有可用的網頁 Office 伺服器（都沒開、連不上、已滿或不支援這種格式），請稍後再試或通知管理員。",
    "BOUND_SERVER_DOWN": "這份文件正在另一台網頁 Office 伺服器上編輯，那一台目前連不上；請稍後再試。",
}


def message(code: str) -> str:
    return MESSAGES.get(code, code)


# --------------------------------------------------------------------------- #
# 設定
# --------------------------------------------------------------------------- #

def _path() -> Path:
    from ..config import settings
    return settings.data_dir / "office_editor.json"


def _key_path() -> Path:
    from ..config import settings
    return settings.data_dir / "office_editor.key"


def get() -> dict[str, Any]:
    global _cache
    with _LOCK:
        if _cache is not None:
            return json.loads(json.dumps(_cache))
        data = dict(_DEFAULTS)
        p = _path()
        if p.exists():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    data.update({k: raw[k] for k in _DEFAULTS if k in raw})
                    data["servers"] = [_upgrade_server(x, raw.get("allowed_ips")) for x in data["servers"]
                                       if isinstance(x, dict)]
                    from .url_safety import repair_ipv6_base
                    data["wopi_base"] = repair_ipv6_base(str(data["wopi_base"] or "")) or data["wopi_base"]
            except Exception:                       # noqa: BLE001 —— 讀不出來就當沒啟用（預設關閉）
                log.warning("office_editor.json 讀不出來，當作未啟用", exc_info=True)
                data = dict(_DEFAULTS)
        _cache = data
        return json.loads(json.dumps(data))


def _upgrade_server(x: dict, old_ips=None) -> dict:
    """舊版（v1.17.64 試做第一版）只有一份全站的允許來源 IP、伺服器沒有啟用 / 上限 / 格式欄位 —— 補上。"""
    from .url_safety import repair_ipv6_base
    y = dict(x)
    y["url"] = repair_ipv6_base(str(y.get("url") or "")) or y.get("url")
    y.setdefault("enabled", True)
    if "allowed_ips" not in y:
        y["allowed_ips"] = [str(i) for i in (old_ips or [])]
    y.setdefault("max_docs", DEFAULT_MAX_DOCS)
    y.setdefault("use", True)
    y.setdefault("formats", list(EDIT_EXTS))
    y.setdefault("theme", "")
    return y


def _auth_enabled() -> bool:
    try:
        from . import auth_settings
        return bool(auth_settings.is_enabled())
    except Exception:                               # noqa: BLE001
        return False


def is_enabled() -> bool:
    """功能開著、而且登入也開著（權杖要綁使用者；沒有登入就沒有「誰」）。"""
    s = get()
    return bool(s["enabled"]) and _auth_enabled()


def is_ready() -> bool:
    """工具頁可以用：啟用＋至少一台啟用中的伺服器。"""
    return is_enabled() and any(x.get("enabled", True) for x in get()["servers"])


_NAME_CTRL = re.compile(r"[\x00-\x1f\x7f]")


def clean_server(item: dict) -> dict:
    from .url_safety import safe_remote_base_url
    name = _NAME_CTRL.sub(" ", str(item.get("name") or "")).strip()
    if not name or len(name) > 40:
        raise OfficeEditorError("BAD_NAME")
    kind = str(item.get("kind") or "").strip().lower()
    if kind not in KINDS:
        raise OfficeEditorError("BAD_KIND")
    try:
        url = safe_remote_base_url(str(item.get("url") or ""))
    except ValueError:
        raise OfficeEditorError("BAD_URL")
    sid = str(item.get("id") or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9]{8,32}", sid):
        sid = secrets.token_hex(6)
    try:
        max_docs = int(item.get("max_docs", DEFAULT_MAX_DOCS))
    except (TypeError, ValueError):
        raise OfficeEditorError("BAD_MAX_DOCS")
    if not 1 <= max_docs <= 10000:
        raise OfficeEditorError("BAD_MAX_DOCS")
    formats = [f for f in (item.get("formats") if isinstance(item.get("formats"), list) else EDIT_EXTS)
               if f in EDIT_EXTS]
    # 佈景主題（選填，COOL / OxOOL）：開編輯器時多送表單欄位 `theme`，伺服器開著 use_integration_theme 時
    # 改載入 browser/dist/<主題>/branding-*.css（例如讓共編的名字標籤一直顯示、字放大）。
    # 主題目錄不存在時編輯器會載不到樣式 → 一定是選填、預設空白；只收英數、底線、連字號
    theme = str(item.get("theme") or "").strip()
    if theme and not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", theme):
        raise OfficeEditorError("BAD_THEME")
    return {"id": sid, "name": name, "kind": kind, "url": url, "theme": theme,
            "enabled": bool(item.get("enabled", True)),
            "allowed_ips": clean_ips(item.get("allowed_ips") or []),
            "max_docs": max_docs, "use": bool(item.get("use", True)),
            "formats": sorted(set(formats), key=EDIT_EXTS.index)}


def clean_ips(items) -> list[str]:
    out: list[str] = []
    for raw in items or []:
        v = str(raw or "").strip()
        if not v:
            continue
        try:
            net = ipaddress.ip_network(v, strict=False)
        except ValueError:
            raise OfficeEditorError("BAD_IP", detail=v[:60])
        s = str(net) if net.num_addresses > 1 else str(net.network_address)
        if s not in out:
            out.append(s)
    if len(out) > 50:
        raise OfficeEditorError("BAD_IP", detail="too many")
    return out


def save(new: dict) -> dict:
    """存設定（管理頁 / API）。回存好的設定。"""
    global _cache
    cur = get()
    data = dict(cur)
    if "enabled" in new:
        data["enabled"] = bool(new["enabled"])
    if "servers" in new:
        servers = [clean_server(x) for x in (new["servers"] or [])[:10] if isinstance(x, dict)]
        ids = [s["id"] for s in servers]
        if len(set(ids)) != len(ids):
            servers = [dict(s, id=secrets.token_hex(6)) if ids.count(s["id"]) > 1 else s for s in servers]
        data["servers"] = servers
    if "wopi_base" in new:
        wb = str(new.get("wopi_base") or "").strip()
        if wb:
            from .url_safety import safe_remote_base_url
            try:
                wb = safe_remote_base_url(wb)
            except ValueError:
                raise OfficeEditorError("BAD_URL")
        data["wopi_base"] = wb
    if "strategy" in new:
        st = str(new.get("strategy") or "")
        if st not in STRATEGIES:
            raise OfficeEditorError("BAD_STRATEGY")
        data["strategy"] = st
    if "token_hours" in new:
        try:
            h = int(new.get("token_hours"))
        except (TypeError, ValueError):
            raise OfficeEditorError("BAD_HOURS")
        if not 1 <= h <= 24:
            raise OfficeEditorError("BAD_HOURS")
        data["token_hours"] = h
    if data["enabled"] and not _auth_enabled():
        raise OfficeEditorError("AUTH_REQUIRED")
    data["updated_at"] = time.time()
    with _LOCK:
        atomic_json.write_json(_path(), data, mode=0o600)
    settings_changed()
    return get()


def settings_changed() -> None:
    """設定檔換過了（儲存、匯入備份）：記憶體裡照舊設定算出來的都放掉。"""
    global _cache
    with _LOCK:
        _cache = None
    _discovery.clear()
    # 管理員改了伺服器或策略：沒鎖住的綁定放掉（下次開照新規則挑）；鎖住的留著（正在編輯，換台會各存各的）
    with _route_guard:
        for k in [k for k in _bindings if not lock_server(k)]:
            _bindings.pop(k, None)
        _health.clear()


def server(sid: str) -> Optional[dict]:
    for s in get()["servers"]:
        if s["id"] == sid:
            return s
    return None


def default_server() -> Optional[dict]:
    s = [x for x in get()["servers"] if x.get("enabled", True)]
    return s[0] if s else None


def wopi_base(request=None) -> str:
    return wopi_base_source(request)[0]


def wopi_base_source(request=None) -> tuple[str, str]:
    """回 (網址, 來源)；來源是 setting / site_url / direct / none；broken＝填過但格式不對，要重填。

    網頁 Office 伺服器回連本站的網址：設定值 → 站台網址 → 這次連線確實連到的本機位址。

    權杖會照這個網址送出去，所以**不可以直接用請求的 Host**（那是用戶端自己填的）。兩項都沒設定時，
    只收「Host 就是這台主機自己」的情況（`_direct_base`）；其他回空字串，請管理員填。"""
    from .url_safety import safe_remote_base_url
    s = get()
    if s["wopi_base"]:
        try:
            return safe_remote_base_url(s["wopi_base"]), "setting"
        except ValueError:
            return "", "broken"
    try:
        from . import notify_settings
        su = (notify_settings.get().get("site_url") or "").strip()
        if su:
            return safe_remote_base_url(su), "site_url"
    except Exception:                               # noqa: BLE001
        pass
    here = _direct_base(request) if request is not None else ""
    return (here, "direct") if here else ("", "none")


def _direct_base(request) -> str:
    """直接用這台主機的 IP（或主機名稱）連進來時的網址；對不上就回空字串。

    IP 跟這條連線在本機這一端的位址比（作業系統給的，用戶端改不了）；本機迴路位址不算：
    那是反向代理轉進來的，文件伺服器也連不到。"""
    import socket
    from urllib.parse import urlsplit
    from ..mcp.server import request_base
    base = request_base(request)
    host = (urlsplit(base).hostname or "").lower() if base else ""
    if not host:
        return ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        name = socket.gethostname().lower()
        return base if host in {name, name.split(".", 1)[0]} and host != "localhost" else ""
    try:
        local = ipaddress.ip_address(str((request.scope.get("server") or ("",))[0]))
    except ValueError:
        return ""
    local = getattr(local, "ipv4_mapped", None) or local
    return base if ip == local and not ip.is_loopback else ""


# --------------------------------------------------------------------------- #
# 權杖金鑰（獨立檔、0600，不進設定備份）
# --------------------------------------------------------------------------- #

_key_lock = threading.Lock()


def _secret() -> bytes:
    p = _key_path()
    with _key_lock:
        if p.exists():
            try:
                k = bytes.fromhex(p.read_text(encoding="utf-8").strip())
                if len(k) >= 32:
                    return k
            except ValueError:
                pass
        k = secrets.token_bytes(32)
        atomic_json.write_text(p, k.hex(), mode=0o600)
        return k


# --------------------------------------------------------------------------- #
# 檔案鍵：u<使用者 id>-<工作區檔案 id>
# --------------------------------------------------------------------------- #

FILE_KEY_RE = re.compile(r"^u([1-9][0-9]{0,9})-([0-9a-f]{32})$")


def file_key(user_id: int, file_id: str) -> str:
    return f"u{int(user_id)}-{file_id}"


def split_key(key: str) -> Optional[tuple[int, str]]:
    m = FILE_KEY_RE.match(key or "")
    if not m:
        return None
    return int(m.group(1)), m.group(2)


# --------------------------------------------------------------------------- #
# 權杖
# --------------------------------------------------------------------------- #

def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


@dataclass
class Grant:
    user_id: int
    key: str
    mode: str          # edit / view
    server_id: str
    base: str          # WOPI 基底網址（驗簽章時組網址用）
    origin: str        # 使用者瀏覽器的來源（PostMessageOrigin）
    exp: int
    label: str = ""
    sid: str = ""      # 編輯工作階段（管理員可以強制中止）
    share: str = ""    # 經工作區分享開的（共編）：分享編號；每次 WOPI 都重新檢查這個人還有沒有編輯權


def issue_token(user_id: int, key: str, mode: str, server_id: str, base: str,
                origin: str, label: str = "", sid: str = "", share: str = "") -> tuple[str, int]:
    """回（權杖, 到期的毫秒時間戳）。`user_id` 是**操作者**；`key` 是檔案（擁有者的工作區）。
    兩者不同的只能是經工作區分享開的（`share` 必填，WOPI 每次都重新確認分享還有效、這個人還有編輯權）。"""
    if mode not in ("edit", "view"):
        raise OfficeEditorError("BAD_MODE")
    exp = int(time.time()) + int(get()["token_hours"]) * 3600
    payload = {"u": int(user_id), "k": key, "m": mode, "s": server_id, "b": base,
               "o": origin, "e": exp, "l": label[:120], "n": secrets.token_hex(4), "i": sid}
    if share:
        payload["h"] = share
    body = _b64(json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("ascii"))
    sig = _b64(hmac.new(_secret(), body.encode("ascii"), hashlib.sha256).digest())
    return f"{body}.{sig}", exp * 1000


_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,4000}\.[A-Za-z0-9_-]{43}$")


def check_token(token: str) -> Optional[Grant]:
    if not _TOKEN_RE.match(token or ""):
        return None
    body, sig = token.split(".", 1)
    want = _b64(hmac.new(_secret(), body.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(want, sig):
        return None
    try:
        p = json.loads(_unb64(body))
        g = Grant(user_id=int(p["u"]), key=str(p["k"]), mode=str(p["m"]), server_id=str(p["s"]),
                  base=str(p["b"]), origin=str(p["o"]), exp=int(p["e"]), label=str(p.get("l") or ""),
                  sid=str(p.get("i") or ""), share=str(p.get("h") or ""))
    except Exception:                               # noqa: BLE001
        return None
    if g.exp < time.time() or g.mode not in ("edit", "view") or not FILE_KEY_RE.match(g.key):
        return None
    return g


# --------------------------------------------------------------------------- #
# 查詢字串
# --------------------------------------------------------------------------- #

_QS_VALUE_RE = re.compile(r"^[A-Za-z0-9._-]{1,4096}$")


#: COOL / OxOOL 重新連線（例如伺服器重啟後）會多帶 `permission=edit|readonly|view`（2026-12-11 正式機的 OxOOL 升到
#: 5.0.4 後實際看到，jt-zbr-doc 也照這樣放行）。只是伺服器自己報的狀態，**不給任何權限**：讀寫照權杖的模式。
_PERMISSION_VALUES = ("edit", "readonly", "view")


def parse_query(raw: str) -> Optional[dict[str, str]]:
    """只收 `access_token`（＋`access_token_ttl`、`permission`），各一次、值只能是固定的字元。其他一律 None。"""
    if not raw or len(raw) > 5000:
        return None
    out: dict[str, str] = {}
    for part in raw.split("&"):
        if "=" not in part:
            return None
        k, v = part.split("=", 1)
        if k not in ("access_token", "access_token_ttl", "permission") or k in out:
            return None
        if k == "permission":
            if v not in _PERMISSION_VALUES:
                return None
        elif not _QS_VALUE_RE.match(v):
            return None
        out[k] = v
    if "access_token" not in out:
        return None
    if "access_token_ttl" in out and not out["access_token_ttl"].isdigit():
        return None
    return out


# --------------------------------------------------------------------------- #
# discovery（編輯網址、簽章公鑰）
# --------------------------------------------------------------------------- #

@dataclass
class Discovery:
    actions: dict[str, dict[str, str]] = field(default_factory=dict)   # ext -> {edit/view: urlsrc}
    keys: list[Any] = field(default_factory=list)                      # [current, old]（RSA 公鑰）
    fetched_at: float = 0.0
    product: str = ""
    #: 程式家族，只看 urlsrc 的路徑：Euro-Office / ONLYOFFICE 一族在 `/hosting/wopi/` 底下＝"eo"，其他＝""
    family: str = ""


_discovery: dict[str, Discovery] = {}
_disc_lock = threading.Lock()


def _rsa_key(modulus_b64: str, exponent_b64: str):
    from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicNumbers
    n = int.from_bytes(base64.b64decode(modulus_b64), "big")
    e = int.from_bytes(base64.b64decode(exponent_b64), "big")
    return RSAPublicNumbers(e, n).public_key()


def parse_discovery(xml_bytes: bytes) -> Discovery:
    from defusedxml import ElementTree as ET
    root = ET.fromstring(xml_bytes)
    d = Discovery(fetched_at=time.time())
    for app in root.iter("app"):
        for act in app.iter("action"):
            ext = "." + (act.get("ext") or "").lower().strip(".")
            name = (act.get("name") or "").lower()
            urlsrc = act.get("urlsrc") or ""
            if ext == "." or name not in ("edit", "view") or not urlsrc.startswith(("http://", "https://")):
                continue
            d.actions.setdefault(ext, {})[name] = urlsrc
    from urllib.parse import urlsplit
    if any("/hosting/wopi/" in urlsplit(u).path for a in d.actions.values() for u in a.values()):
        d.family = "eo"
    pk = root.find(".//proof-key")
    if pk is not None:
        for m, e in (("modulus", "exponent"), ("oldmodulus", "oldexponent")):
            if pk.get(m) and pk.get(e):
                try:
                    d.keys.append(_rsa_key(pk.get(m), pk.get(e)))
                except Exception:                   # noqa: BLE001
                    log.warning("discovery 的 %s 讀不出來", m)
    return d


class _TooLarge(Exception):
    pass


def _get_limited(url: str, max_bytes: int, *, total: float = 20.0) -> tuple[int, bytes]:
    """讀網頁 Office 伺服器的小檔案：邊收邊數，太大或太久就停（不是整份收完才量）。不跟轉址。"""
    import httpx
    deadline = time.monotonic() + total
    buf = bytearray()
    with httpx.stream("GET", url, timeout=10.0, follow_redirects=False) as r:
        for chunk in r.iter_bytes():
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise _TooLarge()
            if time.monotonic() > deadline:
                raise TimeoutError()
        return r.status_code, bytes(buf)


def fetch_discovery(srv: dict, *, force: bool = False) -> Discovery:
    with _disc_lock:
        d = _discovery.get(srv["id"])
        if d and not force and time.time() - d.fetched_at < DISCOVERY_TTL:
            return d
    from .url_safety import safe_remote_base_url
    try:
        base = safe_remote_base_url(srv["url"])
    except ValueError:
        raise OfficeEditorError("BAD_URL") from None
    try:
        status, content = _get_limited(f"{base}/hosting/discovery", 2 * 1024 * 1024)
        if status != 200:
            raise OfficeEditorError("DISCOVERY_FAILED", 502, f"HTTP {status}")
        d = parse_discovery(content)
    except OfficeEditorError:
        raise
    except _TooLarge:
        raise OfficeEditorError("DISCOVERY_FAILED", 502, "too large")
    except Exception as exc:                        # noqa: BLE001
        raise OfficeEditorError("DISCOVERY_FAILED", 502, f"{type(exc).__name__}")
    with _disc_lock:
        _discovery[srv["id"]] = d
    return d


def capabilities(srv: dict) -> dict:
    """伺服器自報的產品名與版本（COOL / OxOOL 都有 /hosting/capabilities）；讀不到回空。"""
    from .url_safety import safe_remote_base_url
    try:
        status, content = _get_limited(f"{safe_remote_base_url(srv['url'])}/hosting/capabilities", 200_000)
        if status == 200:
            j = json.loads(content)
            if isinstance(j, dict):
                return {k: j.get(k) for k in ("productName", "productVersion", "productVersionHash",
                                              "hasProxyPrefix", "hasWOPIExtendedData") if k in j}
    except Exception:                               # noqa: BLE001
        pass
    return {}


_PLACEHOLDER_RE = re.compile(r"<[^>]*>")


def same_origin(urlsrc: str, server_url: str) -> bool:
    """discovery 給的編輯網址跟設定的伺服器網址是不是同一個來源：權杖會用表單送到編輯網址，不同源就不送。"""
    from urllib.parse import urlsplit
    a, b = urlsplit(urlsrc), urlsplit(server_url)

    def origin(u):
        host = (u.hostname or "").lower()
        try:
            host = str(ipaddress.ip_address(host))          # 同一個 IPv6 位址有好幾種寫法
        except ValueError:
            pass
        return u.scheme.lower(), host, u.port or (443 if u.scheme.lower() == "https" else 80)
    try:
        return origin(a) == origin(b)
    except ValueError:
        return False


def action_url(urlsrc: str, wopi_src: str, lang: str = "") -> str:
    """把 discovery 的 urlsrc 組成編輯網址：去掉 `<…>` 佔位、加 WOPISrc（與介面語言）。"""
    from urllib.parse import quote
    u = _PLACEHOLDER_RE.sub("", urlsrc).rstrip("?&")
    sep = "&" if "?" in u else "?"
    u = f"{u}{sep}WOPISrc={quote(wopi_src, safe='')}"
    if lang:
        u += f"&lang={quote(lang, safe='')}"
    return u


def save_on_close(srv: dict, disc: Optional[Discovery] = None) -> bool:
    """NCODS（Euro-Office）的行為：管理員選了 ncods **而且** discovery 真的是 Euro-Office 一族才算。

    這一族只在最後一位編輯者關閉文件之後才存回來（之前不送「已存檔」、也不收 Action_Save），
    唯讀開啟要說 UserCanWrite=true＋ReadOnly=true（不然編輯器跳「檔案被鎖住或沒有權限」）。
    discovery 用快取的（WOPI 端點驗簽章時已經讀過，這裡不會再連線）；類型選錯（例如把 COOL 設成 ncods）
    或讀不到 discovery，一律照一般行為。
    """
    if srv.get("kind") != "ncods":
        return False
    d = disc if disc is not None else _discovery.get(srv.get("id", ""))
    if d is None:
        try:
            d = fetch_discovery(srv)
        except OfficeEditorError:
            return False
    return d.family == "eo"


def theme_param(srv: dict, disc: Optional[Discovery] = None) -> str:
    """編輯器跟著本站用淺色（使用者 2026-12-11）：COOL 用 darkTheme，Euro-Office 用 thm（1 淺、2 深），OxOOL 本來就淺色。"""
    if save_on_close(srv, disc):
        return "&thm=1"
    return "&darkTheme=false"


def same_time(a: str, b: str) -> bool:
    """WOPI 時間戳是不是同一個時間（到毫秒；格式不同也算，例如 Euro-Office 只給三位小數）。讀不出來就逐字比。"""
    def _p(x: str) -> Optional[int]:
        try:
            t = datetime.fromisoformat(x.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return int(t.timestamp() * 1000) if abs(t.timestamp()) < 1e11 else None
    pa, pb = _p(a), _p(b)
    if pa is None or pb is None:
        return a.strip() == b.strip()
    return pa == pb


CONFLICT_LABEL = "編輯衝突"


def conflict_name(name: str, ext: str, n: int = 1) -> str:
    """離開時存檔晚了一步的那份另存的名字：「報告.docx」→「報告 (編輯衝突).docx」、第二份「報告 (編輯衝突 2).docx」。"""
    base = name[:-len(ext)] if ext and name.lower().endswith(ext.lower()) else name
    suffix = f" ({CONFLICT_LABEL}{' ' + str(n) if n > 1 else ''})"
    return base[:200 - len(suffix) - len(ext)].rstrip() + suffix + ext


# --------------------------------------------------------------------------- #
# 簽章
# --------------------------------------------------------------------------- #

def _ticks_to_unix(ticks: int) -> float:
    return (ticks - 621355968000000000) / 1e7


def proof_message(token: str, url: str, timestamp: int) -> bytes:
    t = token.encode("utf-8")
    u = url.upper().encode("utf-8")
    return (len(t).to_bytes(4, "big") + t + len(u).to_bytes(4, "big") + u
            + (8).to_bytes(4, "big") + int(timestamp).to_bytes(8, "big", signed=True))


def _verify(key, sig_b64: str, msg: bytes) -> bool:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    try:
        key.verify(base64.b64decode(sig_b64), msg, padding.PKCS1v15(), hashes.SHA256())
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


def check_proof(srv: dict, token: str, url: str, headers) -> bool:
    """驗 `X-WOPI-Proof` / `X-WOPI-ProofOld`。驗不過時重讀一次 discovery（伺服器可能剛換鑰匙）。"""
    ts_raw = (headers.get("x-wopi-timestamp") or "").strip()
    proof = (headers.get("x-wopi-proof") or "").strip()
    proof_old = (headers.get("x-wopi-proofold") or "").strip()
    if not ts_raw.isdigit() or not proof or len(proof) > 2000 or len(proof_old) > 2000:
        return False
    ts = int(ts_raw)
    if abs(time.time() - _ticks_to_unix(ts)) > PROOF_MAX_AGE:
        return False
    msg = proof_message(token, url, ts)
    for force in (False, True):
        try:
            d = fetch_discovery(srv, force=force)
        except OfficeEditorError:
            return False
        if not d.keys:
            return False
        cur, old = d.keys[0], (d.keys[1] if len(d.keys) > 1 else None)
        # MS-WOPI：①新鑰驗 Proof ②新鑰驗 ProofOld（伺服器剛換鑰匙）③舊鑰驗 Proof（我們的快取比較新）
        if _verify(cur, proof, msg) or (proof_old and _verify(cur, proof_old, msg)) \
                or (old is not None and _verify(old, proof, msg)):
            return True
    return False


def ip_allowed(srv: dict, ip: str) -> bool:
    """這台伺服器的允許來源。**沒填＝一律拒絕**（預設拒絕）。"""
    nets = srv.get("allowed_ips") or []
    if not nets:
        return False
    try:
        a = ipaddress.ip_address((ip or "").strip())
    except ValueError:
        return False
    return any(a in ipaddress.ip_network(n, strict=False) for n in nets)


# --------------------------------------------------------------------------- #
# 鎖（記憶體；服務是單一行程）
# --------------------------------------------------------------------------- #

_locks: dict[str, tuple[str, float, str]] = {}
_locks_guard = threading.Lock()


def get_lock(key: str) -> str:
    with _locks_guard:
        v = _locks.get(key)
        if v and v[1] > time.time():
            return v[0]
        _locks.pop(key, None)
        return ""


def lock_op(key: str, op: str, lock: str, server_id: str, old: str = "") -> tuple[bool, str]:
    """取得 / 更新 / 放開鎖，**檢查與寫入在同一把鎖裡**（分開做的話，兩個同時的 LOCK 都會先看到沒鎖）。

    回（有沒有成功, 失敗時目前的鎖值）。鎖綁在拿到它的那台伺服器：值一樣但來自別台也算衝突，
    不然另一台拿到同一個字串就能更新、放開或蓋掉別人的鎖。`old` 是換鎖（UnlockAndRelock）的舊值。"""
    now = time.time()
    with _locks_guard:
        v = _locks.get(key)
        if v and v[1] <= now:
            _locks.pop(key, None)
            v = None
        cur = v[0] if v else ""
        mine = bool(v) and v[2] == server_id
        if op == "LOCK":
            ok = (mine and cur == old) if old else (not v or (mine and cur == lock))
        else:                                        # REFRESH_LOCK / UNLOCK
            ok = mine and cur == lock
        if not ok:
            return False, cur
        if op == "UNLOCK":
            _locks.pop(key, None)
        else:
            _locks[key] = (lock, now + LOCK_TTL, server_id)
        return True, lock


def lock_server(key: str) -> str:
    """鎖住這份文件的是哪一台伺服器（沒鎖回空字串）。"""
    with _locks_guard:
        v = _locks.get(key)
        return v[2] if v and v[1] > time.time() else ""


def set_lock(key: str, lock: str, server_id: str = "") -> None:
    with _locks_guard:
        _locks[key] = (lock, time.time() + LOCK_TTL, server_id)


def clear_lock(key: str) -> None:
    with _locks_guard:
        _locks.pop(key, None)


# --------------------------------------------------------------------------- #
# 檔案時間
# --------------------------------------------------------------------------- #

def iso_mtime(path: Path) -> str:
    st = path.stat()
    return datetime.fromtimestamp(st.st_mtime_ns / 1e9, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def version(path: Path) -> str:
    st = path.stat()
    return f"{st.st_mtime_ns:x}-{st.st_size:x}"


# --------------------------------------------------------------------------- #
# 多台伺服器：健康狀態、文件綁定、挑選
# --------------------------------------------------------------------------- #

#: 伺服器標成「掛了」之後多久再試一次
HEALTH_TTL = 45.0
#: 一份文件綁在某一台伺服器上：最後一次讀寫之後多久內，不管誰再開都導到同一台
#: （同一個帳號在兩台電腦開同一份＝同一個編輯工作階段，一起編輯；也不會兩台伺服器各存各的）
BIND_TTL = 20 * 60

_health: dict[str, tuple[str, float]] = {}          # server_id -> ("up" | "down", 時間)
_bindings: dict[str, dict] = {}                     # file_key -> {"server", "user", "seen"}
_route_guard = threading.Lock()
_file_locks: dict[str, threading.Lock] = {}


def _file_lock(key: str) -> threading.Lock:
    with _route_guard:
        lk = _file_locks.get(key)
        if lk is None:
            lk = _file_locks[key] = threading.Lock()
            if len(_file_locks) > 5000:              # 不讓它無限長大（鎖只在挑選那一下用到）
                for k in list(_file_locks)[:1000]:
                    if k != key:
                        _file_locks.pop(k, None)
        return lk


def mark_health(sid: str, up: bool) -> None:
    with _route_guard:
        _health[sid] = ("up" if up else "down", time.time())


def health(sid: str) -> str:
    """up / down / unknown（掛了超過 HEALTH_TTL 就當不知道，下次開檔會再試）。"""
    with _route_guard:
        v = _health.get(sid)
    if not v:
        return "unknown"
    if v[0] == "down" and time.time() - v[1] > HEALTH_TTL:
        return "unknown"
    return v[0]


def check_unknown() -> list[dict]:
    """設定頁打開時：狀態還是「尚未檢查」的伺服器（服務剛重啟、還沒人開過檔）各讀一次 discovery，
    結果記進健康狀態。只讀、不帶任何使用者資料；已經知道狀態的不重測。"""
    from concurrent.futures import ThreadPoolExecutor
    todo = [x for x in get()["servers"] if x.get("enabled", True) and health(x["id"]) == "unknown"]

    def one(srv):
        try:
            fetch_discovery(srv)
            mark_health(srv["id"], True)
        except OfficeEditorError:
            mark_health(srv["id"], False)
    if todo:
        with ThreadPoolExecutor(max_workers=min(4, len(todo))) as ex:
            list(ex.map(one, todo))
    return status()


def _fresh_bindings() -> dict[str, dict]:
    now = time.time()
    with _route_guard:
        for k in [k for k, b in _bindings.items() if now - b["seen"] > BIND_TTL]:
            _bindings.pop(k, None)
        return {k: dict(b) for k, b in _bindings.items()}


#: 沒有人開著、也沒有鎖的文件，最後一次讀寫之後還綁在那台多久：只是讓伺服器把關閉後的最後一次存檔送回來
#: （NCODS 最後一人關閉後才存，實測約一分鐘內）。原本一律綁 20 分鐘，管理員改了優先順序、
#: 沒人在編輯的文件還一直開在舊的那台（使用者 2026-12-13）。
RELEASE_GRACE = 120.0


def bound_server(key: str) -> str:
    """這份文件現在綁在哪一台：鎖住它的那台優先；其次是**有人開著**時最近有讀寫的那台；
    都關了之後只再留 `RELEASE_GRACE`，之後就照策略重新挑。"""
    ls = lock_server(key)
    if ls:
        return ls
    b = _fresh_bindings().get(key)
    if not b:
        return ""
    if participants(key) or time.time() - b["seen"] <= RELEASE_GRACE:
        return b["server"]
    return ""


def bind(key: str, sid: str, uid: int) -> None:
    with _route_guard:
        _bindings[key] = {"server": sid, "user": int(uid), "seen": time.time()}


def touch(key: str, sid: str, uid: int) -> None:
    """WOPI 每一次讀寫都更新綁定（只更新綁在同一台的；別台的讀者不搶綁定）。"""
    with _route_guard:
        b = _bindings.get(key)
        if b is None or b["server"] == sid:
            _bindings[key] = {"server": sid, "user": int(uid), "seen": time.time()}


def open_counts() -> tuple[dict[str, int], dict[tuple[str, int], int]]:
    """每台伺服器、每台每個人目前開著幾份（最近 BIND_TTL 內有讀寫的文件）。"""
    per_srv: dict[str, int] = {}
    per_user: dict[tuple[str, int], int] = {}
    for b in _fresh_bindings().values():
        per_srv[b["server"]] = per_srv.get(b["server"], 0) + 1
        per_user[(b["server"], b["user"])] = per_user.get((b["server"], b["user"]), 0) + 1
    return per_srv, per_user


def user_cap(max_docs: int) -> int:
    return max(1, min(10, int(max_docs) // 4))


def _supports(disc: Discovery, ext: str, mode: str) -> bool:
    acts = disc.actions.get(ext) or {}
    return "edit" in acts if mode == "edit" else bool(acts.get("view") or acts.get("edit"))


def candidates(ext: str) -> list[dict]:
    """依策略排好的候選伺服器（還沒看健康與滿不滿）。"""
    st = get()
    servers = [x for x in st["servers"] if x.get("enabled", True)]
    strategy = st.get("strategy", "priority")
    if strategy == "fixed":
        servers = [x for x in servers if x.get("use", True)]
    elif strategy == "by_format":
        servers = [x for x in servers if ext in (x.get("formats") or [])]
    elif strategy == "balance":
        per_srv, _ = open_counts()
        order = {x["id"]: i for i, x in enumerate(servers)}
        servers = sorted(servers, key=lambda x: (per_srv.get(x["id"], 0), order[x["id"]]))
    return servers


def choose(key: str, uid: int, ext: str, mode: str) -> tuple[dict, Discovery]:
    """挑一台伺服器開這份文件，並綁定。

    * 這份文件正綁在某一台（鎖住、或最近有讀寫）→ 一律用那一台（同一個帳號在兩台電腦開同一份＝同一個編輯工作階段）；
      那台連不上：有鎖就回 BOUND_SERVER_DOWN（換台會兩邊各存各的），沒鎖就放掉綁定重挑。
    * 其他：照策略排序，略過掛了的、滿了的（這台上限或一個人佔四分之一）、不支援這種格式的，連得上就用。
    同一份文件的挑選與綁定在同一把鎖裡做，兩個人同時開不會落到兩台。"""
    with _file_lock(key):
        servers = {x["id"]: x for x in get()["servers"] if x.get("enabled", True)}
        if not servers:
            raise OfficeEditorError("NO_SERVER", 409)
        bsid = bound_server(key)
        if bsid and bsid in servers:
            srv = servers[bsid]
            try:
                disc = fetch_discovery(srv)
                mark_health(bsid, True)
            except OfficeEditorError:
                mark_health(bsid, False)
                if lock_server(key):
                    raise OfficeEditorError("BOUND_SERVER_DOWN", 503)
                disc = None
            if disc is not None and _supports(disc, ext, mode):
                bind(key, bsid, uid)
                return srv, disc
        per_srv, per_user = open_counts()
        for srv in candidates(ext):
            sid = srv["id"]
            if health(sid) == "down":
                continue
            cap = int(srv.get("max_docs") or DEFAULT_MAX_DOCS)
            if per_srv.get(sid, 0) >= cap or per_user.get((sid, int(uid)), 0) >= user_cap(cap):
                continue
            try:
                disc = fetch_discovery(srv)
            except OfficeEditorError:
                mark_health(sid, False)
                continue
            mark_health(sid, True)
            if not _supports(disc, ext, mode):
                continue
            bind(key, sid, uid)
            return srv, disc
        raise OfficeEditorError("NO_AVAILABLE_SERVER", 503)


# --------------------------------------------------------------------------- #
# 編輯工作階段：誰在編輯什麼、強制中止（使用者 2026-12-11：要讓使用者馬上知道）
# --------------------------------------------------------------------------- #

#: 管理員按下強制中止後，給使用者的頁面多久時間先存檔再關（使用者那頁每 3 秒問一次狀態）
TERMINATE_GRACE = 20.0
#: 使用者那頁多久沒來問狀態，就當作頁面已經關了（清單上標「已離開」）
PAGE_GONE_AFTER = 30.0
SID_RE = re.compile(r"^[0-9a-f]{24}$")

_sessions: dict[str, dict] = {}
_sess_guard = threading.Lock()


def _revoked_path() -> Path:
    from ..config import settings
    return settings.data_dir / "office_editor_revoked.json"


def _load_revoked() -> dict[str, list]:
    """強制中止的工作階段：sid → [權杖到期時間, 從什麼時候起無效]。存檔：服務重啟之後收回的權杖照樣無效
    （按下中止那一刻就寫，不等使用者那頁回報 —— 那頁可能已經關了）。"""
    p = _revoked_path()
    try:
        raw = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except Exception:                               # noqa: BLE001 —— 讀不出來就當空的（權杖最多幾小時就自己到期）
        log.warning("office_editor_revoked.json 讀不出來", exc_info=True)
        raw = {}
    now = time.time()
    out = {}
    for k, v in (raw.items() if isinstance(raw, dict) else []):
        try:
            exp, at = (int(v[0]), float(v[1])) if isinstance(v, list) else (int(v), 0.0)
        except (TypeError, ValueError, IndexError):
            continue
        if isinstance(k, str) and SID_RE.match(k) and exp > now:
            out[k] = [exp, at]
    return out


_revoked: Optional[dict[str, list]] = None


def _revoke(sid: str, exp: int, at: Optional[float] = None) -> None:
    """記下「這個工作階段從 at 起無效」（at 不給＝現在）。已經記過、而且比較早生效的就不往後延。"""
    global _revoked
    when = time.time() if at is None else float(at)
    with _sess_guard:
        if _revoked is None:
            _revoked = _load_revoked()
        old = _revoked.get(sid)
        _revoked[sid] = [int(exp), min(when, old[1]) if old else when]
        now = time.time()
        _revoked = {k: v for k, v in _revoked.items() if v[0] > now}
        atomic_json.write_json(_revoked_path(), _revoked, mode=0o600)


#: 「關閉後才存」的伺服器（NCODS）：使用者那頁關掉編輯器之後，伺服器還要幾秒～約一分鐘才把內容存回來，
#: 強制中止時權杖要多留這麼久，不然那一次存檔會被擋掉（內容只剩在伺服器上）
EXIT_SAVE_GRACE = 120.0


#: 編輯工作階段也寫進資料目錄（v1.17.70）：服務重啟後「誰正在編輯」不會不見、頁面的輪詢也接得上
#: （原本只在記憶體，重新部署後頁面每 3 秒問一次都 404，卡片上看不到有人在編輯）。
#: 「頁面還開著」（page_seen）每 3 秒更新、不寫檔；讀回來時當作剛看到，頁面下一次輪詢就接上，關掉的 30 秒後自然消失。
_sess_loaded = False


def _sessions_path() -> Path:
    from ..config import settings
    return settings.data_dir / "office_editor_sessions.json"


def _ensure_sessions() -> None:
    global _sess_loaded
    if _sess_loaded:
        return
    with _sess_guard:
        if _sess_loaded:
            return
        _sess_loaded = True
        p = _sessions_path()
        try:
            raw = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
        except Exception:                           # noqa: BLE001 —— 讀不出來就當沒有（頁面重新開檔就有）
            log.warning("office_editor_sessions.json 讀不出來", exc_info=True)
            raw = {}
        now = time.time()
        for sid, v in (raw.items() if isinstance(raw, dict) else []):
            if not SID_RE.match(str(sid)) or not isinstance(v, dict) or float(v.get("exp") or 0) < now:
                continue
            try:
                v = {**v, "page_seen": now}
                v["user_id"] = int(v["user_id"])
                str(v["key"]), str(v["state"]), float(v["opened_at"])
            except Exception:                       # noqa: BLE001 —— 欄位不齊的那一筆略過
                continue
            _sessions.setdefault(str(sid), v)


def _persist_sessions() -> None:
    with _sess_guard:
        snap = {k: {kk: vv for kk, vv in v.items() if kk != "page_seen"}
                for k, v in _sessions.items() if v.get("state") != "closed"}
    try:
        atomic_json.write_json(_sessions_path(), snap)
    except Exception:                               # noqa: BLE001 —— 寫不進去不影響編輯（只是重啟後看不到誰在編輯）
        log.warning("office_editor_sessions.json 寫不進去", exc_info=True)


def new_session(user_id: int, label: str, key: str, file_name: str, srv: dict, mode: str, exp_ms: int,
                save_on_close: bool = False, share: str = "") -> str:
    _ensure_sessions()
    sid = secrets.token_hex(12)
    now = time.time()
    with _sess_guard:
        _sessions[sid] = {"sid": sid, "user_id": int(user_id), "user": label, "key": key, "file": file_name[:200],
                          "server_id": srv["id"], "server": srv["name"], "kind": srv["kind"], "mode": mode,
                          "opened_at": now, "last_wopi": 0.0, "page_seen": now, "state": "active",
                          "deadline": 0.0, "by": "", "saved": None, "exp": int(exp_ms // 1000),
                          "save_on_close": bool(save_on_close), "share": share}
        # 不讓它無限長大：權杖到期的、關掉很久的丟掉
        for k in [k for k, v in _sessions.items() if v["exp"] < now or v["state"] in ("closed",) and now - v["page_seen"] > 3600]:
            _sessions.pop(k, None)
    _persist_sessions()
    return sid


def session_info(sid: str) -> Optional[dict]:
    """這個工作階段的檔案代號、分享編號、操作者（給工具頁判斷分享還有效沒、列出一起編輯的人）。"""
    _ensure_sessions()
    with _sess_guard:
        v = _sessions.get(sid)
        return {k: v[k] for k in ("key", "share", "user_id", "state")} if v else None


def revoke_now(sid: str, by: str) -> bool:
    """分享被撤銷 / 到期 / 拿掉編輯權：這個人的權杖立刻無效（不給寬限期，之後的讀寫一律 401），
    頁面下一次輪詢收到 `revoked` 就關掉編輯畫面。WOPI 那邊本來就每次重新檢查分享，這裡是讓頁面知道。"""
    _ensure_sessions()
    now = time.time()
    with _sess_guard:
        v = _sessions.get(sid)
        if v is None or v["state"] == "revoked":
            return False
        v["state"] = "revoked"
        v["by"] = by[:120]
        v["deadline"] = now
        exp = v["exp"]
    _revoke(sid, exp, at=now)
    _persist_sessions()
    from . import doc_commit
    doc_commit.barrier(v["key"])                 # 正在寫的那一次寫完才算撤銷完成
    return True


def participants(key: str, exclude_sid: str = "") -> list[dict]:
    """這份文件現在有誰開著（編輯畫面還在輪詢、權杖沒到期、沒被中止）。給畫面顯示「一起編輯的人」。"""
    _ensure_sessions()
    now = time.time()
    seen: dict[int, dict] = {}
    with _sess_guard:
        for v in _sessions.values():
            if v["key"] != key or v["sid"] == exclude_sid or v["exp"] < now or v["state"] != "active":
                continue
            if now - v["page_seen"] > PAGE_GONE_AFTER:
                continue
            cur = seen.get(v["user_id"])
            if cur is None or (v["mode"] == "edit" and cur["mode"] != "edit"):
                seen[v["user_id"]] = {"user": v["user"], "mode": v["mode"], "since": v["opened_at"]}
    return sorted(seen.values(), key=lambda x: x["since"])


def editing_for_owner(owner_uid: int) -> dict[str, list[dict]]:
    """這個人工作區裡哪些檔案現在有人開著（file_id → 開著的人）。給「我的工作區」標「編輯中」。"""
    _ensure_sessions()
    prefix = f"u{int(owner_uid)}-"
    with _sess_guard:
        keys = {v["key"] for v in _sessions.values() if v["key"].startswith(prefix)}
    out = {}
    for k in keys:
        who = participants(k)
        if who:
            out[k[len(prefix):]] = who
    return out


#: 頭像顏色跟「我的帳號」那個圓圈一樣依帳號來源（static/css/generated-inline.css 的 av-*）
_AVATAR_COLORS = {"ldap": "#1e40af", "ad": "#7c3aed", "local": "#16a34a"}


def avatar_data_uri(user_id: int) -> str:
    """編輯器右上角使用者清單的頭像（WOPI `UserExtraInfo.avatar`）：jtdt 沒有存照片，
    跟「我的帳號」一樣畫縮寫圓圈（顯示名稱去掉空白取前兩個字、轉大寫，顏色依帳號來源）。
    用 data: 網址直接帶圖（COOL / OxOOL 的 CSP 都允許 data: 圖片），不另開端點、網址也不帶帳號資訊。"""
    import base64
    import html as _html
    from . import user_manager
    u = user_manager.get_by_id(int(user_id)) or {}
    name = str(u.get("display_name") or u.get("username") or "?")
    ini = ("".join(name.split())[:2] or "?").upper()
    color = _AVATAR_COLORS.get(str(u.get("source") or ""), "#64748b")
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" viewBox="0 0 64 64">'
           f'<circle cx="32" cy="32" r="32" fill="{color}"/>'
           '<text x="32" y="32" dy=".35em" text-anchor="middle" font-family="sans-serif" font-size="24" '
           f'font-weight="700" fill="#fff">{_html.escape(ini)}</text></svg>')
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode("utf-8")).decode("ascii")


def _state(v: dict, now: float) -> str:
    if v["state"] == "terminating" and now >= v["deadline"]:
        return "terminated"
    return v["state"]


def session_revoked(sid: str) -> bool:
    """WOPI 每一次都問：這個權杖的工作階段被中止了沒（中止中的寬限期內還算有效，讓使用者那頁先存檔）。"""
    _ensure_sessions()
    global _revoked
    if not sid:
        return False
    now = time.time()
    with _sess_guard:
        v = _sessions.get(sid)
        if v is not None and _state(v, now) == "terminated" and not v["save_on_close"]:
            return True                              # 關閉後才存的：照下面記的生效時間（多留存檔的時間）
        if _revoked is None:
            _revoked = _load_revoked()
        r = _revoked.get(sid)
        return bool(r) and now >= r[1]


def touch_session(sid: str) -> None:
    _ensure_sessions()
    with _sess_guard:
        v = _sessions.get(sid)
        if v is not None:
            v["last_wopi"] = time.time()


def page_poll(sid: str, user_id: int) -> Optional[dict]:
    """使用者那頁每 3 秒來問一次：回狀態（不是這個人的 → None）。順便記「頁面還開著」。"""
    _ensure_sessions()
    now = time.time()
    with _sess_guard:
        v = _sessions.get(sid)
        if v is None or v["user_id"] != int(user_id):
            return None
        v["page_seen"] = now
        st = _state(v, now)
        if st == "terminated" and v["state"] != "terminated":
            v["state"] = "terminated"
            done = True
        else:
            done = False
        out = {"state": st, "by": v["by"], "server": v["server"]}
    if done:
        _revoke(sid, v["exp"], at=now + (EXIT_SAVE_GRACE if v["save_on_close"] else 0.0))
        _persist_sessions()
    return out


def page_ack(sid: str, user_id: int, saved: bool) -> bool:
    """使用者那頁收到中止通知、存好檔（或存不了）之後回報：立刻收回權杖。"""
    _ensure_sessions()
    with _sess_guard:
        v = _sessions.get(sid)
        if v is None or v["user_id"] != int(user_id) or v["state"] not in ("terminating", "terminated"):
            return False
        v["state"] = "terminated"
        v["saved"] = bool(saved)
        exp = v["exp"]
        # 關閉後才存的伺服器：編輯畫面剛關，存檔還在路上 —— 多留一段時間給那一次存檔
        later = EXIT_SAVE_GRACE if v["save_on_close"] else 0.0
    _revoke(sid, exp, at=time.time() + later)
    _persist_sessions()
    return True


def page_close(sid: str, user_id: int) -> bool:
    """使用者自己關掉編輯畫面。"""
    _ensure_sessions()
    with _sess_guard:
        v = _sessions.get(sid)
        if v is None or v["user_id"] != int(user_id):
            return False
        if v["state"] == "active":
            v["state"] = "closed"
        v["page_seen"] = time.time()
    _persist_sessions()
    return True


def terminate(sid: str, by: str) -> Optional[dict]:
    """管理員強制中止：先標「中止中」，使用者那頁 3 秒內收到、先存檔再關；寬限期過了權杖一律無效。"""
    _ensure_sessions()
    now = time.time()
    with _sess_guard:
        v = _sessions.get(sid)
        if v is None or v["state"] not in ("active",):
            return None
        v["state"] = "terminating"
        v["deadline"] = now + TERMINATE_GRACE
        v["by"] = by[:120]
        out = dict(v)
    # 先寫進檔案：寬限期一到，就算服務重啟、沒人回報也無效（關閉後才存的伺服器再多留存檔的時間）
    _revoke(sid, out["exp"], at=out["deadline"] + (EXIT_SAVE_GRACE if out["save_on_close"] else 0.0))
    _persist_sessions()
    return out


def terminate_server(server_id: str, by: str) -> list[dict]:
    _ensure_sessions()
    with _sess_guard:
        sids = [k for k, v in _sessions.items() if v["server_id"] == server_id and v["state"] == "active"]
    return [x for x in (terminate(k, by) for k in sids) if x]


def list_sessions() -> list[dict]:
    """管理頁「正在編輯」：還沒關、權杖還沒到期的（頁面離開超過 PAGE_GONE_AFTER 的標「已離開」）。"""
    _ensure_sessions()
    now = time.time()
    out = []
    with _sess_guard:
        for v in _sessions.values():
            st = _state(v, now)
            if v["exp"] < now or st == "closed":
                continue
            if st in ("terminated", "revoked") and now - max(v["deadline"], v["page_seen"]) > 600:
                continue
            row = {k: v[k] for k in ("sid", "user", "file", "server", "kind", "mode", "opened_at", "last_wopi", "by", "saved",
                                     "save_on_close")}
            row["shared"] = bool(v.get("share"))     # 經工作區分享開的（共編）
            row["state"] = st
            row["page_open"] = now - v["page_seen"] <= PAGE_GONE_AFTER
            row["locked"] = bool(get_lock(v["key"])) and lock_server(v["key"]) == v["server_id"]
            out.append(row)
    out.sort(key=lambda r: r["opened_at"], reverse=True)
    return out


def status() -> list[dict]:
    """管理頁用：每台的健康狀態與目前開著幾份。"""
    per_srv, _ = open_counts()
    return [{"id": x["id"], "health": health(x["id"]), "open": per_srv.get(x["id"], 0)} for x in get()["servers"]]


def reset_for_tests() -> None:
    global _cache
    with _LOCK:
        _cache = None
    _discovery.clear()
    with _locks_guard:
        _locks.clear()
    with _route_guard:
        _health.clear()
        _bindings.clear()
        _file_locks.clear()
    global _revoked, _sess_loaded
    with _sess_guard:
        _sessions.clear()
        _revoked = None
        _sess_loaded = False
    try:
        _sessions_path().unlink(missing_ok=True)
    except Exception:                               # noqa: BLE001
        pass


def frame_origins() -> list[str]:
    """工具頁 CSP 要多放的來源（`frame-src` / `form-action`）：已設定的伺服器，格式在存檔時就驗過。"""
    if not is_ready():
        return []
    out = []
    for s in get()["servers"]:
        if not s.get("enabled", True):
            continue
        u = s.get("url") or ""
        if re.fullmatch(r"https?://[a-z0-9.\-\[\]:]+", u) and u not in out:
            out.append(u)
    return out
