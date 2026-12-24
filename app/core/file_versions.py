"""工作區檔案的版本歷史（v1.17.70 工作區檔案分享第三期；規格 `docs-share/workspace-share/spec-draft-v0.md`）。

辦公文件編輯器存回工作區時（擁有者自己或分享對象一起編輯），**新一輪編輯的第一次存檔前**先把舊內容
存成一個版本 —— 不是每次自動存檔都存（COOL 幾分鐘就自動存一次，全存會塞滿額度）：

* 「新一輪」＝距離上一次存檔超過 `SESSION_GAP`（30 分鐘），或距離上一個版本超過 `MAX_INTERVAL`（2 小時，
  一直開著編的也會留中間版本）。
* 版本放在檔案自己的目錄 `u<擁有者>/<file_id>/versions/`：算在擁有者的額度（規格決定 6）、刪檔時一起刪、
  分享中的檔案不被保留期限清掉時版本也一樣。
* 保留：每個檔案最多 `versions_keep` 個、最多 `versions_days` 天（工作區設定，預設 10 個、30 天；
  保留數 0 ＝不留版本）。存版本時放不下額度 → 先丟最舊的版本；還是放不下就這一次不留版本（**存檔本身照常**，
  存不回去比沒有版本更糟），記稽核讓管理員知道。
* 還原只給擁有者：先把目前內容也存成一個版本（`restore`），再把那一版寫回去；文件正在編輯（有 WOPI 鎖或
  有人開著）時不准還原，避免跟編輯器裡的內容打架。
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Optional

from . import atomic_json

log = logging.getLogger(__name__)

VERSIONS_DIR = "versions"
SESSION_GAP = 30 * 60
MAX_INTERVAL = 2 * 3600
KEEP_MAX = 100
DAYS_MAX = 3650
VID_RE = re.compile(r"^[0-9a-f]{16}$")

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


class VersionError(Exception):
    def __init__(self, code: str, status: int = 400):
        super().__init__(code)
        self.code = code
        self.status = status
        self.message = MESSAGES.get(code, code)


MESSAGES = {
    "NOT_FOUND": "找不到這個版本。",
    "EDITING": "這份文件正在辦公文件編輯器裡編輯中，請所有人關閉編輯畫面後再還原。",
    "QUOTA": "工作區容量不夠，沒辦法還原（還原前會先把目前內容存成一個版本）。請先刪除舊檔或舊版本。",
    "DISABLED": "工作區功能未啟用。",
}


def _lock(path: Path) -> threading.Lock:
    k = str(path)
    with _locks_guard:
        lk = _locks.get(k)
        if lk is None:
            lk = _locks[k] = threading.Lock()
        return lk


def limits() -> tuple[int, int]:
    """（每個檔案最多幾個版本, 最多幾天）。保留數 0 ＝不留版本；天數 0 ＝不看天數。"""
    from . import workspace
    s = workspace.get_settings()
    keep = max(0, min(KEEP_MAX, int(s.get("versions_keep", 10) or 0)))
    days = max(0, min(DAYS_MAX, int(s.get("versions_days", 30) or 0)))
    return keep, days


def _entry(key: str, file_id: str) -> Path:
    from . import workspace
    return workspace._root() / key / file_id                     # noqa: SLF001


def _vdir(d: Path) -> Path:
    return d / VERSIONS_DIR


def _index(d: Path) -> dict[str, Any]:
    p = _vdir(d) / "index.json"
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("versions"), list):
            return raw
    except FileNotFoundError:
        pass
    except Exception:                               # noqa: BLE001 —— 讀不出來當沒有（版本檔還在，管理員可以找回）
        log.warning("版本索引讀不出來：%s", p, exc_info=True)
    return {"versions": [], "last_save_at": 0.0, "last_snapshot_at": 0.0}


def _write_index(d: Path, idx: dict[str, Any]) -> None:
    _vdir(d).mkdir(parents=True, exist_ok=True)
    atomic_json.write_json(_vdir(d) / "index.json", idx)


def _vpath(d: Path, v: dict) -> Path:
    return _vdir(d) / f"{v['id']}{v['ext']}"


def _prune(d: Path, idx: dict[str, Any], keep: int, days: int, now: float) -> int:
    """照保留數與天數丟掉舊版本（新的在前）。回丟掉幾個。"""
    vs = sorted(idx["versions"], key=lambda v: v["archived_at"], reverse=True)
    stay, drop = [], []
    for v in vs:
        too_old = days and now - v["archived_at"] > days * 86400
        if too_old or len(stay) >= keep:
            drop.append(v)
        else:
            stay.append(v)
    for v in drop:
        _vpath(d, v).unlink(missing_ok=True)
    idx["versions"] = stay
    return len(drop)


def _room_for(key: str, size: int) -> bool:
    from . import workspace
    u = workspace.usage_for_key(key)
    return not u["quota_bytes"] or u["used_bytes"] + size <= u["quota_bytes"]


def snapshot(key: str, file_id: str, by: str = "", reason: str = "edit", force: bool = False,
             now: Optional[float] = None) -> Optional[dict]:
    """存檔**之前**呼叫：要不要把目前內容存成一個版本（見模組說明的規則）。存了回那一筆，沒存回 None。
    出錯不丟例外（不可以擋掉存檔），記在日誌。"""
    keep, days = limits()
    if keep <= 0:
        return None
    d = _entry(key, file_id)
    from . import workspace
    meta = workspace.find_for_key(key, file_id)
    if not meta:
        return None
    src = d / f"file{meta.get('ext', '')}"
    if not src.is_file():
        return None
    now = time.time() if now is None else now
    with _lock(d):
        try:
            idx = _index(d)
            fresh = (now - float(idx.get("last_save_at") or 0) > SESSION_GAP
                     or now - float(idx.get("last_snapshot_at") or 0) > MAX_INTERVAL)
            if not (force or fresh):
                return None
            size = src.stat().st_size
            # 放不下：先丟最舊的版本騰空間；還是放不下就這一次不留（存檔照常）
            while not _room_for(key, size) and idx["versions"]:
                oldest = min(idx["versions"], key=lambda v: v["archived_at"])
                _vpath(d, oldest).unlink(missing_ok=True)
                idx["versions"].remove(oldest)
            if not _room_for(key, size):
                _write_index(d, idx)
                _audit("workspace_version_skipped", by, meta.get("name", ""), {"file_id": file_id, "reason": "quota"})
                return None
            v = {"id": secrets.token_hex(8), "ext": meta.get("ext", ""), "size": size,
                 "saved_at": float(meta.get("saved_at") or 0), "archived_at": now, "by": by[:120], "reason": reason}
            _vdir(d).mkdir(parents=True, exist_ok=True)
            tmp = _vpath(d, v).with_suffix(v["ext"] + ".part")
            shutil.copyfile(src, tmp)
            os.replace(tmp, _vpath(d, v))
            idx["versions"].append(v)
            idx["last_snapshot_at"] = now
            _prune(d, idx, keep, days, now)
            _write_index(d, idx)
            return v if any(x["id"] == v["id"] for x in idx["versions"]) else None
        except Exception:                           # noqa: BLE001
            log.warning("存版本失敗（存檔照常）：%s/%s", key, file_id, exc_info=True)
            return None


def note_saved(key: str, file_id: str, now: Optional[float] = None) -> None:
    """存檔成功之後呼叫：記下這次存檔的時間（判斷下一次是不是新一輪編輯）。"""
    if limits()[0] <= 0:
        return
    d = _entry(key, file_id)
    if not d.is_dir():
        return
    with _lock(d):
        try:
            idx = _index(d)
            idx["last_save_at"] = time.time() if now is None else now
            _write_index(d, idx)
        except Exception:                           # noqa: BLE001
            log.warning("記錄存檔時間失敗：%s/%s", key, file_id, exc_info=True)


def list_versions(key: str, file_id: str) -> list[dict]:
    d = _entry(key, file_id)
    out = []
    for v in sorted(_index(d)["versions"], key=lambda v: v["archived_at"], reverse=True):
        if _vpath(d, v).is_file():
            out.append({k: v.get(k) for k in ("id", "ext", "size", "saved_at", "archived_at", "by", "reason")})
    return out


def count(key: str, file_id: str) -> int:
    p = _vdir(_entry(key, file_id)) / "index.json"
    if not p.is_file():
        return 0
    return len(list_versions(key, file_id))


def version_path(key: str, file_id: str, vid: str) -> Optional[tuple[Path, dict]]:
    if not VID_RE.match(vid or ""):
        return None
    d = _entry(key, file_id)
    for v in _index(d)["versions"]:
        if v["id"] == vid and _vpath(d, v).is_file():
            return _vpath(d, v), v
    return None


def delete_version(key: str, file_id: str, vid: str) -> bool:
    if not VID_RE.match(vid or ""):
        return False
    d = _entry(key, file_id)
    with _lock(d):
        idx = _index(d)
        hit = [v for v in idx["versions"] if v["id"] == vid]
        if not hit:
            return False
        _vpath(d, hit[0]).unlink(missing_ok=True)
        idx["versions"] = [v for v in idx["versions"] if v["id"] != vid]
        _write_index(d, idx)
        return True


def is_being_edited(key: str, file_id: str) -> bool:
    """辦公文件編輯器裡有人開著這份（或還握著 WOPI 鎖）。"""
    try:
        from . import office_editor as oe
        k = oe.file_key(int(key[1:]), file_id) if key.startswith("u") and key[1:].isdigit() else ""
        return bool(k) and (bool(oe.get_lock(k)) or bool(oe.participants(k)))
    except Exception:                               # noqa: BLE001
        return False


def restore(key: str, file_id: str, vid: str, by: str = "") -> dict:
    """把那一版寫回去（先把目前內容存成一個版本）。回更新後的檔案 meta。"""
    from . import workspace
    if not workspace.is_enabled():
        raise VersionError("DISABLED", 404)
    found = version_path(key, file_id, vid)
    if found is None or workspace.find_for_key(key, file_id) is None:
        raise VersionError("NOT_FOUND", 404)
    if is_being_edited(key, file_id):
        raise VersionError("EDITING", 409)
    path, v = found
    data = path.read_bytes()
    from . import doc_commit
    with doc_commit.lock(f"{key}-{file_id}"):
        if is_being_edited(key, file_id):            # 拿到鎖之後再看一次：剛好有人開始編輯
            raise VersionError("EDITING", 409)
        snapshot(key, file_id, by=by, reason="restore", force=True)
        try:
            meta = workspace.replace_content_for_key(key, file_id, data)
        except workspace.QuotaExceeded:
            raise VersionError("QUOTA", 413) from None
        note_saved(key, file_id)
        return meta


def prune_all() -> int:
    """排程呼叫：每個檔案照目前的保留數與天數丟掉過期的版本。回丟掉幾個。"""
    from . import workspace
    keep, days = limits()
    root = workspace._root()                         # noqa: SLF001
    if not root.is_dir():
        return 0
    n = 0
    now = time.time()
    for idx_path in root.glob(f"*/*/{VERSIONS_DIR}/index.json"):
        d = idx_path.parent.parent
        with _lock(d):
            try:
                idx = _index(d)
                dropped = _prune(d, idx, keep, days, now) if keep > 0 else _drop_all(d, idx)
                if dropped:
                    _write_index(d, idx)
                n += dropped
            except Exception:                       # noqa: BLE001
                log.warning("清理版本失敗：%s", d, exc_info=True)
    return n


def _drop_all(d: Path, idx: dict[str, Any]) -> int:
    n = len(idx["versions"])
    for v in idx["versions"]:
        _vpath(d, v).unlink(missing_ok=True)
    idx["versions"] = []
    return n


def _audit(event: str, by: str, target: str, details: dict) -> None:
    try:
        from . import audit_db
        audit_db.log_event(event, username=by, ip="", target=target[:120], details=details)
    except Exception:                               # noqa: BLE001
        log.warning("版本稽核寫入失敗", exc_info=True)
