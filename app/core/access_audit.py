"""下載成品、根層級 API 呼叫、被擋下的存取的稽核記錄。

## 為什麼另外寫一支

原本的稽核只有 `_auth_gate` 記的 `tool_invoke`：`/tools/` 底下的 POST / PUT /
DELETE。所以有兩塊一直沒有紀錄：

* **下載成品**（全部是 GET）：「我的作業」的下載、各工具結果頁的下載鈕、
  工作區的檔案下載。檔案離開系統的那一刻沒有留下任何一筆。
* **根層級的 `/api/` 工具端點**（`/api/convert-to-pdf`、`/api/llm-review`）：
  `/api/` 是公開前綴，`_auth_gate` 一進來就放行，記 `tool_invoke` 的那一段
  走不到。工具自己的 API（`/tools/<工具>/api/<工具>`）不受影響 —— 那條路
  照樣經過 `_auth_gate`，本來就有紀錄。

## 判準

**下載＝GET 請求、回應成功、而且 `Content-Disposition` 是 `attachment`。**
不看路徑清單：之後新加的下載端點只要照慣例回附件，就會自動被記到；
預覽、縮圖、逐頁圖、錄音播放一律是 `inline` 或沒有那個標頭，不會記。
（逐頁預覽一份 30 頁的文件就是 30 次以上的請求，記下來的話真正要查的事
會被淹沒。）

同一個人五分鐘內下載同一個網址只記一筆：大檔的 Range 續傳、使用者連按
兩次都會產生好幾個請求，記好幾筆沒有意義。

**只在啟用認證時記**，跟 `tool_invoke` 一致：認證關閉時沒有帳號，記下來的
只有 IP，而那時整個站本來就是開放的。

稽核員看歷史檔案（`/admin/history/`）已經每次都寫一筆 `auditor_view`，
這裡不重複記。
"""
from __future__ import annotations

import logging
import re
import threading
import time
from typing import Optional
from urllib.parse import unquote

logger = logging.getLogger(__name__)

#: 同一個人下載同一個網址，多久之內只記一筆（秒）。
DEDUPE_SECONDS = 300

#: 去重表的上限。超過就先清掉過期的；還是太多就整份清空（只會多記幾筆，
#: 不會少記）。
_DEDUPE_MAX = 20_000

#: 根層級的 `/api/` 工具端點 → 工具代號。這幾支不經過 `_auth_gate`
#: 的 `tool_invoke`，在這裡補記。
ROOT_API_TOOLS = {
    "/api/convert-to-pdf": "office-to-pdf",
    "/api/llm-review": "pdf-fill",
}

#: 已經由別的事件記錄的路徑前綴（不重複記下載）。
_ALREADY_AUDITED = (
    "/admin/history/",   # auditor_view：稽核員每一次讀取都記
)

_JOB_DL_RE = re.compile(r"^/api/jobs/([A-Za-z0-9_-]{1,64})/download")

_lock = threading.Lock()
_seen: dict[tuple[str, str], float] = {}


def is_download(method: str, status: int, headers) -> bool:
    """這個回應是不是「把檔案交給使用者」。"""
    if (method or "").upper() != "GET":
        return False
    if not (200 <= int(status or 0) < 300):
        return False
    cd = ""
    try:
        cd = headers.get("content-disposition") or ""
    except Exception:  # noqa: BLE001
        return False
    return cd.strip().lower().startswith("attachment")


def filename_from_disposition(cd: str) -> str:
    """從 `Content-Disposition` 取檔名（`filename*=` 優先，那份才是原始檔名）。"""
    if not cd:
        return ""
    m = re.search(r"filename\*\s*=\s*(?:UTF-8|utf-8)''([^;]+)", cd)
    if m:
        try:
            return unquote(m.group(1).strip().strip('"'))[:255]
        except Exception:  # noqa: BLE001
            pass
    m = re.search(r'filename\s*=\s*"([^"]*)"', cd) or re.search(r"filename\s*=\s*([^;]+)", cd)
    return m.group(1).strip()[:255] if m else ""


