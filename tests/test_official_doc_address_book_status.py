"""地址簿的 STATUSCODE（v1.17.58）：F / D 的機關目前不能電子交換。

不從地址簿濾掉（機關還在、紙本照寄），而是：查機關時標出來、交換表單（SW）不放、
`can_exchange()` 回 False。v1.17.58 之前存的 `orgs.json` 每筆只有兩欄 → 狀態不知道，當作可以。
"""
from __future__ import annotations

import json

from app.core import official_doc_sources as ods
from tests.test_official_doc_sources import A, _point, allow_fake, clean, srv  # noqa: F401

CSV = ("﻿ORGID,ORGNAME,STATUSCODE,UPDATETIME\n"
       "Q10000000A,嘉禾市政府,T,2026-01-01 00:00:00\n"
       "Q20000000B,嘉禾市暫停示範處,F,2026-01-01 00:00:00\n"
       "Q30000000C,嘉禾市停止示範局,D,2026-01-01 00:00:00\n").encode("utf-8")


def _load(srv, body=CSV):
    srv.routes["/ab.csv"] = (200, {}, body)
    _point(A, srv.url("/ab.csv"))
    r = ods.download_now(A)
    assert r["ok"] and r["count"] == 3, r


def test_status_is_kept_and_shown_in_search(clean, allow_fake, srv):
    _load(srv)
    by = {o["orgName"]: o for o in ods.search_orgs("嘉禾", limit=10)}
    assert by["嘉禾市政府"]["status"] == "T" and by["嘉禾市政府"]["exchangeable"] is True
    assert by["嘉禾市暫停示範處"]["status"] == "F" and by["嘉禾市暫停示範處"]["exchangeable"] is False
    assert by["嘉禾市停止示範局"]["status"] == "D" and by["嘉禾市停止示範局"]["exchangeable"] is False


def test_not_exchangeable_orgs_are_not_dropped(clean, allow_fake, srv):
    """機關還在，只是不能電子交換 —— 名稱照樣對得到代碼（DI 本文要填）。"""
    _load(srv)
    assert ods.exact_org_code("嘉禾市暫停示範處") == "Q20000000B"
    assert ods.org_status("Q20000000B") == "F"
    assert ods.can_exchange("Q20000000B") is False
    assert ods.can_exchange("q30000000c") is False          # 代碼不分大小寫
    assert ods.can_exchange("Q10000000A") is True


def test_json_status_key_is_read(clean, allow_fake, srv):
    body = json.dumps([{"orgId": "Q1", "orgName": "嘉禾甲", "statusCode": "d"},
                       {"orgId": "Q2", "orgName": "嘉禾乙", "statusCode": "T"},
                       {"orgId": "Q3", "orgName": "嘉禾丙"}], ensure_ascii=False).encode()
    _load(srv, body)
    assert ods.org_status("Q1") == "D" and not ods.can_exchange("Q1")
    assert ods.org_status("Q3") == "" and ods.can_exchange("Q3")


def test_old_two_column_orgs_json_still_works(clean, allow_fake, srv):
    """舊版存的 orgs.json（每筆兩欄）照樣查得到，狀態不知道 → 當作可以交換。"""
    _load(srv)
    p = ods._source_dir(A) / "current" / "orgs.json"
    obj = json.loads(p.read_text(encoding="utf-8"))
    obj["orgs"] = [row[:2] for row in obj["orgs"]]
    p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    hit = ods.search_orgs("嘉禾市暫停示範處")[0]
    assert hit["status"] == "" and hit["exchangeable"] is True
    assert ods.exact_org_code("嘉禾市政府") == "Q10000000A"
    assert ods.can_exchange("Q20000000B") is True
