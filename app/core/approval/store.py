"""簽核的存取：流程範本、案件、版本、核准票、事件，以及案件檔案的目錄。

每個工具一個 `ApprovalStore`：自己的 SQLite 檔、自己的資料表前綴（`<前綴>_flows`、`_cases`、
`_case_versions`、`_votes`、`_events`）。這一層只管存取，規則在 `engine`。

* 狀態轉換一律 `UPDATE … WHERE id=? AND rev=?`（樂觀鎖）：兩個人同時按，只有一個成功。
* `v<已送出版本+1>` 是「編輯中」那一份，送出時才變成正式版本。
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from .. import db

log = logging.getLogger(__name__)

CASE_ID_RE = re.compile(r"^[0-9a-f]{32}\Z")
_NAME = re.compile(r"^[a-z][a-z0-9_]*$")


def dumps(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def loads(s: Optional[str], default: Any) -> Any:
    try:
        return json.loads(s) if s else default
    except ValueError:
        return default


class ApprovalStore:
    """`flow_json`／`case_json`／`version_json`：該表裡存 JSON 的額外欄位與預設值；
    `version_cols`：版本表的一般額外欄位。欄位本身由 `migrations` 建立。"""

    def __init__(self, *, prefix: str, db_path: Callable[[], Path], cases_root: Callable[[], Path],
                 number_prefix: str, migrations: list, case_fields: tuple = ("subject",),
                 flow_json: Optional[dict] = None, case_json: Optional[dict] = None,
                 case_cols: tuple = (), version_cols: tuple = (), version_json: Optional[dict] = None):
        cols = (*case_fields, *(flow_json or {}), *(case_json or {}), *case_cols, *version_cols, *(version_json or {}))
        for n in (prefix, *cols):                     # 這些會組進 SQL：只收程式裡寫死的識別字
            if not _NAME.match(n):
                raise ValueError(f"bad identifier: {n}")
        self.prefix, self.number_prefix, self.migrations = prefix, number_prefix, migrations
        self.db_path, self.cases_root = db_path, cases_root
        self.case_fields, self.case_cols = tuple(case_fields), tuple(case_cols)
        self.flow_json, self.case_json = dict(flow_json or {}), dict(case_json or {})
        self.version_cols, self.version_json = tuple(version_cols), dict(version_json or {})
        self._inited: set[str] = set()
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ 連線

    def conn(self) -> sqlite3.Connection:
        p = self.db_path()
        key = str(p)
        if key not in self._inited:
            with self._lock:
                if key not in self._inited:
                    p.parent.mkdir(parents=True, exist_ok=True)
                    db.migrate(p, self.migrations)
                    self._inited.add(key)
        return db.get_conn(p)

    # ------------------------------------------------------------------ 流程範本

    def _flow_row(self, r: sqlite3.Row) -> dict:
        out = {"id": r["id"], "name": r["name"], "description": r["description"], "enabled": bool(r["enabled"]),
               "version": r["version"], "applicants": loads(r["applicants"], []), "stages": loads(r["stages"], []),
               "created_at": r["created_at"], "updated_at": r["updated_at"]}
        for k, default in self.flow_json.items():
            out[k] = loads(r[k], default) or type(default)()
        return out

    def list_flows(self) -> list[dict]:
        return [self._flow_row(r) for r in
                self.conn().execute(f"SELECT * FROM {self.prefix}_flows ORDER BY name, id").fetchall()]

    def get_flow(self, flow_id: int) -> Optional[dict]:
        r = self.conn().execute(f"SELECT * FROM {self.prefix}_flows WHERE id=?", (int(flow_id),)).fetchone()
        return self._flow_row(r) if r else None

    def save_flow(self, flow_id: Optional[int], data: dict) -> dict:
        """新增或修改（修改＝版本 +1；進行中的案件用自己凍結的那份，不受影響）。`data` 要先檢查過。"""
        c = self.conn()
        now = time.time()
        vals = {"name": data["name"], "description": data["description"], "enabled": 1 if data["enabled"] else 0,
                "applicants": dumps(data["applicants"]), "stages": dumps(data["stages"]),
                **{k: dumps(data.get(k) or type(d)()) for k, d in self.flow_json.items()}, "updated_at": now}
        with db.tx(c):
            if flow_id is None:
                vals.update(version=1, created_at=now)
                cur = c.execute(f"INSERT INTO {self.prefix}_flows({', '.join(vals)}) "
                                f"VALUES ({','.join('?' * len(vals))})", tuple(vals.values()))
                flow_id = cur.lastrowid
            else:
                cur = c.execute(f"UPDATE {self.prefix}_flows SET {', '.join(f'{k}=?' for k in vals)}, "
                                "version=version+1 WHERE id=?", (*vals.values(), int(flow_id)))
                if cur.rowcount == 0:
                    raise LookupError("flow not found")
        return self.get_flow(int(flow_id))

    def delete_flow(self, flow_id: int) -> bool:
        """刪除範本。已經用過的案件保留自己凍結的那份與名稱，`flow_id` 不清（只是查不到範本）。"""
        c = self.conn()
        with db.tx(c):
            return c.execute(f"DELETE FROM {self.prefix}_flows WHERE id=?", (int(flow_id),)).rowcount > 0

    # ------------------------------------------------------------------ 案件

    def _case_row(self, r: sqlite3.Row) -> dict:
        d = {k: r[k] for k in r.keys()}
        for k, default in self.case_json.items():
            d[k] = loads(d.get(k), default)
        return d

    def _next_number(self, c: sqlite3.Connection, now: float) -> str:
        head = f"{self.number_prefix}-{time.strftime('%Y%m%d', time.localtime(now))}"
        # 從最大的往下接，不可以數有幾件：刪過草稿之後會算出已經用掉的號碼
        r = c.execute(f"SELECT number FROM {self.prefix}_cases WHERE number LIKE ? ORDER BY LENGTH(number) DESC, number DESC"
                      " LIMIT 1", (f"{head}-%",)).fetchone()
        return f"{head}-{(int(r[0].rsplit('-', 1)[1]) if r else 0) + 1:04d}"

    def create_case(self, applicant_id: int, applicant_label: str, flow: dict, **cols) -> dict:
        """`cols`：工具自己的欄位，跟案件一起寫進去（不會留下只有案號、沒有內容的案件）。"""
        for k in cols:
            if k not in {*self.case_fields, *self.case_cols, *self.case_json}:
                raise KeyError(k)
        vals = [dumps(v) if k in self.case_json else v for k, v in cols.items()]
        c = self.conn()
        now = time.time()
        cid = uuid.uuid4().hex
        with db.tx(c):
            number = self._next_number(c, now)
            c.execute(
                f"INSERT INTO {self.prefix}_cases(id, number, applicant_id, applicant_label, flow_id, flow_name, state, "
                f"stage_idx, version, rev, created_at, updated_at{''.join(f', {k}' for k in cols)}) "
                f"VALUES (?,?,?,?,?,?,?,?,?,?,?,?{',?' * len(cols)})",
                (cid, number, int(applicant_id), applicant_label, flow["id"], flow["name"], "draft", 0, 0, 1, now, now, *vals))
        return self.get_case(cid)

    def get_case(self, case_id: str) -> Optional[dict]:
        if not isinstance(case_id, str) or not CASE_ID_RE.match(case_id):
            return None
        r = self.conn().execute(f"SELECT * FROM {self.prefix}_cases WHERE id=?", (case_id,)).fetchone()
        return self._case_row(r) if r else None

    def update_case(self, case_id: str, rev: int, **cols) -> Optional[dict]:
        """改欄位＋ rev +1；`rev` 對不上（別人剛改過）回 None。"""
        allowed = {*self.case_fields, *self.case_cols, *self.case_json, "flow_id", "flow_name", "state", "stage_idx",
                   "version", "submitted_at", "closed_at"}
        sets, args = [], []
        for k, v in cols.items():
            if k not in allowed:
                raise KeyError(k)
            sets.append(f"{k}=?")
            args.append(dumps(v) if k in self.case_json else v)
        sets += ["rev=rev+1", "updated_at=?"]
        args += [time.time(), case_id, int(rev)]
        c = self.conn()
        with db.tx(c):
            n = c.execute(f"UPDATE {self.prefix}_cases SET {', '.join(sets)} WHERE id=? AND rev=?", args).rowcount
        return self.get_case(case_id) if n else None

    def list_cases(self, where: str = "1=1", args: tuple = (), limit: int = 200) -> list[dict]:
        """`where` 只能是程式裡寫死的條件，值一律走 `args`。"""
        rows = self.conn().execute(f"SELECT * FROM {self.prefix}_cases WHERE {where} ORDER BY updated_at DESC LIMIT ?",
                                   (*args, int(limit))).fetchall()
        return [self._case_row(r) for r in rows]

    def delete_case(self, case_id: str, rev: Optional[int] = None) -> bool:
        """整件刪除，回有沒有刪。`rev`：排程清理用，讀到之後又被改過的不刪。"""
        c = self.conn()
        with db.tx(c):
            n = c.execute(f"DELETE FROM {self.prefix}_cases WHERE id=? AND (? IS NULL OR rev=?)", (case_id, rev, rev)).rowcount
        if n:
            self._remove_files(case_id)
        return bool(n)

    def _remove_files(self, case_id: str) -> None:
        d = self.case_dir(case_id)
        shutil.rmtree(d, ignore_errors=True)
        if d.exists():                                  # Windows 上有人正在下載時刪不掉：記下來，下次清理再刪
            log.warning("案件 %s 的檔案還刪不掉，下次清理再試", case_id)
            with self._leftovers().open("a", encoding="ascii") as f:
                f.write(case_id + "\n")

    def _leftovers(self) -> Path:
        return self.cases_root() / ".leftovers"

    def retry_leftovers(self) -> None:
        """上次沒刪掉的檔案再刪一次。只處理自己記下來、而且資料庫裡真的已經沒有的案件。"""
        p = self._leftovers()
        if not p.exists():
            return
        ids = {x for x in p.read_text(encoding="ascii", errors="ignore").split() if CASE_ID_RE.match(x)}
        p.unlink(missing_ok=True)
        for i in ids:
            if self.get_case(i) is None and self.case_dir(i).exists():
                self._remove_files(i)

    # ------------------------------------------------------------------ 版本、票、事件

    def _version_row(self, r: sqlite3.Row) -> dict:
        out = {"version": r["version"], "flow_version": r["flow_version"], "stages": loads(r["stages"], []),
               "fields": loads(r["fields"], {}), "created_at": r["created_at"]}
        out.update({k: r[k] for k in self.version_cols})
        out.update({k: loads(r[k], d) or type(d)() for k, d in self.version_json.items()})
        return out

    def add_version(self, c: sqlite3.Connection, case_id: str, v: dict) -> None:
        """在呼叫端的交易裡寫入（跟狀態轉換一起成功或一起失敗）。"""
        vals = {"case_id": case_id, "version": v["version"], "flow_version": v["flow_version"],
                "stages": dumps(v["stages"]), "fields": dumps(v["fields"]), "created_at": time.time(),
                **{k: v[k] for k in self.version_cols},
                **{k: dumps(v.get(k) or type(d)()) for k, d in self.version_json.items()}}
        c.execute(f"INSERT INTO {self.prefix}_case_versions({', '.join(vals)}) VALUES ({','.join('?' * len(vals))})",
                  tuple(vals.values()))

    def get_version(self, case_id: str, version: int) -> Optional[dict]:
        r = self.conn().execute(f"SELECT * FROM {self.prefix}_case_versions WHERE case_id=? AND version=?",
                                (case_id, int(version))).fetchone()
        return self._version_row(r) if r else None

    def votes(self, case_id: str, version: int, stage_idx: Optional[int] = None) -> list[dict]:
        q = f"SELECT * FROM {self.prefix}_votes WHERE case_id=? AND version=?"
        args: list[Any] = [case_id, int(version)]
        if stage_idx is not None:
            q += " AND stage_idx=?"
            args.append(int(stage_idx))
        return [dict(r) for r in self.conn().execute(q + " ORDER BY ts", args).fetchall()]

    def add_event(self, c: sqlite3.Connection, case_id: str, action: str, *, actor_id: Optional[int], actor_label: str,
                  version: int, stage_idx: Optional[int] = None, comment: str = "",
                  detail: Optional[dict] = None) -> None:
        c.execute(
            f"INSERT INTO {self.prefix}_events(case_id, ts, actor_id, actor_label, action, version, stage_idx, comment, "
            "detail) VALUES (?,?,?,?,?,?,?,?,?)",
            (case_id, time.time(), actor_id, actor_label, action, int(version), stage_idx, comment,
             dumps(detail or {})))

    def events(self, case_id: str) -> list[dict]:
        out = []
        for r in self.conn().execute(f"SELECT * FROM {self.prefix}_events WHERE case_id=? ORDER BY ts, id",
                                     (case_id,)).fetchall():
            d = dict(r)
            d["detail"] = loads(r["detail"], {})
            out.append(d)
        return out

    def participant_case_ids(self, user_id: int) -> set[str]:
        """這個人投過票或做過動作的案件（「我已處理」）。"""
        c = self.conn()
        a = {r[0] for r in c.execute(f"SELECT DISTINCT case_id FROM {self.prefix}_votes WHERE user_id=?",
                                     (int(user_id),))}
        b = {r[0] for r in c.execute(f"SELECT DISTINCT case_id FROM {self.prefix}_events WHERE actor_id=? AND action IN "
                                     "('approve','return','reject')", (int(user_id),))}
        return a | b

    # ------------------------------------------------------------------ 檔案

    def case_dir(self, case_id: str) -> Path:
        if not CASE_ID_RE.match(case_id or ""):
            raise ValueError("bad case id")
        return self.cases_root() / case_id

    def version_dir(self, case_id: str, version: int) -> Path:
        return self.case_dir(case_id) / f"v{int(version)}"


def base_schema(prefix: str, extra: str = "") -> Callable[[sqlite3.Connection], None]:
    """新工具的第一個 migration：五張共用的表。`extra` 是案件表的額外欄位（每行一個，逗號結尾）。
    用印申請的表早就存在、欄位不同，用自己的。"""
    if not _NAME.match(prefix):
        raise ValueError("bad prefix")

    def run(conn: sqlite3.Connection) -> None:
        conn.executescript(f"""
            CREATE TABLE IF NOT EXISTS {prefix}_flows (
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1, version INTEGER NOT NULL DEFAULT 1,
                applicants TEXT NOT NULL DEFAULT '[]', stages TEXT NOT NULL DEFAULT '[]',
                created_at REAL NOT NULL, updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS {prefix}_cases (
                id TEXT PRIMARY KEY, number TEXT NOT NULL UNIQUE,
                applicant_id INTEGER NOT NULL, applicant_label TEXT NOT NULL DEFAULT '',
                flow_id INTEGER, flow_name TEXT NOT NULL DEFAULT '', subject TEXT NOT NULL DEFAULT '',
                {extra}
                state TEXT NOT NULL, stage_idx INTEGER NOT NULL DEFAULT 0, version INTEGER NOT NULL DEFAULT 0,
                rev INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL, updated_at REAL NOT NULL,
                submitted_at REAL, closed_at REAL
            );
            CREATE INDEX IF NOT EXISTS idx_{prefix}_cases_applicant ON {prefix}_cases(applicant_id, updated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_{prefix}_cases_state ON {prefix}_cases(state, updated_at DESC);
            CREATE TABLE IF NOT EXISTS {prefix}_case_versions (
                case_id TEXT NOT NULL REFERENCES {prefix}_cases(id) ON DELETE CASCADE,
                version INTEGER NOT NULL, flow_version INTEGER NOT NULL, stages TEXT NOT NULL,
                fields TEXT NOT NULL, content TEXT NOT NULL DEFAULT '{{}}', created_at REAL NOT NULL,
                PRIMARY KEY (case_id, version)
            );
            CREATE TABLE IF NOT EXISTS {prefix}_votes (
                case_id TEXT NOT NULL REFERENCES {prefix}_cases(id) ON DELETE CASCADE,
                version INTEGER NOT NULL, stage_idx INTEGER NOT NULL, user_id INTEGER NOT NULL,
                user_label TEXT NOT NULL DEFAULT '', decision TEXT NOT NULL, comment TEXT NOT NULL DEFAULT '',
                ts REAL NOT NULL, PRIMARY KEY (case_id, version, stage_idx, user_id)
            );
            CREATE TABLE IF NOT EXISTS {prefix}_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                case_id TEXT NOT NULL REFERENCES {prefix}_cases(id) ON DELETE CASCADE,
                ts REAL NOT NULL, actor_id INTEGER, actor_label TEXT NOT NULL DEFAULT '', action TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 0, stage_idx INTEGER, comment TEXT NOT NULL DEFAULT '',
                detail TEXT NOT NULL DEFAULT '{{}}'
            );
            CREATE INDEX IF NOT EXISTS idx_{prefix}_events_case ON {prefix}_events(case_id, ts);
        """)
    return run
