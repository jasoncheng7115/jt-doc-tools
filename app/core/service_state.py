"""主機端的變更留稽核：服務啟動與停止、版本更新、監聽位址變更（v1.17.88）。

更新的方式不只一種（`jtdt update`、安裝程式升級、直接覆蓋程式碼），監聽位址也可以直接改
服務定義檔，逐條接都會漏。所以改成**啟動時跟上一次啟動的紀錄比對**：不一樣就記一筆，
不管是用哪一種方式改的。
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from . import atomic_json, audit_db

logger = logging.getLogger(__name__)


def _path() -> Path:
    from ..config import settings
    return settings.data_dir / "service_state.json"


def record_start(version: str, host: str, port: int) -> list[str]:
    """服務啟動時呼叫一次。回這次寫了哪些稽核事件。"""
    now = {"version": str(version), "host": str(host), "port": int(port)}
    try:
        old = json.loads(_path().read_text(encoding="utf-8"))
        if not isinstance(old, dict):
            old = {}
    except (OSError, ValueError):
        old = {}                       # 第一次啟動（含剛升級到有這個檔的版本）：只記下來
    events = ["service_start"]
    details = {"version": now["version"], "bind": f"{now['host']}:{now['port']}"}
    if old.get("version"):
        # 上一次結束時沒有留下停止紀錄：當機、斷電，或直接把行程砍掉
        details["previous_stop_recorded"] = bool(old.get("stopped"))
    audit_db.log_event("service_start", username="system", target=now["version"], details=details)
    if old.get("version") and old["version"] != now["version"]:
        audit_db.log_event("system_update", username="system", target=now["version"],
                           details={"from": old["version"], "to": now["version"]})
        events.append("system_update")
    if old.get("host") and (old["host"], old.get("port")) != (now["host"], now["port"]):
        audit_db.log_event("service_bind_change", username="system",
                           target=f"{now['host']}:{now['port']}",
                           details={"from": f"{old['host']}:{old.get('port')}",
                                    "to": f"{now['host']}:{now['port']}"})
        events.append("service_bind_change")
    if old != now:
        atomic_json.write_json(_path(), now)
    return events


def record_stop(version: str) -> None:
    """服務正常停止時呼叫一次。"""
    audit_db.log_event("service_stop", username="system", target=str(version))
    try:
        state = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if isinstance(state, dict):
        atomic_json.write_json(_path(), {**state, "stopped": True})
