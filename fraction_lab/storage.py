"""存储与事务服务：所有状态变更在此串行化并落库。"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

from . import engine
from .schemas import ApiError

STATE_ORDER = {"empty": 0, "filled": 1, "review": 2, "confirmed": 3}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


# --------------------------------------------------------------------------- #
# 序列化辅助
# --------------------------------------------------------------------------- #
def _load_schema(conn: sqlite3.Connection, worksheet_id: str) -> engine.Schema:
    row = conn.execute(
        "SELECT schema_json, title FROM worksheet WHERE id = ?", (worksheet_id,)
    ).fetchone()
    if row is None:
        raise ApiError(404, "not_found", f"题单不存在: {worksheet_id}")
    return engine.build_schema(worksheet_id, row["title"], json.loads(row["schema_json"]))


def _load_entries(
    conn: sqlite3.Connection, schema: engine.Schema, method_id: str
) -> dict[str, engine.Entry]:
    rows = conn.execute(
        "SELECT * FROM entry WHERE method_id = ?", (method_id,)
    ).fetchall()
    entries: dict[str, engine.Entry] = {
        bid: engine.Entry(
            id=None,
            blank_id=bid,
            value=None,
            state="empty",
            updated_at=None,
        )
        for bid in schema.blanks
    }
    for r in rows:
        entries[r["blank_id"]] = engine.Entry(
            id=r["id"],
            blank_id=r["blank_id"],
            value=r["value"],
            state=r["state"],
            confirmed_template_id=r["confirmed_template_id"],
            confirmed_at=r["confirmed_at"],
            updated_at=r["updated_at"],
        )
    return entries


def _add_event(
    conn: sqlite3.Connection,
    method_id: str,
    attempt_id: str,
    kind: str,
    detail: dict[str, Any],
    blank_id: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO event (method_id, attempt_id, kind, blank_id, detail_json, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (method_id, attempt_id, kind, blank_id, json.dumps(detail, ensure_ascii=False), _now()),
    )


def _get_method_row(conn: sqlite3.Connection, method_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM method WHERE id = ?", (method_id,)).fetchone()
    if row is None:
        raise ApiError(404, "not_found", f"方法不存在: {method_id}")
    return row


def _check_open(row: sqlite3.Row) -> None:
    if row["status"] != "open":
        raise ApiError(409, "method_frozen", "该方法已交卷冻结，不能修改；请从其分出草稿")


def _reject_formal(row: sqlite3.Row) -> None:
    """普通练习接口与正式答卷完全隔离。"""
    if "formal" in row.keys() and row["formal"]:
        raise ApiError(
            409,
            "formal_paper",
            "这是正式小测答卷，不能通过普通练习接口访问或改写；请使用正式答卷接口",
        )


def _check_revision(row: sqlite3.Row, expected: int) -> None:
    if row["revision"] != expected:
        raise ApiError(
            409,
            "revision_conflict",
            f"方法已被其他终端更新（当前 revision={row['revision']}，请求基于 {expected}），请刷新后重试",
        )


def _entry_public(schema: engine.Schema, entry: engine.Entry) -> dict[str, Any]:
    blank = schema.blanks[entry.blank_id]
    return {
        "blank_id": entry.blank_id,
        "label": blank.label,
        "required": blank.required,
        "allowed_cards": sorted(blank.cards),
        "value": entry.value,
        "state": entry.state,
        "confirmed_template_id": entry.confirmed_template_id,
        "confirmed_at": entry.confirmed_at,
        "updated_at": entry.updated_at,
    }


def _method_public(
    conn: sqlite3.Connection, row: sqlite3.Row, schema: engine.Schema
) -> dict[str, Any]:
    entries = _load_entries(conn, schema, row["id"])
    ordered = [entries[bid] for bid in schema.blanks]
    return {
        "id": row["id"],
        "attempt_id": row["attempt_id"],
        "worksheet_id": row["worksheet_id"],
        "name": row["name"],
        "parent_method_id": row["parent_method_id"],
        "branch_blank_id": row["branch_blank_id"],
        "is_draft": bool(row["is_draft"]),
        "status": row["status"],
        "revision": row["revision"],
        "created_at": row["created_at"],
        "submitted_at": row["submitted_at"],
        "entries": [_entry_public(schema, e) for e in ordered],
    }


# --------------------------------------------------------------------------- #
# 教师端
# --------------------------------------------------------------------------- #
def create_worksheet(conn: sqlite3.Connection, payload: dict) -> dict:
    ws_id = _new_id("ws")
    # 先构造一次，触发全部领域校验。
    schema = engine.build_schema(ws_id, payload["title"], payload)
    now = _now()
    conn.execute(
        "INSERT INTO worksheet (id, title, schema_json, created_at) VALUES (?, ?, ?, ?)",
        (ws_id, payload["title"], json.dumps(payload, ensure_ascii=False), now),
    )
    conn.commit()
    return get_worksheet(conn, ws_id)


def get_worksheet(conn: sqlite3.Connection, worksheet_id: str) -> dict:
    row = conn.execute(
        "SELECT id, title, schema_json, created_at FROM worksheet WHERE id = ?",
        (worksheet_id,),
    ).fetchone()
    if row is None:
        raise ApiError(404, "not_found", f"题单不存在: {worksheet_id}")
    schema = _load_schema(conn, worksheet_id)
    return {
        "id": row["id"],
        "title": row["title"],
        "created_at": row["created_at"],
        "blanks": [
            {
                "id": b.id,
                "label": b.label,
                "required": b.required,
                "cards": sorted(b.cards),
                "templates": [
                    {
                        "id": t.id,
                        "allowed_value": t.allowed_value,
                        "requires": [
                            {"blank_id": rb, "allowed_values": sorted(rv)}
                            for rb, rv in t.requires.items()
                        ],
                    }
                    for t in b.templates
                ],
            }
            for b in (schema.blanks[k] for k in sorted(schema.blanks))
        ],
    }


def list_worksheets(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT id FROM worksheet ORDER BY created_at").fetchall()
    return [{"id": r["id"], **{k: v for k, v in get_worksheet(conn, r["id"]).items() if k != "id"}} for r in rows]


# --------------------------------------------------------------------------- #
# 学生端：题单尝试与方法
# --------------------------------------------------------------------------- #
def create_attempt(conn: sqlite3.Connection, worksheet_id: str, student: str) -> dict:
    schema = _load_schema(conn, worksheet_id)
    now = _now()
    attempt_id = _new_id("att")
    method_id = _new_id("m")
    conn.execute(
        "INSERT INTO attempt (id, worksheet_id, student, status, root_method_id, created_at)"
        " VALUES (?, ?, ?, 'in_progress', ?, ?)",
        (attempt_id, worksheet_id, student, method_id, now),
    )
    conn.execute(
        "INSERT INTO method (id, attempt_id, worksheet_id, parent_method_id, branch_blank_id,"
        " name, is_draft, status, revision, created_at) VALUES (?, ?, ?, NULL, NULL, ?, 0, 'open', 1, ?)",
        (method_id, attempt_id, worksheet_id, "方法一", now),
    )
    for bid in schema.blanks:
        conn.execute(
            "INSERT INTO entry (id, method_id, blank_id, value, state, updated_at)"
            " VALUES (?, ?, ?, NULL, 'empty', ?)",
            (_new_id("e"), method_id, bid, now),
        )
    _add_event(conn, method_id, attempt_id, "create", {"student": student})
    conn.commit()
    return get_attempt(conn, attempt_id)


def get_attempt(conn: sqlite3.Connection, attempt_id: str) -> dict:
    row = conn.execute("SELECT * FROM attempt WHERE id = ?", (attempt_id,)).fetchone()
    if row is None:
        raise ApiError(404, "not_found", f"尝试不存在: {attempt_id}")
    _reject_formal(row)
    return _attempt_public(conn, row)


def _attempt_public(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    schema = _load_schema(conn, row["worksheet_id"])
    methods = conn.execute(
        "SELECT * FROM method WHERE attempt_id = ? ORDER BY created_at, id", (row["id"],)
    ).fetchall()
    return {
        "id": row["id"],
        "worksheet_id": row["worksheet_id"],
        "student": row["student"],
        "status": row["status"],
        "root_method_id": row["root_method_id"],
        "methods": [
            {
                "id": m["id"],
                "name": m["name"],
                "parent_method_id": m["parent_method_id"],
                "branch_blank_id": m["branch_blank_id"],
                "is_draft": bool(m["is_draft"]),
                "status": m["status"],
                "revision": m["revision"],
                "submitted_at": m["submitted_at"],
                "entries": [_entry_public(schema, _load_entries(conn, schema, m["id"])[bid])
                            for bid in schema.blanks],
            }
            for m in methods
        ],
    }


def list_attempts(conn: sqlite3.Connection, worksheet_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT id FROM attempt WHERE worksheet_id = ? AND formal = 0"
        " ORDER BY created_at",
        (worksheet_id,),
    ).fetchall()
    return [get_attempt(conn, r["id"]) for r in rows]


def get_method(conn: sqlite3.Connection, method_id: str) -> dict:
    row = _get_method_row(conn, method_id)
    _reject_formal(row)
    schema = _load_schema(conn, row["worksheet_id"])
    return _method_public(conn, row, schema)


def get_events(conn: sqlite3.Connection, method_id: str) -> dict:
    _reject_formal(_get_method_row(conn, method_id))
    rows = conn.execute(
        "SELECT id, kind, blank_id, detail_json, created_at FROM event"
        " WHERE method_id = ? ORDER BY id",
        (method_id,),
    ).fetchall()
    return {
        "method_id": method_id,
        "events": [
            {
                "id": r["id"],
                "kind": r["kind"],
                "blank_id": r["blank_id"],
                "detail": json.loads(r["detail_json"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ],
    }


# --------------------------------------------------------------------------- #
# 学生端：填写 / 纠正
# --------------------------------------------------------------------------- #
def fill_entry(
    conn: sqlite3.Connection, method_id: str, blank_id: str, card: str, expected_revision: int
) -> dict:
    try:
        conn.execute("BEGIN IMMEDIATE")
        _fill_in_tx(conn, method_id, blank_id, card, expected_revision, guard=None)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return get_method(conn, method_id)


def _fill_in_tx(
    conn: sqlite3.Connection,
    method_id: str,
    blank_id: str,
    card: str,
    expected_revision: int,
    guard,
    allow_formal: bool = False,
) -> None:
    """在调用方已开启的事务内落一次填写；guard 在读到方法行后立即调用。

    正式答卷借用同一套演算规则，只在 guard 里追加“未收卷且未停表”的准入判断，
    因此填写/确认逻辑本身不分叉；普通练习入口默认拒绝 formal 方法。
    """
    row = _get_method_row(conn, method_id)
    if not allow_formal:
        _reject_formal(row)
    _check_open(row)
    _check_revision(row, expected_revision)
    if guard is not None:
        guard(conn, row)
    schema = _load_schema(conn, row["worksheet_id"])
    if blank_id not in schema.blanks:
        raise ApiError(422, "unknown_blank", f"未知空: {blank_id}")
    engine.check_card(schema, blank_id, card)
    entries = _load_entries(conn, schema, method_id)
    entry = entries[blank_id]
    now = _now()

    if entry.value == card:
        # 同值重复填写不改变任何证据状态（review 仍须显式重新确认）。
        return

    old_value = entry.value
    entry.value = card
    entry.state = "filled"
    entry.confirmed_template_id = None
    entry.confirmed_at = None
    entry.updated_at = now
    conn.execute(
        "UPDATE entry SET value = ?, state = 'filled', confirmed_template_id = NULL,"
        " confirmed_at = NULL, updated_at = ? WHERE method_id = ? AND blank_id = ?",
        (card, now, method_id, blank_id),
    )
    _add_event(
        conn, method_id, row["attempt_id"], "fill",
        {"blank_id": blank_id, "old_value": old_value, "new_value": card},
        blank_id,
    )

    reviewed = engine.cascade_review(schema, entries)
    _persist_reviewed(conn, method_id, row["attempt_id"], reviewed, entries, now)
    conn.execute(
        "UPDATE method SET revision = revision + 1 WHERE id = ?", (method_id,)
    )


def _persist_reviewed(
    conn: sqlite3.Connection,
    method_id: str,
    attempt_id: str,
    reviewed: list[str],
    entries: dict[str, engine.Entry],
    now: str,
) -> None:
    for bid in reviewed:
        conn.execute(
            "UPDATE entry SET state = 'review', confirmed_template_id = NULL,"
            " confirmed_at = NULL, updated_at = ? WHERE method_id = ? AND blank_id = ?",
            (now, method_id, bid),
        )
        _add_event(
            conn, method_id, attempt_id, "invalidate",
            {"blank_id": bid, "retained_answer": entries[bid].value, "reason": "lost_all_support"},
            bid,
        )


# --------------------------------------------------------------------------- #
# 学生端：显式确认（单空或相互引用的步骤组整体提交）
# --------------------------------------------------------------------------- #
def confirm_entries(
    conn: sqlite3.Connection,
    method_id: str,
    blank_ids: list[str],
    updates: dict[str, str],
    expected_revision: int,
) -> dict:
    try:
        conn.execute("BEGIN IMMEDIATE")
        _confirm_in_tx(
            conn, method_id, blank_ids, updates, expected_revision, guard=None
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return get_method(conn, method_id)


def _confirm_in_tx(
    conn: sqlite3.Connection,
    method_id: str,
    blank_ids: list[str],
    updates: dict[str, str],
    expected_revision: int,
    guard,
    allow_formal: bool = False,
) -> None:
    """在调用方已开启的事务内落一次确认；guard 语义同 _fill_in_tx。"""
    row = _get_method_row(conn, method_id)
    if not allow_formal:
        _reject_formal(row)
    _check_open(row)
    _check_revision(row, expected_revision)
    if guard is not None:
        guard(conn, row)
    schema = _load_schema(conn, row["worksheet_id"])
    now = _now()

    unknown = [b for b in blank_ids if b not in schema.blanks]
    if unknown:
        raise ApiError(422, "unknown_blank", f"未知空: {sorted(unknown)}")
    extra = set(updates) - set(blank_ids)
    if extra:
        raise ApiError(422, "update_outside_group", f"更新的空不在确认组内: {sorted(extra)}")
    for bid, card in updates.items():
        engine.check_card(schema, bid, card)

    entries = _load_entries(conn, schema, method_id)

    # 原子地先应用组内更正。
    for bid, card in updates.items():
        entry = entries[bid]
        if entry.value != card:
            old = entry.value
            entry.value = card
            entry.state = "filled"
            entry.confirmed_template_id = None
            entry.confirmed_at = None
            entry.updated_at = now
            conn.execute(
                "UPDATE entry SET value = ?, state = 'filled', confirmed_template_id = NULL,"
                " confirmed_at = NULL, updated_at = ? WHERE method_id = ? AND blank_id = ?",
                (card, now, method_id, bid),
            )
            _add_event(
                conn, method_id, row["attempt_id"], "fill",
                {"blank_id": bid, "old_value": old, "new_value": card, "in_group": True},
                bid,
            )

    for bid in blank_ids:
        if entries[bid].value is None:
            raise ApiError(422, "blank_empty", f"空 {bid} 尚未填写卡片，不能确认")

    try:
        chosen = engine.resolve_grounded(schema, blank_ids, entries)
    except engine.EngineError as exc:
        raise ApiError(409, "ungrounded_confirmation", str(exc))

    for bid, tpl in chosen.items():
        entries[bid].state = "confirmed"
        entries[bid].confirmed_template_id = tpl.id
        entries[bid].confirmed_at = now
        entries[bid].updated_at = now
        conn.execute(
            "UPDATE entry SET state = 'confirmed', confirmed_template_id = ?,"
            " confirmed_at = ?, updated_at = ? WHERE method_id = ? AND blank_id = ?",
            (tpl.id, now, now, method_id, bid),
        )
        _add_event(
            conn, method_id, row["attempt_id"], "confirm",
            {"blank_id": bid, "template_id": tpl.id, "group": sorted(blank_ids)},
            bid,
        )

    # 组内更正可能使组外下游失去依据（review 空不能作前提）。
    reviewed = engine.cascade_review(schema, entries)
    _persist_reviewed(conn, method_id, row["attempt_id"], reviewed, entries, now)

    conn.execute("UPDATE method SET revision = revision + 1 WHERE id = ?", (method_id,))


# --------------------------------------------------------------------------- #
# 学生端：分支（继承确认快照，之后彼此独立）
# --------------------------------------------------------------------------- #
def branch_method(
    conn: sqlite3.Connection,
    parent_id: str,
    name: str,
    source_blank_id: str,
    expected_revision: int,
    as_draft: bool,
) -> dict:
    try:
        conn.execute("BEGIN IMMEDIATE")
        parent = _get_method_row(conn, parent_id)
        _reject_formal(parent)
        # 已交卷方法允许分出草稿，其余变更一律禁止。
        if parent["status"] == "open":
            _check_revision(parent, expected_revision)
        schema = _load_schema(conn, parent["worksheet_id"])
        if source_blank_id not in schema.blanks:
            raise ApiError(422, "unknown_blank", f"未知空: {source_blank_id}")
        parent_entries = _load_entries(conn, schema, parent_id)
        source = parent_entries[source_blank_id]
        if not source.usable_as_premise:
            raise ApiError(
                422,
                "branch_source_not_confirmed",
                f"只能从当前方法里已确认的步骤创建分支，空 {source_blank_id} 当前状态为 {source.state}",
            )

        now = _now()
        child_id = _new_id("m")
        # 从已交卷方案分出的强制为草稿，原交卷内容不受影响。
        is_draft = 1 if (as_draft or parent["status"] != "open") else 0
        conn.execute(
            "INSERT INTO method (id, attempt_id, worksheet_id, parent_method_id, branch_blank_id,"
            " name, is_draft, status, revision, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'open', 1, ?)",
            (child_id, parent["attempt_id"], parent["worksheet_id"], parent_id,
             source_blank_id, name, is_draft, now),
        )
        # 继承分支时刻的完整证明快照（含原答与确认状态），副本与父方法独立。
        for bid in schema.blanks:
            e = parent_entries[bid]
            conn.execute(
                "INSERT INTO entry (id, method_id, blank_id, value, state,"
                " confirmed_template_id, confirmed_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (_new_id("e"), child_id, bid, e.value, e.state,
                 e.confirmed_template_id, e.confirmed_at, e.updated_at),
            )
        _add_event(
            conn, child_id, parent["attempt_id"], "branch",
            {
                "parent_method_id": parent_id,
                "source_blank_id": source_blank_id,
                "source_template_id": source.confirmed_template_id,
                "inherited_snapshot": True,
            },
            source_blank_id,
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return get_method(conn, child_id)


# --------------------------------------------------------------------------- #
# 学生端：交卷（必填空全部确认，历史冻结）
# --------------------------------------------------------------------------- #
def submit_method(conn: sqlite3.Connection, method_id: str, expected_revision: int) -> dict:
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = _get_method_row(conn, method_id)
        _reject_formal(row)
        _check_open(row)
        _check_revision(row, expected_revision)
        schema = _load_schema(conn, row["worksheet_id"])
        entries = _load_entries(conn, schema, method_id)

        missing = engine.required_missing(schema, entries)
        if missing:
            raise ApiError(
                409,
                "required_blanks_unconfirmed",
                f"以下必填空尚未通过确认: {', '.join(missing)}",
            )
        # 交卷前再做一次全量证据审计，防止无依据确认混入。
        unsupported = [
            bid for bid, e in entries.items()
            if e.state == "confirmed" and not engine.is_supported(schema, bid, entries)
        ]
        if unsupported:
            raise ApiError(
                409, "unsupported_confirmation",
                f"以下确认在当前状态下缺少依据: {', '.join(sorted(unsupported))}",
            )

        now = _now()
        snapshot = {
            "method_id": method_id,
            "worksheet_id": row["worksheet_id"],
            "revision": row["revision"],
            "frozen_at": now,
            "entries": [
                {
                    "blank_id": bid,
                    "value": entries[bid].value,
                    "state": entries[bid].state,
                    "confirmed_template_id": entries[bid].confirmed_template_id,
                }
                for bid in schema.blanks
            ],
        }
        submission_id = _new_id("sub")
        conn.execute(
            "INSERT INTO submission (id, method_id, attempt_id, snapshot_json, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (submission_id, method_id, row["attempt_id"],
             json.dumps(snapshot, ensure_ascii=False), now),
        )
        conn.execute(
            "UPDATE method SET status = 'submitted', submitted_at = ?,"
            " revision = revision + 1 WHERE id = ?",
            (now, method_id),
        )
        _add_event(
            conn, method_id, row["attempt_id"], "submit",
            {"submission_id": submission_id, "frozen_revision": row["revision"]},
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return get_method(conn, method_id)


def get_submission(conn: sqlite3.Connection, method_id: str) -> dict:
    _reject_formal(_get_method_row(conn, method_id))
    row = conn.execute(
        "SELECT id, snapshot_json, created_at FROM submission WHERE method_id = ?"
        " ORDER BY created_at DESC LIMIT 1",
        (method_id,),
    ).fetchone()
    if row is None:
        raise ApiError(404, "not_found", "该方法尚无交卷记录")
    return {
        "submission_id": row["id"],
        "method_id": method_id,
        "created_at": row["created_at"],
        "snapshot": json.loads(row["snapshot_json"]),
    }
