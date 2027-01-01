"""稽核記錄防竄改：改、刪、插、截尾、整個換回舊的都查得出來；正常清理與升級不誤報。"""
from __future__ import annotations

import shutil
import sqlite3
import threading
import time

import pytest

from app.config import settings
from app.core import audit_chain as C, audit_db, db, integrity


@pytest.fixture
def box(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(integrity, "alert", lambda *a: box_alerts.append(a[0]))
    box_alerts.clear()
    C._head_written.clear()
    audit_db.shutdown()                                 # 別的測試留下的寫入執行緒不可以同時開著這個檔案
    audit_db.init()
    yield audit_db.conn()
    db.close_thread_conns()


box_alerts: list[str] = []


def ev(i: int = 0, ts: float | None = None, kind: str = "t") -> tuple:
    return (ts if ts is not None else time.time(), f"u{i}", "127.0.0.1", kind, f"目標{i}", '{"n": %d}' % i)


def fill(c, n: int = 5, **kw) -> None:
    for i in range(n):
        C.write(c, ev(i, **kw))


def kinds(c) -> list[str]:
    return [p["kind"] for p in C.verify(c)["problems"]]


def test_clean_chain_passes(box):
    assert C.verify(box)["status"] == "not_started"
    fill(box)
    r = C.verify(box)
    assert (r["status"], r["checked"], r["legacy"], r["total"]) == ("ok", 5, 0, 0)
    assert integrity.key_path().stat().st_size == 32


@pytest.mark.parametrize("sql", [
    "UPDATE audit_events SET username='other' WHERE id=3",
    "UPDATE audit_events SET details_json='{}' WHERE id=3",
    "UPDATE audit_events SET ts=ts-60 WHERE id=3",
    "UPDATE audit_events SET ip='10.0.0.1' WHERE id=3",
    "UPDATE audit_events SET mac='' WHERE id=3",
    "DELETE FROM audit_events WHERE id=3",
    "DELETE FROM audit_events WHERE id=5",
    "DELETE FROM audit_events WHERE id=1",
    "DELETE FROM audit_events",
    "INSERT INTO audit_events(ts,username,ip,event_type,target,details_json) VALUES(1,'a','','x','','{}')",
    "UPDATE audit_events SET id=9 WHERE id=5",
    "UPDATE audit_chain SET last_id=4",
    "UPDATE audit_chain SET base_id=3",
    "DELETE FROM audit_chain",
])
def test_any_direct_change_is_found(box, sql):
    fill(box)
    box.execute(sql)
    r = C.verify(box)
    assert r["status"] == "problem" and r["total"] >= 1, sql


def test_swapping_two_rows_is_found(box):
    fill(box)
    a, b = (tuple(box.execute("SELECT ts,username,ip,event_type,target,details_json,mac FROM audit_events WHERE id=?", (i,)).fetchone()) for i in (2, 4))
    for i, v in ((2, b), (4, a)):
        box.execute("UPDATE audit_events SET ts=?,username=?,ip=?,event_type=?,target=?,details_json=?,mac=? WHERE id=?", (*v, i))
    assert "changed" in kinds(box)


def test_whole_database_replaced_by_an_older_copy(box, tmp_path):
    fill(box)
    box.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    shutil.copy2(audit_db.audit_db_path(), tmp_path / "old.sqlite")
    fill(box, 5)
    C.write_head(box, force=True)
    db.close_thread_conns()
    for s in ("-wal", "-shm"):
        (tmp_path / f"audit.sqlite{s}").unlink(missing_ok=True)
    (tmp_path / "old.sqlite").replace(audit_db.audit_db_path())
    c = audit_db.conn()
    assert kinds(c) == ["rolled_back"]
    C._head_written.clear()
    C.write(c, ev(99))                                  # 服務繼續寫：不可以把線索蓋掉就算了
    assert box_alerts == ["audit-chain"]
    r = C.verify(c)
    assert r["restarts"] == 1 and c.execute("SELECT details_json FROM audit_events WHERE event_type=?", (C.ALERT_EVENT,)).fetchone()[0] == '{"reason": "rolled_back"}'


def test_restoring_a_backup_on_purpose_is_not_reported(box, tmp_path):
    from app.core import db_health
    fill(box)
    assert db_health.backup_all()["created"]
    fill(box)
    C.write_head(box, force=True)
    db.close_thread_conns()
    assert db_health.restore("audit.sqlite")["ok"]
    c = audit_db.conn()
    C.write(c, ev())
    assert C.verify(c)["status"] == "ok" and box_alerts == []


def test_state_removed_restarts_loudly(box):
    fill(box)
    box.execute("DELETE FROM audit_chain")
    C.write(box, ev(7))
    assert box_alerts == ["audit-chain"]
    r = C.verify(box)
    assert r["status"] == "ok" and r["restarts"] == 1 and r["legacy"] == 5


def test_old_rows_are_outside_the_range(box):
    box.execute("INSERT INTO audit_events(ts,username,ip,event_type,target,details_json) VALUES(1,'old','','x','','{}')")
    fill(box, 3)
    r = C.verify(box)
    assert (r["status"], r["legacy"], r["checked"], r["restarts"]) == ("ok", 1, 3, 0) and box_alerts == []


def test_upgrading_a_v1_database_keeps_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    C._head_written.clear()
    c = sqlite3.connect(tmp_path / "audit.sqlite")
    audit_db._m1_initial(c)
    c.execute("INSERT INTO audit_events(ts,username,ip,event_type,target,details_json) VALUES(1,'old','','x','','{}')")
    c.execute("PRAGMA user_version=1")
    c.commit()
    c.close()
    audit_db.init()
    C.write(audit_db.conn(), ev())
    r = C.verify(audit_db.conn())
    assert (r["status"], r["legacy"], r["checked"]) == ("ok", 1, 1)
    db.close_thread_conns()


def test_a_v1_table_that_was_emptied_is_not_reported_as_missing(box):
    """清空過的資料表，下一個編號不會從 1 開始：不可以當成少了幾筆。"""
    for _ in range(3):
        box.execute("INSERT INTO audit_events(ts,username,ip,event_type,target,details_json) VALUES(1,'old','','x','','{}')")
    box.execute("DELETE FROM audit_events")
    fill(box, 2)
    r = C.verify(box)
    assert (r["status"], r["checked"], r["legacy"]) == ("ok", 2, 0) and box_alerts == []


def test_purge_keeps_rows_written_while_the_clock_was_ahead(box):
    now = time.time()
    for i, age in enumerate((130, 100, -2)):
        C.write(box, ev(i, ts=now - age * C.DAY))
    assert C.purge(box, now - 90 * C.DAY, now) == 2        # 只刪真的到期的
    r = C.verify(box)
    assert (r["status"], r["checked"]) == ("ok", 1)
    assert C.purge(box, now - 90 * C.DAY, now) == 0


def test_purge_waits_when_the_key_cannot_be_read(box):
    now = time.time()
    for i, age in enumerate((100, 90, 1)):
        C.write(box, ev(i, ts=now - age * C.DAY))
    key = integrity.key_path().read_bytes()
    integrity.key_path().write_bytes(b"")
    assert C.purge(box, now - 30 * C.DAY, now) == 0
    integrity.key_path().write_bytes(key)
    assert C.verify(box)["status"] == "ok" and C.purge(box, now - 30 * C.DAY, now) == 2
    assert C.verify(box)["status"] == "ok"


def test_restoring_drops_the_last_result(box):
    fill(box)
    C.result_path().write_text('{"status": "ok", "at": 1}', encoding="utf-8")
    C.accept_restore()
    assert C.last_result() is None


def test_purge_moves_the_start_and_ignores_future_rows(box):
    now = time.time()
    for i, age in enumerate((100, 90, -400, 80, 1, 0)):    # 第 3 筆是主機時間跑到未來時寫的
        C.write(box, ev(i, ts=now - age * C.DAY))
    assert C.purge(box, now - 30 * C.DAY, now) == 4
    r = C.verify(box)
    assert (r["status"], r["checked"]) == ("ok", 2)
    C.write(box, ev(8))
    assert C.verify(box)["status"] == "ok"
    assert C.purge(box, now + 10, now + 10) == 3 and C.verify(box)["status"] == "ok"    # 全部到期
    C.write(box, ev(9))
    assert C.verify(box)["status"] == "ok"
    assert C.purge(box, 5) == 0


def test_purge_does_not_hide_a_broken_state(box):
    fill(box, 4, ts=10.0)
    box.execute("UPDATE audit_chain SET last_id=2")
    C.purge(box, 1000.0)
    assert C.verify(box)["status"] == "problem"


def test_a_damaged_key_never_loses_events(box):
    fill(box, 2)
    good = integrity.key_path().read_bytes()
    integrity.key_path().write_bytes(b"x" * 40)
    C.write(box, ev(3))
    assert box.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == 3
    assert C.verify(box)["status"] == "no_key"
    integrity.key_path().write_bytes(good)
    C.write(box, ev(4))
    assert kinds(box) == ["unsigned"]


def test_another_key_is_told_apart_from_tampering(box):
    fill(box, 2)
    integrity.key_path().unlink()
    assert set(kinds(box)) == {"other_key"}
    C.write(box, ev(4))
    assert box_alerts == ["audit-chain"]


def test_two_writers_share_one_chain(box):
    """服務與命令列同時寫。"""
    def work(k):
        c = audit_db._open_writer(audit_db.audit_db_path())
        for i in range(40):
            C.write(c, ev(i, kind=k))
        c.close()
    ts = [threading.Thread(target=work, args=(k,)) for k in "abc"]
    [t.start() for t in ts]
    [t.join() for t in ts]
    r = C.verify(box)
    assert (r["status"], r["checked"], r["restarts"]) == ("ok", 120, 0)


def test_writer_thread_signs(box):
    audit_db.log_event("login_success", username="amy")
    end = time.time() + 10
    while time.time() < end and not box.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]:
        time.sleep(0.02)
    time.sleep(0.05)
    assert C.verify(box)["status"] == "ok" and box.execute("SELECT mac FROM audit_events").fetchone()[0]


