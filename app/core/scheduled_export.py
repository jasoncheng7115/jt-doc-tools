"""排程設定匯出 — 定期把全站設定打包成 zip，並輪替舊檔。

預設**關閉**。啟用後由背景執行緒每小時檢查一次「距離上次匯出是否已達週期」，
到期就呼叫 `settings_export.export_to_zip` 產生一份備份到指定目錄，並依「保留份數」
刪掉最舊的。設定存 `data/scheduled_export.json`（mode 600）。

設定欄位：
  - enabled: bool（預設 False）
  - interval: 'daily' | 'weekly'（預設 daily）
  - target_dir: 匯出目錄（預設 data/settings_backups，隨 data 一起被既有備援帶走）
  - keep: 保留份數（預設 14，超過刪最舊）
  - categories: 要匯出的類別 id 清單（None/空 = 預設全含的類別）
  - last_run: epoch（唯讀，唔手動改）
"""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

from . import safe_paths
from . import atomic_json
from ..config import settings

logger = logging.getLogger(__name__)

_INTERVAL_SECONDS = {"daily": 86400, "weekly": 7 * 86400}
_CHECK_EVERY = 3600  # 每小時檢查一次是否到期

_LOCK = threading.RLock()
_CACHE: dict[str, Any] | None = None

_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "interval": "daily",
    "target_dir": "",        # 空 = data/settings_backups
    "keep": 14,
    "categories": None,      # None = settings_export 的預設類別
    "last_run": 0.0,
    "last_result": "",
}


def _path() -> Path:
    return settings.data_dir / "scheduled_export.json"


def _default_target() -> Path:
    return settings.data_dir / "settings_backups"


def get_settings() -> dict[str, Any]:
    global _CACHE
    with _LOCK:
        if _CACHE is None:
            p = _path()
            if p.exists():
                try:
                    raw = json.loads(p.read_text(encoding="utf-8"))
                    merged = json.loads(json.dumps(_DEFAULTS))
                    merged.update({k: raw[k] for k in raw if k in _DEFAULTS})
                    _CACHE = merged
                except Exception:
                    _CACHE = json.loads(json.dumps(_DEFAULTS))
            else:
                _CACHE = json.loads(json.dumps(_DEFAULTS))
        d = json.loads(json.dumps(_CACHE))
    # Present the effective target dir for the UI.
    d["target_dir_effective"] = d.get("target_dir") or str(_default_target())
    return d


def save_settings(new: dict[str, Any]) -> dict[str, Any]:
    """Validate + persist. Preserves last_run/last_result (read-only)."""
    global _CACHE
    interval = (new.get("interval") or "daily").strip()
    if interval not in _INTERVAL_SECONDS:
        raise ValueError("interval 只能是 daily 或 weekly")
    try:
        keep = int(new.get("keep", 14))
    except (TypeError, ValueError):
        raise ValueError("保留份數必須是整數")
    if keep < 1 or keep > 500:
        raise ValueError("保留份數需在 1–500 之間")
    target_dir = (new.get("target_dir") or "").strip()
    if target_dir:
        # 存檔當下就驗，讓管理員立刻看到錯誤（而不是等排程跑到才失敗）
        try:
            target_dir = str(safe_paths.safe_output_dir(target_dir))
        except safe_paths.UnsafeOutputDir as e:
            raise ValueError(str(e))
    cats = new.get("categories")
    if cats is not None and not isinstance(cats, list):
        raise ValueError("categories 必須是清單或 null")
    cur = get_settings()
    merged = {
        "enabled": bool(new.get("enabled")),
        "interval": interval,
        "target_dir": target_dir,
        "keep": keep,
        "categories": list(cats) if cats else None,
        "last_run": cur.get("last_run", 0.0),
        "last_result": cur.get("last_result", ""),
    }
    _write(merged)
    return get_settings()


def _write(d: dict[str, Any]) -> None:
    global _CACHE
    with _LOCK:
        atomic_json.write_json(_path(), d, mode=0o600)
        _CACHE = d


