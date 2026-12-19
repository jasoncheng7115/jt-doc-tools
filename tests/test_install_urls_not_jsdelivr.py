"""一行安裝的下載網址不可以用 jsDelivr（v1.17.80）。

jsDelivr 不提供超過 50 MB 的 GitHub 套件；本專案超過之後，`@main` 的網址在快取
過期（或 purge）後一律回 403「Package size exceeded the configured limit of 50 MB」
—— 照說明貼指令的人直接裝不起來。一律改用 GitHub 的 raw.githubusercontent.com。
更新記錄（歷史）不算。
"""
from __future__ import annotations

import re

from tools.repo_paths import public_root

PAT = re.compile(r"cdn\.jsdelivr\.net/gh/jasoncheng7115/")
SKIP_DIRS = {".git", "node_modules", "screenshots", "__pycache__"}


def test_no_install_url_points_at_jsdelivr():
    root = public_root()
    hits = []
    for p in root.rglob("*"):
        if not p.is_file() or set(p.relative_to(root).parts) & SKIP_DIRS:
            continue
        if p.name.startswith("CHANGELOG") or p.suffix.lower() not in {
                ".md", ".html", ".json", ".sh", ".ps1", ".cmd", ".py", ".nsi", ".nsh", ".txt"}:
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if PAT.search(line):
                hits.append(f"{p.relative_to(root)}:{n}")
    assert not hits, "還有 jsDelivr 的下載網址（改用 https://raw.githubusercontent.com/jasoncheng7115/jt-doc-tools/main/…）：\n" + "\n".join(hits[:30])


def test_the_admin_sop_uses_github_raw():
    from pathlib import Path
    tpl = Path(__file__).resolve().parents[1] / "app" / "admin" / "templates" / "admin_office_editor.html"
    assert "raw.githubusercontent.com/jasoncheng7115/jt-doc-tools/main/install-office.sh" in tpl.read_text(encoding="utf-8")
