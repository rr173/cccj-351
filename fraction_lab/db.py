"""SQLite 连接与表结构。"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

DEFAULT_DB_PATH = str(Path(__file__).resolve().parent.parent / "data" / "fraction_lab.db")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS worksheet (
    id          TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    schema_json TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS attempt (
    id               TEXT PRIMARY KEY,
    worksheet_id     TEXT NOT NULL REFERENCES worksheet(id),
    student          TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'in_progress',
    root_method_id   TEXT,
    created_at       TEXT NOT NULL,
    -- 正式小测答卷的尝试与普通练习彼此独立：formal=1 的尝试不出现在
    -- 普通练习列表里，也不能通过普通练习接口修改。
    formal           INTEGER NOT NULL DEFAULT 0,
    paper_id         TEXT
);

CREATE TABLE IF NOT EXISTS method (
    id               TEXT PRIMARY KEY,
    attempt_id       TEXT NOT NULL REFERENCES attempt(id),
    worksheet_id     TEXT NOT NULL REFERENCES worksheet(id),
    parent_method_id TEXT REFERENCES method(id),
    branch_blank_id  TEXT,
    name             TEXT NOT NULL,
    is_draft         INTEGER NOT NULL DEFAULT 0,
    status           TEXT NOT NULL DEFAULT 'open',
    revision         INTEGER NOT NULL DEFAULT 1,
    created_at       TEXT NOT NULL,
    submitted_at     TEXT,
    formal           INTEGER NOT NULL DEFAULT 0,
    paper_id         TEXT
);

CREATE TABLE IF NOT EXISTS entry (
    id                      TEXT PRIMARY KEY,
    method_id               TEXT NOT NULL REFERENCES method(id),
    blank_id                TEXT NOT NULL,
    value                   TEXT,
    state                   TEXT NOT NULL DEFAULT 'empty',
    confirmed_template_id   TEXT,
    confirmed_at            TEXT,
    updated_at              TEXT NOT NULL,
    UNIQUE(method_id, blank_id)
);

CREATE TABLE IF NOT EXISTS event (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    method_id   TEXT NOT NULL,
    attempt_id  TEXT NOT NULL,
    kind        TEXT NOT NULL,
    blank_id    TEXT,
    detail_json TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS submission (
    id            TEXT PRIMARY KEY,
    method_id     TEXT NOT NULL,
    attempt_id    TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_entry_method ON entry(method_id);
CREATE INDEX IF NOT EXISTS idx_event_method ON event(method_id);
CREATE INDEX IF NOT EXISTS idx_method_attempt ON method(attempt_id);

-- -------------------------------------------------------------------------- --
-- 同伴互评
-- -------------------------------------------------------------------------- --
CREATE TABLE IF NOT EXISTS review_round (
    id            TEXT PRIMARY KEY,
    worksheet_id  TEXT NOT NULL REFERENCES worksheet(id),
    status        TEXT NOT NULL DEFAULT 'open',   -- open | published
    created_at    TEXT NOT NULL,
    published_at  TEXT
);

CREATE TABLE IF NOT EXISTS review_paper (
    id          TEXT PRIMARY KEY,
    round_id    TEXT NOT NULL REFERENCES review_round(id),
    method_id   TEXT NOT NULL,
    author      TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    UNIQUE(round_id, method_id),
    UNIQUE(round_id, author)
);

CREATE TABLE IF NOT EXISTS review_quota (
    round_id TEXT NOT NULL REFERENCES review_round(id),
    student  TEXT NOT NULL,
    quota    INTEGER NOT NULL CHECK (quota >= 0),
    PRIMARY KEY (round_id, student)
);

CREATE TABLE IF NOT EXISTS review_avoidance (
    round_id TEXT NOT NULL REFERENCES review_round(id),
    student  TEXT NOT NULL,
    author   TEXT NOT NULL,
    PRIMARY KEY (round_id, student, author)
);

CREATE TABLE IF NOT EXISTS review_assignment (
    id            TEXT PRIMARY KEY,
    round_id      TEXT NOT NULL REFERENCES review_round(id),
    paper_id      TEXT NOT NULL REFERENCES review_paper(id),
    reviewer      TEXT NOT NULL,
    state         TEXT NOT NULL DEFAULT 'open',  -- open | claimed | submitted | cancelled
    cancel_reason TEXT,
    created_at    TEXT NOT NULL,
    claimed_at    TEXT,
    cancelled_at  TEXT
);

CREATE TABLE IF NOT EXISTS review_comment (
    id            TEXT PRIMARY KEY,
    assignment_id TEXT NOT NULL REFERENCES review_assignment(id),
    round_id      TEXT NOT NULL REFERENCES review_round(id),
    paper_id      TEXT NOT NULL REFERENCES review_paper(id),
    reviewer      TEXT NOT NULL,
    content       TEXT NOT NULL,
    client_token  TEXT,
    created_at    TEXT NOT NULL,
    UNIQUE(assignment_id)
);

CREATE INDEX IF NOT EXISTS idx_review_paper_round ON review_paper(round_id);
CREATE INDEX IF NOT EXISTS idx_review_assignment_round ON review_assignment(round_id);
CREATE INDEX IF NOT EXISTS idx_review_assignment_reviewer ON review_assignment(round_id, reviewer);
CREATE INDEX IF NOT EXISTS idx_review_comment_round ON review_comment(round_id, paper_id);

-- -------------------------------------------------------------------------- --
-- 正式小测（限时答卷）
--
-- 正式答卷与普通练习各自独立：试卷拥有自己的 attempt/method（formal=1），
-- 但普通练习接口拒绝操作 formal 方法，互评建轮也拒绝正式方法。
-- 计时全部用库里持久化的墙钟时刻计算，服务重启不丢，也不依赖内存计时器。
-- -------------------------------------------------------------------------- --
CREATE TABLE IF NOT EXISTS formal_quiz (
    id               TEXT PRIMARY KEY,
    worksheet_id     TEXT NOT NULL REFERENCES worksheet(id),
    title            TEXT NOT NULL,
    entry_start      TEXT NOT NULL,
    entry_end        TEXT NOT NULL,
    duration_seconds REAL NOT NULL CHECK (duration_seconds > 0),
    client_token     TEXT,
    created_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS formal_roster (
    quiz_id   TEXT NOT NULL REFERENCES formal_quiz(id),
    student   TEXT NOT NULL,
    position  INTEGER NOT NULL,
    PRIMARY KEY (quiz_id, student)
);

CREATE TABLE IF NOT EXISTS formal_paper (
    id             TEXT PRIMARY KEY,
    quiz_id        TEXT NOT NULL REFERENCES formal_quiz(id),
    student        TEXT NOT NULL,
    attempt_id     TEXT NOT NULL,
    method_id      TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'in_progress',  -- in_progress | submitted | expired
    first_entry_at TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    collected_at   TEXT,
    collect_reason TEXT,   -- submitted | timeout
    UNIQUE(quiz_id, student)
);

CREATE TABLE IF NOT EXISTS formal_pause (
    id           TEXT PRIMARY KEY,
    quiz_id      TEXT NOT NULL REFERENCES formal_quiz(id),
    student      TEXT,                 -- NULL 表示全班停表
    scope        TEXT NOT NULL,        -- class | student
    client_token TEXT,
    started_at   TEXT NOT NULL,
    resolved_at  TEXT,
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS formal_submission (
    id            TEXT PRIMARY KEY,
    paper_id      TEXT NOT NULL UNIQUE REFERENCES formal_paper(id),
    quiz_id       TEXT NOT NULL REFERENCES formal_quiz(id),
    student       TEXT NOT NULL,
    method_id     TEXT NOT NULL,
    reason        TEXT NOT NULL,
    collected_at  TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_formal_roster_quiz ON formal_roster(quiz_id, position);
CREATE INDEX IF NOT EXISTS idx_formal_paper_quiz ON formal_paper(quiz_id);
CREATE INDEX IF NOT EXISTS idx_formal_pause_quiz ON formal_pause(quiz_id, student);
CREATE INDEX IF NOT EXISTS idx_formal_submission_quiz ON formal_submission(quiz_id);

-- -------------------------------------------------------------------------- --
-- 正式小测成绩：评分细则、成绩版本、申诉与幂等键
--
-- 评分只读收卷冻结快照（formal_submission），不改写任何收卷证据。
-- 首次发布产生细则 v1 与成绩版本 1；勘误产生新细则版本与成绩版本；
-- 申诉批准只产生新成绩版本（细则版本不变），因此申诉裁决不会使
-- 以现行细则为基础的勘误过期。
-- -------------------------------------------------------------------------- --
CREATE TABLE IF NOT EXISTS formal_rubric (
    id           TEXT PRIMARY KEY,
    quiz_id      TEXT NOT NULL REFERENCES formal_quiz(id),
    version      INTEGER NOT NULL,
    kind         TEXT NOT NULL,              -- initial | errata
    max_json     TEXT NOT NULL,              -- {空: 整数满分}（首版后固定）
    rules_json   TEXT NOT NULL,              -- {空: {卡片: 分数}}
    base_version INTEGER,                    -- 勘误基于的细则版本；首版为 NULL
    created_at   TEXT NOT NULL,
    UNIQUE(quiz_id, version)
);

CREATE TABLE IF NOT EXISTS formal_grade_version (
    id             TEXT PRIMARY KEY,
    quiz_id        TEXT NOT NULL REFERENCES formal_quiz(id),
    version        INTEGER NOT NULL,
    cause          TEXT NOT NULL,            -- initial | errata | appeal
    rubric_version INTEGER NOT NULL,
    ref_id         TEXT,                     -- 触发源：细则 id 或申诉 id
    created_at     TEXT NOT NULL,
    UNIQUE(quiz_id, version)
);

CREATE TABLE IF NOT EXISTS formal_grade_report (
    id         TEXT PRIMARY KEY,
    version_id TEXT NOT NULL REFERENCES formal_grade_version(id),
    quiz_id    TEXT NOT NULL,
    student    TEXT NOT NULL,
    status     TEXT NOT NULL,                -- graded | absent（缺考无分数）
    total      INTEGER,
    items_json TEXT NOT NULL,                -- [{空, 卷面, 状态, 得分, 满分, 来源}]
    created_at TEXT NOT NULL,
    UNIQUE(version_id, student)
);

CREATE TABLE IF NOT EXISTS formal_appeal (
    id             TEXT PRIMARY KEY,
    quiz_id        TEXT NOT NULL REFERENCES formal_quiz(id),
    student        TEXT NOT NULL,
    blank_id       TEXT NOT NULL,
    report_version INTEGER NOT NULL,         -- 学生提交时所见成绩单版本
    reason         TEXT NOT NULL,
    state          TEXT NOT NULL DEFAULT 'pending',
                   -- pending | approved | rejected | needs_resubmit（勘误改分后需重提）
    ruling_score   INTEGER,
    ruling_reason  TEXT,
    ruled_at       TEXT,
    created_at     TEXT NOT NULL
);

-- 发布/勘误/申诉/裁决的幂等键：同一调用者在同一小测内重送同标识同内容
-- 返回原操作结果，异内容拒绝。
CREATE TABLE IF NOT EXISTS formal_idempotency (
    quiz_id      TEXT NOT NULL,
    caller       TEXT NOT NULL,              -- 'teacher' 或学生标识
    client_token TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    result_json  TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    PRIMARY KEY (quiz_id, caller, client_token)
);

CREATE INDEX IF NOT EXISTS idx_formal_rubric_quiz ON formal_rubric(quiz_id, version);
CREATE INDEX IF NOT EXISTS idx_formal_grade_version_quiz ON formal_grade_version(quiz_id, version);
CREATE INDEX IF NOT EXISTS idx_formal_grade_report_quiz ON formal_grade_report(quiz_id, student);
CREATE INDEX IF NOT EXISTS idx_formal_appeal_quiz ON formal_appeal(quiz_id, student);
CREATE INDEX IF NOT EXISTS idx_formal_appeal_state ON formal_appeal(quiz_id, state);
"""


