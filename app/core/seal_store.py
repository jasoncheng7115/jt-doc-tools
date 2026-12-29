"""用印申請：流程範本、案件、版本、核准票、事件（`data/seal_requests.sqlite`）與案件檔案。

規格 `docs-share/seal-approval/jtdt-seal-approval-spec-v1.md`。這一層只管存取，規則在 `seal_flow`；
讀寫本身在簽核共用核心（`approval.store`），這裡只定義用印申請的資料表與欄位。

* 案件檔案放 `<資料目錄>/seal_cases/<case_id>/v<版本>/`（不放暫存區、不放工作區）。
  `v<已送出版本+1>` 是「編輯中」那一份：草稿、補件時改的都是它，送出時才變成正式版本。
* 每次送出都是新版本，當下的流程關卡、候選人、文件雜湊、印章圖雜湊一起凍結在 `case_versions`。
* 狀態轉換一律 `UPDATE … WHERE id=? AND rev=?`（樂觀鎖）：兩個人同時按，只有一個成功。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from .approval import CASE_ID_RE, ApprovalStore  # noqa: F401 — CASE_ID_RE 給其他模組用
from .approval.store import dumps as _j


def db_path() -> Path:
    from ..config import settings
    return settings.data_dir / "seal_requests.sqlite"


def cases_root() -> Path:
    from ..config import settings
    return settings.data_dir / "seal_cases"


def _m1_initial(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS seal_flows (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            name          TEXT NOT NULL,
            description   TEXT NOT NULL DEFAULT '',
            enabled       INTEGER NOT NULL DEFAULT 1,
            version       INTEGER NOT NULL DEFAULT 1,
            applicants    TEXT NOT NULL DEFAULT '[]',
            assets        TEXT NOT NULL DEFAULT '[]',
            stages        TEXT NOT NULL DEFAULT '[]',
            created_at    REAL NOT NULL,
            updated_at    REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS seal_cases (
            id              TEXT PRIMARY KEY,
            number          TEXT NOT NULL UNIQUE,
            applicant_id    INTEGER NOT NULL,
            applicant_label TEXT NOT NULL DEFAULT '',
            flow_id         INTEGER,
            flow_name       TEXT NOT NULL DEFAULT '',
            subject         TEXT NOT NULL DEFAULT '',
            purpose         TEXT NOT NULL DEFAULT '',
            recipient       TEXT NOT NULL DEFAULT '',
            doc_type        TEXT NOT NULL DEFAULT '',
            due_date        TEXT NOT NULL DEFAULT '',
            note            TEXT NOT NULL DEFAULT '',
            assets          TEXT NOT NULL DEFAULT '[]',
            placements      TEXT NOT NULL DEFAULT '[]',
            state           TEXT NOT NULL,
            stage_idx       INTEGER NOT NULL DEFAULT 0,
            version         INTEGER NOT NULL DEFAULT 0,
            rev             INTEGER NOT NULL DEFAULT 1,
            created_at      REAL NOT NULL,
            updated_at      REAL NOT NULL,
            submitted_at    REAL,
            closed_at       REAL
        );
        CREATE INDEX IF NOT EXISTS idx_seal_cases_applicant ON seal_cases(applicant_id, updated_at DESC);
        CREATE INDEX IF NOT EXISTS idx_seal_cases_state ON seal_cases(state, updated_at DESC);
        CREATE TABLE IF NOT EXISTS seal_case_versions (
            case_id       TEXT NOT NULL REFERENCES seal_cases(id) ON DELETE CASCADE,
            version       INTEGER NOT NULL,
            flow_version  INTEGER NOT NULL,
            doc_name      TEXT NOT NULL,
            doc_sha256    TEXT NOT NULL,
            doc_pages     INTEGER NOT NULL,
            assets        TEXT NOT NULL,
            placements    TEXT NOT NULL,
            stages        TEXT NOT NULL,
            attachments   TEXT NOT NULL,
            fields        TEXT NOT NULL,
            created_at    REAL NOT NULL,
            PRIMARY KEY (case_id, version)
        );
        CREATE TABLE IF NOT EXISTS seal_votes (
            case_id     TEXT NOT NULL REFERENCES seal_cases(id) ON DELETE CASCADE,
            version     INTEGER NOT NULL,
            stage_idx   INTEGER NOT NULL,
            user_id     INTEGER NOT NULL,
            user_label  TEXT NOT NULL DEFAULT '',
            decision    TEXT NOT NULL,
            comment     TEXT NOT NULL DEFAULT '',
            ts          REAL NOT NULL,
            PRIMARY KEY (case_id, version, stage_idx, user_id)
        );
        CREATE TABLE IF NOT EXISTS seal_events (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            case_id     TEXT NOT NULL REFERENCES seal_cases(id) ON DELETE CASCADE,
            ts          REAL NOT NULL,
            actor_id    INTEGER,
            actor_label TEXT NOT NULL DEFAULT '',
            action      TEXT NOT NULL,
            version     INTEGER NOT NULL DEFAULT 0,
            stage_idx   INTEGER,
            comment     TEXT NOT NULL DEFAULT '',
            detail      TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_seal_events_case ON seal_events(case_id, ts);
    """)