def target_for(path: str) -> str:
    """稽核記錄的「目標」欄：工具代號、`workspace`、`admin` 或作業所屬的工具。"""
    if path.startswith("/tools/"):
        return path[len("/tools/"):].split("/", 1)[0]
    m = _JOB_DL_RE.match(path)
    if m:
        try:
            from .job_manager import job_manager
            job = job_manager.get(m.group(1))
            if job is not None and job.tool_id:
                return job.tool_id
        except Exception:  # noqa: BLE001
            pass
        return "jobs"
    if path.startswith("/workspace/"):
        return "workspace"
    if path.startswith("/admin"):
        return "admin"
    seg = path.strip("/").split("/", 1)[0]
    return seg[:64]


def _first_time(username: str, key: str, now: Optional[float] = None) -> bool:
    """這個人在去重時間內第一次下載這個網址嗎？（是 → 登記並回 True）"""
    now = time.time() if now is None else now
    k = (username, key)
    with _lock:
        last = _seen.get(k)
        if last is not None and now - last < DEDUPE_SECONDS:
            return False
        if len(_seen) >= _DEDUPE_MAX:
            for kk in [kk for kk, ts in _seen.items() if now - ts >= DEDUPE_SECONDS]:
                _seen.pop(kk, None)
            if len(_seen) >= _DEDUPE_MAX:
                _seen.clear()
        _seen[k] = now
        return True


def reset() -> None:
    """清掉去重表與節流表（測試用）。"""
    with _lock:
        _seen.clear()
        _denied.clear()
        _denied_all[:] = [0.0, 0, 0]


# ---- 被擋下的存取（`access_denied`，v1.17.88）--------------------------------
# 判斷的地方只要呼叫 `mark_denied()` 說明原因；真的回了 401 / 403 / 404 / 429
# 才由 `after_response()` 寫一筆。這樣「拿來過濾清單、最後沒有拒絕」的判斷不會
# 誤記。沒有說明原因的 403 記成 `forbidden` —— 之後新加的拒絕不用另外接。
#
# **一定要節流**：來源位址可以用 X-Forwarded-For 偽造，逐筆照寫等於讓外面的人
# 可以把稽核資料庫灌滿。同一個來源、同一個帳號、同一個原因每分鐘最多記
# `DENIED_PER_KEY` 筆，全站每分鐘最多 `DENIED_TOTAL` 筆；最後一筆帶
# `throttled: true`，下一分鐘的第一筆帶前面略過的筆數。

DENIED_WINDOW = 60.0
DENIED_PER_KEY = 10
DENIED_TOTAL = 300
_DENIED_KEYS_MAX = 5_000

_denied: dict[tuple[str, str, str], list] = {}      # key → [視窗起點, 已記, 略過]
_denied_all: list = [0.0, 0, 0]


def mark_denied(request, reason: str, **details) -> None:
    """這個請求因為 `reason` 被擋下。Token 本身不可以放進 details。"""
    try:
        request.state.audit_denied = {"reason": reason, **details}
    except Exception:  # noqa: BLE001 — 記不下來不可以影響拒絕本身
        pass


