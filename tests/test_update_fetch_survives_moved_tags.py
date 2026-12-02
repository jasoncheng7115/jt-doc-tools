"""`jtdt update` 的 fetch 不可以被「移動過的標籤」擋死。

## 由來（2026-09-13，我自己造成的）

為了把一筆誤入版控的個人資料從歷史裡移除，改寫了歷史並 force-push。
所有標籤都指向新的 commit，而既有安裝的本地標籤還指著舊的 —— 於是：

    $ git fetch --tags origin
     ! [rejected]  v1.15.26 -> v1.15.26  (would clobber existing tag)
    離開碼 1

`svc_update` 一看到非零就**中止升級並還原**，訊息只說 `git fetch failed`。
也就是**每一台用 git 安裝的機器都再也更新不了**，而且看不出原因是標籤。
（實測：不帶 `--tags` 的 fetch 回 0，帶 `--force` 的也回 0。）

## 判準（v1.17.58 起）

* 升級**不拉標籤**：每個 fetch 都帶 `--no-tags`（連自動跟隨的也不拉），
  移動過的標籤從此擋不到升級。標籤指著舊 commit，拉一次就把整段歷史帶回來，
  客戶的 `.git` 因此越來越大（上課機 219 MB）。
* 萬一哪天又要拉標籤：**一定要帶 `--force`**，而且要跟分支分開拉、失敗只警告。
"""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "app" / "cli.py"


def _fetch_calls() -> list[list[str]]:
    """從 AST 撈出所有 `git ... fetch ...` 的引數清單（字面值部分）。"""
    tree = ast.parse(CLI.read_text(encoding="utf-8"))
    out: list[list[str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        first = node.args[0]
        if not isinstance(first, ast.List):
            continue
        lits = [e.value for e in first.elts
                if isinstance(e, ast.Constant) and isinstance(e.value, str)]
        if "fetch" in lits:
            out.append(lits)
    return out


def test_no_fetch_pulls_tags_without_force():
    calls = _fetch_calls()
    assert calls, "找不到任何 git fetch 呼叫 —— 這條檢查的判準失效了"
    for c in calls:
        if "--tags" in c:
            assert "--force" in c, (
                "拉標籤沒帶 --force —— 上游改寫過歷史時 git 會回 "
                "`would clobber existing tag` 並以離開碼 1 結束，"
                "於是每一台既有安裝都更新不了")


def test_every_fetch_skips_tags():
    """標籤會把舊歷史拉回來，也會被移動過的標籤擋住 —— 升級只要 origin/main。"""
    for c in _fetch_calls():
        assert "--no-tags" in c, f"這個 fetch 沒帶 --no-tags：{c}"
