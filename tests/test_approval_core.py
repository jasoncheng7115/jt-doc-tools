"""簽核共用核心：用一個跟用印無關的假工具跑完整流程（證明核心不依賴用印）。

用印申請自己的行為由 `tests/test_seal_*.py` 檢查；這裡檢查的是「別的工具接上來能不能用」。
"""
from __future__ import annotations

import ast
import json
import threading
from pathlib import Path

import pytest

from app.core import approval
from app.core.approval import ApprovalEngine, ApprovalStore, FlowError, people
from app.core.approval.store import base_schema

ROOT = Path(__file__).resolve().parents[1]


def _user(ids, name, **kw):
    return {"id": ids[name], "label": f"{name}@local", "admin": False, "auditor": False, **kw}


@pytest.fixture
def tool(admin_session, tmp_path):
    """假工具「示範送審」：案件多一個欄位 `ref`，版本存 `content`。"""
    from app.core import group_manager, user_manager
    ids = {n: user_manager.create_local(f"ap_{n.lower()}", f"ap_{n.lower()}", "UserPass1234")
           for n in ("A", "R1", "R2", "R3", "X")}
    gid = group_manager.create_local("ap_group")
    group_manager.set_members(gid, [ids["R2"], ids["R3"]])
    store = ApprovalStore(prefix="demo", db_path=lambda: tmp_path / "demo.sqlite",
                          cases_root=lambda: tmp_path / "demo_cases", number_prefix="DM",
                          migrations=[base_schema("demo", "ref TEXT NOT NULL DEFAULT '',")],
                          case_fields=("subject", "ref"), version_json={"content": {}})
    calls: list = []
    on = {"ready": True}

    def ready():
        if not on["ready"]:
            raise FlowError("NOT_ENABLED", 404)

    eng = ApprovalEngine(store, ready=ready,
                         on_stage=lambda c, who: calls.append(("stage", c["stage_idx"], sorted(who))),
                         on_approved=lambda c: calls.append(("approved", c["state"])),
                         on_closed=lambda c, st, why: calls.append((st, why)))
    return {"ids": ids, "gid": gid, "store": store, "eng": eng, "calls": calls, "on": on}


def _subj(t, *names):
    return [{"type": "group", "key": str(t["gid"])} if n == "G" else {"type": "user", "key": str(t["ids"][n])}
            for n in names]


def _flow(t, *stages, applicants=()):
    raw = [{"name": f"第 {i + 1} 關", "rule": r, "n": n, "candidates": _subj(t, *who)}
           for i, (r, n, who) in enumerate(stages)]
    return t["store"].save_flow(None, {"name": "示範流程", "description": "", "enabled": True,
                                       "applicants": _subj(t, *applicants), "stages": approval.clean_stages(raw)})


def _submit(t, flow, case=None, content=None):
    a, e = _user(t["ids"], "A"), t["eng"]
    case = case or e.create_draft(a, flow["id"])
    return e.submit(a, case, flow, {"stages": e.freeze_stages(flow, a["id"]), "fields": {"subject": "x"},
                                    "content": content or {}})


def _code(fn, *a, **kw):
    with pytest.raises(FlowError) as e:
        fn(*a, **kw)
    return e.value.code


# ------------------------------------------------------------------ 結構

def test_core_does_not_import_any_tool():
    """核心不可以認得任何一個工具：用到用印或別的工具的模組就失去共用的意義。"""
    allowed = {"db", "permissions", "sessions", "user_manager", "auth_db", "audit_db", "people", "store", "engine",
               "errors"}
    files = sorted((ROOT / "app" / "core" / "approval").glob("*.py"))
    assert len(files) >= 5
    for f in files:
        for n in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if isinstance(n, ast.ImportFrom) and n.level:
                names = {n.module.split(".")[0]} if n.module else {a.name for a in n.names}
                assert names <= allowed, f"{f.name}:{n.lineno} {names - allowed}"
        assert "seal_" not in "\n".join(
            x.value for x in ast.walk(ast.parse(f.read_text(encoding="utf-8")))
            if isinstance(x, ast.Constant) and isinstance(x.value, str) and "SELECT" in x.value)


def test_seal_requests_use_the_shared_core():
    """用印申請不可以又長出自己的一套（同一件事兩份，改了一份另一份就錯）。"""
    from app.core import seal_flow, seal_store
    assert isinstance(seal_flow.ENGINE, ApprovalEngine) and seal_flow.ENGINE.store is seal_store.STORE
    assert seal_flow.FlowError is FlowError
    text = (ROOT / "app/core/seal_flow.py").read_text(encoding="utf-8")
    for sql in ("INSERT INTO seal_votes", "INSERT INTO seal_case_versions"):
        assert sql not in text