def db_path() -> str:
    return os.environ.get("FRACTION_LAB_DB", DEFAULT_DB_PATH)


def get_conn() -> sqlite3.Connection:
    path = db_path()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    # check_same_thread=False：FastAPI 的同步路由/依赖可能在线程池的不同
    # 线程上执行，连接只在单个请求内顺序使用；写操作靠 BEGIN IMMEDIATE
    # 与 busy_timeout 在数据库层串行化。
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    # 旧库可能没有正式小测新增的列；先补列再执行完整建表脚本。
    _migrate_legacy_columns(conn)
    conn.executescript(SCHEMA_SQL)
    conn.commit()


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {r["name"] for r in rows}


def _migrate_legacy_columns(conn: sqlite3.Connection) -> None:
    """给正式小测之前建立的库补上 formal 相关列（幂等）。"""
    tables = {
        r["name"]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    if "attempt" in tables:
        cols = _table_columns(conn, "attempt")
        if "formal" not in cols:
            conn.execute(
                "ALTER TABLE attempt ADD COLUMN formal INTEGER NOT NULL DEFAULT 0"
            )
        if "paper_id" not in cols:
            conn.execute("ALTER TABLE attempt ADD COLUMN paper_id TEXT")
    if "method" in tables:
        cols = _table_columns(conn, "method")
        if "formal" not in cols:
            conn.execute(
                "ALTER TABLE method ADD COLUMN formal INTEGER NOT NULL DEFAULT 0"
            )
        if "paper_id" not in cols:
            conn.execute("ALTER TABLE method ADD COLUMN paper_id TEXT")
    conn.commit()
