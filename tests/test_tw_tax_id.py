"""統一編號檢查碼：2023 年 4 月起是「被 5 整除」，全站只能有一份。測試號碼都是 0 開頭的杜撰值。"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.core.tw_tax_id import is_valid

ROOT = Path(__file__).resolve().parent.parent


def _old_rule(no: str) -> bool:
    total = sum(sum(divmod(int(d) * w, 10)) for d, w in zip(no, (1, 2, 1, 2, 1, 2, 4, 1)))
    return total % 10 == 0 or (no[6] == "7" and (total + 1) % 10 == 0)


@pytest.mark.parametrize("no,ok", [
    ("00000005", True), ("00000011", True), ("00000070", True), ("00000071", False), ("00000074", True), ("00000075", True),
    ("00000001", False), ("0000000", False), ("000000050", False), ("0000000A", False), ("", False),
    ("０００００００５", True), (" 0000005", False), ("00000005\n", False),
])
def test_rule(no, ok):
    assert is_valid(no) is ok


def test_everything_the_old_rule_accepted_still_passes():
    nums = [f"{i:08d}" for i in range(0, 10 ** 8, 997)]
    old = [n for n in nums if _old_rule(n)]
    assert old and all(is_valid(n) for n in old)
    assert sum(map(is_valid, nums)) > 1.8 * len(old), "新規則應該多接受約一倍的號碼"


def test_all_tools_use_the_same_check():
    from app.tools.business_card_reader import extract
    from app.tools.doc_deident import patterns
    from app.tools.submission_check.checks import l1_rules
    assert extract.vat_checksum_ok is patterns._twbiz_valid is l1_rules._validate_tax_id is is_valid
    from app.tools.text_deident.router import _fake_twbiz
    assert all(is_valid(_fake_twbiz("")) for _ in range(200))


def test_no_second_copy_of_the_weights():
    hits = [str(p.relative_to(ROOT)) for p in (ROOT / "app").rglob("*.py")
            if re.search(r"1, ?2, ?1, ?2, ?1, ?2, ?4, ?1", p.read_text(encoding="utf-8"))]
    assert hits == [str(Path("app/core/tw_tax_id.py"))]


def test_deident_masks_a_number_only_the_new_rule_accepts():
    """端到端：一般 API 送進文字，只有新規則才通過的統編也要被遮掉。"""
    from fastapi.testclient import TestClient
    from app.main import app
    no = "00000005"
    assert not _old_rule(no)
    r = TestClient(app).post("/tools/text-deident/api/text-deident", json={"text": f"統一編號 {no}", "mode": "mask"})
    assert r.status_code == 200, r.text
    assert no not in r.json().get("text", r.text), r.text


def test_submission_check_accepts_it():
    from app.tools.submission_check.checks.l1_rules import extract_tax_ids
    assert extract_tax_ids("統編 00000005，代號 00000001") == [("00000005", True), ("00000001", False)]