def test_bad_identifiers_are_refused(tmp_path):
    """資料表與欄位名稱會組進 SQL：只收程式裡寫死的識別字。"""
    kw = {"db_path": lambda: tmp_path / "x", "cases_root": lambda: tmp_path, "number_prefix": "X", "migrations": []}
    for bad in ("a b", "x;--", "", "1a", "A"):
        with pytest.raises(ValueError):
            ApprovalStore(prefix=bad, **kw)
        with pytest.raises(ValueError):
            base_schema(bad)
    with pytest.raises(ValueError):
        ApprovalStore(prefix="ok", case_fields=("subject", "x=1"), **kw)


# ------------------------------------------------------------------ 流程

@pytest.mark.parametrize("raw", [
    None, [], [{}], [{"name": "", "rule": "any", "candidates": [{"type": "user", "key": "1"}]}],
    [{"name": "a", "rule": "x", "candidates": [{"type": "user", "key": "1"}]}],
    [{"name": "a", "rule": "any", "candidates": []}],
    [{"name": "a", "rule": "n", "n": 0, "candidates": [{"type": "user", "key": "1"}]}],
    [{"name": "a", "rule": "n", "n": True, "candidates": [{"type": "user", "key": "1"}]}],
    [{"name": "a", "rule": "any", "candidates": [{"type": "user", "key": "x"}]}],
    [{"name": "a", "rule": "any", "candidates": [{"type": "user", "key": "1"}]}] * 11])
def test_bad_stages(raw):
    assert _code(approval.clean_stages, raw) == "BAD_FLOW"


def test_three_rules_to_the_end(tool):
    t, e = tool, tool["eng"]
    flow = _flow(t, ("any", 1, ["R1", "X"]), ("n", 2, ["R1", "G"]), ("all", 1, ["G"]))
    c = _submit(t, flow, content={"sha": "abc"})
    assert (c["state"], c["version"], c["number"][:3]) == ("reviewing", 1, "DM-")
    assert t["store"].get_version(c["id"], 1)["content"] == {"sha": "abc"}
    assert _code(e.approve, _user(t["ids"], "A"), c) == "SELF_APPROVAL"
    assert _code(e.approve, _user(t["ids"], "R2"), c) == "NOT_ELIGIBLE"
    for who, stage, state in (("X", 1, "reviewing"), ("R1", 1, "reviewing"), ("R2", 2, "reviewing"),
                              ("R2", 2, "reviewing"), ("R3", 2, "approved")):
        c = e.approve(_user(t["ids"], who), c, "同意")
        assert (c["stage_idx"], c["state"]) == (stage, state), who
    assert c["closed_at"]
    ids = t["ids"]
    assert t["calls"] == [("stage", 0, sorted([ids["R1"], ids["X"]])),
                          ("stage", 1, sorted([ids["R1"], ids["R2"], ids["R3"]])),
                          ("stage", 2, sorted([ids["R2"], ids["R3"]])), ("approved", "approved")]
    assert [x["action"] for x in t["store"].events(c["id"])] == [
        "submit", "approve", "stage_passed", "approve", "approve", "stage_passed", "approve", "approve", "approved"]


def test_return_and_resubmit_starts_over(tool):
    t, e = tool, tool["eng"]
    flow = _flow(t, ("any", 1, ["R1"]), ("any", 1, ["R2"]))
    c = e.approve(_user(t["ids"], "R1"), _submit(t, flow))
    assert _code(e.return_case, _user(t["ids"], "R2"), c, " ") == "COMMENT_REQUIRED"
    c = e.return_case(_user(t["ids"], "R2"), c, "金額要改")
    assert c["state"] == "returned" and t["calls"][-1] == ("returned", "金額要改")
    c = _submit(t, flow, c)
    assert (c["version"], c["stage_idx"]) == (2, 0)
    assert e.can_review(t["ids"]["R1"], c), "舊版本的核准不算數"
    assert not e.can_review(t["ids"]["R2"], c)
    assert e.was_reviewer(t["ids"]["R2"], c) and not e.was_reviewer(t["ids"]["X"], c)


def test_reject_and_withdraw(tool):
    t, e = tool, tool["eng"]
    flow = _flow(t, ("any", 1, ["R1"]))
    c = e.reject(_user(t["ids"], "R1"), _submit(t, flow), "不需要")
    assert c["state"] == "rejected" and c["closed_at"]
    assert _code(e.approve, _user(t["ids"], "R1"), c) == "BAD_STATE"
    c = _submit(t, flow)
    assert _code(e.withdraw, _user(t["ids"], "R1"), c) == "NOT_APPLICANT"
    c = e.withdraw(_user(t["ids"], "A"), c)
    assert c["state"] == "withdrawn"
    assert _code(e.withdraw, _user(t["ids"], "A"), c) == "BAD_STATE"


