"""稽核記錄防竄改：每一筆的簽章都包含前一筆的簽章，改、刪、插一筆都會對不起來。

* 只有 `audit_db` 的寫入執行緒（與命令列）會新增；新增與更新鏈尾在同一個交易裡。
* 升級以前就有的紀錄沒有簽章，從啟用那一筆開始算，之前的列為「不在檢查範圍」。
* 保留期限到期的從最前面刪，刪到哪裡簽進起點；所以正常清理不會被當成被刪。
* 鏈尾另外寫一份到 `data/.audit_head.json`（最多每分鐘一次）：整個資料庫被換回舊的那一份也看得出來。
* 簽不了（金鑰檔壞掉）時紀錄照寫、不簽：寧可少了保護也不可以少一筆稽核；檢查時會列為「沒有簽章」。
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Optional

from . import atomic_json, db, integrity

log = logging.getLogger(__name__)

DAY = 86400.0
HEAD_EVERY = 60.0
MAX_LISTED = 50
ALERT_EVENT = "audit_chain_restarted"
_COLS = "id, ts, username, ip, event_type, target, details_json, mac"
_head_written: dict[str, float] = {}


def schema(conn: sqlite3.Connection) -> None:
    if "mac" not in {r[1] for r in conn.execute("PRAGMA table_info(audit_events)")}:
        conn.execute("ALTER TABLE audit_events ADD COLUMN mac TEXT NOT NULL DEFAULT ''")
    conn.execute("CREATE TABLE IF NOT EXISTS audit_chain (id INTEGER PRIMARY KEY CHECK (id=1), started_at REAL NOT NULL,"
                 " base_id INTEGER NOT NULL, base_mac TEXT NOT NULL, last_id INTEGER NOT NULL, last_mac TEXT NOT NULL,"
                 " sig TEXT NOT NULL)")


def head_path() -> Path:
    from ..config import settings
    return settings.data_dir / ".audit_head.json"


# ------------------------------------------------------------------ 鏈的狀態

_STATE = ("started_at", "base_id", "base_mac", "last_id", "last_mac")


def _load(conn: sqlite3.Connection) -> tuple[Optional[dict], str]:
    """`(狀態, 簽章檢查結果)`；沒有狀態時是 `(None, "missing")`。"""
    r = conn.execute(f"SELECT {', '.join(_STATE)}, sig FROM audit_chain WHERE id=1").fetchone()  # noqa: S608
    if r is None:
        return None, "missing"
    st = dict(zip(_STATE, tuple(r)[:5]))
    return st, integrity.check("audit-state", st, r[5])


def _save(conn: sqlite3.Connection, st: dict) -> None:
    conn.execute(f"INSERT OR REPLACE INTO audit_chain(id, {', '.join(_STATE)}, sig) VALUES(1,?,?,?,?,?,?)",  # noqa: S608
                 (*(st[k] for k in _STATE), integrity.sign("audit-state", st)))


def _mac(prev: str, row: tuple) -> str:
    return integrity.sign("audit-event", [prev, *row])


def _read_head() -> tuple[Optional[dict], str]:
    try:
        h = json.loads(head_path().read_text(encoding="utf-8"))
        return h, integrity.check("audit-head", {k: h[k] for k in ("last_id", "last_mac", "ts")}, h.get("sig"))
    except FileNotFoundError:
        return None, "missing"
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None, "changed"


def write_head(conn: sqlite3.Connection, *, force: bool = False) -> bool:
    """鏈尾寫到資料庫以外的地方。失敗不影響稽核本身。
    回 True ＝ 上次寫的鏈尾在資料庫裡找不到：整個資料庫被換成舊的了。"""
    key, now = str(head_path()), time.time()
    if not force and now - _head_written.get(key, 0) < HEAD_EVERY:
        return False
    _head_written[key] = now
    try:
        st, ok = _load(conn)
        if st is None or ok != "ok":
            return False
        head, head_ok = _read_head()
        back = head_ok == "ok" and not _has(conn, st, head)
        h = {"last_id": st["last_id"], "last_mac": st["last_mac"], "ts": now}
        atomic_json.write_json(head_path(), {**h, "sig": integrity.sign("audit-head", h)}, mode=0o600)
        return back
    except Exception as e:  # noqa: BLE001
        log.warning("稽核鏈尾寫不進去：%s", type(e).__name__)
        return False


def _has(conn: sqlite3.Connection, st: dict, head: dict) -> bool:
    if head["last_id"] <= st["base_id"]:                # 已經到期清掉的那一段
        return True
    r = conn.execute("SELECT mac FROM audit_events WHERE id=?", (head["last_id"],)).fetchone()
    return r is not None and r[0] == head["last_mac"]


# ------------------------------------------------------------------ 新增與清理

def append(conn: sqlite3.Connection, event: tuple) -> Optional[str]:
    """新增一筆並接上鏈。`event`＝(ts, username, ip, event_type, target, details_json)。
    鏈斷了要重新起算時回原因（呼叫端另外記一筆），平常回 None。"""
    restarted = None
    try:
        with db.tx(conn):
            st, ok = _load(conn)
            if ok != "ok":
                old = st is not None or head_path().exists() or conn.execute(
                    "SELECT 1 FROM audit_events WHERE mac<>'' LIMIT 1").fetchone() is not None
                restarted = ok if old else None
                last = conn.execute("SELECT COALESCE(MAX(id),0) FROM audit_events").fetchone()[0]
                st = {"started_at": event[0], "base_id": last, "base_mac": "", "last_id": last, "last_mac": ""}
            rid = _insert(conn, event)
            if not st["last_mac"]:                      # 起點以實際的編號為準：清空過的資料表，編號不會從 1 開始
                st.update(base_id=rid - 1, last_id=rid - 1)
            mac = _mac(st["last_mac"], (rid, *event))
            conn.execute("UPDATE audit_events SET mac=? WHERE id=?", (mac, rid))
            _save(conn, {**st, "last_id": rid, "last_mac": mac})
    except (integrity.IntegrityKeyError, OSError) as e:
        log.error("稽核記錄沒有簽章（%s）：請檢查資料目錄裡的 .integrity_key", e)
        _insert(conn, event)
        return None
    back = write_head(conn, force=restarted is not None)
    return restarted or ("rolled_back" if back else None)


def write(conn: sqlite3.Connection, event: tuple) -> None:
    """寫入執行緒用的：新增一筆；鏈有異常時另外記一筆 `audit_chain_restarted` 並通知管理員。"""
    reason = append(conn, event)
    if reason:
        append(conn, (time.time(), "system", "", ALERT_EVENT, "audit", json.dumps({"reason": reason})))
        log.error("稽核記錄的防竄改鏈有異常：%s", reason)
        integrity.alert("audit-chain", "jt-doc-tools 的稽核記錄可能被動過", [
            "稽核資料庫的狀態跟上次寫入時對不起來，已經從這裡重新起算。",
            "如果剛從備份還原過資料，這是正常的；不是的話請檢查誰動過主機上的資料目錄。",
            "可以在「設定 → 稽核記錄」按「檢查完整性」看結果。"])


def _insert(conn: sqlite3.Connection, event: tuple) -> int:
    return conn.execute("INSERT INTO audit_events(ts,username,ip,event_type,target,details_json) VALUES (?,?,?,?,?,?)",
                        event).lastrowid


def purge(conn: sqlite3.Connection, cutoff: float, now: Optional[float] = None) -> int:
    """刪掉 `cutoff` 以前的，**只從最前面連續刪**：中間不會留洞。

    主機時間曾經跑到未來時寫的那幾筆，後面還有已經到期的紀錄才一起刪（它其實更早）；後面沒有的一律留著，
    不可以因為時間不對就提早刪掉。"""
    now = time.time() if now is None else now
    with db.tx(conn):
        valid = conn.execute("SELECT MIN(id) FROM audit_events WHERE ts>=? AND ts<=?", (cutoff, now + DAY)).fetchone()[0]
        last = conn.execute("SELECT MAX(id) FROM audit_events WHERE ts<? AND (? IS NULL OR id<?)",
                            (cutoff, valid, valid)).fetchone()[0]
        if last is None:
            return 0
        keep = last + 1
        try:
            st, ok = _load(conn)
        except integrity.IntegrityKeyError as e:        # 起點簽不了就先不清：只刪不記的話，之後會變成「少了幾筆」
            log.error("稽核記錄這次沒有清理，金鑰讀不到：%s", e)
            return 0
        mac = conn.execute("SELECT mac FROM audit_events WHERE id<? AND mac<>'' ORDER BY id DESC LIMIT 1", (keep,)).fetchone()
        n = conn.execute("DELETE FROM audit_events WHERE id<?", (keep,)).rowcount
        if ok == "ok" and last > st["base_id"]:
            _save(conn, {**st, "base_id": last, "base_mac": mac[0] if mac else st["base_mac"]})
    return n


def accept_restore() -> None:
    """管理員從備份還原了稽核資料庫：舊的鏈尾與上次的檢查結果都不再適用（還原這件事由呼叫端記稽核）。"""
    head_path().unlink(missing_ok=True)
    result_path().unlink(missing_ok=True)
    _head_written.clear()


# ------------------------------------------------------------------ 檢查

def result_path() -> Path:
    from ..config import settings
    return settings.data_dir / "audit_check.json"


def _read_result() -> dict:
    try:
        r = json.loads(result_path().read_text(encoding="utf-8"))
        return r if isinstance(r, dict) else {}
    except (OSError, ValueError):
        return {}


def last_result() -> Optional[dict]:
    """上次檢查稽核記錄的結果；沒有檢查過回 None。"""
    r = _read_result()
    return {k: v for k, v in r.items() if k != "daily"} if "status" in r else None


def check_now(by: str = "system") -> dict:
    """檢查、存結果；有問題就記稽核並通知管理員。"""
    from . import audit_db
    t = time.time()
    r = verify(audit_db.conn())
    r.update(at=t, by=by, seconds=round(time.time() - t, 1))
    atomic_json.write_json(result_path(), {**r, "daily": _read_result().get("daily") or {}}, mode=0o600)
    if r["status"] in ("problem", "no_key"):
        audit_db.log_event("audit_integrity_failed", username=by, target="audit", details={
            "status": r["status"], "problems": r["total"], "first": r["problems"][:5]})
        integrity.alert("audit-check", "jt-doc-tools 的稽核記錄沒有通過完整性檢查", [
            "稽核金鑰讀不到，這次沒有檢查。" if r["status"] == "no_key" else f"發現 {r['total']} 處對不起來。",
            "請到「設定 → 稽核記錄」看是哪幾筆。"])
    return r


def daily() -> Optional[dict]:
    """每日檢查（掛在 6 小時一次的清理上，每一項滿 20 小時才做）：稽核記錄、收文與發文的簽章。

    三項各記各的時間：有人手動檢查過稽核記錄，或其中一項出錯，都不會讓其他兩項跳過。"""
    out: Optional[dict] = None
    for name, fn in (("audit", check_now), ("inbox", _check_inbox), ("outbox", _check_outbox)):
        try:
            at = float((_read_result().get("daily") or {}).get(name) or 0)
        except (TypeError, ValueError, AttributeError):
            at = 0.0
        if 0 <= time.time() - at < 20 * 3600:
            continue
        try:
            r = fn()
        except Exception:  # noqa: BLE001 — 下一次清理再試
            log.exception("每日完整性檢查沒有做完：%s", name)
            continue
        out = r if name == "audit" else out
        now = _read_result()
        atomic_json.write_json(result_path(), {**now, "daily": {**(now.get("daily") or {}), name: time.time()}}, mode=0o600)
    return out


def _check_box(area: str, box: Any) -> None:
    if not box.db_path().exists():
        return
    for bad in box.verify_all(files=False)["bad"]:
        integrity.report(area, bad["number"], bad["status"], username="system", id=bad["id"])


def _check_inbox() -> None:
    from . import doc_inbox
    _check_box("收文", doc_inbox)


def _check_outbox() -> None:
    from . import doc_outbox
    _check_box("發文", doc_outbox)


def verify(conn: sqlite3.Connection, progress: Optional[Callable[[int], None]] = None) -> dict:
    """從頭算一次。回 `{"status", "checked", "legacy", "since", "problems": [{"id","kind"}], "total", "restarts"}`。
    `restarts` 是範圍內「重新起算」的次數：鏈本身是好的，但之前出過事，要看那幾筆稽核。

    `status`：`ok`、`not_started`（還沒有簽過的紀錄）、`problem`、`no_key`（金鑰檔壞掉，沒辦法檢查）。
    `kind`：`changed` 內容被改、`missing` 前面少了幾筆、`unsigned` 沒有簽章、`tail_missing` 最後面少了幾筆、
    `rolled_back` 整個資料庫被換成舊的、`state_missing`／`state_changed`／`other_key` 鏈的狀態不對。
    """
    out: dict[str, Any] = {"status": "ok", "checked": 0, "legacy": 0, "since": None, "problems": [], "total": 0, "restarts": 0}

    def bad(kind: str, rid: int = 0, **extra) -> None:
        out["total"] += 1
        out["status"] = "problem"
        if len(out["problems"]) < MAX_LISTED:
            out["problems"].append({"id": rid, "kind": kind, **extra})

    try:
        signer = integrity.Signer()
    except integrity.IntegrityKeyError as e:
        return {**out, "status": "no_key", "detail": str(e)}
    conn.execute("BEGIN")                               # 讀的是同一個時間點：檢查期間新寫入的不會混進來
    try:
        head, head_ok = _read_head()
        if head_ok not in ("ok", "missing"):
            head = None
        st, ok = _load(conn)
        if st is None:
            out["legacy"] = conn.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]
            if head_ok != "missing" or conn.execute(
                    "SELECT 1 FROM audit_events WHERE mac<>'' LIMIT 1").fetchone():
                bad("state_missing")
            else:
                out["status"] = "not_started"
            return out
        if ok != "ok":
            bad("other_key" if ok == "other_key" else "state_changed")
        out["since"] = st["started_at"]
        out["legacy"] = conn.execute("SELECT COUNT(*) FROM audit_events WHERE id<=?", (st["base_id"],)).fetchone()[0]
        prev, prev_id, head_seen = st["base_mac"], st["base_id"], head is None or head["last_id"] <= st["base_id"]
        for r in conn.execute(f"SELECT {_COLS} FROM audit_events WHERE id>? ORDER BY id", (st["base_id"],)):  # noqa: S608
            rid, mac = r[0], r[7]
            out["checked"] += 1
            out["restarts"] += r[4] == ALERT_EVENT
            if progress and out["checked"] % 20000 == 0:
                progress(out["checked"])
            if rid != prev_id + 1:
                bad("missing", rid, count=rid - prev_id - 1)
            elif not mac:
                bad("unsigned", rid)
            else:
                got = signer.check("audit-event", [prev, *tuple(r)[:7]], mac)
                if got != "ok":
                    bad(got, rid)
            if head is not None and rid == head["last_id"]:
                head_seen = mac == head["last_mac"]
            prev, prev_id = mac or prev, rid
        if prev_id < st["last_id"]:
            bad("tail_missing", prev_id, count=st["last_id"] - prev_id)
        elif ok == "ok" and prev != st["last_mac"]:
            bad("changed", prev_id)
        if head_ok not in ("ok", "missing") and ok == "ok":
            bad("head_changed")
        elif head_ok == "ok" and not head_seen:
            bad("rolled_back", head["last_id"])
        return out
    except integrity.IntegrityKeyError as e:
        return {**out, "status": "no_key", "detail": str(e)}
    finally:
        if conn.in_transaction:
            conn.execute("COMMIT")