def _denied_slot(key: tuple[str, str, str], now: float) -> Optional[dict]:
    """這一筆要不要寫。不寫回 None；要寫回要附在 details 的節流資訊。"""
    extra: dict = {}
    with _lock:
        if now - _denied_all[0] >= DENIED_WINDOW:
            if _denied_all[2]:
                extra["suppressed_site"] = _denied_all[2]
            _denied_all[:] = [now, 0, 0]
        ent = _denied.get(key)
        if ent is None or now - ent[0] >= DENIED_WINDOW:
            if ent is not None and ent[2]:
                extra["suppressed"] = ent[2]
            if len(_denied) >= _DENIED_KEYS_MAX:
                for k in [k for k, e in _denied.items() if now - e[0] >= DENIED_WINDOW]:
                    _denied.pop(k, None)
                if len(_denied) >= _DENIED_KEYS_MAX:
                    _denied.clear()
            ent = _denied[key] = [now, 0, 0]
        if ent[1] >= DENIED_PER_KEY or _denied_all[1] >= DENIED_TOTAL:
            ent[2] += 1
            _denied_all[2] += 1
            return None
        ent[1] += 1
        _denied_all[1] += 1
        if ent[1] >= DENIED_PER_KEY or _denied_all[1] >= DENIED_TOTAL:
            extra["throttled"] = True
    return extra


def log_denied(reason: str, *, username: str = "", ip: str = "", path: str = "",
               details: Optional[dict] = None, now: Optional[float] = None) -> bool:
    """寫一筆 `access_denied`（經過節流）。回有沒有寫。"""
    extra = _denied_slot((ip, username, reason), time.time() if now is None else now)
    if extra is None:
        return False
    from . import audit_db
    audit_db.log_event("access_denied", username=username, ip=ip, target=path[:300],
                       details={"reason": reason, **(details or {}), **extra})
    return True


def _after_denied(request, status: int, path: str, method: str) -> bool:
    """被擋下的存取記一筆 `access_denied`；有記回 True。"""
    mark = getattr(request.state, "audit_denied", None)
    if status not in (403, 413) and not (mark and status in (401, 404, 410, 429)):
        return False
    if mark and mark.get("reason") == "reauth_prompt":      # 畫面接著會問密碼：沒有答對的另外記 `reauth_fail`
        return True
    info = dict(mark or {"reason": "upload_too_large" if status == 413 else "forbidden"})
    reason = info.pop("reason")
    username = info.pop("username", "") or (_actor(request) or {}).get("username") or ""
    from .client_ip import real_client_ip
    log_denied(reason, username=username, ip=real_client_ip(request), path=path,
               details={"method": method, "status": status, **info, **_via(request)})
    return True


def record_denied(request, status: int) -> None:
    """給跑在稽核中介層外面的那一層用（上傳大小上限）。寫不進去不可以影響拒絕本身。"""
    try:
        _after_denied(request, status, request.scope.get("path") or "", request.scope.get("method") or "")
    except Exception:  # noqa: BLE001
        pass


def _actor(request) -> Optional[dict]:
    """這個請求是誰。`/api/` 底下的請求 `_auth_gate` 不會設 `request.state.user`，
    瀏覽器帶 session 下載作業結果時要自己查一次。"""
    user = getattr(request.state, "user", None)
    if user:
        return user
    try:
        from . import sessions
        tok = request.cookies.get(sessions.COOKIE_NAME, "")
        return sessions.lookup(tok) if tok else None
    except Exception:  # noqa: BLE001
        return None


def _via(request) -> dict:
    label = getattr(request.state, "api_token_label", None)
    if label is None:
        return {}
    via = "mcp" if getattr(request.state, "api_via_mcp", False) else "api_token"
    return {"via": via, "token": str(label)[:64]}


# ---- 管理區的變更補記（v1.17.88）---------------------------------------------
# 管理區有一百多個會改東西的端點，逐一接稽核一定會漏（公司資料、字型、站台名稱、
# 統編資料庫都漏過）。所以反過來：處理期間**一筆事件都沒寫**的，這裡補一筆
# `settings_change`。之後新加的設定頁不用另外接也會有紀錄；要記更多細節就自己寫。

#: 用 POST 但沒有改到東西的（測試連線、預覽、搜尋…）。
_ADMIN_READ_ONLY_RE = re.compile(
    r"/(?:test|check|preview|simulate|probe|search|models|check-latest-version"
    r"|[a-z-]*test-connection|[a-z-]*test-login)(?:/[^/]+)?/?$")