def _do_export(cfg: dict) -> dict:
    """Run one export to the target dir + rotate old backups."""
    from . import settings_export
    try:
        from ..main import VERSION
    except Exception:
        VERSION = "unknown"
    # target_dir 為 admin 設定。允許外部備份路徑（/mnt/backup 這類是合理用法），
    # 但一律經 safe_output_dir 正規化並擋掉系統目錄 / 相對路徑（見該函式說明）。
    raw = cfg.get("target_dir")
    target = safe_paths.safe_output_dir(raw) if raw else _default_target()
    target.mkdir(parents=True, exist_ok=True)
    name = f"jtdt-settings-{time.strftime('%Y%m%d-%H%M%S')}-v{VERSION}.zip"
    out_path = target / name
    result = settings_export.export_to_zip(
        out_path, cfg.get("categories"), app_version=VERSION)
    problem = settings_export.import_problem(out_path)
    if problem:
        logger.warning("settings export cannot be imported from the settings page: %s", problem)
    _rotate(target, int(cfg.get("keep", 14)))
    return {"file": str(out_path), "file_count": result["file_count"],
            "bytes": result["total_bytes"], "warning": problem}


def _record(result: str) -> None:
    """只更新上次執行的時間與結果；設定照磁碟上現在的，不拿開始時讀的那一份蓋回去。"""
    global _CACHE
    with _LOCK:
        _CACHE = None
        cur = {k: v for k, v in get_settings().items() if k in _DEFAULTS}
        _write({**cur, "last_run": time.time(), "last_result": result})


def _rotate(target: Path, keep: int) -> None:
    """Keep only the newest `keep` jtdt-settings-*.zip in target, plus the newest one the
    settings page can actually import (a backup that grew too large must not push it out)."""
    from . import settings_export
    try:
        backups = sorted(
            [p for p in target.glob("jtdt-settings-*.zip") if p.is_file()],
            key=lambda p: p.stat().st_mtime, reverse=True)
        usable = next((p for p in backups if not settings_export.import_problem(p)), None)
        for p in backups[keep:]:
            if p == usable:
                continue
            try:
                p.unlink()
            except OSError:
                pass
    except Exception:
        logger.exception("scheduled_export rotate failed")


def run_export_now() -> dict:
    """Force one export immediately (admin 'test' button). Updates last_run."""
    cfg = get_settings()
    res = _do_export(cfg)
    _record(f"{'WARN' if res.get('warning') else 'OK'}: {res['file_count']} 檔 / {res['bytes']/1024:.0f} KB" + (f"；{res['warning']}" if res.get("warning") else ""))
    return res


# ---------- background scheduler ----------

_SCHED_THREAD: threading.Thread | None = None
_SCHED_STOP = threading.Event()


def start_scheduler() -> None:
    global _SCHED_THREAD
    with _LOCK:
        if _SCHED_THREAD is not None and _SCHED_THREAD.is_alive():
            return
        _SCHED_STOP.clear()
        _SCHED_THREAD = threading.Thread(
            target=_loop, name="scheduled-export", daemon=True)
        _SCHED_THREAD.start()


def stop_scheduler() -> None:
    _SCHED_STOP.set()
    if _SCHED_THREAD is not None:
        _SCHED_THREAD.join(timeout=5)


def _due(cfg: dict, now: float) -> bool:
    if not cfg.get("enabled"):
        return False
    period = _INTERVAL_SECONDS.get(cfg.get("interval", "daily"), 86400)
    return (now - float(cfg.get("last_run") or 0.0)) >= period


def _audit_scheduled(details: dict) -> None:
    try:
        from . import audit_db
        audit_db.log_event("settings_export", username="system", target="schedule", details=details)
    except Exception:  # noqa: BLE001
        logger.warning("排程匯出的稽核紀錄寫入失敗", exc_info=True)


def _loop() -> None:
    # Small initial delay so startup isn't slowed by a first export.
    if _SCHED_STOP.wait(60):
        return
    while not _SCHED_STOP.is_set():
        try:
            cfg = get_settings()
            if _due(cfg, time.time()):
                res = _do_export(cfg)
                _record(f"{'WARN' if res.get('warning') else 'OK'}: {res['file_count']} 檔" + (f"；{res['warning']}" if res.get("warning") else ""))
                _audit_scheduled({"ok": True, "file": res["file"], "file_count": res["file_count"]})
                # 只記檔案數（int，非使用者可控），不把檔名塞進 log → 徹底無 log
                # injection 疑慮（CodeQL 不認 re.sub 為 sanitizer，改從源頭不記 tainted 值）。
                logger.info("scheduled settings export done: %d files",
                            int(res["file_count"]))
        except Exception as e:  # noqa: BLE001
            logger.exception("scheduled export failed")
            _audit_scheduled({"ok": False, "error": type(e).__name__})
            try:
                cur = {k: get_settings()[k] for k in _DEFAULTS}
                cur["last_result"] = "FAILED（見 server log）"
                _write(cur)
            except Exception:
                pass
        if _SCHED_STOP.wait(_CHECK_EVERY):
            break
