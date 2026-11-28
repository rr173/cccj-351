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
    created_at       TEXT NOT NULL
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
    submitted_at     TEXT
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
"""


def db_path() -> str:
    return os.environ.get("FRACTION_LAB_DB", DEFAULT_DB_PATH)


def get_conn() -> sqlite3.Connection:
    path = db_path()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)
    conn.commit()
