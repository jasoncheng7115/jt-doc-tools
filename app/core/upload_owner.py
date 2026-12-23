"""Track upload_id ownership for ACL on /preview, /download, /file endpoints.

Without this, two users with auth ON could fetch each other's uploaded
PDFs by guessing or observing the upload_id (in browser history, server
logs, screenshare, etc.). UUID4 is unguessable but it leaks via URLs.

Design:
- Each new upload writes a sidecar JSON `<temp>/.owners/<upload_id>.json`
  with the user_id of the request that created it. Sidecar (not in-memory)
  so ACL survives service restarts.
- On read endpoints, we compare current user_id vs the recorded owner.
  Admin (effective_tools == ALL) is always allowed.
- When auth is OFF: ACL is a no-op (single-user mode, no isolation needed).
- When the owner record is missing: deny non-admins (could be a legacy
  upload from before this fix, or a tampered URL). Admins can still access
  for support / debugging.
- Sidecar files are auto-cleaned by the temp_dir sweeper since they live
  inside `<temp>/.owners/` (same TTL as the actual uploads).
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Optional

from fastapi import HTTPException, Request

from .safe_paths import is_uuid_hex
from . import atomic_json


def _owners_dir() -> Path:
    from ..config import settings
    d = settings.temp_dir / ".owners"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _user_id(request: Request) -> Optional[int]:
    user = getattr(getattr(request, "state", None), "user", None)
    if not user:
        return None
    if isinstance(user, dict):
        v = user.get("user_id")
    else:
        v = getattr(user, "user_id", None)
    try:
        return int(v) if v is not None else None
    except Exception:
        return None


def current_user_id(request: Request) -> Optional[int]:
    """這個請求是誰（伺服器端認出的使用者編號；認證關閉時是 None）。
    給「每個人各存一份」的功能用 —— 跟上傳歸屬同一套認人的方法，不另寫一份。"""
    return _user_id(request)


def _is_admin(uid: int) -> bool:
    try:
        from . import permissions as _perm
        return _perm.effective_tools(uid) == "ALL"
    except Exception:
        return False


def _auth_enabled() -> bool:
    try:
        from . import auth_settings as _as
        return _as.is_enabled()
    except Exception:
        return False


def auth_enabled() -> bool:
    """認證有沒有開（給自己保存歸屬的工具用：公文撰擬的案件把擁有者記在案件裡，
    判斷規則仍要跟這裡一致 —— 不另外讀一次認證設定）。"""
    return _auth_enabled()


def is_admin(uid: Optional[int]) -> bool:
    return uid is not None and _is_admin(uid)


def owner_of(upload_id: str) -> Optional[int]:
    """歸屬紀錄裡的擁有者（沒有紀錄、讀不到回 None）。給「把舊的暫存資料搬到正式位置」用：
    搬過去時擁有者要照**原本的紀錄**，不是照打開它的那個人（管理員打開別人的舊案件時，
    不可以把案件變成管理員的）。"""
    if not is_uuid_hex(upload_id):
        return None
    try:
        f = _owners_dir() / f"{upload_id}.json"
        v = int(json.loads(f.read_text(encoding="utf-8")).get("user_id") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    return v or None


def record(upload_id: str, request: Request) -> None:
    """Record that this upload_id belongs to the request's user. Best-effort
    (errors swallowed). Skipped when auth is off (single-user mode)."""
    if not is_uuid_hex(upload_id):
        return
    if not _auth_enabled():
        return
    uid = _user_id(request)
    if uid is None:
        return
    try:
        f = _owners_dir() / f"{upload_id}.json"
        atomic_json.write_json(f, {"user_id": uid, "ts": time.time()})
    except Exception:
        pass


#: **管理員可不可以讀別人的檔案？** 這是產品的權限契約，不是實作細節。
#:
#: 現況（外部稽核 F10 指出的不一致）：
#:   * 上傳檔 / 預覽（`upload_owner.check`）—— 管理員**直接放行**
#:   * 背景作業的產出（`main._job_access`）—— 有主的作業**嚴格比對擁有者，
#:     管理員也不行**
#:
#: 同一份文件，走哪條路決定管理員看不看得到 —— 「管理員看不到使用者的隱私
#: 資料」這句話因此只在部分範圍成立。**政策由一個常數決定、兩條路共用**，
#: 要改政策就是改這裡（並且對應的測試會告訴你哪些行為跟著變）。
#:
#: 目前選 True（維持既有行為）：客戶的支援情境需要管理員撈得到檔案。
#: 代價是管理員讀得到使用者的文件 —— 所以**每一次都要寫稽核**（見下），
#: 而且權限矩陣與產品說明要如實寫出來。
ADMIN_MAY_READ_USER_FILES = True

#: 同一個管理員對同一個資源，多久內只記一筆越權稽核。
_OVERRIDE_LOG_WINDOW = 300.0
_OVERRIDE_LOGGED: dict[tuple[int, str], float] = {}


def _override_actor(cur_uid: int, request: Request = None) -> str:
    """稽核那一列的「使用者」欄。

    v1.16.71 以前這一列**沒有填使用者與 IP**（只在 details 裡放 `admin_user_id`），
    於是在稽核記錄頁依帳號篩選時，管理員讀別人檔案的紀錄一筆都篩不出來 ——
    而這一筆存在的目的正是「誰讀了誰的東西」。格式跟其他事件一樣（`sessions.user_label`）。
    """
    try:
        from . import sessions as _ses
        user = getattr(getattr(request, "state", None), "user", None) if request else None
        if isinstance(user, dict):
            return _ses.user_label(user) or user.get("username") or str(cur_uid)
    except Exception:  # noqa: BLE001
        pass
    return str(cur_uid)


def _override_ip(request: Request = None) -> str:
    if request is None:
        return ""
    try:
        from . import client_ip as _cip
        return _cip.real_client_ip(request)
    except Exception:  # noqa: BLE001
        return ""


def admin_override_allowed(cur_uid: int, resource: str, owner_id=None,
                           request: Request = None) -> bool:
    """管理員的越權讀取要不要放行 —— **兩條路都走這裡**。

    放行時寫一筆稽核（`admin_file_override`）：管理員讀得到別人的文件是
    產品決定，但「誰在什麼時候讀了誰的東西」必須查得到。
    """
    if not ADMIN_MAY_READ_USER_FILES:
        return False
    # **去重**：一頁縮圖會打幾十個請求，逐個寫稽核會把稽核洗掉
    # （「什麼都記」等於「什麼都查不到」）。同一個管理員對同一個資源在
    # 視窗內只記一筆。
    now = time.time()
    key = (int(cur_uid), str(resource))
    last = _OVERRIDE_LOGGED.get(key, 0.0)
    if now - last >= _OVERRIDE_LOG_WINDOW:
        _OVERRIDE_LOGGED[key] = now
        if len(_OVERRIDE_LOGGED) > 2000:      # 不讓它無限長大
            for k, ts in sorted(_OVERRIDE_LOGGED.items(), key=lambda kv: kv[1])[:1000]:
                _OVERRIDE_LOGGED.pop(k, None)
        try:
            from . import audit_db
            audit_db.log_event(
                "admin_file_override",
                username=_override_actor(cur_uid, request),
                ip=_override_ip(request),
                target=str(resource),
                details={"owner_id": owner_id, "admin_user_id": cur_uid},
            )
        except Exception:  # noqa: BLE001
            pass
    return True


def check(upload_id: str, request: Request) -> bool:
    """Return True if the request's user is allowed to access this upload's
    files. Allow-all when auth is off.

    管理員的越權讀取走 `admin_override_allowed()` —— 見上方
    `ADMIN_MAY_READ_USER_FILES` 對這個政策的說明。
    """
    if not _auth_enabled():
        return True
    if not is_uuid_hex(upload_id):
        return False
    cur_uid = _user_id(request)
    if cur_uid is None:
        return False
    f = _owners_dir() / f"{upload_id}.json"
    if _is_admin(cur_uid):
        owner = None
        try:
            if f.exists():
                owner = int(json.loads(f.read_text(encoding="utf-8"))
                            .get("user_id") or 0) or None
        except Exception:  # noqa: BLE001
            owner = None
        if owner is not None and owner == cur_uid:
            return True            # 自己的東西，不算越權、不寫稽核
        return admin_override_allowed(cur_uid, f"upload:{upload_id}",
                                      owner_id=owner, request=request)
    if not f.exists():
        # No record — be safe and deny non-admins. Could be: legacy upload
        # from before this fix, sweeper cleaned it, or someone guessed an id.
        return False
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return False
    return _same_owner(int(data.get("user_id") or 0), cur_uid, upload_id, request)


def _same_owner(owner: int, cur_uid: int, upload_id: str, request: Request) -> bool:
    """不是本人就說明原因，真的被拒絕時會寫一筆 `access_denied`（見 `access_audit`）。
    只有「確定是別人的」才算；找不到歸屬紀錄多半是過期被清掉，不算。"""
    if owner == cur_uid:
        return True
    if owner:
        from . import access_audit
        access_audit.mark_denied(request, "not_owner", resource=f"upload:{upload_id}",
                                 owner_id=owner)
    return False


def require(upload_id: str, request: Request) -> None:
    """Hard ACL check — raise 403 if not allowed. Convenience for
    endpoints; equivalent to `if not check(...): raise HTTPException(403)`."""
    if not check(upload_id, request):
        raise HTTPException(403, "access denied")


def is_owner(upload_id: str, request: Request) -> bool:
    """**嚴格**判斷這個請求的人是不是這份上傳的擁有者 —— 管理員也不例外。

    `check()` 讓管理員越權**讀**別人的檔案（支援情境，見 `ADMIN_MAY_READ_USER_FILES`）；
    這一支給「拿別人的作業做事」的動作用（例如會議摘要把替換送回轉逐字稿那件作業、
    請 JTLW 重跑校正）—— 那不是讀，管理員也不可以替別人做。
    認證關閉時一律 True（單機模式沒有「別人」）；沒有歸屬紀錄一律 False。
    """
    if not is_uuid_hex(upload_id):
        return False
    if not _auth_enabled():
        return True
    cur_uid = _user_id(request)
    if cur_uid is None:
        return False
    f = _owners_dir() / f"{upload_id}.json"
    try:
        owner = int(json.loads(f.read_text(encoding="utf-8")).get("user_id") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return False
    return _same_owner(owner, cur_uid, upload_id, request)


def extract_upload_id(filename: str) -> str:
    """Pull the upload_id (32-hex) out of a temp filename.

    Scans **every** `_`-separated segment, not just the first one. Temp names
    are not all `<uuid>_...` — pdf-watermark uses `wm_<uuid>_p1.png`, the API
    path uses `wm_api_<uuid>_out.pdf`. Looking only at the first segment made
    `extract_upload_id("wm_<uuid>_p1.png")` return `""`, and callers that wrote
    `if uid: require(...)` then skipped the ACL entirely.

    The old behaviour was patched at one call site by stripping `"wm_"` there —
    per-call-site workarounds don't survive the next tool that picks a new
    prefix. Do the scan here, once.
    """
    if not filename:
        return ""
    for seg in filename.replace(".", "_").split("_"):
        if is_uuid_hex(seg):
            return seg
    return ""


def record_uid(upload_id: str, user_id: int) -> None:
    """Record ownership for a known user_id (no Request needed).

    For background jobs and tests, where the owning user is known but there's
    no live request to read it from.
    """
    if not is_uuid_hex(upload_id) or not user_id:
        return
    try:
        f = _owners_dir() / f"{upload_id}.json"
        atomic_json.write_json(f, {"user_id": int(user_id), "ts": time.time()})
    except Exception:  # noqa: BLE001
        pass


def require_by_filename(filename: str, request: Request) -> None:
    """ACL for endpoints that serve a temp file **by name**. Fail-closed.

    `if uid: require(uid, request)` is the wrong shape: an unrecognised name
    silently means "no ACL at all". Temp dir really does hold files that don't
    start with a uuid (`wm_temp_<uuid>.png` — a user-uploaded watermark image),
    so this isn't hypothetical.

    Deny when no upload_id can be found — admins excepted (support / triage),
    and a no-op when auth is off (single-user mode).

    Raises 404, not 403: 403 confirms "this file exists, you just can't have
    it", which is itself information the caller shouldn't get.
    """
    if not _auth_enabled():
        return
    uid = extract_upload_id(filename)
    if uid:
        if not check(uid, request):
            raise HTTPException(404)
        return
    cur = _user_id(request)
    if cur is not None and _is_admin(cur):
        # 查不到擁有者的檔案（例如浮水印上傳圖）管理員照樣打得開 —— 也要留紀錄（v1.16.80）
        admin_override_allowed(cur, f"file:{filename[:200]}", request=request)
        return
    raise HTTPException(404)
