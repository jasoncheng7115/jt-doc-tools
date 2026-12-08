"""統編資料庫下載匯入的時候，查詢頁不可以 500（database is locked）。

教材會話 2026-12-08 回報：在練習站下載統編資料時，打開 /tools/vat-lookup/ 回 500。
匯入是一個長的寫入交易；讀的那一邊如果也做了寫入（每次讀都先跑一次建表 / 補欄位 / FTS 探測），
就得等寫入鎖，10 秒後 `database is locked`。判準：別的連線佔著寫入鎖的時候，
`get_meta()`、`get_category_stats()`、`lookup_vat()`、查詢頁都要照常回應。
"""
from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from app.core import vat_db
from tests.test_vat_db import vat_tmp  # noqa: F401


def _seed():
    vat_db.ingest_csv(("統一編號,營業人名稱,營業地址\n"
                       "12345678,測試公司,台北\n").encode("utf-8"), source="test")


@pytest.fixture
def writer(vat_tmp):  # noqa: F811
    """另一條連線開著寫入交易不放（模擬下載匯入中）。"""
    _seed()
    conn = sqlite3.connect(str(vat_db._db_path()), isolation_level=None, timeout=1)
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT OR REPLACE INTO vat_meta(key, value) VALUES ('importing', '1')")
    yield conn
    conn.execute("ROLLBACK")
    conn.close()


def _fast(fn, *a):
    t0 = time.monotonic()
    out = fn(*a)
    return out, time.monotonic() - t0


def test_reads_do_not_wait_for_the_import(writer):
    meta, t1 = _fast(vat_db.get_meta)
    cats, t2 = _fast(vat_db.get_category_stats)
    hit, t3 = _fast(vat_db.lookup_vat, "12345678")
    assert hit and hit["name"] == "測試公司"
    assert max(t1, t2, t3) < 3, ("讀取被寫入鎖卡住了", t1, t2, t3)


def test_page_does_not_500_during_import(writer, client):
    r = client.get("/tools/vat-lookup/")
    assert r.status_code == 200, r.status_code


def test_reads_do_not_create_missing_indexes_while_importing(vat_tmp):  # noqa: F811
    """換表那一段索引還沒建好時，讀的一方不可以自己去建索引（那是寫入，會被匯入卡住）。"""
    _seed()
    conn = sqlite3.connect(str(vat_db._db_path()), isolation_level=None, timeout=1)
    conn.execute("DROP INDEX IF EXISTS idx_vat_category")      # 換表後、索引還沒建好的那一刻
    conn.execute("BEGIN IMMEDIATE")                             # 匯入那邊正在寫（例如在建索引）
    conn.execute("INSERT OR REPLACE INTO vat_meta(key, value) VALUES ('importing', '1')")
    try:
        meta, t = _fast(vat_db.get_meta)
        assert t < 3, ("讀取去等寫入鎖了", t)
    finally:
        conn.execute("ROLLBACK")
        conn.close()


def test_reads_issue_no_schema_writes(vat_tmp):  # noqa: F811
    """讀取路徑完全不下 CREATE / ALTER / DROP（舊寫法每次讀都先跑一次建表與補欄位）。"""
    _seed()
    seen = []
    orig = vat_db._connect

    def traced():
        c = orig()
        c.set_trace_callback(seen.append)
        return c
    vat_db._connect = traced
    try:
        vat_db.get_meta()
        vat_db.get_category_stats()
        vat_db.lookup_vat("12345678")
    finally:
        vat_db._connect = orig
    ddl = [s for s in seen if s.strip().upper().startswith(("CREATE", "ALTER", "DROP"))]
    assert not ddl, ddl


def test_swap_is_one_transaction(vat_tmp):  # noqa: F811
    """匯入完的換表（刪舊表、改名、建索引、寫 meta）要在同一個交易裡：
    中間沒有「舊表沒了、新表還沒好」的時刻讓讀的人看到。"""
    _seed()
    seen = []
    orig = vat_db._connect

    def traced():
        c = orig()
        c.set_trace_callback(seen.append)
        return c
    vat_db._connect = traced
    try:
        vat_db.ingest_csv(("統一編號,營業人名稱,營業地址\n"
                           "87654321,範例商行,新北\n").encode("utf-8"), source="test2")
    finally:
        vat_db._connect = orig
    norm = [x.strip().upper() for x in seen]
    i_drop = next(i for i, x in enumerate(norm) if x.startswith("DROP TABLE IF EXISTS VAT_REGISTRY") and "STAGING" not in x)
    i_rename = next(i for i, x in enumerate(norm) if "RENAME TO VAT_REGISTRY" in x)
    begin = max(i for i, x in enumerate(norm[:i_drop]) if x.startswith("BEGIN"))
    commits = [i for i, x in enumerate(norm) if x.startswith("COMMIT") and i > begin]
    assert commits and commits[0] > i_rename, "刪舊表到改名之間不可以提交"
    assert vat_db.lookup_vat("87654321")["name"] == "範例商行"