def test_daily_check_reports_once_a_day(box, monkeypatch):
    seen = []
    monkeypatch.setattr(audit_db, "log_event", lambda k, **kw: seen.append(k))
    fill(box)
    assert C.daily()["status"] == "ok" and C.daily() is None and not seen
    box.execute("UPDATE audit_events SET username='x' WHERE id=2")
    r = C.check_now("amy")
    assert r["status"] == "problem" and seen == ["audit_integrity_failed"] and box_alerts == ["audit-check"]
    assert C.last_result()["by"] == "amy"


def test_purpose_and_key_file(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    t = integrity.sign("a", {"x": 1})
    assert integrity.check("a", {"x": 1}, t) == "ok" and integrity.check("b", {"x": 1}, t) == "changed"
    assert integrity.check("a", {"x": 2}, t) == "changed" and integrity.check("a", {"x": 1}, None) == "unsigned"
    import os
    if os.name == "posix":
        assert integrity.key_path().stat().st_mode & 0o777 == 0o600
    integrity.key_path().write_bytes(b"")
    with pytest.raises(integrity.IntegrityKeyError):    # 檔案在但壞了：不可以自己換一把
        integrity.sign("a", 1)
    assert integrity.key_path().read_bytes() == b""


def test_only_the_service_and_administrators_can_read_the_key(box, monkeypatch):
    """Windows 的新檔案會繼承資料夾權限，一般使用者讀得到金鑰；要真的看權限，不能只看有沒有呼叫。"""
    import stat
    import subprocess
    import sys
    C.write(box, ev(1))
    p = integrity.key_path()
    if sys.platform == "win32":
        acl = subprocess.run(["icacls", str(p)], capture_output=True).stdout
        assert b"(I)" not in acl and b"Users" not in acl
        return
    p.chmod(0o644)                                          # 例如從備份還原回來的
    integrity.protect()
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    calls = []
    monkeypatch.setattr(integrity.sys, "platform", "win32")
    monkeypatch.setattr(integrity.subprocess, "run", lambda a, **k: calls.append(a) or subprocess.CompletedProcess(a, 0))
    integrity.protect()
    monkeypatch.undo()
    assert calls[0][0] == "icacls" and "/inheritance:r" in calls[0] and integrity._key()
