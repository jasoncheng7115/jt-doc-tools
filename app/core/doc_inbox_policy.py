"""收文匣：功能開關與單位名單（`data/doc_inbox.json`）。

* **預設不啟用**；要先啟用帳號登入才能啟用（多人共用一定要分得出是誰）。
* 每個單位一個收文匣，三種人：收發人員（上傳、分文、退文、刪除）、承辦人（只看得到分給自己的）、
  單位主管（看得到全部，可以分文）。成員可以是使用者、群組或組織單位。
* 設定檔讀不出來時當成沒啟用：名單讀不到就不知道誰能看，寧可都不給看。
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from . import atomic_json
from .approval.errors import FlowError
from .approval.people import check_subjects

log = logging.getLogger(__name__)

ROLES = ("clerks", "handlers", "managers")
MAX_UNITS = 200
MAX_NAME = 60
MAX_DAYS = 36500

_LOCK = threading.Lock()


class _Unreadable(Exception):
    pass


def _path() -> Path:
    from ..config import settings
    return settings.data_dir / "doc_inbox.json"


def _read() -> dict[str, Any]:
    p = _path()
    if not p.exists():
        return {"enabled": False, "units": [], "retention_days": 0}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        units = [_clean_unit(u) for u in raw["units"]]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise _Unreadable(str(e)) from e
    rd = raw.get("retention_days")
    return {"enabled": raw.get("enabled") is True, "units": units,
            "retention_days": rd if type(rd) is int and 0 <= rd <= MAX_DAYS else 0}


def _clean_unit(u: dict) -> dict:
    return {"id": str(u["id"]), "name": str(u["name"]), "enabled": u.get("enabled") is not False,
            **{r: check_subjects(u.get(r)) for r in ROLES}}


def _update(fn) -> Any:
    with _LOCK:
        try:
            data = _read()
        except _Unreadable:
            raise FlowError("UNREADABLE", 409) from None
        out = fn(data)
        data["updated_at"] = time.time()
        atomic_json.write_json(_path(), data, mode=0o600)
        return out


def readable() -> bool:
    try:
        _read()
        return True
    except _Unreadable:
        return False


def is_enabled() -> bool:
    """功能開著，而且有啟用帳號登入。"""
    from . import auth_settings
    try:
        return _read()["enabled"] and auth_settings.is_enabled()
    except _Unreadable:
        log.error("doc_inbox.json 讀不出來：收文匣暫時當成沒有啟用")
        return False


def switched_on() -> bool:
    """只看開關（管理頁用）。"""
    try:
        return _read()["enabled"]
    except _Unreadable:
        return False


def save_settings(body: dict) -> dict:
    """一次存好幾項：**全部檢查過才一起寫入**，有一項不對就一項都不改。回 `{欄位: [之前, 之後]}`。"""
    from . import auth_settings
    new = {k: body[k] for k in ("retention_days", "enabled") if k in body}
    if any(not isinstance(new[k], bool) for k in new if k != "retention_days"):
        raise FlowError("BAD_SETTING")
    days = new.get("retention_days", 0)
    if type(days) is not int or not 0 <= days <= MAX_DAYS:
        raise FlowError("BAD_RETENTION")
    if new.get("enabled") and not auth_settings.is_enabled():
        raise FlowError("AUTH_REQUIRED", 409)
    was: dict = {}

    def go(d: dict) -> None:
        was.update({k: [d.get(k), v] for k, v in new.items()})
        d.update(new)
    if new:
        _update(go)
    return was


def set_enabled(on: Any) -> None:
    save_settings({"enabled": on})

def retention_days() -> int:
    try:
        return _read()["retention_days"]
    except _Unreadable:
        return 0


def set_retention_days(days: Any) -> None:
    save_settings({"retention_days": days})


def units(*, all_units: bool = False) -> list[dict]:
    try:
        return [u for u in _read()["units"] if all_units or u["enabled"]]
    except _Unreadable:
        return []


def unit(unit_id: str) -> Optional[dict]:
    return next((u for u in units() if u["id"] == unit_id), None)


def save_unit(unit_id: Optional[str], body: Any) -> dict:
    """新增（`unit_id=None`）或修改；修改時只送要改的欄位。"""
    if not isinstance(body, dict):
        raise FlowError("BAD_SETTING")

    def go(data: dict) -> dict:
        cur = next((u for u in data["units"] if u["id"] == unit_id), None)
        if unit_id is not None and cur is None:
            raise FlowError("UNIT_NOT_FOUND", 404)
        if cur is None:
            if len(data["units"]) >= MAX_UNITS:
                raise FlowError("TOO_MANY")
            cur = {"id": uuid.uuid4().hex, "name": "", "enabled": True, **{r: [] for r in ROLES}}
        new = dict(cur)
        if "name" in body or not cur["name"]:
            name = body.get("name")
            name = re.sub(r"[\x00-\x1f\x7f\s]+", " ", name).strip() if isinstance(name, str) else ""
            if not name or len(name) > MAX_NAME:
                raise FlowError("BAD_NAME")
            if any(u["name"] == name and u["id"] != new["id"] for u in data["units"]):
                raise FlowError("DUPLICATE_NAME", 409)
            new["name"] = name
        if "enabled" in body:
            if not isinstance(body["enabled"], bool):
                raise FlowError("BAD_SETTING")
            new["enabled"] = body["enabled"]
        for r in ROLES:
            if r in body:
                try:
                    new[r] = check_subjects(body[r])
                except ValueError as e:
                    raise FlowError(str(e)) from None
        data["units"] = [new if u["id"] == new["id"] else u for u in data["units"]]
        if unit_id is None:
            data["units"].append(new)
        return new

    return _update(go)


def delete_unit(unit_id: str) -> dict:
    """還有公文（收文或發文）的單位不能刪（公文會沒有人看得到），只能停用。"""
    from . import doc_inbox, doc_outbox

    def go(data: dict) -> dict:
        cur = next((u for u in data["units"] if u["id"] == unit_id), None)
        if cur is None:
            raise FlowError("UNIT_NOT_FOUND", 404)
        if doc_inbox.count_in_unit(unit_id) or doc_outbox.count_in_unit(unit_id):
            raise FlowError("UNIT_NOT_EMPTY", 409)
        data["units"] = [u for u in data["units"] if u["id"] != unit_id]
        return cur

    return _update(go)