def test_simultaneous_approvals_count_once(tool):
    """同一個人在兩個分頁同時按核准：只有一票，案件只往前一關。"""
    t, e = tool, tool["eng"]
    c = _submit(t, _flow(t, ("any", 1, ["R1"]), ("any", 1, ["R1", "R2"])))
    got, gate = [], threading.Barrier(4)

    def run():
        from app.core import db
        gate.wait()
        try:
            e.approve(_user(t["ids"], "R1"), c)
            got.append("ok")
        except FlowError as x:
            got.append(x.code)
        finally:
            db.close_thread_conns()

    th = [threading.Thread(target=run) for _ in range(4)]
    [x.start() for x in th]
    [x.join(30) for x in th]
    now = t["store"].get_case(c["id"])
    assert got.count("ok") == 1 and len(got) == 4, got
    assert now["stage_idx"] == 1 and len(t["store"].votes(c["id"], 1)) == 1


def test_not_enough_reviewers_and_reassign(tool):
    t, e = tool, tool["eng"]
    from app.core import group_manager
    # 申請者自己是唯一的候選人
    assert _code(_submit, t, _flow(t, ("any", 1, ["A"]))) == "INSUFFICIENT_APPROVERS"
    c = _submit(t, _flow(t, ("n", 2, ["G"])))
    assert e.stage_status(c)["stuck"] is False
    group_manager.set_members(t["gid"], [t["ids"]["R2"]])              # 送出後有人離開群組
    st = e.stage_status(c)
    assert st["stuck"] is True and st["remaining"] == [t["ids"]["R2"]]
    assert not e.can_review(t["ids"]["R3"], c), "已經不在群組裡的人不能審"
    admin = _user(t["ids"], "X", admin=True)
    assert _code(e.reassign, _user(t["ids"], "X"), c, _subj(t, "R1", "R2"), "人不夠") == "NOT_ADMIN"
    assert _code(e.reassign, admin, c, _subj(t, "R1", "R2"), "") == "COMMENT_REQUIRED"
    assert _code(e.reassign, admin, c, [], "人不夠") == "BAD_REASSIGN"
    assert _code(e.reassign, admin, c, _subj(t, "R1"), "人不夠") == "INSUFFICIENT_APPROVERS"
    c = e.reassign(admin, c, _subj(t, "R1", "R2"), "人不夠")
    assert e.stage_status(c)["stuck"] is False and e.review_queue(t["ids"]["R1"])[0]["id"] == c["id"]


def test_reassign_needs_someone_who_can_still_approve(tool):
    """全員核准：甲核准過、乙離開後只改派給甲的話，沒有人可以再按，案件會永遠停在審核中。"""
    t, e = tool, tool["eng"]
    c = e.approve(_user(t["ids"], "R1"), _submit(t, _flow(t, ("all", 1, ["R1", "R2"]))))
    admin = _user(t["ids"], "X", admin=True)
    assert _code(e.reassign, admin, c, _subj(t, "R1"), "離職") == "REASSIGN_NO_ONE_LEFT"
    c = e.reassign(admin, t["store"].get_case(c["id"]), _subj(t, "R1", "R3"), "離職")
    assert e.stage_status(c)["remaining"] == [t["ids"]["R3"]]
    assert e.approve(_user(t["ids"], "R3"), c)["state"] == "approved"
    c = e.approve(_user(t["ids"], "R1"), _submit(t, _flow(t, ("n", 2, ["R1", "R2"]))))      # 湊得到兩票才收
    c = e.reassign(admin, c, _subj(t, "R1", "R3"), "離職")
    assert e.approve(_user(t["ids"], "R3"), c)["state"] == "approved"


def test_reassign_counts_votes_already_cast(tool):
    """至少兩人核准、甲核准過、乙離開：只改派給丙就夠，已經投的票照算。"""
    t, e = tool, tool["eng"]
    c = e.approve(_user(t["ids"], "R1"), _submit(t, _flow(t, ("n", 2, ["R1", "R2"]))))
    c = e.reassign(_user(t["ids"], "X", admin=True), c, _subj(t, "R3"), "離職")
    assert e.approve(_user(t["ids"], "R3"), c)["state"] == "approved"