#: 上傳檔案檢查順帶寫的紀錄，不代表管理區的變更已經記過了（換標誌、匯入字型時檢查也會寫一筆）
_SIDE_EVENTS = frozenset({"upload_blocked", "upload_unscanned", "upload_rule_match", "upload_rules_broken"})


def admin_change_target(method: str, path: str) -> str:
    """這個請求是不是「在管理區改了東西」。是 → 回設定名稱，不是 → 空字串。"""
    if method not in ("POST", "PUT", "PATCH", "DELETE") or not path.startswith("/admin/"):
        return ""
    if _ADMIN_READ_ONLY_RE.search(path):
        return ""
    parts = [p for p in path.split("/")[2:] if p and p != "api"]
    return parts[0][:64] if parts else ""


def _after_admin_change(request, status: int, headers, path: str, method: str) -> None:
    target = admin_change_target(method, path)
    where = headers.get("location") or ""
    if not target or "error=" in where or re.match(r"/(?:login|setup|2fa)", where):
        return                                      # 被轉去登入或帶著錯誤回來：沒有改到
    from . import audit_db
    from .client_ip import real_client_ip
    audit_db.log_event("settings_change", username=(_actor(request) or {}).get("username") or "",
                       ip=real_client_ip(request), target=target,
                       details={"method": method, "path": path[:300], "status": status,
                                **_via(request)})


def after_response(request, response, events: Optional[list] = None) -> None:
    """請求處理完之後呼叫。符合條件就寫一筆稽核記錄；任何錯誤都吞掉
    （稽核寫不進去不可以讓使用者拿不到檔案）。"""
    from . import auth_settings
    path = request.scope.get("path") or ""
    method = request.method.upper()
    status = int(getattr(response, "status_code", 0) or 0)
    if status >= 400:
        # 認證關閉時也記：強制檢查 API Token、CSRF 這幾種跟有沒有帳號無關
        if _after_denied(request, status, path, method):
            return
        # 不是被擋下、只是處理失敗（檔案有問題、沒有裝 Office…）：往下照樣記使用了哪支工具
    headers = getattr(response, "headers", {}) or {}
    if status < 400 and events is not None and not set(events) - _SIDE_EVENTS:
        _after_admin_change(request, status, headers, path, method)
    if not auth_settings.is_enabled():
        return

    if is_download(method, status, headers):
        if path.startswith(_ALREADY_AUDITED):
            return
        user = _actor(request)
        if not user:
            return
        username = user.get("username") or ""
        if not _first_time(username, path):
            return
        from . import audit_db
        from .client_ip import real_client_ip
        size = headers.get("content-length") or ""
        details = {
            "path": path,
            "filename": filename_from_disposition(headers.get("content-disposition") or ""),
            "size_bytes": int(size) if str(size).isdigit() else 0,
            "status": status,
        }
        details.update(_via(request))
        audit_db.log_event("file_download", username=username,
                           ip=real_client_ip(request), target=target_for(path),
                           details=details)
        return

    if method in ("POST", "PUT", "DELETE") and path in ROOT_API_TOOLS:
        user = _actor(request)
        if not user:
            return
        from . import audit_db
        from .client_ip import real_client_ip
        clen = request.headers.get("content-length") or "0"
        details = {
            "method": method,
            "action": "api",
            "path": path,
            "size_bytes": int(clen) if clen.isdigit() else 0,
            "content_type": (request.headers.get("content-type") or "").split(";", 1)[0],
            "status": status,
        }
        for k in ("upload_filename", "upload_filenames", "upload_count"):
            v = getattr(request.state, k, None)
            if v is not None:
                details[k.replace("upload_", "")] = v
        details.update(_via(request))
        audit_db.log_event("tool_invoke", username=user.get("username") or "",
                           ip=real_client_ip(request), target=ROOT_API_TOOLS[path],
                           details=details)
