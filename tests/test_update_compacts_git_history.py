"""升級成功之後把 `.git` 收成只剩目前這一版（v1.17.58）。

一行安裝是 `git clone --depth=1`，一開始很小；但每次 `jtdt update` 都把中間
每一版拉進來，舊版還會 `fetch --tags` 把舊標籤的整段歷史帶回來 —— 上課機的
`.git` 長到 219 MB，其中 92 MB 是一次標籤 fetch。

判準：

* 收完之後只剩一個 commit、沒有標籤，工作樹不變，**下一次升級照常**。
* 原本是完整 clone 的也收得動。
* 失敗只回報、不丟例外（升級已經成功，這只是清理）。
* **只在健康檢查通過之後才收** —— 之前收會把回復用的 `pre_sha` 清掉。
"""
from __future__ import annotations

import ast
import os
import pathlib
import shutil
import subprocess

import pytest

from app import cli

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="需要 git")

ENV = {**os.environ,
       "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
       "GIT_CONFIG_NOSYSTEM": "1", "HOME": os.devnull}


def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], env=ENV,
                          capture_output=True, text=True, check=True)


def _commit_big(origin: pathlib.Path, n: int):
    # 每一版都換掉同一個大檔 —— 歷史越長，`.git` 就越大
    (origin / "big.bin").write_bytes(os.urandom(400_000))
    (origin / "VERSION").write_text(f"{n}\n", encoding="utf-8")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-qm", f"v{n}")
    _git(origin, "tag", f"v{n}")


@pytest.fixture
def setup(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(origin)],
                   env=ENV, check=True, capture_output=True)
    for n in range(1, 7):
        _commit_big(origin, n)
    return tmp_path, origin


def _clone(tmp_path, origin, shallow: bool):
    inst = tmp_path / "inst"
    args = ["git", "clone", "-q"]
    if shallow:
        args += ["--depth=1"]
    subprocess.run([*args, origin.as_uri(), str(inst)], env=ENV,
                   check=True, capture_output=True)
    return inst


def _update_like_jtdt(inst):
    """照 `svc_update` 的拉法：分支、不拉標籤、對齊 origin/main。"""
    _git(inst, "fetch", "--no-tags", "origin")
    _git(inst, "reset", "-q", "--hard", "origin/main")


@pytest.mark.parametrize("shallow", [True, False], ids=["depth1-clone", "full-clone"])
def test_history_is_reduced_to_one_commit(setup, shallow):
    tmp_path, origin = setup
    inst = _clone(tmp_path, origin, shallow)
    # 舊版 jtdt 的作法：拉標籤 → 整段歷史都回來了
    _git(inst, "fetch", "--tags", "--force", "origin")
    _commit_big(origin, 7)
    _update_like_jtdt(inst)
    before = cli._dir_size(inst / ".git", set())
    head = _git(inst, "rev-parse", "HEAD").stdout.strip()

    msg = cli._compact_git_history(inst, "git", ENV)

    assert "compacted" in msg, msg
    assert _git(inst, "rev-list", "--all", "--count").stdout.strip() == "1"
    assert _git(inst, "tag", "-l").stdout.strip() == "", "標籤會把舊歷史留住"
    assert _git(inst, "rev-parse", "HEAD").stdout.strip() == head
    assert _git(inst, "status", "--porcelain").stdout.strip() == "", "工作樹被動到了"
    after = cli._dir_size(inst / ".git", set())
    assert after < before / 2, f"{before} -> {after}"


def test_the_next_upgrade_still_works(setup):
    tmp_path, origin = setup
    inst = _clone(tmp_path, origin, shallow=True)
    _commit_big(origin, 7)
    _update_like_jtdt(inst)
    cli._compact_git_history(inst, "git", ENV)

    _commit_big(origin, 8)
    _update_like_jtdt(inst)
    assert (inst / "VERSION").read_text(encoding="utf-8").strip() == "8"
    # 收完再收一次也沒事
    assert "compacted" in cli._compact_git_history(inst, "git", ENV)
    assert _git(inst, "rev-list", "--all", "--count").stdout.strip() == "1"


def test_a_failure_is_reported_not_raised(setup, tmp_path):
    _tmp, origin = setup
    inst = _clone(tmp_path, origin, shallow=True)
    _git(inst, "remote", "set-url", "origin", (tmp_path / "gone").as_uri())
    msg = cli._compact_git_history(inst, "git", ENV)
    assert "upgrade itself is fine" in msg
    # git 本身不見了也一樣
    msg = cli._compact_git_history(inst, str(tmp_path / "no-such-git"), ENV)
    assert "upgrade itself is fine" in msg
    assert (inst / "VERSION").read_text(encoding="utf-8").strip() == "6"


def test_no_git_dir_is_a_no_op(tmp_path):
    assert cli._compact_git_history(tmp_path, "git", ENV) == ""


# ---------------------------------------------------------------- 結構層

def _svc_update():
    tree = ast.parse(pathlib.Path(cli.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "svc_update":
            return node
    raise AssertionError("找不到 svc_update()")


def _calls(node, name):
    return [n for n in ast.walk(node)
            if isinstance(n, ast.Call) and getattr(n.func, "id", "") == name]


def test_compaction_runs_only_after_a_successful_health_check():
    fn = _svc_update()
    calls = _calls(fn, "_compact_git_history")
    assert len(calls) == 1, "升級流程裡要有、而且只有一處收歷史"
    ifs = [n for n in ast.walk(fn) if isinstance(n, ast.If)
           and _calls(n.test, "_wait_healthy")]
    assert ifs, "找不到健康檢查的判斷 —— 這條檢查的判準失效了"
    inside = [c for i in ifs for stmt in i.body for c in _calls(stmt, "_compact_git_history")]
    assert inside, "收歷史要放在健康檢查通過的分支裡，不然失敗時回不去 pre_sha"


def test_ownership_is_restored_after_compaction():
    """root 跑的 gc 會在 .git 裡寫新檔 —— 要還給服務帳號。"""
    fn = _svc_update()
    for i in ast.walk(fn):
        if isinstance(i, ast.If) and _calls(i.test, "_wait_healthy"):
            src = ast.unparse(i)
            assert src.index("_compact_git_history") < src.index("_restore_ownership"), (
                "收完歷史之後要把擁有者改回去")
            return
    raise AssertionError("找不到健康檢查的判斷")
