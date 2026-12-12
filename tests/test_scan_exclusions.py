"""原碼掃描（SAST）排除清單在各工具設定檔裡一致（v1.17.68）。

客戶請第三方做原碼檢測：測試、第三方、產生的檔、開發工具不算產品原碼。清單寫在好幾個工具的設定檔裡
（Sonar、Semgrep、Snyk、Bandit、GitHub linguist）加上 SECURITY.md 給人看 —— 同一份清單寫好幾處一定會漂，
這裡逐一比對，而且**產品原碼（app/、static/js/）絕不可以被排除**。
"""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

from tools.repo_paths import public_root

ROOT = Path(__file__).resolve().parent.parent
PUB = public_root()

#: 唯一的清單（改這裡，再改各設定檔）
EXCLUDED_DIRS = ["tests", "static/vendor", "paper-backup-offline", "docs", "tools", "scripts"]
EXCLUDED_FILES = ["build-*.py", "docker-gpu-excl.py", "packaging/windows/*.exe"]
NEVER_EXCLUDED = ["app", "static/js", "static/css", "install.sh", "install.ps1", "install-office.sh"]


def _sonar() -> list[str]:
    txt = (PUB / "sonar-project.properties").read_text(encoding="utf-8").replace("\\\n", "")
    m = re.search(r"^sonar\.exclusions=(.+)$", txt, re.M)
    return [x.strip() for x in m.group(1).split(",") if x.strip()]


def _lines(name: str) -> list[str]:
    return [x.strip() for x in (PUB / name).read_text(encoding="utf-8").splitlines()
            if x.strip() and not x.strip().startswith("#")]


def _snyk() -> list[str]:
    return [x.strip()[2:].strip() for x in (PUB / ".snyk").read_text(encoding="utf-8").splitlines()
            if x.strip().startswith("- ")]


def _norm(p: str) -> str:
    return p.rstrip("/").removesuffix("/**").rstrip("/")


@pytest.mark.parametrize("name, got", [
    ("sonar-project.properties", lambda: _sonar()),
    (".semgrepignore", lambda: _lines(".semgrepignore")),
    (".snyk", lambda: _snyk()),
])
def test_every_scanner_config_lists_the_same_exclusions(name, got):
    have = {_norm(x) for x in got()}
    for want in EXCLUDED_DIRS + EXCLUDED_FILES:
        assert want in have, f"{name} 少了 {want}"
    for keep in NEVER_EXCLUDED:
        assert not any(keep == h or keep.startswith(h + "/") for h in have if "*" not in h), f"{name} 排除了產品原碼 {keep}"


def test_bandit_and_security_md_match():
    cfg = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dirs = set(cfg["tool"]["bandit"]["exclude_dirs"])
    assert set(EXCLUDED_DIRS) <= dirs and not dirs & set(NEVER_EXCLUDED)
    sec = (PUB / "SECURITY.md").read_text(encoding="utf-8")
    part = sec[sec.index("## 原碼掃描範圍"):sec.index("## 設計原則")]
    for x in EXCLUDED_DIRS + EXCLUDED_FILES:
        assert f"`{x}/`" in part or f"`{x}`" in part, f"SECURITY.md 沒列 {x}"


def test_excluded_paths_exist_and_vendor_is_marked():
    for d in EXCLUDED_DIRS:
        assert (PUB / d).is_dir(), d
    ga = (PUB / ".gitattributes").read_text(encoding="utf-8")
    assert "static/vendor/** linguist-vendored" in ga and "paper-backup-offline/** linguist-generated" in ga