def _m2_stamping(conn: sqlite3.Connection) -> None:
    """第 3 版：保管人用印、成果、作廢、取件紀錄。"""
    for ddl in (
        "ALTER TABLE seal_cases ADD COLUMN final_placements TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE seal_cases ADD COLUMN stamp_exec TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE seal_cases ADD COLUMN stamp_started_at REAL",
        "ALTER TABLE seal_cases ADD COLUMN stamp_error TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE seal_cases ADD COLUMN stamped_by INTEGER",
        "ALTER TABLE seal_cases ADD COLUMN stamped_by_label TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE seal_cases ADD COLUMN stamped_sha256 TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE seal_cases ADD COLUMN done_at REAL",
        "ALTER TABLE seal_cases ADD COLUMN first_download_at REAL",
        "ALTER TABLE seal_cases ADD COLUMN void_reason TEXT NOT NULL DEFAULT ''",
    ):
        conn.execute(ddl)


def _m3_watermark(conn: sqlite3.Connection) -> None:
    """流程可以設定用印時附加浮水印；送出時凍結到版本裡（之後改流程不影響已送出的案件）。"""
    conn.execute("ALTER TABLE seal_flows ADD COLUMN watermark TEXT NOT NULL DEFAULT '{}'")
    conn.execute("ALTER TABLE seal_case_versions ADD COLUMN watermark TEXT NOT NULL DEFAULT '{}'")


def _m4_documents(conn: sqlite3.Connection) -> None:
    """一件申請可以有多份用印文件（分開蓋、分開下載）。舊版本這一欄是 `[]`，讀的時候用
    doc_name / doc_sha256 / doc_pages 補成一份（編號 `main`）。"""
    conn.execute("ALTER TABLE seal_case_versions ADD COLUMN documents TEXT NOT NULL DEFAULT '[]'")


_MIGRATIONS = [_m1_initial, _m2_stamping, _m3_watermark, _m4_documents]

CASE_FIELDS = ("subject", "purpose", "recipient", "doc_type", "due_date", "note")

STORE = ApprovalStore(
    prefix="seal", db_path=lambda: db_path(), cases_root=lambda: cases_root(), number_prefix="SR",
    migrations=_MIGRATIONS, case_fields=CASE_FIELDS,
    flow_json={"assets": [], "watermark": {}},
    case_json={"assets": [], "placements": [], "final_placements": []},
    case_cols=("stamp_exec", "stamp_started_at", "stamp_error", "stamped_by", "stamped_by_label", "stamped_sha256",
               "done_at", "first_download_at", "void_reason"),
    version_cols=("doc_name", "doc_sha256", "doc_pages"),
    version_json={"assets": [], "placements": [], "attachments": [], "watermark": {}, "documents": []})

conn = STORE.conn
list_flows, get_flow = STORE.list_flows, STORE.get_flow
save_flow, delete_flow = STORE.save_flow, STORE.delete_flow
create_case, get_case, update_case = STORE.create_case, STORE.get_case, STORE.update_case
list_cases, delete_case = STORE.list_cases, STORE.delete_case
add_version, get_version, votes = STORE.add_version, STORE.get_version, STORE.votes
add_event, events, participant_case_ids = STORE.add_event, STORE.events, STORE.participant_case_ids
case_dir, version_dir = STORE.case_dir, STORE.version_dir