def test_approving_while_being_reassigned_is_refused(tool, monkeypatch):
    """核准的人讀到舊名單、管理員剛好改派：要重新整理再按，不可以照舊名單算。"""
    t, e = tool, tool["eng"]
    c = _submit(t, _flow(t, ("all", 1, ["R1", "R2"])))
    real = e.current_stage
    def race(case):
        st = real(case)
        monkeypatch.setattr(e, "current_stage", real)
        e.reassign(_user(t["ids"], "X", admin=True), t["store"].get_case(c["id"]), _subj(t, "R1"), "離職")
        return st
    monkeypatch.setattr(e, "_require_reviewer", lambda *a: monkeypatch.setattr(e, "current_stage", race))
    assert _code(e.approve, _user(t["ids"], "R1"), c) == "CONFLICT"
    assert e.approve(_user(t["ids"], "R1"), t["store"].get_case(c["id"]))["state"] == "approved"


def test_cases_stuck_by_an_older_version_are_listed_again(tool):
    """舊版改派留下的：必要的人都核准了還在審核中。要標成需要改派，改派給別人之後可以走完。"""
    from app.core.approval.store import dumps
    t, e = tool, tool["eng"]
    c = e.approve(_user(t["ids"], "R1"), _submit(t, _flow(t, ("all", 1, ["R1", "R2"]))))
    st = t["store"].get_version(c["id"], 1)["stages"]
    st[0]["required_users"] = [t["ids"]["R1"]]
    conn = t["store"].conn()
    conn.execute(f"UPDATE {t['store'].prefix}_case_versions SET stages=? WHERE case_id=?", (dumps(st), c["id"]))
    conn.commit()
    assert e.stage_status(c)["stuck"] is True
    c = e.reassign(_user(t["ids"], "X", admin=True), c, _subj(t, "R3"), "補審")
    assert e.approve(_user(t["ids"], "R3"), c)["state"] == "approved"


def test_progress_counts_only_the_current_reviewers(tool):
    t, e = tool, tool["eng"]
    c = e.approve(_user(t["ids"], "R1"), _submit(t, _flow(t, ("all", 1, ["R1", "R2"]))))
    c = e.reassign(_user(t["ids"], "X", admin=True), c, _subj(t, "R3"), "離職")
    st = e.stage_status(c)
    assert (st["approved"], st["need"], st["remaining"]) == (0, 1, [t["ids"]["R3"]])


def test_files_that_could_not_be_deleted_are_retried(tool, monkeypatch):
    """Windows 上有人正在下載時刪不掉：下一次清理要再刪，不可以永遠留在硬碟上。"""
    import shutil
    t, s = tool, tool["store"]
    c = _submit(t, _flow(t, ("any", 1, ["R1"])))
    s.case_dir(c["id"]).mkdir(parents=True, exist_ok=True)
    real = shutil.rmtree
    monkeypatch.setattr(shutil, "rmtree", lambda *a, **k: None)
    assert s.delete_case(c["id"]) and s.case_dir(c["id"]).exists()
    monkeypatch.setattr(shutil, "rmtree", real)
    t["eng"].purge_expired(0, "x", "x")
    assert not s.case_dir(c["id"]).exists() and not (s.cases_root() / ".leftovers").exists()


def test_numbers_continue_after_a_draft_is_deleted(tool):
    t, e = tool, tool["eng"]
    f = _flow(t, ("any", 1, ["R1"]))["id"]
    a, b = (e.create_draft(_user(t["ids"], "A"), f) for _ in range(2))
    assert t["store"].delete_case(a["id"]) is True
    c = e.create_draft(_user(t["ids"], "A"), f)
    assert int(c["number"].rsplit("-", 1)[1]) == int(b["number"].rsplit("-", 1)[1]) + 1
    assert t["store"].delete_case(b["id"], rev=b["rev"] + 1) is False and t["store"].get_case(b["id"])


def test_review_queue_has_no_hidden_limit(tool):
    """先取全站最近 500 件再挑自己的，比較舊的就永遠看不到。"""
    t, e = tool, tool["eng"]
    mine = _submit(t, _flow(t, ("any", 1, ["R1"])))
    other = _submit(t, _flow(t, ("any", 1, ["R2"])))
    c = t["store"].conn()
    row = dict(c.execute("SELECT * FROM demo_cases WHERE id=?".replace("demo", t["store"].prefix), (other["id"],)).fetchone())
    ver = dict(c.execute(f"SELECT * FROM {t['store'].prefix}_case_versions WHERE case_id=?", (other["id"],)).fetchone())
    ver.pop("id", None)
    for i in range(520):
        cid = f"{i:032x}"
        for table, r in (("cases", {**row, "id": cid, "number": f"X-{i}", "updated_at": row["updated_at"] + 10}),
                         ("case_versions", {**ver, "case_id": cid})):
            c.execute(f"INSERT INTO {t['store'].prefix}_{table}({','.join(r)}) VALUES({','.join('?' * len(r))})", tuple(r.values()))
    c.commit()
    got = e.review_queue(t["ids"]["R1"])
    assert [x["id"] for x in got] == [mine["id"]] and "_stages" not in got[0]
    assert len(e.review_queue(t["ids"]["R2"])) == 521


