"""簽核的規則：關卡怎麼算通過、誰能審、狀態怎麼走。

* **候選人送出時凍結、核准時再驗一次資格**：凍結的是「關卡指定的人 / 群組 / OU」（全員核准還凍結
  當下的人員名單），核准當下用即時的群組成員判斷，被移出群組、停用的人不算票。
* **申請者本人一律不能核准自己的案件**，也不算進候選人數。
* **送出前檢查每一關的合格人數夠不夠**；送出後人不夠了，案件停在那一關、標「需要改派」，由管理員改派，
  不會被跳過。
* 每次送出（含補件後重送）都是新版本、從第一關重審；舊版本的核准不算數。
* 狀態轉換全部在同一個交易裡「先確認狀態、版本、關卡沒變，再寫」：兩個人同時按只有一個生效，
  同一個人不會重複計票。

共用的狀態：`draft` → `reviewing` →（全部核准）`approved_state`；`returned`（退回補件）、
`rejected`（駁回）、`withdrawn`（撤回）。`approved_state` 之後怎麼走由各工具決定。
"""
from __future__ import annotations

import time
from typing import Any, Callable, Iterable, Optional

from .. import db
from . import people
from .errors import FlowError
from .store import ApprovalStore, dumps, loads

RULES = ("any", "all", "n")
MAX_STAGES = 10
MAX_N = 50
MAX_COMMENT = 1000
EDITABLE = ("draft", "returned")


def _need(stage: dict, eligible: int) -> int:
    return {"any": 1, "n": int(stage["n"]), "all": eligible}[stage["rule"]]


def check_text(v: Any, limit: int, required: bool = False) -> str:
    s = (v if isinstance(v, str) else "").strip()
    if (required and not s) or len(s) > limit:
        raise FlowError("BAD_FLOW")
    return s


def check_candidates(v: Any, code: str = "BAD_FLOW") -> list[dict]:
    try:
        return people.check_subjects(v)
    except ValueError:
        raise FlowError(code)


def clean_stages(raw: Any) -> list[dict]:
    """檢查流程範本的關卡：1～10 關，每關要有名稱、規則、至少一個候選對象。"""
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_STAGES:
        raise FlowError("BAD_FLOW")
    stages = []
    for st in raw:
        if not isinstance(st, dict) or st.get("rule") not in RULES:
            raise FlowError("BAD_FLOW")
        rule, n = st["rule"], st.get("n", 1)
        if rule == "n" and (not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= MAX_N):
            raise FlowError("BAD_FLOW")
        cands = check_candidates(st.get("candidates") or [])
        if not cands:
            raise FlowError("BAD_FLOW")
        stages.append({"name": check_text(st.get("name"), 60, True), "rule": rule,
                       "n": n if rule == "n" else 1, "candidates": cands})
    return stages


