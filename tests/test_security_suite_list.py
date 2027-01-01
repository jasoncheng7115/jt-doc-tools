"""資安測試清單只有一份：`tests/security_suite.txt`，CI 與 TEST_PLAN_SECURITY.md 都讀它。

兩邊各列一份的話一定會漂掉（外部審查指出：發文匣寫在說明表裡，兩邊的指令卻都沒有跑它）。
"""
from __future__ import annotations

import re
from pathlib import Path

from tools.repo_paths import public_root

ROOT = Path(__file__).resolve().parents[1]
SUITE = (ROOT / "tests" / "security_suite.txt").read_text(encoding="utf-8").splitlines()
USE = "@tests/security_suite.txt"


def test_the_list_is_clean():
    assert len(SUITE) > 30 and SUITE == sorted(set(SUITE))
    assert not [s for s in SUITE if not re.fullmatch(r"tests/test_[a-z0-9_]+\.py", s) or not (ROOT / s).is_file()]


def test_ci_and_the_plan_both_use_it():
    ci = (public_root() / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    job = ci.split("\n  security:\n", 1)[1].split("\n      - name: bandit", 1)[0]
    plan = _plan()
    for text in (job, plan.split("```bash", 1)[1].split("```", 1)[0]):
        assert USE in text and not re.search(r"tests/test_\w+\.py", text), "清單要寫在 security_suite.txt，不要另外列"


def test_everything_the_plan_describes_is_run():
    names = {n for line in _plan().splitlines() if line.startswith("| `test_")
             for n in re.findall(r"test_\w+\.py", line.split("|")[1])}
    assert len(names) > 20
    assert not sorted(n for n in names if f"tests/{n}" not in SUITE)


def _plan() -> str:
    """測試計畫的 §1（自動化）。"""
    text = (ROOT / "TEST_PLAN_SECURITY.md").read_text(encoding="utf-8")
    return text.split("\n## 1. ", 1)[1].split("\n## 2. ", 1)[0]