def test_flow_visibility_and_switch(tool):
    t, e = tool, tool["eng"]
    f = _flow(t, ("any", 1, ["R1"]), applicants=("A",))
    assert [x["id"] for x in e.flows_for(t["ids"]["A"])] == [f["id"]] and e.flows_for(t["ids"]["X"]) == []
    for bad in (None, "1", True, 99999):
        assert _code(e.create_draft, _user(t["ids"], "A"), bad) == "FLOW_NOT_FOUND"
    t["on"]["ready"] = False
    assert _code(e.create_draft, _user(t["ids"], "A"), f["id"]) == "NOT_ENABLED"


def test_stale_page_cannot_overwrite(tool):
    """拿著舊的 `rev` 存檔或重送：不可以蓋掉別人剛改的。"""
    t = tool
    c = t["eng"].create_draft(_user(t["ids"], "A"), _flow(t, ("any", 1, ["R1"]))["id"])
    assert t["store"].update_case(c["id"], c["rev"], subject="甲", ref="R-1")["ref"] == "R-1"
    assert t["store"].update_case(c["id"], c["rev"], subject="乙") is None
    assert _code(_submit, t, t["store"].list_flows()[0], c) == "BAD_STATE"
    with pytest.raises(KeyError):
        t["store"].update_case(c["id"], c["rev"], applicant_id=1)


def test_retention(tool, monkeypatch):
    from app.core import audit_db
    t, e, logs = tool, tool["eng"], []
    monkeypatch.setattr(audit_db, "log_event", lambda ev, **k: logs.append((ev, k["target"], k["details"]["count"])))
    flow = _flow(t, ("any", 1, ["R1"]))
    done = e.approve(_user(t["ids"], "R1"), _submit(t, flow))
    open_case = _submit(t, flow)
    d = t["store"].version_dir(done["id"], 1)
    d.mkdir(parents=True)
    later = done["closed_at"] + 31 * 86400
    assert e.purge_expired(0, "demo_purge", "demo", later) == 0
    assert e.purge_expired(60, "demo_purge", "demo", later) == 0
    assert e.purge_expired(30, "demo_purge", "demo", later) == 1 and logs == [("demo_purge", "demo", 1)]
    assert t["store"].get_case(done["id"]) is None and not d.exists() and t["store"].get_case(open_case["id"])


def test_two_tools_do_not_share_cases(tool, tmp_path):
    other = ApprovalStore(prefix="other", db_path=lambda: tmp_path / "other.sqlite",
                          cases_root=lambda: tmp_path / "o", number_prefix="OT", migrations=[base_schema("other")])
    c = _submit(tool, _flow(tool, ("any", 1, ["R1"])))
    assert other.get_case(c["id"]) is None and other.list_flows() == [] and other.list_cases() == []


@pytest.mark.parametrize("bad", ["../x", "a" * 31, "A" * 32, "", None, "a" * 32 + "\n"])
def test_case_id_never_leaves_the_folder(tool, bad):
    assert tool["store"].get_case(bad) is None
    with pytest.raises(ValueError):
        tool["store"].case_dir(bad)


def test_every_core_error_has_a_message():
    used = set()
    for f in (ROOT / "app" / "core" / "approval").glob("*.py"):
        for n in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "FlowError" and isinstance(n.args[0], ast.Constant):
                used.add(n.args[0].value)
    assert used and used <= set(approval.MESSAGES), used - set(approval.MESSAGES)
    for loc in ("en", "ja", "th", "vi"):
        cat = json.loads(Path(ROOT / "app" / "i18n" / f"{loc}.json").read_text(encoding="utf-8"))
        assert not [m for m in approval.MESSAGES.values() if m not in cat], loc


def test_subject_check_messages():
    assert people.check_subjects(None) == []
    with pytest.raises(ValueError, match="BAD_SUBJECT"):
        people.check_subjects([{"type": "role", "key": "1"}])
    with pytest.raises(ValueError, match="TOO_MANY"):
        people.check_subjects([{"type": "user", "key": str(i)} for i in range(501)])
