"""電子公文交換（發文匣）的設定（`data/doc_outbox.json`）：總開關、各單位的文號規則、保留期限。

* **預設不啟用**，管理員到「設定 → 電子公文交換」開啟；要先啟用帳號登入。
* 單位與人員沿用收文匣的名單（`doc_inbox_policy`），但兩個開關互不影響。
* 設定檔讀不出來時當成沒啟用。
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any

from . import atomic_json, doc_inbox_policy
from .approval.errors import FlowError

log = logging.getLogger(__name__)

MAX_DAYS = 36500
#: 文號規則的預設：民國年 3 碼＋7 位流水號，每年重新編號
DEFAULT_RULE = {"word": "", "with_year": True, "digits": 7, "yearly": True, "start": 1, "manual": False}
_LOCK = threading.Lock()


class _Unreadable(Exception):
    pass


def _path() -> Path:
    from ..config import settings
    return settings.data_dir / "doc_outbox.json"


def _read() -> dict[str, Any]:
    p = _path()
    if not p.exists():
        return {"enabled": False, "retention_days": 0, "numbering": {}, "reauth": True}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        rules = {str(k): clean_rule(v) for k, v in (raw.get("numbering") or {}).items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, FlowError) as e:
        raise _Unreadable(str(e)) from e
    rd = raw.get("retention_days")
    return {"enabled": raw.get("enabled") is True, "numbering": rules, "reauth": raw.get("reauth") is not False,
            "retention_days": rd if type(rd) is int and 0 <= rd <= MAX_DAYS else 0}


def _update(fn) -> None:
    with _LOCK:
        try:
            data = _read()
        except _Unreadable:
            raise FlowError("UNREADABLE", 409) from None
        fn(data)
        data["updated_at"] = time.time()
        atomic_json.write_json(_path(), data, mode=0o600)


def readable() -> bool:
    try:
        _read()
        return True
    except _Unreadable:
        return False


def switched_on() -> bool:
    try:
        return _read()["enabled"]
    except _Unreadable:
        return False


def is_enabled() -> bool:
    """開關開著，而且有啟用帳號登入。"""
    from . import auth_settings
    try:
        return _read()["enabled"] and auth_settings.is_enabled()
    except _Unreadable:
        log.error("doc_outbox.json 讀不出來：電子公文交換暫時當成沒有啟用")
        return False


def save_settings(body: dict) -> dict:
    """一次存好幾項：**全部檢查過才一起寫入**，有一項不對就一項都不改。回 `{欄位: [之前, 之後]}`。"""
    from . import auth_settings
    new = {k: body[k] for k in ("reauth", "retention_days", "enabled") if k in body}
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

def reauth_on() -> bool:
    """決行、取號、產生交換包與改流程之前要不要再確認身分。**預設要**；設定檔讀不出來時也要。"""
    try:
        return _read()["reauth"]
    except _Unreadable:
        return True


def set_reauth(on: Any) -> None:
    save_settings({"reauth": on})


def confirm_first(request: Any) -> None:
    """這個請求的人剛剛確認過身分才往下做，不然丟 `REAUTH_REQUIRED`。"""
    if is_enabled() and reauth_on():
        from . import reauth
        reauth.require(request)


def retention_days() -> int:
    try:
        return _read()["retention_days"]
    except _Unreadable:
        return 0


def set_retention_days(days: Any) -> None:
    save_settings({"retention_days": days})


# ------------------------------------------------------------------ 單位（沿用收文匣的名單）

def units(*, all_units: bool = False) -> list[dict]:
    return doc_inbox_policy.units(all_units=all_units)


def unit(unit_id: str) -> dict | None:
    return doc_inbox_policy.unit(unit_id)


# ------------------------------------------------------------------ 文號規則

def clean_rule(raw: Any) -> dict:
    if not isinstance(raw, dict):
        raise FlowError("BAD_NUMBERING")
    r = {**DEFAULT_RULE, **{k: raw[k] for k in DEFAULT_RULE if k in raw}}
    word = r["word"]
    if not isinstance(word, str):
        raise FlowError("BAD_NUMBERING")
    word = re.sub(r"[\x00-\x1f\x7f\s]+", "", word)
    if len(word) > 20 or re.search(r"[<>&\"'/\\]", word):
        raise FlowError("BAD_NUMBERING")
    if any(not isinstance(r[k], bool) for k in ("with_year", "yearly", "manual")):
        raise FlowError("BAD_NUMBERING")
    if type(r["digits"]) is not int or not 1 <= r["digits"] <= 10:
        raise FlowError("BAD_NUMBERING")
    if type(r["start"]) is not int or not 1 <= r["start"] <= 10 ** r["digits"] - 1:
        raise FlowError("BAD_NUMBERING")
    if r["yearly"] and not r["with_year"]:              # 每年重編而號碼裡沒有年度，第二年一定重複
        raise FlowError("NUMBERING_NEEDS_YEAR")
    return {**r, "word": word}


def rule(unit_id: str) -> dict:
    try:
        return _read()["numbering"].get(unit_id) or dict(DEFAULT_RULE)
    except _Unreadable:
        return dict(DEFAULT_RULE)


def set_rule(unit_id: str, raw: Any) -> dict:
    if not any(u["id"] == unit_id for u in units(all_units=True)):
        raise FlowError("UNIT_NOT_FOUND", 404)
    new = clean_rule(raw)
    _update(lambda d: d["numbering"].update({unit_id: new}))
    return new


def format_number(r: dict, year: int, seq: int) -> str:
    """`嘉資字第1150000001號`。`year` 是民國年。"""
    head = r["word"]
    if head and not head.endswith("第"):
        head += "第" if head.endswith("字") else "字第"
    return f"{head}{f'{year:03d}' if r['with_year'] else ''}{seq:0{r['digits']}d}號"
