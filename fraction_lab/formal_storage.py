"""正式小测：小测、名册、入场、正式答卷、停表与收卷的事务服务。

所有写操作都在 ``BEGIN IMMEDIATE`` 事务内完成，时刻统一取事务内的一次
``formal_clock.utcnow()``。因此停表、解除、作答与收卷并发时，结果等价于
按服务端判定时刻的某个串行顺序：

- 作答写事务先结算到期：若此刻已到期，就在同一事务里按实际到期时刻收卷，
  提交后再拒绝本次作答——后来的停表无法恢复已到期的卷；
- 停表创建事务先结算全部到期卷，再落停表记录，因此停表不会把已到期的作答
  “停”回来；
- 收卷是唯一写入 ``formal_submission`` 的终态，重复查询/重送交卷返回同一结果。
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from . import formal_clock, storage
from .schemas import ApiError

IN_PROGRESS = "in_progress"
SUBMITTED = "submitted"
EXPIRED = "expired"

REASON_SUBMITTED = "submitted"
REASON_TIMEOUT = "timeout"


# --------------------------------------------------------------------------- #
# 装载
# --------------------------------------------------------------------------- #
def _get_quiz(conn: sqlite3.Connection, quiz_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM formal_quiz WHERE id = ?", (quiz_id,)).fetchone()
    if row is None:
        raise ApiError(404, "not_found", f"正式小测不存在: {quiz_id}")
    return row


def _get_paper(conn: sqlite3.Connection, paper_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM formal_paper WHERE id = ?", (paper_id,)).fetchone()
    if row is None:
        raise ApiError(404, "not_found", f"正式答卷不存在: {paper_id}")
    return row


def _paper_for_student(
    conn: sqlite3.Connection, quiz_id: str, student: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM formal_paper WHERE quiz_id = ? AND student = ?",
        (quiz_id, student),
    ).fetchone()


def _roster(conn: sqlite3.Connection, quiz_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT student, position FROM formal_roster WHERE quiz_id = ? ORDER BY position",
        (quiz_id,),
    ).fetchall()


def _submission_row(
    conn: sqlite3.Connection, paper_id: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM formal_submission WHERE paper_id = ?", (paper_id,)
    ).fetchone()


def _pause_rows(
    conn: sqlite3.Connection, quiz_id: str, student: str
) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM formal_pause WHERE quiz_id = ?"
        " AND (student IS NULL OR student = ?) ORDER BY started_at, id",
        (quiz_id, student),
    ).fetchall()


def _clock(
    conn: sqlite3.Connection, quiz: sqlite3.Row, paper: sqlite3.Row
) -> formal_clock.PaperClock:
    intervals = [
        formal_clock.Interval(
            start=formal_clock.parse_ts(p["started_at"]),
            end=None if p["resolved_at"] is None else formal_clock.parse_ts(p["resolved_at"]),
        )
        for p in _pause_rows(conn, quiz["id"], paper["student"])
    ]
    return formal_clock.PaperClock(
        first_entry_at=formal_clock.parse_ts(paper["first_entry_at"]),
        duration_seconds=quiz["duration_seconds"],
        intervals=intervals,
    )


# --------------------------------------------------------------------------- #
# 快照与收卷
# --------------------------------------------------------------------------- #
def _snapshot(
    conn: sqlite3.Connection,
    quiz: sqlite3.Row,
    paper: sqlite3.Row,
    reason: str,
    collected_at: str,
) -> dict[str, Any]:
    schema = storage._load_schema(conn, quiz["worksheet_id"])
    entries = storage._load_entries(conn, schema, paper["method_id"])
    return {
        "paper_id": paper["id"],
        "quiz_id": quiz["id"],
        "student": paper["student"],
        "worksheet_id": quiz["worksheet_id"],
        "method_id": paper["method_id"],
        "reason": reason,
        "collected_at": collected_at,
        "frozen_at": collected_at,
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


def _freeze_in_tx(
    conn: sqlite3.Connection,
    quiz: sqlite3.Row,
    paper: sqlite3.Row,
    reason: str,
    collected_at: str,
) -> sqlite3.Row:
    """冻结整份卷（含未完成的空），写唯一收卷记录并返回它。

    调用方必须已处于写事务中。若已有收卷记录则直接返回既有记录。
    """
    existing = _submission_row(conn, paper["id"])
    if existing is not None:
        return existing

    method = conn.execute(
        "SELECT * FROM method WHERE id = ?", (paper["method_id"],)
    ).fetchone()
    snapshot = _snapshot(conn, quiz, paper, reason, collected_at)
    sub_id = storage._new_id("fsub")
    conn.execute(
        "INSERT INTO formal_submission (id, paper_id, quiz_id, student, method_id,"
        " reason, collected_at, snapshot_json, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (sub_id, paper["id"], quiz["id"], paper["student"], paper["method_id"],
         reason, collected_at, json.dumps(snapshot, ensure_ascii=False),
         formal_clock.to_ts(formal_clock.utcnow())),
    )
    status = EXPIRED if reason == REASON_TIMEOUT else SUBMITTED
    conn.execute(
        "UPDATE formal_paper SET status = ?, collected_at = ?, collect_reason = ?"
        " WHERE id = ?",
        (status, collected_at, reason, paper["id"]),
    )
    conn.execute(
        "UPDATE method SET status = 'submitted', submitted_at = ?,"
        " revision = revision + 1 WHERE id = ?",
        (collected_at, paper["method_id"]),
    )
    conn.execute(
        "UPDATE attempt SET status = ? WHERE id = ?", (status, paper["attempt_id"])
    )
    if method is not None:
        storage._add_event(
            conn,
            paper["method_id"],
            paper["attempt_id"],
            "collect",
            {"paper_id": paper["id"], "reason": reason, "collected_at": collected_at},
        )
    return _submission_row(conn, paper["id"])


def _settle_in_tx(
    conn: sqlite3.Connection, quiz: sqlite3.Row, paper: sqlite3.Row, now
) -> sqlite3.Row | None:
    """若已到期则按实际到期时刻收卷并返回收卷记录；否则返回既有记录或 None。"""
    if paper["status"] != IN_PROGRESS:
        return _submission_row(conn, paper["id"])
    clock = _clock(conn, quiz, paper)
    if not clock.is_expired(now):
        return None
    collected_at = formal_clock.to_ts(clock.expiry_at(now))
    return _freeze_in_tx(conn, quiz, paper, REASON_TIMEOUT, collected_at)


def _settle_quiz_in_tx(conn: sqlite3.Connection, quiz: sqlite3.Row, now) -> None:
    rows = conn.execute(
        "SELECT * FROM formal_paper WHERE quiz_id = ? AND status = ?",
        (quiz["id"], IN_PROGRESS),
    ).fetchall()
    for paper in rows:
        _settle_in_tx(conn, quiz, paper, now)


# --------------------------------------------------------------------------- #
# 视图
# --------------------------------------------------------------------------- #
def _entry_views(
    conn: sqlite3.Connection, quiz: sqlite3.Row, paper: sqlite3.Row
) -> list[dict]:
    schema = storage._load_schema(conn, quiz["worksheet_id"])
    entries = storage._load_entries(conn, schema, paper["method_id"])
    return [storage._entry_public(schema, entries[bid]) for bid in schema.blanks]


def _method_view(
    conn: sqlite3.Connection, quiz: sqlite3.Row, paper: sqlite3.Row
) -> dict:
    m = conn.execute(
        "SELECT * FROM method WHERE id = ?", (paper["method_id"],)
    ).fetchone()
    return {
        "id": m["id"],
        "attempt_id": m["attempt_id"],
        "worksheet_id": m["worksheet_id"],
        "name": m["name"],
        "is_draft": bool(m["is_draft"]),
        "status": m["status"],
        "revision": m["revision"],
        "created_at": m["created_at"],
        "submitted_at": m["submitted_at"],
        "entries": _entry_views(conn, quiz, paper),
    }


def _quiz_public(quiz: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": quiz["id"],
        "worksheet_id": quiz["worksheet_id"],
        "title": quiz["title"],
        "entry_start": quiz["entry_start"],
        "entry_end": quiz["entry_end"],
        "duration_seconds": quiz["duration_seconds"],
        "created_at": quiz["created_at"],
    }


def _submission_public(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "submission_id": row["id"],
        "paper_id": row["paper_id"],
        "quiz_id": row["quiz_id"],
        "student": row["student"],
        "method_id": row["method_id"],
        "reason": row["reason"],
        "collected_at": row["collected_at"],
        "snapshot": json.loads(row["snapshot_json"]),
    }


def _remaining_at(
    clock: formal_clock.PaperClock, reference
) -> float:
    return round(clock.remaining_seconds(reference), 3)


def _paper_view(
    conn: sqlite3.Connection,
    quiz: sqlite3.Row,
    paper: sqlite3.Row,
    now,
    include_method: bool = True,
    include_submission: bool = False,
) -> dict[str, Any]:
    """在结算后的状态下构造学生/教师可见的答卷视图。"""
    clock = _clock(conn, quiz, paper)
    collected_at = (
        formal_clock.parse_ts(paper["collected_at"])
        if paper["collected_at"] is not None
        else None
    )
    if paper["status"] == IN_PROGRESS:
        paused = clock.is_paused(now)
        remaining = _remaining_at(clock, now)
        expires_at = formal_clock.to_ts(clock.expiry_at(now))
        elapsed = round(clock.elapsed_seconds(now), 3)
    else:
        reference = collected_at or now
        paused = False
        remaining = _remaining_at(clock, reference)
        expires_at = formal_clock.to_ts(clock.expiry_at(reference))
        elapsed = round(clock.elapsed_seconds(reference), 3)

    out: dict[str, Any] = {
        "id": paper["id"],
        "quiz_id": quiz["id"],
        "worksheet_id": quiz["worksheet_id"],
        "student": paper["student"],
        "status": paper["status"],
        "first_entry_at": paper["first_entry_at"],
        "created_at": paper["created_at"],
        "duration_seconds": quiz["duration_seconds"],
        "elapsed_seconds": elapsed,
        "remaining_seconds": remaining,
        "paused": paused,
        "expires_at": expires_at,
        "entry_start": quiz["entry_start"],
        "entry_end": quiz["entry_end"],
        "collected_at": paper["collected_at"],
        "collect_reason": paper["collect_reason"],
        "method_id": paper["method_id"],
        "attempt_id": paper["attempt_id"],
    }
    if include_method:
        out["method"] = _method_view(conn, quiz, paper)
    if include_submission:
        sub = _submission_row(conn, paper["id"])
        out["submission"] = None if sub is None else _submission_public(sub)
    return out


# --------------------------------------------------------------------------- #
# 教师端：建小测、查看进度与卷面
# --------------------------------------------------------------------------- #
def create_quiz(conn: sqlite3.Connection, payload: dict) -> tuple[dict, bool]:
    """创建正式小测。返回 (视图, 是否新建)；同 client_token 重送返回既有小测。"""
    token = payload.get("client_token")
    students = payload["students"]
    cleaned = [s.strip() for s in students]
    if any(not s for s in cleaned):
        raise ApiError(422, "invalid_roster", "名册中的学生标识不能为空")
    if len(set(cleaned)) != len(cleaned):
        raise ApiError(422, "duplicate_student", "名册中存在重复学生")
    try:
        entry_start = formal_clock.parse_ts(payload["entry_start"])
        entry_end = formal_clock.parse_ts(payload["entry_end"])
    except (TypeError, ValueError) as exc:
        raise ApiError(422, "invalid_time", f"入场时刻格式非法: {exc}")
    if entry_start >= entry_end:
        raise ApiError(422, "invalid_window", "入场开始时刻必须早于结束时刻")

    try:
        conn.execute("BEGIN IMMEDIATE")
        ws = conn.execute(
            "SELECT id FROM worksheet WHERE id = ?", (payload["worksheet_id"],)
        ).fetchone()
        if ws is None:
            raise ApiError(404, "not_found", f"题单不存在: {payload['worksheet_id']}")
        if token is not None:
            existing = conn.execute(
                "SELECT * FROM formal_quiz WHERE client_token = ?", (token,)
            ).fetchone()
            if existing is not None:
                conn.commit()
                return get_quiz_detail(conn, existing["id"]), False

        now = formal_clock.to_ts(formal_clock.utcnow())
        quiz_id = storage._new_id("fq")
        conn.execute(
            "INSERT INTO formal_quiz (id, worksheet_id, title, entry_start, entry_end,"
            " duration_seconds, client_token, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (quiz_id, payload["worksheet_id"], payload.get("title") or "正式小测",
             formal_clock.to_ts(entry_start), formal_clock.to_ts(entry_end),
             float(payload["duration_seconds"]), token, now),
        )
        for pos, student in enumerate(cleaned):
            conn.execute(
                "INSERT INTO formal_roster (quiz_id, student, position)"
                " VALUES (?, ?, ?)",
                (quiz_id, student, pos),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return get_quiz_detail(conn, quiz_id), True


def list_quizzes(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM formal_quiz ORDER BY created_at, id"
    ).fetchall()
    return [_quiz_public(r) for r in rows]


def get_quiz_detail(conn: sqlite3.Connection, quiz_id: str) -> dict:
    """教师视图：小测信息 + 名册进度（按名册顺序）。"""
    try:
        conn.execute("BEGIN IMMEDIATE")
        quiz = _get_quiz(conn, quiz_id)
        now = formal_clock.utcnow()
        _settle_quiz_in_tx(conn, quiz, now)
        roster = _roster(conn, quiz_id)
        papers = {
            p["student"]: p
            for p in conn.execute(
                "SELECT * FROM formal_paper WHERE quiz_id = ?", (quiz_id,)
            ).fetchall()
        }
        progress = []
        for r in roster:
            paper = papers.get(r["student"])
            if paper is None:
                progress.append({
                    "student": r["student"],
                    "status": "not_entered",
                    "entered": False,
                    "paper_id": None,
                    "first_entry_at": None,
                    "collected_at": None,
                    "collect_reason": None,
                    "remaining_seconds": None,
                    "expires_at": None,
                    "paused": False,
                })
                continue
            clock = _clock(conn, quiz, paper)
            if paper["status"] == IN_PROGRESS:
                paused = clock.is_paused(now)
                remaining = _remaining_at(clock, now)
                expires_at = formal_clock.to_ts(clock.expiry_at(now))
            else:
                reference = (
                    formal_clock.parse_ts(paper["collected_at"])
                    if paper["collected_at"] is not None else now
                )
                paused = False
                remaining = _remaining_at(clock, reference)
                expires_at = formal_clock.to_ts(clock.expiry_at(reference))
            progress.append({
                "student": r["student"],
                "status": paper["status"],
                "entered": True,
                "paper_id": paper["id"],
                "first_entry_at": paper["first_entry_at"],
                "collected_at": paper["collected_at"],
                "collect_reason": paper["collect_reason"],
                "remaining_seconds": remaining,
                "expires_at": expires_at,
                "paused": paused,
            })
        pauses = conn.execute(
            "SELECT * FROM formal_pause WHERE quiz_id = ? ORDER BY started_at, id",
            (quiz_id,),
        ).fetchall()
        out = _quiz_public(quiz)
        out["students"] = progress
        out["counts"] = {
            "roster": len(roster),
            "entered": sum(1 for p in progress if p["entered"]),
            "in_progress": sum(1 for p in progress if p["status"] == IN_PROGRESS),
            "submitted": sum(1 for p in progress if p["status"] == SUBMITTED),
            "expired": sum(1 for p in progress if p["status"] == EXPIRED),
        }
        out["pauses"] = [_pause_public(p) for p in pauses]
        out["collected_papers"] = [
            _paper_view(conn, quiz, p, now, include_submission=True)
            for p in conn.execute(
                "SELECT * FROM formal_paper WHERE quiz_id = ? AND status != ?"
                " ORDER BY collected_at, id",
                (quiz_id, IN_PROGRESS),
            ).fetchall()
        ]
        conn.commit()
        return out
    except Exception:
        conn.rollback()
        raise


def list_papers(conn: sqlite3.Connection, quiz_id: str) -> dict:
    """教师视图：全部已入场答卷（含未收卷的当前卷面）。"""
    try:
        conn.execute("BEGIN IMMEDIATE")
        quiz = _get_quiz(conn, quiz_id)
        now = formal_clock.utcnow()
        _settle_quiz_in_tx(conn, quiz, now)
        rows = conn.execute(
            "SELECT * FROM formal_paper WHERE quiz_id = ? ORDER BY created_at, id",
            (quiz_id,),
        ).fetchall()
        papers = [_paper_view(conn, quiz, p, now) for p in rows]
        conn.commit()
        return {"quiz_id": quiz_id, "papers": papers}
    except Exception:
        conn.rollback()
        raise


def get_paper_for_student(
    conn: sqlite3.Connection, quiz_id: str, student: str
) -> dict:
    """教师或本人查看某位学生的正式答卷。"""
    try:
        conn.execute("BEGIN IMMEDIATE")
        quiz = _get_quiz(conn, quiz_id)
        now = formal_clock.utcnow()
        paper = _paper_for_student(conn, quiz_id, student)
        if paper is None:
            raise ApiError(404, "not_found", f"学生 {student} 尚未入场")
        _settle_in_tx(conn, quiz, paper, now)
        paper = _get_paper(conn, paper["id"])
        out = _paper_view(conn, quiz, paper, now)
        conn.commit()
        return out
    except Exception:
        conn.rollback()
        raise


# --------------------------------------------------------------------------- #
# 学生端：入场
# --------------------------------------------------------------------------- #
def enter_quiz(conn: sqlite3.Connection, quiz_id: str, student: str) -> tuple[dict, bool]:
    """首次入场创建正式答卷；重连/重送返回同一份卷。返回 (视图, 是否新建)。"""
    try:
        conn.execute("BEGIN IMMEDIATE")
        quiz = _get_quiz(conn, quiz_id)
        now = formal_clock.utcnow()
        roster = {r["student"] for r in _roster(conn, quiz_id)}
        if student not in roster:
            raise ApiError(403, "not_in_roster", f"学生 {student} 不在本次小测名册内")

        existing = _paper_for_student(conn, quiz_id, student)
        if existing is not None:
            _settle_in_tx(conn, quiz, existing, now)
            existing = _get_paper(conn, existing["id"])
            out = _paper_view(conn, quiz, existing, now)
            conn.commit()
            return out, False

        entry_start = formal_clock.parse_ts(quiz["entry_start"])
        entry_end = formal_clock.parse_ts(quiz["entry_end"])
        if now < entry_start:
            raise ApiError(409, "entry_not_open", "入场尚未开始")
        if now >= entry_end:
            raise ApiError(409, "entry_closed", "入场时段已结束")

        # 正式答卷使用独立的 attempt / method（formal=1），与普通练习互不可见。
        attempt_id = storage._new_id("att")
        method_id = storage._new_id("m")
        paper_id = storage._new_id("fp")
        ts = formal_clock.to_ts(now)
        schema = storage._load_schema(conn, quiz["worksheet_id"])
        conn.execute(
            "INSERT INTO attempt (id, worksheet_id, student, status, root_method_id,"
            " created_at, formal, paper_id)"
            " VALUES (?, ?, ?, 'in_progress', ?, ?, 1, ?)",
            (attempt_id, quiz["worksheet_id"], student, method_id, ts, paper_id),
        )
        conn.execute(
            "INSERT INTO method (id, attempt_id, worksheet_id, parent_method_id,"
            " branch_blank_id, name, is_draft, status, revision, created_at,"
            " formal, paper_id)"
            " VALUES (?, ?, ?, NULL, NULL, ?, 0, 'open', 1, ?, 1, ?)",
            (method_id, attempt_id, quiz["worksheet_id"], "正式答卷", ts, paper_id),
        )
        for bid in schema.blanks:
            conn.execute(
                "INSERT INTO entry (id, method_id, blank_id, value, state, updated_at)"
                " VALUES (?, ?, ?, NULL, 'empty', ?)",
                (storage._new_id("e"), method_id, bid, ts),
            )
        conn.execute(
            "INSERT INTO formal_paper (id, quiz_id, student, attempt_id, method_id,"
            " status, first_entry_at, created_at)"
            " VALUES (?, ?, ?, ?, ?, 'in_progress', ?, ?)",
            (paper_id, quiz_id, student, attempt_id, method_id, ts, ts),
        )
        storage._add_event(
            conn, method_id, attempt_id, "formal_enter",
            {"quiz_id": quiz_id, "paper_id": paper_id, "student": student},
        )
        paper = _get_paper(conn, paper_id)
        out = _paper_view(conn, quiz, paper, now)
        conn.commit()
        return out, True
    except Exception:
        conn.rollback()
        raise


# --------------------------------------------------------------------------- #
# 学生端：查看答卷、填写、确认、提前交卷
# --------------------------------------------------------------------------- #
def get_paper(conn: sqlite3.Connection, paper_id: str, viewer: str) -> dict:
    """查看答卷（结算到期后）。viewer 为本人；教师视图请用教师接口。"""
    try:
        conn.execute("BEGIN IMMEDIATE")
        paper = _get_paper(conn, paper_id)
        if paper["student"] != viewer:
            raise ApiError(403, "forbidden", "只能查看本人的正式答卷")
        quiz = _get_quiz(conn, paper["quiz_id"])
        now = formal_clock.utcnow()
        _settle_in_tx(conn, quiz, paper, now)
        paper = _get_paper(conn, paper_id)
        out = _paper_view(conn, quiz, paper, now, include_submission=True)
        conn.commit()
        return out
    except Exception:
        conn.rollback()
        raise


def _prepare_write(
    conn: sqlite3.Connection, paper_id: str, viewer: str | None = None
) -> tuple[sqlite3.Row, sqlite3.Row, Any]:
    """在写事务内校验身份、结算并检查准入，返回 (quiz, paper, now)。

    若本次调用结算出到期收卷，则先提交收卷（终态），再抛 409 拒绝新作答；
    若处于停表则提交（无变更）后抛 409。调用方无需再处理“已收卷”分支。
    """
    paper = _get_paper(conn, paper_id)
    if viewer is not None and paper["student"] != viewer:
        raise ApiError(403, "forbidden", "只能操作本人的正式答卷")
    quiz = _get_quiz(conn, paper["quiz_id"])
    now = formal_clock.utcnow()
    sub = _settle_in_tx(conn, quiz, paper, now)
    if sub is not None:
        conn.commit()  # 收卷是终态，必须落库后再拒绝作答
        raise ApiError(
            409, "paper_collected",
            "正式答卷已收卷，不能再作答；请查看答卷的冻结结果",
        )
    paper = _get_paper(conn, paper_id)
    if _clock(conn, quiz, paper).is_paused(now):
        conn.commit()
        raise ApiError(
            409, "paper_paused",
            "当前处于停表状态，可以查看答卷但不能填写、确认或交卷",
        )
    return quiz, paper, now


def _write_view(
    conn: sqlite3.Connection, quiz: sqlite3.Row, paper: sqlite3.Row, now
) -> dict:
    return _paper_view(
        conn, quiz, _get_paper(conn, paper["id"]), now, include_submission=True
    )


def fill(
    conn: sqlite3.Connection, paper_id: str, blank_id: str, card: str,
    expected_revision: int, viewer: str | None = None,
) -> dict:
    try:
        conn.execute("BEGIN IMMEDIATE")
        quiz, paper, now = _prepare_write(conn, paper_id, viewer)
        # 正式答卷与普通练习共用同一套演算规则，不做分支。
        storage._fill_in_tx(
            conn, paper["method_id"], blank_id, card, expected_revision,
            guard=None, allow_formal=True,
        )
        out = _write_view(conn, quiz, paper, now)
        conn.commit()
        return out
    except Exception:
        conn.rollback()
        raise


def confirm(
    conn: sqlite3.Connection, paper_id: str, blank_ids: list[str],
    updates: dict[str, str], expected_revision: int, viewer: str | None = None,
) -> dict:
    try:
        conn.execute("BEGIN IMMEDIATE")
        quiz, paper, now = _prepare_write(conn, paper_id, viewer)
        storage._confirm_in_tx(
            conn, paper["method_id"], blank_ids, updates, expected_revision,
            guard=None, allow_formal=True,
        )
        out = _write_view(conn, quiz, paper, now)
        conn.commit()
        return out
    except Exception:
        conn.rollback()
        raise


def submit(
    conn: sqlite3.Connection, paper_id: str, expected_revision: int | None,
    viewer: str | None = None,
) -> dict:
    """提前交卷；若已到期/已收卷则返回既有同一份结果。

    正式小测的交卷按当时作答状态冻结整卷（含未完成的空），不再要求必填空
    全部确认——这是限时收卷语义，与普通练习的“作业式”交卷不同。
    重送交卷/到期后再交卷都返回既有的同一份冻结结果（幂等）。
    """
    try:
        conn.execute("BEGIN IMMEDIATE")
        paper = _get_paper(conn, paper_id)
        if viewer is not None and paper["student"] != viewer:
            raise ApiError(403, "forbidden", "只能操作本人的正式答卷")
        quiz = _get_quiz(conn, paper["quiz_id"])
        now = formal_clock.utcnow()
        sub = _settle_in_tx(conn, quiz, paper, now)
        if sub is not None:
            paper = _get_paper(conn, paper_id)
            out = _paper_view(conn, quiz, paper, now, include_submission=True)
            conn.commit()
            return out
        paper = _get_paper(conn, paper_id)
        if _clock(conn, quiz, paper).is_paused(now):
            conn.commit()
            raise ApiError(
                409, "paper_paused",
                "当前处于停表状态，可以查看答卷但不能填写、确认或交卷",
            )
        row = storage._get_method_row(conn, paper["method_id"])
        storage._check_open(row)
        if expected_revision is not None:
            storage._check_revision(row, expected_revision)
        _freeze_in_tx(
            conn, quiz, paper, REASON_SUBMITTED, formal_clock.to_ts(now)
        )
        out = _write_view(conn, quiz, paper, now)
        conn.commit()
        return out
    except Exception:
        conn.rollback()
        raise


def get_paper_submission(
    conn: sqlite3.Connection, paper_id: str, viewer: str, is_teacher: bool = False
) -> dict:
    try:
        conn.execute("BEGIN IMMEDIATE")
        paper = _get_paper(conn, paper_id)
        if not is_teacher and paper["student"] != viewer:
            raise ApiError(403, "forbidden", "只能查看本人的正式答卷")
        quiz = _get_quiz(conn, paper["quiz_id"])
        now = formal_clock.utcnow()
        _settle_in_tx(conn, quiz, paper, now)
        row = _submission_row(conn, paper_id)
        if row is None:
            raise ApiError(404, "not_collected", "该正式答卷尚未收卷")
        out = _submission_public(row)
        conn.commit()
        return out
    except Exception:
        conn.rollback()
        raise


# --------------------------------------------------------------------------- #
# 停表与解除
# --------------------------------------------------------------------------- #
def _pause_public(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "quiz_id": row["quiz_id"],
        "scope": row["scope"],
        "student": row["student"],
        "started_at": row["started_at"],
        "resolved_at": row["resolved_at"],
        "active": row["resolved_at"] is None,
        "client_token": row["client_token"],
    }


def create_pause(
    conn: sqlite3.Connection, quiz_id: str, student: str | None, client_token: str | None
) -> tuple[dict, bool]:
    """发起停表。重送同一次停表返回既有结果。

    幂等判定：同 client_token，或同一作用域（全班/同一学生）仍有未解除停表。
    """
    try:
        conn.execute("BEGIN IMMEDIATE")
        quiz = _get_quiz(conn, quiz_id)
        now = formal_clock.utcnow()
        # 先结算到期：已到期的作答不能被后来的停表恢复。
        _settle_quiz_in_tx(conn, quiz, now)

        if student is not None:
            roster = {r["student"] for r in _roster(conn, quiz_id)}
            if student not in roster:
                raise ApiError(403, "not_in_roster", f"学生 {student} 不在本次小测名册内")

        if client_token is not None:
            existing = conn.execute(
                "SELECT * FROM formal_pause WHERE quiz_id = ? AND client_token = ?",
                (quiz_id, client_token),
            ).fetchone()
            if existing is not None:
                conn.commit()
                return _pause_public(existing), False

        if student is None:
            existing = conn.execute(
                "SELECT * FROM formal_pause WHERE quiz_id = ? AND student IS NULL"
                " AND resolved_at IS NULL ORDER BY started_at, id LIMIT 1",
                (quiz_id,),
            ).fetchone()
        else:
            existing = conn.execute(
                "SELECT * FROM formal_pause WHERE quiz_id = ? AND student = ?"
                " AND resolved_at IS NULL ORDER BY started_at, id LIMIT 1",
                (quiz_id, student),
            ).fetchone()
        if existing is not None:
            conn.commit()
            return _pause_public(existing), False

        pause_id = storage._new_id("fpse")
        ts = formal_clock.to_ts(now)
        conn.execute(
            "INSERT INTO formal_pause (id, quiz_id, student, scope, client_token,"
            " started_at, resolved_at, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, NULL, ?)",
            (pause_id, quiz_id, student, "class" if student is None else "student",
             client_token, ts, ts),
        )
        row = conn.execute(
            "SELECT * FROM formal_pause WHERE id = ?", (pause_id,)
        ).fetchone()
        conn.commit()
        return _pause_public(row), True
    except Exception:
        conn.rollback()
        raise


def resolve_pause(
    conn: sqlite3.Connection, pause_id: str, quiz_id: str | None = None
) -> dict:
    """解除停表。重复解除返回既有结果。"""
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM formal_pause WHERE id = ?", (pause_id,)
        ).fetchone()
        if row is None:
            raise ApiError(404, "not_found", f"停表记录不存在: {pause_id}")
        if quiz_id is not None and row["quiz_id"] != quiz_id:
            raise ApiError(404, "not_found", f"停表记录不属于该小测: {pause_id}")
        if row["resolved_at"] is None:
            now = formal_clock.to_ts(formal_clock.utcnow())
            conn.execute(
                "UPDATE formal_pause SET resolved_at = ? WHERE id = ?",
                (now, pause_id),
            )
            row = conn.execute(
                "SELECT * FROM formal_pause WHERE id = ?", (pause_id,)
            ).fetchone()
        conn.commit()
        return _pause_public(row)
    except Exception:
        conn.rollback()
        raise


def list_pauses(conn: sqlite3.Connection, quiz_id: str) -> dict:
    _get_quiz(conn, quiz_id)
    rows = conn.execute(
        "SELECT * FROM formal_pause WHERE quiz_id = ? ORDER BY started_at, id",
        (quiz_id,),
    ).fetchall()
    return {"quiz_id": quiz_id, "pauses": [_pause_public(r) for r in rows]}