class ApprovalEngine:
    """一個工具的簽核。

    `ready()`：功能沒啟用時丟 `FlowError`。`approved_state`：全部核准後的狀態。
    `closed`：終結狀態（不能再動）。`withdrawable`：申請者可以撤回的狀態。
    `in_tx(連線, 案件編號)`：送出、核准、改派、換狀態都在**同一個交易裡**、寫完之後呼叫（例如更新案件的簽章）。
    `on_stage(案件, 這一關還沒審的人)`、`on_approved(案件)`、`on_closed(案件, 新狀態, 意見)`：
    狀態寫入之後才呼叫，用來通知。
    """

    def __init__(self, store: ApprovalStore, *, ready: Callable[[], None], approved_state: str = "approved",
                 closed: Iterable[str] = ("rejected", "withdrawn", "approved"),
                 withdrawable: Iterable[str] = ("draft", "reviewing", "returned"),
                 in_tx: Callable[[Any, str], None] = lambda c, case_id: None, strict_rev: bool = False,
                 on_stage: Callable[[dict, list], None] = lambda case, ids: None,
                 on_approved: Callable[[dict], None] = lambda case: None,
                 on_closed: Callable[[dict, str, str], None] = lambda case, state, comment: None):
        # `strict_rev`：換狀態時案件要跟呼叫端讀到的同一版，別人剛動過就回 CONFLICT
        self.store, self.ready, self.in_tx, self.strict_rev = store, ready, in_tx, strict_rev
        self.approved_state = approved_state
        self.closed, self.withdrawable = tuple(closed), tuple(withdrawable)
        self.on_stage, self.on_approved, self.on_closed = on_stage, on_approved, on_closed

    @property
    def _cases(self) -> str:
        return f"{self.store.prefix}_cases"

    # ------------------------------------------------------------------ 流程

    def flows_for(self, uid: int) -> list[dict]:
        """這個人可以用的流程（啟用中、申請對象沒設＝不限，或有對到）。"""
        return [f for f in self.store.list_flows() if f["enabled"] and f["stages"]
                and (not f["applicants"] or people.matches(uid, f["applicants"]))]

    def usable_flow(self, uid: int, flow_id: Any) -> dict:
        flow = self.store.get_flow(flow_id) if isinstance(flow_id, int) and not isinstance(flow_id, bool) else None
        if flow is None or flow["id"] not in {f["id"] for f in self.flows_for(uid)}:
            raise FlowError("FLOW_NOT_FOUND", 404)
        return flow

    def freeze_stages(self, flow: dict, applicant_id: int) -> list[dict]:
        frozen = []
        for i, st in enumerate(flow["stages"]):
            elig = people.eligible_users(st["candidates"], exclude=applicant_id)
            self._enough(st, elig, i)
            d = {"name": st["name"], "rule": st["rule"], "n": int(st["n"]), "candidates": st["candidates"]}
            if st["rule"] == "all":
                d["required_users"] = elig
            frozen.append(d)
        return frozen

    @staticmethod
    def _enough(stage: dict, elig: list[int], idx: int) -> None:
        need = _need(stage, len(elig))
        if not elig or len(elig) < need:
            raise FlowError("INSUFFICIENT_APPROVERS", 409,
                            {"stage": idx + 1, "name": stage["name"], "need": max(need, 1), "have": len(elig)})

    # ------------------------------------------------------------------ 目前這一關

    def current_stage(self, case: dict) -> Optional[dict]:
        if case["state"] != "reviewing" or not case["version"]:
            return None
        v = self.store.get_version(case["id"], case["version"])
        if not v or case["stage_idx"] >= len(v["stages"]):
            return None
        return v["stages"][case["stage_idx"]]

    @staticmethod
    def eligible_now(uid: int, case: dict, stage: dict) -> bool:
        if int(uid) == int(case["applicant_id"]):
            return False
        if stage["rule"] == "all" and int(uid) not in [int(x) for x in stage.get("required_users", [])]:
            return False
        return people.matches(uid, stage["candidates"])

    def stage_status(self, case: dict) -> Optional[dict]:
        """目前這一關：需要幾票、已經幾票、還有誰能投、是不是卡住（需要改派）。"""
        st = self.current_stage(case)
        if st is None:
            return None
        vs = self.store.votes(case["id"], case["version"], case["stage_idx"])
        voted = {int(v["user_id"]) for v in vs if v["decision"] == "approve"}
        if st["rule"] == "all":
            req = [int(x) for x in st.get("required_users", [])]
            still = [u for u in req if u not in voted]
            remaining = [u for u in still if self.eligible_now(u, case, st)]
            stuck, need = len(remaining) < len(still), len(req)
        else:
            need = _need(st, 0)
            remaining = [u for u in people.eligible_users(st["candidates"], exclude=case["applicant_id"])
                         if u not in voted]
            stuck = len(voted) + len(remaining) < need
        stuck = stuck or not remaining                  # 還在審核中卻沒有人可以按（舊版改派留下的）：一樣要改派
        return {"index": case["stage_idx"], "name": st["name"], "rule": st["rule"], "need": need,
                "approved": len(voted & set(req)) if st["rule"] == "all" else len(voted), "remaining": remaining, "stuck": stuck,
                "voters": [{"user_id": v["user_id"], "label": v["user_label"], "ts": v["ts"]} for v in vs]}

    def can_review(self, uid: int, case: dict) -> bool:
        st = self.current_stage(case)
        if st is None or not self.eligible_now(uid, case, st):
            return False
        return int(uid) not in {int(v["user_id"]) for v in
                                self.store.votes(case["id"], case["version"], case["stage_idx"])}

    def review_queue(self, uid: int) -> list[dict]:
        """待我審核的案件，最近更新的在前。資格一次算好再比對，案件再多也不會漏掉舊的。"""
        uid = int(uid)
        if not people.user_enabled(uid):
            return []
        p, mine = self.store.prefix, people.subjects_of(uid)
        out = []
        for r in self.store.conn().execute(
                f"SELECT c.*, v.stages AS _stages FROM {self._cases} c JOIN {p}_case_versions v "
                "ON v.case_id=c.id AND v.version=c.version WHERE c.state='reviewing' AND c.applicant_id<>? AND NOT EXISTS "
                f"(SELECT 1 FROM {p}_votes x WHERE x.case_id=c.id AND x.version=c.version AND x.stage_idx=c.stage_idx "
                "AND x.user_id=?) ORDER BY c.updated_at DESC", (uid, uid)):
            stages = loads(r["_stages"], [])
            if r["stage_idx"] >= len(stages):
                continue
            st = stages[r["stage_idx"]]
            if st["rule"] == "all" and uid not in [int(x) for x in st.get("required_users", [])]:
                continue
            if mine & people.norm(st["candidates"]):
                case = self.store._case_row(r)
                case.pop("_stages")
                out.append(case)
        return out

    def was_reviewer(self, uid: int, case: dict) -> bool:
        """任一版任一關的候選人，或投過票的人。"""
        for ver in range(1, int(case["version"] or 0) + 1):
            v = self.store.get_version(case["id"], ver)
            if v and int(uid) != int(case["applicant_id"]) and any(
                    people.matches(uid, st["candidates"]) for st in v["stages"]):
                return True
            if int(uid) in {int(x["user_id"]) for x in self.store.votes(case["id"], ver)}:
                return True
        return False

    # ------------------------------------------------------------------ 動作

    @staticmethod
    def require_applicant(user: dict, case: dict) -> None:
        if int(case["applicant_id"]) != int(user["id"]):
            raise FlowError("NOT_APPLICANT", 403)

    def require_editable(self, user: dict, case: dict) -> None:
        self.require_applicant(user, case)
        if case["state"] not in EDITABLE:
            raise FlowError("BAD_STATE", 409)

    def create_draft(self, user: dict, flow_id: Any) -> dict:
        self.ready()
        return self.store.create_case(user["id"], user["label"], self.usable_flow(user["id"], flow_id))

    def submit(self, user: dict, case: dict, flow: dict, version: dict, comment: str = "") -> dict:
        """送出（或補件後重送）：成為新版本、從第一關開始。工具要先做完自己的檢查；`version` 是工具要凍結的
        內容（含 `stages`＝`freeze_stages()` 的結果），版號由這裡決定。"""
        self.ready()
        self.require_editable(user, case)
        s, c, now = self.store, self.store.conn(), time.time()
        new_v = int(case["version"]) + 1
        with db.tx(c):
            n = c.execute(f"UPDATE {self._cases} SET state='reviewing', stage_idx=0, version=?, submitted_at=?, "
                          "flow_name=?, rev=rev+1, updated_at=? WHERE id=? AND rev=? AND state IN ('draft','returned')",
                          (new_v, now, flow["name"], now, case["id"], case["rev"])).rowcount
            if not n:
                raise FlowError("BAD_STATE", 409)
            s.add_version(c, case["id"], {**version, "version": new_v, "flow_version": flow["version"]})
            s.add_event(c, case["id"], "resubmit" if case["version"] else "submit", actor_id=user["id"],
                        actor_label=user["label"], version=new_v, comment=comment.strip()[:MAX_COMMENT])
            self.in_tx(c, case["id"])
        out = s.get_case(case["id"])
        self._notify_stage(out)
        return out

    def _notify_stage(self, case: dict) -> None:
        st = self.stage_status(case)
        if st:
            self.on_stage(case, st["remaining"])

    def _require_reviewer(self, user: dict, case: dict) -> None:
        if int(user["id"]) == int(case["applicant_id"]):
            raise FlowError("SELF_APPROVAL", 403)
        if self.current_stage(case) is None:
            raise FlowError("BAD_STATE", 409)
        if not self.can_review(user["id"], case):
            raise FlowError("NOT_ELIGIBLE", 403)

    def approve(self, user: dict, case: dict, comment: str = "") -> dict:
        self.ready()
        self._require_reviewer(user, case)
        st = self.current_stage(case)
        comment = (comment or "").strip()[:MAX_COMMENT]
        s, c, now, p = self.store, self.store.conn(), time.time(), self.store.prefix
        with db.tx(c):
            row = c.execute(f"SELECT state, stage_idx, version, rev FROM {self._cases} WHERE id=?",
                            (case["id"],)).fetchone()
            if (not row or row["state"] != "reviewing" or row["stage_idx"] != case["stage_idx"]
                    or row["version"] != case["version"]):
                raise FlowError("BAD_STATE", 409)
            frozen = loads(c.execute(f"SELECT stages FROM {p}_case_versions WHERE case_id=? AND version=?",
                                     (case["id"], case["version"])).fetchone()[0], [])
            if frozen[case["stage_idx"]] != st:         # 剛剛被改派：照舊名單算會讓案件卡住
                raise FlowError("CONFLICT", 409)
            try:
                c.execute(f"INSERT INTO {p}_votes(case_id, version, stage_idx, user_id, user_label, decision, comment, "
                          "ts) VALUES (?,?,?,?,?,?,?,?)", (case["id"], case["version"], case["stage_idx"], user["id"],
                                                           user["label"], "approve", comment, now))
            except Exception:
                raise FlowError("NOT_ELIGIBLE", 403)
            s.add_event(c, case["id"], "approve", actor_id=user["id"], actor_label=user["label"],
                        version=case["version"], stage_idx=case["stage_idx"], comment=comment)
            approved = {int(r[0]) for r in c.execute(
                f"SELECT user_id FROM {p}_votes WHERE case_id=? AND version=? AND stage_idx=? AND decision='approve'",
                (case["id"], case["version"], case["stage_idx"]))}
            if st["rule"] == "all":
                passed = {int(x) for x in st.get("required_users", [])} <= approved
            else:
                passed = len(approved) >= _need(st, 0)
            last = passed and case["stage_idx"] + 1 >= len(s.get_version(case["id"], case["version"])["stages"])
            if last:
                closing = ", closed_at=?" if self.approved_state in self.closed else ""
                c.execute(f"UPDATE {self._cases} SET state=?, rev=rev+1, updated_at=?{closing} WHERE id=?",
                          (self.approved_state, now, *([now] if closing else []), case["id"]))
            else:
                c.execute(f"UPDATE {self._cases} SET stage_idx=stage_idx+?, rev=rev+1, updated_at=? WHERE id=?",
                          (int(passed), now, case["id"]))
            if passed:
                s.add_event(c, case["id"], "approved" if last else "stage_passed", actor_id=None, actor_label="",
                            version=case["version"], stage_idx=case["stage_idx"])
            self.in_tx(c, case["id"])
        out = s.get_case(case["id"])
        if last:
            self.on_approved(out)
        elif passed:
            self._notify_stage(out)
        return out

    def _close_by_reviewer(self, user: dict, case: dict, comment: str, new_state: str, action: str) -> dict:
        self.ready()
        if int(user["id"]) == int(case["applicant_id"]):
            raise FlowError("SELF_APPROVAL", 403)
        if not self.can_review(user["id"], case):
            raise FlowError("NOT_ELIGIBLE", 403)
        return self.move(user, case, new_state, action, from_states=("reviewing",), comment=comment,
                         comment_required=True, stage_idx=case["stage_idx"])

    def return_case(self, user: dict, case: dict, comment: str) -> dict:
        """退回補件：交回申請者修改，重送後從第一關重審。"""
        return self._close_by_reviewer(user, case, comment, "returned", "return")

    def reject(self, user: dict, case: dict, comment: str) -> dict:
        return self._close_by_reviewer(user, case, comment, "rejected", "reject")

    def withdraw(self, user: dict, case: dict, comment: str = "") -> dict:
        """申請者撤回。"""
        self.require_applicant(user, case)
        return self.move(user, case, "withdrawn", "withdraw", from_states=self.withdrawable, comment=comment,
                         any_version=True, notify=False)

    def move(self, user: dict, case: dict, new_state: str, action: str, *, from_states: Iterable[str],
             comment: str = "", comment_required: bool = False, stage_idx: Optional[int] = None,
             any_version: bool = False, notify: bool = True, cols: Optional[dict] = None) -> dict:
        """換狀態＋寫事件。目前不在 `from_states`、版本或關卡已經變了就是 `BAD_STATE`。
        權限由呼叫端先檢查；工具自己的後續狀態（例如用印退回）也用這個。`cols`：工具自己的欄位，同一個交易寫進去。"""
        comment = (comment or "").strip()
        if comment_required and not comment:
            raise FlowError("COMMENT_REQUIRED")
        comment = comment[:MAX_COMMENT]
        s, c, now = self.store, self.store.conn(), time.time()
        states = tuple(from_states)
        sets, args = "state=?, rev=rev+1, updated_at=?", [new_state, now]
        if new_state in self.closed:
            sets += ", closed_at=?"
            args.append(now)
        for k, v in (cols or {}).items():
            if k not in {*self.store.case_cols, "closed_at"}:
                raise KeyError(k)
            sets += f", {k}=?"
            args.append(v)
        where = f"id=? AND state IN ({','.join('?' * len(states))})"
        args += [case["id"], *states]
        if not any_version:
            where += " AND version=?"
            args.append(case["version"])
        if stage_idx is not None:
            where += " AND stage_idx=?"
            args.append(stage_idx)
        if self.strict_rev:
            where += " AND rev=?"
            args.append(case["rev"])
        with db.tx(c):
            if not c.execute(f"UPDATE {self._cases} SET {sets} WHERE {where}", args).rowcount:
                now_rev = c.execute(f"SELECT rev FROM {self._cases} WHERE id=?", (case["id"],)).fetchone()
                raise FlowError("CONFLICT" if self.strict_rev and now_rev and now_rev[0] != case["rev"] else "BAD_STATE", 409)
            s.add_event(c, case["id"], action, actor_id=user["id"], actor_label=user["label"],
                        version=case["version"], stage_idx=stage_idx, comment=comment)
            self.in_tx(c, case["id"])
        out = s.get_case(case["id"])
        if notify:
            self.on_closed(out, new_state, comment)
        return out

    def add_comment(self, user: dict, case: dict, text: str) -> None:
        text = (text or "").strip()
        if not text:
            raise FlowError("COMMENT_REQUIRED")
        c = self.store.conn()
        with db.tx(c):
            self.store.add_event(c, case["id"], "comment", actor_id=user["id"], actor_label=user["label"],
                                 version=case["version"], comment=text[:2000])

    def reassign(self, user: dict, case: dict, candidates: Any, reason: str) -> dict:
        """管理員改派目前這一關的候選人（候選人都不在了、或人數不夠時用）。原因必填、寫進事件。"""
        self.ready()
        if not user["admin"]:
            raise FlowError("NOT_ADMIN", 403)
        reason = (reason or "").strip()
        if not reason:
            raise FlowError("COMMENT_REQUIRED")
        if self.current_stage(case) is None:
            raise FlowError("BAD_STATE", 409)
        cands = check_candidates(candidates, "BAD_REASSIGN")
        if not cands:
            raise FlowError("BAD_REASSIGN")
        idx = case["stage_idx"]
        stages = self.store.get_version(case["id"], case["version"])["stages"]
        new = {**stages[idx], "candidates": cands}
        elig = people.eligible_users(cands, exclude=case["applicant_id"])
        if new["rule"] == "all":
            new["required_users"] = elig
        voted = {int(v["user_id"]) for v in self.store.votes(case["id"], case["version"], idx) if v["decision"] == "approve"}
        left = [u for u in elig if u not in voted]
        if new["rule"] == "all" or len(voted) + len(left) < _need(new, 0):      # 已經投的票照算
            self._enough(new, elig, idx)
        if not left:
            raise FlowError("REASSIGN_NO_ONE_LEFT", 409)    # 只剩已經核准過的人：改派之後沒有人可以按，案件會卡住
        stages[idx] = new
        s, c, now = self.store, self.store.conn(), time.time()
        with db.tx(c):
            n = c.execute(f"UPDATE {self._cases} SET rev=rev+1, updated_at=? WHERE id=? AND rev=? AND state='reviewing'",
                          (now, case["id"], case["rev"])).rowcount
            if not n:
                raise FlowError("BAD_STATE", 409)
            c.execute(f"UPDATE {s.prefix}_case_versions SET stages=? WHERE case_id=? AND version=?",
                      (dumps(stages), case["id"], case["version"]))
            s.add_event(c, case["id"], "reassign", actor_id=user["id"], actor_label=user["label"],
                        version=case["version"], stage_idx=idx, comment=reason[:MAX_COMMENT],
                        detail={"candidates": cands})
            self.in_tx(c, case["id"])
        return s.get_case(case["id"])

    # ------------------------------------------------------------------ 保留期限

    def purge_expired(self, days: int, audit_event: str, target: str, now: Optional[float] = None) -> int:
        """保留期限到期的結束案件整筆刪除（資料與檔案）並寫稽核。0 天＝不刪。回刪了幾件。"""
        self.store.retry_leftovers()
        if days <= 0:
            return 0
        cutoff = (now or time.time()) - days * 86400
        rows = self.store.list_cases(
            f"state IN ({','.join('?' * len(self.closed))}) AND closed_at IS NOT NULL AND closed_at<?",
            (*self.closed, cutoff), limit=10000)
        rows = [c for c in rows if self.store.delete_case(c["id"], rev=c["rev"])]      # 這期間又被打開的不刪
        if rows:
            from .. import audit_db
            audit_db.log_event(audit_event, username="system", ip="", target=target,
                               details={"count": len(rows), "retention_days": days,
                                        "numbers": [c["number"] for c in rows][:50]})
        return len(rows)
