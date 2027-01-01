"""發文匣：擬稿 → 送核 → 決行 → 取文號 → 產生交換包 → 登記已送出。

狀態：`draft` 擬稿、`reviewing` 審核中、`returned` 退回修改、`approved` 已決行、`numbered` 已取號、
`sent` 已送出；結束的還有 `rejected` 不同意、`withdrawn` 撤回、`void` 作廢。

* 簽核規則用共用核心 `approval`（自己的 `doc_outbox.sqlite`、前綴 `odout`）。最後一關就是決行；
  單位沒有指定流程時用預設的一關：任一位單位主管。
* **決行的是那一版的本文與附件**：檔案的雜湊記在版本裡，產生交換包前再比一次。取號只填
  「發文日期」「發文字號」兩行，其他一個字都不動。
* 文號決行後才取；每個單位、每一年一組流水號，作廢的號碼不重用，退回修改後重新決行沿用原號。
* 這裡**不連公文電子交換系統**：`sent` 是人回來登記的，不代表對方已經收到。
* 看不到的一律回「找不到」。
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Iterator, Optional

from . import approval, db, doc_inbox_policy, doc_outbox_policy as policy, integrity
from .approval import FlowError, people
from .approval.engine import EDITABLE, ApprovalEngine, clean_stages, check_candidates, check_text
from .approval.store import ApprovalStore, base_schema
from .upload_scan import discard
from .doc_exchange import AddressBook, Document, formats, precheck, transports

DAY = 86400.0
KEEP_DELETED_DAYS = 365
MAX_TEXT = 30_000
MAX_TITLE = 80
MAX_FLOWS = 100
PAGE_MAX = 200
#: 附件先收到這個大小，合計有沒有超過傳送上限由檢查講出來（才說得出差多少）
MAX_ATTACH_BYTES = 20 * 1024 * 1024
MAX_ATTACH_FILES = 50
NUMBER_PAST_DAYS, NUMBER_FUTURE_DAYS = 31, 7
CLOSED = ("rejected", "withdrawn", "sent", "void")
STATE_LABELS = {"draft": "擬稿", "reviewing": "審核中", "returned": "退回修改", "approved": "已決行", "numbered": "已取號",
                "sent": "已登記送出", "rejected": "不同意", "withdrawn": "已撤回", "void": "作廢"}
ACTION_LABELS = {"submit": "送核", "resubmit": "重新送核", "approve": "核准", "stage_passed": "通過一關", "approved": "決行",
                 "return": "退回修改", "reject": "不同意", "withdraw": "撤回", "reassign": "改派", "comment": "備註",
                 "number": "取號", "package": "下載交換包", "sent": "登記已送出", "unsent": "取消已送出",
                 "reopen": "退回擬稿", "void": "作廢", "deleted": "刪除"}
DEFAULT_FLOW_NAME = "單位主管決行"

MESSAGES = {
    **approval.MESSAGES,
    "LOGIN_REQUIRED": "要先登入",
    "NOT_ENABLED": "電子公文交換尚未啟用",
    "NOT_FOUND": "找不到這份公文",
    "UNIT_NOT_FOUND": "找不到這個單位",
    "NOT_ALLOWED": "你在這個單位的角色不能做這個動作",
    "CONFLICT": "這份公文剛被別人更新過，請重新整理後再試一次",
    "BAD_TEXT": "本文是空的，或超過長度上限",
    "BAD_TITLE": "請填寫名稱（80 個字以內）",
    "NOT_LETTER": "只有函可以發文",
    "CHECK_FAILED": "發文前檢查沒有通過，請先處理列出的問題",
    "TOO_MANY": "數量超過上限",
    "FILE_TOO_BIG": "檔案太大",
    "FILE_GONE": "檔案不在伺服器上，請洽管理員",
    "CONTENT_CHANGED": "檔案內容跟決行的那一版不同，不能發文。請退回擬稿重新送核",
    "REAUTH_REQUIRED": "這個動作要先確認是你本人",
    "SEAL_UNKNOWN": "沒有辦法確認這份公文有沒有被動過（完整性金鑰不同或讀不到），請洽管理員",
    "NO_MANAGER": "這個單位沒有可以決行的主管（擬稿的人不能核自己的公文），請管理員在單位名單或流程加上其他人",
    "BAD_DATE": "發文日期不正確，只能是最近 31 天內到 7 天後",
    "NUMBER_REQUIRED": "這個單位的文號是人工填寫，請填發文字號（60 個字以內）",
    "NUMBER_USED": "這個發文字號已經用過了",
    "NUMBER_FULL": "流水號已經用完，請管理員調整文號規則",
    "BAD_SETTING": "設定的格式不正確",
    "BAD_NUMBERING": "文號規則不正確",
    "NUMBERING_NEEDS_YEAR": "每年重新編號時，文號裡要有年度，不然第二年會重複",
    "BAD_RETENTION": "保留期限要是 0（不自動刪除）到 36500 天之間的整數",
    "AUTH_REQUIRED": "要先啟用帳號登入，才能啟用電子公文交換",
    "UNREADABLE": "電子公文交換的設定檔讀不出來，請檢查資料目錄裡的 doc_outbox.json",
}


def message(code: str) -> str:
    return MESSAGES.get(code, code)


# ------------------------------------------------------------------ 資料庫

def db_path() -> Path:
    from ..config import settings
    return settings.data_dir / "doc_outbox.sqlite"


def files_dir() -> Path:
    from ..config import settings
    return settings.data_dir / "doc_outbox"


_CASE_COLS = ("unit_id", "org", "receiver", "speed", "doc_no", "doc_date", "source_case", "sent_at", "deleted_at")

_base = base_schema("odout", """unit_id TEXT NOT NULL DEFAULT '', org TEXT NOT NULL DEFAULT '',
                receiver TEXT NOT NULL DEFAULT '', speed TEXT NOT NULL DEFAULT '', doc_no TEXT NOT NULL DEFAULT '',
                doc_date TEXT NOT NULL DEFAULT '', source_case TEXT NOT NULL DEFAULT '', sent_at REAL, deleted_at REAL,""")


def _m1(conn: sqlite3.Connection) -> None:
    _base(conn)
    if "units" not in {r[1] for r in conn.execute("PRAGMA table_info(odout_flows)")}:
        conn.execute("ALTER TABLE odout_flows ADD COLUMN units TEXT NOT NULL DEFAULT '[]'")
    conn.executescript("""
        CREATE INDEX IF NOT EXISTS idx_odout_cases_unit ON odout_cases(unit_id, deleted_at, updated_at DESC);
        CREATE TABLE IF NOT EXISTS odout_counters (unit_id TEXT NOT NULL, year INTEGER NOT NULL, n INTEGER NOT NULL,
            PRIMARY KEY (unit_id, year));
        CREATE TABLE IF NOT EXISTS odout_numbers (unit_id TEXT NOT NULL, doc_no TEXT NOT NULL, year INTEGER NOT NULL,
            seq INTEGER, case_id TEXT NOT NULL, ts REAL NOT NULL, voided INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (unit_id, doc_no));
    """)


def _m2(conn: sqlite3.Connection) -> None:
    """編輯中的本文、機關代碼與附件清單放進案件那一列：跟 `rev` 一起成功、一起失敗。"""
    if "draft" not in {r[1] for r in conn.execute("PRAGMA table_info(odout_cases)")}:
        conn.execute("ALTER TABLE odout_cases ADD COLUMN draft TEXT NOT NULL DEFAULT '{}'")


def _m3(conn: sqlite3.Connection) -> None:
    """審核中與決行之後的案件加簽章；已經有的在這時候補簽。"""
    if "seal" not in {r[1] for r in conn.execute("PRAGMA table_info(odout_cases)")}:
        conn.execute("ALTER TABLE odout_cases ADD COLUMN seal TEXT NOT NULL DEFAULT ''")
    signer = integrity.Signer()
    with db.tx(conn):
        for r in conn.execute("SELECT id FROM odout_cases WHERE seal=''").fetchall():
            _seal(conn, r["id"], signer)


# ------------------------------------------------------------------ 簽章

#: 送核之後內容就不可以再變的狀態：這幾種一定有簽章
SEALED_STATES = ("reviewing", "approved", "numbered", "sent")
_SEALED = ("id", "number", "unit_id", "applicant_id", "applicant_label", "flow_name", "subject", "org", "receiver", "speed",
           "state", "stage_idx", "version", "doc_no", "doc_date", "source_case")


def _sealed(c: sqlite3.Connection, case: Any) -> list:
    """案件本身、送出的那一版（本文與附件的雜湊、關卡與審核的人）、每一張核准票。"""
    v = c.execute("SELECT flow_version, stages, fields, content FROM odout_case_versions WHERE case_id=? AND version=?",
                  (case["id"], case["version"])).fetchone()
    votes = c.execute("SELECT stage_idx, user_id, user_label, decision, comment, ts FROM odout_votes WHERE case_id=? AND"
                      " version=? ORDER BY stage_idx, user_id", (case["id"], case["version"])).fetchall()
    return [[case[k] for k in _SEALED], list(v) if v else None, [list(x) for x in votes]]


def _seal(c: sqlite3.Connection, case_id: str, signer: Any = None) -> None:
    """在換狀態的同一個交易裡呼叫：簽的就是剛寫進去的內容。"""
    case = c.execute("SELECT * FROM odout_cases WHERE id=?", (case_id,)).fetchone()
    tag = ""
    if case["state"] in SEALED_STATES:
        try:
            tag = (signer or integrity).sign("outbox-case", _sealed(c, case))
        except integrity.IntegrityKeyError:
            raise FlowError("SEAL_UNKNOWN", 503) from None
    c.execute("UPDATE odout_cases SET seal=? WHERE id=?", (tag, case_id))


def _finish(c: sqlite3.Connection, case_id: str) -> None:
    """每次換狀態在同一個交易裡做：沒有發出去就結束的，取過的號標成作廢（紀錄留著，不會再給別件用）；然後簽章。"""
    c.execute("UPDATE odout_numbers SET voided=1 WHERE case_id=? AND EXISTS (SELECT 1 FROM odout_cases WHERE id=?"
              " AND state IN ('void','rejected','withdrawn'))", (case_id, case_id))
    _seal(c, case_id)


store = ApprovalStore(prefix="odout", db_path=db_path, cases_root=files_dir, number_prefix="OUT", migrations=[_m1, _m2, _m3],
                      case_json={"draft": {}}, case_cols=_CASE_COLS, flow_json={"units": []}, version_json={"content": {}})


def _ready() -> None:
    if not policy.is_enabled():
        raise FlowError("NOT_ENABLED", 404)


def _on_stage(case: dict, remaining: list) -> None:
    from . import doc_outbox_notify
    doc_outbox_notify.to_review(case, remaining)


def _on_approved(case: dict) -> None:
    from . import doc_outbox_notify
    unit = policy.unit(case["unit_id"]) or {"clerks": []}
    doc_outbox_notify.approved(case, people.eligible_users(unit["clerks"]))


def _on_closed(case: dict, state: str, comment: str) -> None:
    from . import doc_outbox_notify
    if state in ("returned", "rejected"):
        doc_outbox_notify.closed(case, state, comment)


engine = ApprovalEngine(store, ready=_ready, approved_state="approved", closed=CLOSED, in_tx=_finish, strict_rev=True,
                        on_stage=_on_stage, on_approved=_on_approved, on_closed=_on_closed)


# ------------------------------------------------------------------ 誰能做什麼

def my_units(uid: int) -> list[dict]:
    if not policy.is_enabled() or not people.user_enabled(uid):
        return []
    mine = people.subjects_of(uid)
    out = []
    for u in policy.units():
        roles = [r for r in doc_inbox_policy.ROLES if mine & people.norm(u[r])]
        if roles:
            out.append({"id": u["id"], "name": u["name"], "roles": roles})
    return out


def roles_in(uid: int, unit_id: str) -> set[str]:
    return next((set(u["roles"]) for u in my_units(uid) if u["id"] == unit_id), set())


def _can_see(uid: int, roles: set[str], case: dict) -> bool:
    if int(case["applicant_id"]) == uid or "managers" in roles:
        return True
    if "clerks" in roles and case["state"] in ("approved", "numbered", "sent", "void"):
        return True
    return case["version"] > 0 and engine.was_reviewer(uid, case)


def for_user(user: dict, case_id: str) -> tuple[dict, set[str]]:
    _ready()
    case = store.get_case(case_id)
    if case is None or case["deleted_at"]:
        raise FlowError("NOT_FOUND", 404)
    roles = roles_in(user["id"], case["unit_id"])
    if not _can_see(user["id"], roles, case):
        raise FlowError("NOT_FOUND", 404)
    return case, roles


def allowed_actions(uid: int, roles: set[str], case: dict) -> list[str]:
    """這個人現在能對這一件做什麼（畫面的按鈕與端點都看這裡）。"""
    st, own, clerk = case["state"], int(case["applicant_id"]) == uid, "clerks" in roles
    out = ["comment"]
    if own and st in EDITABLE:
        out += ["edit", "submit"]
    if own and st in engine.withdrawable:
        out.append("withdraw")
    if st == "reviewing" and engine.can_review(uid, case):
        out += ["approve", "return", "reject"]
    if clerk and st == "approved":
        out.append("number")
    if clerk and st == "numbered":
        out += ["package", "sent"]
    if clerk and st == "sent":
        out += ["package", "unsent"]
    if st in ("approved", "numbered") and (clerk or own or "managers" in roles):
        out.append("reopen")
    if st in ("approved", "numbered") and clerk:
        out.append("void")
    if own and st in ("draft", "withdrawn", "rejected"):
        out.append("delete")
    return out


#: 內容要跟簽章一致才可以做的動作（伺服器都會再驗一次；畫面也不顯示這幾個按鈕）
NEEDS_INTACT = ("approve", "number", "package", "sent", "unsent")


def _require(user: dict, roles: set[str], case: dict, action: str) -> None:
    if action in allowed_actions(user["id"], roles, case):
        return
    ever = {a for st in STATE_LABELS if st != "reviewing" for a in allowed_actions(user["id"], roles, {**case, "state": st})}
    raise FlowError("BAD_STATE", 409) if action in ever else FlowError("NOT_ALLOWED", 403)


def _check_rev(case: dict, body: dict) -> None:
    if body.get("rev") != case["rev"]:
        raise FlowError("CONFLICT", 409)


# ------------------------------------------------------------------ 流程

def clean_flow(data: Any) -> dict:
    if not isinstance(data, dict):
        raise FlowError("BAD_FLOW")
    known = {u["id"] for u in policy.units(all_units=True)}
    us = data.get("units") or []
    if not isinstance(us, list) or any(not isinstance(u, str) or u not in known for u in us):
        raise FlowError("BAD_FLOW")
    enabled = data.get("enabled", True)
    if not isinstance(enabled, bool):
        raise FlowError("BAD_FLOW")
    return {"name": check_text(data.get("name"), 60, True), "description": check_text(data.get("description"), 500),
            "enabled": enabled, "applicants": check_candidates(data.get("applicants") or []),
            "stages": clean_stages(data.get("stages")), "units": sorted(set(us))}


def save_flow(flow_id: Optional[int], data: Any) -> dict:
    clean = clean_flow(data)
    if flow_id is None and len(store.list_flows()) >= MAX_FLOWS:
        raise FlowError("TOO_MANY")
    try:
        return store.save_flow(flow_id, clean)
    except LookupError:
        raise FlowError("FLOW_NOT_FOUND", 404) from None


def default_flow(unit_id: str) -> dict:
    unit = policy.unit(unit_id) or {"managers": []}
    return {"id": 0, "name": DEFAULT_FLOW_NAME, "description": "", "enabled": True, "version": 0, "applicants": [],
            "units": [], "stages": [{"name": "決行", "rule": "any", "n": 1, "candidates": unit["managers"]}]}


def flows_for(uid: int, unit_id: str) -> list[dict]:
    """這個人在這個單位可以選的流程。都沒有設定時就是預設的一關。"""
    mine = [f for f in engine.flows_for(uid) if not f["units"] or unit_id in f["units"]]
    return mine or [default_flow(unit_id)]


def _flow(uid: int, unit_id: str, flow_id: Any) -> dict:
    options = flows_for(uid, unit_id)
    if flow_id is None:
        return options[0]
    f = next((f for f in options if type(flow_id) is int and f["id"] == flow_id), None)
    if f is None:
        raise FlowError("FLOW_NOT_FOUND", 404)
    return f


# ------------------------------------------------------------------ 本文與附件（編輯中的那一份）

def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _clean_text(v: Any) -> str:
    if not isinstance(v, str):
        raise FlowError("BAD_TEXT")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", v.replace("\r\n", "\n").replace("\r", "\n")).strip()
    if not text or len(text) > MAX_TEXT:
        raise FlowError("BAD_TEXT")
    return text


def _clean_title(v: Any) -> str:
    title = re.sub(r"[\x00-\x1f\x7f\s]+", " ", v).strip() if isinstance(v, str) else ""
    if not title or len(title) > MAX_TITLE:
        raise FlowError("BAD_TITLE")
    return title


_FIXED = ("發文日期", "發文字號")


def with_number(text: str, doc_date: str = "", doc_no: str = "") -> str:
    """把「發文日期」「發文字號」兩行換成給的值（給空字串就是清空），其他一個字都不動。"""
    values = {"發文日期": roc_date(doc_date) if doc_date else "", "發文字號": doc_no}
    out, done = [], set()
    for line in text.split("\n"):
        m = re.match(r"^\s*(發文日期|發文字號)[：:]", line)
        if m and m.group(1) not in done:
            done.add(m.group(1))
            line = f"{m.group(1)}：{values[m.group(1)]}"
        out.append(line)
    return "\n".join(out)


def _with_fixed_lines(text: str) -> str:
    """本文沒有這兩行時補上（放在受文者後面；沒有受文者就放在抬頭後面）。"""
    lines = text.split("\n")
    have = {k for k in _FIXED if any(re.match(rf"^\s*{k}[：:]", ln) for ln in lines)}
    missing = [f"{k}：" for k in _FIXED if k not in have]
    if not missing:
        return text
    at = next((i + 1 for i, ln in enumerate(lines) if re.match(r"^\s*受文者[：:]", ln)), min(1, len(lines)))
    return "\n".join(lines[:at] + missing + lines[at:])


def roc_date(iso: str) -> str:
    d = _dt.date.fromisoformat(iso)
    return f"中華民國{d.year - 1911}年{d.month}月{d.day}日"


def _dir(case: dict, version: Optional[int] = None) -> Path:
    return store.version_dir(case["id"], case["version"] + 1 if version is None else version)


# 內容怎麼存：
# * **編輯中**的放在案件那一列（`draft`），跟 `rev` 同一個交易更新：不會有「版號是新的、本文是舊的」。
# * **送出的每一版**另外寫成一個檔案，檔名是內容的雜湊，寫好之後不再改；版本紀錄記著檔名與各項雜湊，
#   決行後取號、產生交換包之前都重新比對（`verify_frozen`）。先寫好檔案才換狀態，寫不進去就不會送出。
# * **附件**一個一個檔案、檔名是亂數編號，寫好之後不再改；編輯時拿掉的只刪還沒送出過的。

def _read_meta(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise FlowError("FILE_GONE", 410) from None


def _frozen_path(case: dict) -> Path:
    """送出的那一版的內容檔。v1.18.3 的檔名固定是 `doc.json`。"""
    version = case["version"] or 1
    name = ((store.get_version(case["id"], version) or {}).get("content") or {}).get("doc") or "doc.json"
    if not re.fullmatch(r"doc(-[0-9a-f]{32})?\.json", name):
        raise FlowError("FILE_GONE", 410)
    return _dir(case, version) / name


def _freeze(case: dict, meta: dict) -> str:
    """把要送出的內容寫成檔案，回檔名。檔名帶內容的雜湊：同時送出的兩個請求不會互相蓋掉。"""
    from . import atomic_json
    name = f"doc-{_sha(json.dumps(meta, ensure_ascii=False, sort_keys=True).encode('utf-8'))[:32]}.json"
    d = _dir(case)
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_json.write_json(d / name, meta, mode=0o600)
    return name


def _shows_draft(case: dict) -> bool:
    """看的是不是編輯中的那一份。撤回的也是：沒送過的只有這一份，送過的這一份跟送出的一樣或更新。"""
    return case["state"] in EDITABLE or case["state"] == "withdrawn" or not case["version"]


def _pending(case: dict) -> dict:
    """編輯中的那一份。"""
    if case["draft"]:
        return {"text": case["draft"]["text"], "org_codes": dict(case["draft"]["org_codes"]),
                "attachments": [dict(a) for a in case["draft"]["attachments"]]}
    old = _dir(case) / "doc.json"                       # v1.18.3 存的；下一次儲存就換成新的放法
    try:
        return _read_meta(old if old.exists() or not case["version"] else _frozen_path(case))
    except FlowError as e:
        if e.code != "FILE_GONE":
            raise
        return {"text": "", "org_codes": {}, "attachments": []}      # 檔案不見了：讓擬稿人重新填，不可以卡在打不開


def content(case: dict) -> dict:
    """目前該看的那一份：可以編輯或已撤回時是編輯中的，其他時候是送出的那一版。"""
    if _shows_draft(case):
        return _pending(case)
    return _read_meta(_frozen_path(case))


def create(user: dict, unit_id: str, body: dict) -> dict:
    """新的一件。`body`：`title`、`text`、`org_codes`、`source_case`。本文裡的文號與日期一律清空，決行後才填。"""
    _ready()
    if not roles_in(user["id"], unit_id):
        raise FlowError("UNIT_NOT_FOUND", 404)
    if body.get("mode", "letter") != "letter":
        raise FlowError("NOT_LETTER")
    title, text = _clean_title(body.get("title")), with_number(_with_fixed_lines(_clean_text(body.get("text"))))
    return store.create_case(user["id"], user["label"], default_flow(unit_id), unit_id=unit_id, subject=title,
                             draft={"text": text, "org_codes": _codes(body.get("org_codes")), "attachments": []},
                             source_case=str(body.get("source_case") or "")[:32], **_index(text))


def _codes(v: Any) -> dict:
    if not isinstance(v, dict):
        return {}
    return {k[:80]: c[:40] for k, c in list(v.items())[:40] if isinstance(k, str) and isinstance(c, str)}


def _index(text: str) -> dict:
    """清單要顯示與查詢的欄位。"""
    m = precheck.meta_of(text)
    return {"org": m.get("發文機關", "")[:200], "receiver": (m.get("正本") or m.get("受文者", ""))[:200],
            "speed": m.get("速別", "")[:20]}


def edit(user: dict, case_id: str, body: dict) -> dict:
    case, roles = for_user(user, case_id)
    _require(user, roles, case, "edit")
    _check_rev(case, body)
    meta, cols = _pending(case), {}
    if "text" in body:
        meta["text"] = with_number(_with_fixed_lines(_clean_text(body["text"])))
        cols.update(_index(meta["text"]))
    if "org_codes" in body:
        meta["org_codes"] = _codes(body["org_codes"])
    if "title" in body:
        cols["subject"] = _clean_title(body["title"])
    return _save_pending(case, meta, cols)


def _save_pending(case: dict, meta: dict, cols: dict) -> dict:
    out = store.update_case(case["id"], case["rev"], draft=meta, **cols)     # 兩個分頁同時存：後到的那個 rev 對不上
    if out is None:
        raise FlowError("CONFLICT", 409)
    return out


def add_attachments(user: dict, case_id: str, rev: Any, uploads: list[tuple[str, bytes]]) -> dict:
    case, roles = for_user(user, case_id)
    _require(user, roles, case, "edit")
    _check_rev(case, {"rev": rev})
    meta = _pending(case)
    if len(meta["attachments"]) + len(uploads) > MAX_ATTACH_FILES:
        raise FlowError("TOO_MANY")
    if sum(a["size"] for a in meta["attachments"]) + sum(len(d) for _n, d in uploads) > MAX_ATTACH_BYTES:
        raise FlowError("FILE_TOO_BIG", 413)
    d = _dir(case) / "att"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    written: list[Path] = []
    try:
        for name, data in uploads:
            aid = uuid.uuid4().hex
            name = re.sub(r"[\x00-\x1f\x7f]", "", re.split(r"[\\/]", name or "")[-1]).strip()[:150] or "附件"
            written.append(d / aid)
            (d / aid).write_bytes(data)
            (d / aid).chmod(0o600)
            meta["attachments"].append({"id": aid, "name": name, "size": len(data), "sha256": _sha(data)})
        return _save_pending(case, meta, {})
    except BaseException:
        _drop_unrecorded(case, written)
        raise


def remove_attachment(user: dict, case_id: str, rev: Any, att_id: str) -> dict:
    case, roles = for_user(user, case_id)
    _require(user, roles, case, "edit")
    _check_rev(case, {"rev": rev})
    meta = _pending(case)
    left = [a for a in meta["attachments"] if a["id"] != att_id]
    if len(left) == len(meta["attachments"]):
        raise FlowError("NOT_FOUND", 404)
    out = _save_pending(case, {**meta, "attachments": left}, {})
    if is_file_id(att_id):
        discard(_dir(case) / "att" / att_id)             # 已經存好了：刪不掉（Windows 有人開著）不算失敗
    return out


def is_file_id(v: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-f]{32}", v or ""))


def _drop_unrecorded(case: dict, files: list[Path]) -> None:
    """附件沒有存成功：刪掉沒有人認得的檔案。案件已經記著的（存好之後才出錯）要留，看不出來時也留。"""
    try:
        now = store.get_case(case["id"])
        kept = {a["id"] for a in _pending(now)["attachments"]} if now else set()
    except Exception:  # noqa: BLE001
        return
    for p in files:
        if p.name not in kept:
            discard(p)


def _attachment_path(case: dict, att_id: str) -> Path:
    """附件在加進來的那一版的資料夾；後來的版本沿用同一個檔案。"""
    last = case["version"] + _shows_draft(case)
    return next((p for v in range(max(last, 1), 0, -1) if (p := _dir(case, v) / "att" / att_id).is_file()),
                _dir(case, max(last, 1)) / "att" / att_id)


def attachment(case: dict, att_id: str) -> tuple[str, bytes]:
    a = next((a for a in content(case)["attachments"] if a["id"] == att_id), None)
    if a is None or not is_file_id(att_id):
        raise FlowError("NOT_FOUND", 404)
    try:
        data = _attachment_path(case, att_id).read_bytes()
    except OSError:
        raise FlowError("FILE_GONE", 410) from None
    if _sha(data) != a["sha256"]:                       # 存在主機上的檔案被換掉了
        raise FlowError("CONTENT_CHANGED", 409)
    return a["name"], data


def text_of(case: dict) -> str:
    """要顯示的本文：取過號的把文號與日期填進去。"""
    text = content(case)["text"]
    if case["state"] in ("numbered", "sent", "void") and case["doc_no"]:
        return with_number(text, case["doc_date"], case["doc_no"])
    return text


def document(case: dict, *, presentation: Optional[bytes] = None) -> Document:
    meta = content(case)
    files = tuple(attachment(case, a["id"]) for a in meta["attachments"])
    return Document(text=text_of(case), title=case["subject"], attachments=files, org_codes=meta["org_codes"],
                    presentation=presentation)


def check(case: dict, *, final: bool = False, book: Optional[AddressBook] = None,
          presentation: Optional[bytes] = None) -> tuple[list[dict], Optional[formats.Package]]:
    return precheck.run(document(case, presentation=presentation), transport=transports.get(), final=final, book=book)


# ------------------------------------------------------------------ 送核

def submit(user: dict, case_id: str, body: dict) -> dict:
    case, roles = for_user(user, case_id)
    _require(user, roles, case, "submit")
    _check_rev(case, body)
    if not roles_in(user["id"], case["unit_id"]):       # 已經不在單位名單裡的人不能再送
        raise FlowError("NOT_ALLOWED", 403)
    meta = _pending(case)
    issues, _pkg = check(case)
    if precheck.blocking(issues):
        raise FlowError("CHECK_FAILED", 409, {"issues": describe(issues)})
    flow = _flow(user["id"], case["unit_id"], body.get("flow_id"))
    try:
        stages = engine.freeze_stages(flow, user["id"])
    except FlowError as e:
        if flow["id"] == 0 and e.code == "INSUFFICIENT_APPROVERS":
            raise FlowError("NO_MANAGER", 409) from None
        raise
    frozen = {"doc": _freeze(case, meta), "text_sha256": _sha(meta["text"].encode("utf-8")), "org_codes": meta["org_codes"],
              "attachments": [{k: a[k] for k in ("id", "name", "size", "sha256")} for a in meta["attachments"]]}
    return engine.submit(user, case, flow, {"stages": stages, "fields": {"subject": case["subject"]}, "content": frozen},
                         comment=body.get("comment") if isinstance(body.get("comment"), str) else "")


def describe(issues: list[dict]) -> list[dict]:
    return [{**i, "message": precheck.message(i)} for i in issues]


def integrity_of(case: dict, *, files: bool = True) -> str:
    """`ok` 沒有問題（擬稿中的也是）、`changed` 被動過、`missing` 檔案不在；其他見 `integrity.check`。"""
    try:
        verify_frozen(case, files=files)
    except FlowError as e:
        if e.code == "CONFLICT":                        # 剛好有人正在處理這一件，不是被動過
            return "ok"
        return "missing" if e.code == "FILE_GONE" else e.detail.get("status", "changed")
    return "ok"


def verify_frozen(case: dict, *, files: bool = True) -> None:
    """審核中與決行之後：案件、核准票、本文、附件都跟簽章一致才放行。"""
    if case["state"] not in SEALED_STATES:
        return
    c = store.conn()
    c.execute("BEGIN")                                  # 三張表要讀到同一個時間點
    try:
        row = c.execute("SELECT * FROM odout_cases WHERE id=?", (case["id"],)).fetchone()
        now = _sealed(c, row) if row is not None and row["rev"] == case["rev"] else None
    finally:
        c.execute("COMMIT")
    if now is None:
        raise FlowError("CONFLICT", 409)
    st = integrity.status("outbox-case", now, row["seal"])
    if st != "ok":
        raise FlowError("CONTENT_CHANGED" if st in ("changed", "unsigned") else "SEAL_UNKNOWN", 409, {"status": st})
    if files:
        _verify_files(case)


def _verify_files(case: dict) -> None:
    v = store.get_version(case["id"], case["version"])
    want = (v or {}).get("content") or {}
    meta = _read_meta(_frozen_path(case))
    ok = _sha(meta["text"].encode("utf-8")) == want.get("text_sha256") and meta["org_codes"] == want.get("org_codes")
    ok = ok and [a["id"] for a in meta["attachments"]] == [a["id"] for a in want.get("attachments", [])]
    for a in want.get("attachments", []) if ok else []:
        name, data = attachment(case, a["id"])
        ok = ok and name == a["name"] and _sha(data) == a["sha256"]
    if not ok:
        raise FlowError("CONTENT_CHANGED", 409)


# ------------------------------------------------------------------ 取號、發送

def _issue_date(v: Any) -> str:
    today = _dt.date.today()
    try:
        d = today if v in (None, "") else _dt.date.fromisoformat(v)
    except (TypeError, ValueError):
        raise FlowError("BAD_DATE") from None
    if not today - _dt.timedelta(days=NUMBER_PAST_DAYS) <= d <= today + _dt.timedelta(days=NUMBER_FUTURE_DAYS):
        raise FlowError("BAD_DATE")
    return d.isoformat()


def assign_number(user: dict, case_id: str, body: dict) -> dict:
    """決行之後取號。退回修改過、原本就有號碼的沿用原號。取號與換狀態在同一個交易裡。"""
    case, roles = for_user(user, case_id)
    _require(user, roles, case, "number")
    _check_rev(case, body)
    verify_frozen(case)
    day, r = _issue_date(body.get("doc_date")), policy.rule(case["unit_id"])
    year, keep = int(day[:4]) - 1911, case["doc_no"]
    typed = re.sub(r"[\x00-\x1f\x7f\s]+", "", body.get("doc_no")) if isinstance(body.get("doc_no"), str) else ""
    if r["manual"] and not keep and (not typed or len(typed) > 60 or re.search(r"[<>&\"'〔〕]", typed)):
        raise FlowError("NUMBER_REQUIRED")
    c, now = store.conn(), time.time()
    with db.tx(c):
        no, seq = keep or typed, None
        if not keep and not r["manual"]:
            no, seq = _next(c, case["unit_id"], r, year)
        if not c.execute("UPDATE odout_cases SET state='numbered', doc_no=?, doc_date=?, rev=rev+1, updated_at=?"
                         " WHERE id=? AND rev=? AND state='approved'",
                         (no, day, now, case["id"], case["rev"])).rowcount:
            raise FlowError("CONFLICT", 409)
        if not keep:
            try:
                c.execute("INSERT INTO odout_numbers(unit_id, doc_no, year, seq, case_id, ts) VALUES(?,?,?,?,?,?)",
                          (case["unit_id"], no, year, seq, case["id"], now))
            except sqlite3.IntegrityError:
                raise FlowError("NUMBER_USED", 409) from None
        store.add_event(c, case["id"], "number", actor_id=user["id"], actor_label=user["label"],
                        version=case["version"], comment=no)
        _seal(c, case["id"])
    return store.get_case(case["id"])


def _next(c: sqlite3.Connection, unit_id: str, r: dict, year: int) -> tuple[str, int]:
    key = year if r["yearly"] else 0
    row = c.execute("SELECT n FROM odout_counters WHERE unit_id=? AND year=?", (unit_id, key)).fetchone()
    seq = max((row[0] if row else 0) + 1, r["start"])
    # 改過規則或人工填過的號碼可能剛好撞到，往下找第一個沒用過的
    while c.execute("SELECT 1 FROM odout_numbers WHERE unit_id=? AND doc_no=?",
                    (unit_id, policy.format_number(r, year, seq))).fetchone():
        seq += 1
    if seq >= 10 ** r["digits"]:
        raise FlowError("NUMBER_FULL", 409)
    c.execute("INSERT INTO odout_counters(unit_id, year, n) VALUES(?,?,?) ON CONFLICT(unit_id, year) DO UPDATE SET n=?",
              (unit_id, key, seq, seq))
    return policy.format_number(r, year, seq), seq


def package(user: dict, case_id: str, *, presentation: Optional[bytes] = None, rev: Optional[int] = None) -> tuple[dict, formats.Package]:
    """決行並取號的公文做成交換包。每次都重新檢查與比對內容。

    只做檔案，**不會送出去**：下載幾次都一樣。要送件的傳送方式另外走自己的動作（見 `transports.Transport.send`）。
    `rev`：本文 PDF 是照哪一版產生的；轉檔期間案件被改過就不做，免得 PDF 跟本文不是同一版。"""
    case, roles = for_user(user, case_id)
    if rev is not None and rev != case["rev"]:
        raise FlowError("CONFLICT", 409)
    _require(user, roles, case, "package")
    verify_frozen(case)
    issues, pkg = check(case, final=True, presentation=presentation)
    if pkg is None:
        raise FlowError("CHECK_FAILED", 409, {"issues": describe(issues)})
    c = store.conn()
    with db.tx(c):
        # 做檔案要時間：這期間被退回、作廢或改過的，不可以交出去
        now = c.execute("SELECT rev, state FROM odout_cases WHERE id=? AND deleted_at IS NULL", (case["id"],)).fetchone()
        if not now or (now["rev"], now["state"]) != (case["rev"], case["state"]):
            raise FlowError("CONFLICT", 409)
        store.add_event(c, case["id"], "package", actor_id=user["id"], actor_label=user["label"], version=case["version"],
                        detail={"sha256": _sha(pkg.data), "size": pkg.size, "names": list(pkg.names)})
    return case, pkg


# ------------------------------------------------------------------ 其他動作

def act(user: dict, case_id: str, action: str, body: Any) -> dict:
    body = body if isinstance(body, dict) else {}
    case, roles = for_user(user, case_id)
    comment = body.get("comment") if isinstance(body.get("comment"), str) else ""
    if action == "comment":
        engine.add_comment(user, case, comment)
        return store.get_case(case_id)
    if action == "submit":
        return submit(user, case_id, body)
    if action == "number":
        return assign_number(user, case_id, body)
    _check_rev(case, body)
    _require(user, roles, case, action)
    if action in ("approve", "sent", "unsent"):
        verify_frozen(case)                             # 換狀態時會重新簽章：被動過的不可以跟著變成有效的
    if action == "approve":
        return engine.approve(user, case, comment)
    if action == "return":
        return engine.return_case(user, case, comment)
    if action == "reject":
        return engine.reject(user, case, comment)
    if action == "withdraw":
        return engine.withdraw(user, case, comment)
    if action == "reopen":
        return engine.move(user, case, "returned", "reopen", from_states=("approved", "numbered"), comment=comment,
                           comment_required=True, notify=int(user["id"]) != int(case["applicant_id"]))
    if action == "void":
        return engine.move(user, case, "void", "void", from_states=("approved", "numbered"), comment=comment,
                           comment_required=True, notify=False)
    if action == "sent":
        return engine.move(user, case, "sent", "sent", from_states=("numbered",), comment=comment, notify=False,
                           cols={"sent_at": time.time()})
    if action == "unsent":
        return engine.move(user, case, "numbered", "unsent", from_states=("sent",), comment=comment, comment_required=True,
                           notify=False, cols={"sent_at": None, "closed_at": None})
    if action == "delete":
        out = store.update_case(case_id, case["rev"], deleted_at=time.time())
        if out is None:
            raise FlowError("CONFLICT", 409)
        c = store.conn()
        with db.tx(c):
            store.add_event(c, case_id, "deleted", actor_id=user["id"], actor_label=user["label"], version=case["version"])
        return out
    raise FlowError("NOT_FOUND", 404)


def reassign(user: dict, case: dict, candidates: Any, reason: str) -> dict:
    """管理員改派（規則在共用核心）。改派會重新簽章，先確認沒有被動過。"""
    verify_frozen(case)
    return engine.reassign(user, case, candidates, reason)


def reseal() -> dict:
    """金鑰換過之後重新簽章（命令列用）：只簽別把金鑰簽的、而且本文與附件的雜湊還對得起來的。"""
    c, out = store.conn(), {"resealed": 0, "changed": [], "missing": []}
    for case in _sealed_cases():
        st = integrity_of(case)
        if st == "other_key":
            try:
                _verify_files(case)
                st = ""
            except FlowError as e:
                st = "missing" if e.code == "FILE_GONE" else "changed"
        if not st:
            with db.tx(c):
                _seal(c, case["id"])
            out["resealed"] += 1
        elif st != "ok":
            out["missing" if st == "missing" else "changed"].append(case["number"])
    return out


def verify_all(*, files: bool = True) -> dict:
    """每一件都檢查一次。`files`：本文與附件也重算雜湊（命令列）；每日檢查只看資料庫。"""
    out = {"checked": 0, "bad": []}
    for case in _sealed_cases():
        st = integrity_of(case, files=files)
        out["checked"] += 1
        if st != "ok":
            out["bad"].append({"id": case["id"], "number": case["number"], "status": st})
    return out


def _sealed_cases() -> Iterator[dict]:
    """一件一件讀：累積很多年的站台不用一次全部放進記憶體。"""
    ids = store.conn().execute("SELECT id FROM odout_cases WHERE deleted_at IS NULL AND state IN "  # noqa: S608
                               f"({','.join('?' * len(SEALED_STATES))}) ORDER BY created_at", SEALED_STATES).fetchall()
    for (i,) in ids:
        case = store.get_case(i)
        if case is not None and case["state"] in SEALED_STATES:
            yield case


# ------------------------------------------------------------------ 清單

VIEWS = ("mine", "review", "desk", "all")


def _visible(user: dict, unit_id: str) -> tuple[str, list]:
    parts, args = ["applicant_id=?"], [user["id"]]
    for u in my_units(user["id"]):
        if "managers" in u["roles"]:
            parts.append("unit_id=?")
            args.append(u["id"])
        elif "clerks" in u["roles"]:
            parts.append("(unit_id=? AND state IN ('approved','numbered','sent','void'))")
            args.append(u["id"])
    seen = store.participant_case_ids(user["id"])
    seen |= {c["id"] for c in engine.review_queue(user["id"])}
    if seen:
        parts.append("id IN (SELECT value FROM json_each(?))")       # 一個參數：件數再多也不會超過 SQLite 的上限
        args.append(json.dumps(sorted(seen)))
    where = f"deleted_at IS NULL AND ({' OR '.join(parts)})"
    if unit_id:
        where += " AND unit_id=?"
        args.append(unit_id)
    return where, args


def search(user: dict, *, view: str = "all", unit_id: str = "", state: str = "", q: str = "", limit: int = 50,
           offset: int = 0) -> tuple[list[dict], int]:
    _ready()
    where, args = _visible(user, unit_id)
    if view == "mine":
        where += " AND applicant_id=?"
        args.append(user["id"])
    elif view == "review":
        ids = [c["id"] for c in engine.review_queue(user["id"])]
        if not ids:
            return [], 0
        where += " AND id IN (SELECT value FROM json_each(?))"
        args.append(json.dumps(ids))
    elif view == "desk":
        ids = [u["id"] for u in my_units(user["id"]) if "clerks" in u["roles"]]
        if not ids:
            return [], 0
        where += f" AND state IN ('approved','numbered') AND unit_id IN ({','.join('?' * len(ids))})"
        args += ids
    if state in STATE_LABELS:
        where += " AND state=?"
        args.append(state)
    for word in q.split()[:10]:
        like = "%" + re.sub(r"([\\%_])", r"\\\1", word) + "%"
        where += " AND (" + " OR ".join(f"{k} LIKE ? ESCAPE '\\'" for k in
                                        ("subject", "org", "receiver", "doc_no", "number", "applicant_label")) + ")"
        args += [like] * 6
    c = store.conn()
    total = c.execute(f"SELECT COUNT(*) FROM odout_cases WHERE {where}", args).fetchone()[0]  # noqa: S608
    rows = c.execute(f"SELECT * FROM odout_cases WHERE {where} ORDER BY updated_at DESC, number DESC"  # noqa: S608
                     " LIMIT ? OFFSET ?", [*args, limit, offset]).fetchall()
    return [store._case_row(r) for r in rows], total


def todo_count(uid: int) -> int:
    """側欄的件數：待我審核＋（收發人員）待取號、待發送。"""
    if not policy.is_enabled() or not db_path().exists():
        return 0
    n = len([c for c in engine.review_queue(uid) if not c["deleted_at"]])
    ids = [u["id"] for u in my_units(uid) if "clerks" in u["roles"]]
    if ids:
        n += store.conn().execute("SELECT COUNT(*) FROM odout_cases WHERE deleted_at IS NULL AND state IN "  # noqa: S608
                                  f"('approved','numbered') AND unit_id IN ({','.join('?' * len(ids))})", ids).fetchone()[0]
    return n


def has_access(uid: int) -> bool:
    """側欄要不要出現入口：在任何單位裡，或有別人請他審核的。"""
    return bool(my_units(uid)) or (policy.is_enabled() and db_path().exists() and bool(engine.review_queue(uid)))


def count_in_unit(unit_id: str) -> int:
    if not db_path().exists():
        return 0
    return store.conn().execute("SELECT COUNT(*) FROM odout_cases WHERE unit_id=? AND deleted_at IS NULL",
                                (unit_id,)).fetchone()[0]


def purge(now: Optional[float] = None) -> int:
    """整件移除：刪除滿 365 天的，與結束超過保留期限的（0＝不自動刪除）。號碼紀錄留著，才不會重用。"""
    if not db_path().exists():
        return 0
    now, c = now or time.time(), store.conn()
    ids = [r[0] for r in c.execute("SELECT id FROM odout_cases WHERE deleted_at IS NOT NULL AND deleted_at<?",
                                   (now - KEEP_DELETED_DAYS * DAY,))]
    for i in ids:
        store.delete_case(i)
    return len(ids) + engine.purge_expired(policy.retention_days(), "doc_outbox_purge", "doc-outbox", now)
