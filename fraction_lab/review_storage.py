"""同伴互评：互评轮、回避关系、派单、评语与发布的事务服务。

串行化约定与 storage.py 一致：所有写操作在 BEGIN IMMEDIATE 事务内完成，
回避关系修改与派单重排在同一事务提交，因此教师看到的永远是
“新回避关系 + 新派单”或“旧回避关系 + 旧派单”，不会出现错位组合。
只读的多语句查询包在显式事务里，保证读到同一快照。
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from . import review
from .schemas import ApiError
from .storage import _new_id, _now

REVIEWERS_PER_PAPER = 2

# 派单状态机：open -> claimed -> submitted；任何活跃态可因失去资格或被调换转 cancelled（终态）。
OPEN = "open"
CLAIMED = "claimed"
SUBMITTED = "submitted"
CANCELLED = "cancelled"


# --------------------------------------------------------------------------- #
# 装载辅助
# --------------------------------------------------------------------------- #
def _get_round(conn: sqlite3.Connection, round_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM review_round WHERE id = ?", (round_id,)
    ).fetchone()
    if row is None:
        raise ApiError(404, "not_found", f"互评轮不存在: {round_id}")
    return row


def _get_assignment(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM review_assignment WHERE id = ?", (task_id,)
    ).fetchone()
    if row is None:
        raise ApiError(404, "not_found", f"互评任务不存在: {task_id}")
    return row


def _round_students(conn: sqlite3.Connection, round_id: str) -> dict[str, int]:
    rows = conn.execute(
        "SELECT student, quota FROM review_quota WHERE round_id = ?", (round_id,)
    ).fetchall()
    return {r["student"]: r["quota"] for r in rows}


def _round_papers(conn: sqlite3.Connection, round_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM review_paper WHERE round_id = ? ORDER BY created_at, id",
        (round_id,),
    ).fetchall()


def _avoidance_set(conn: sqlite3.Connection, round_id: str) -> set[tuple[str, str]]:
    rows = conn.execute(
        "SELECT student, author FROM review_avoidance WHERE round_id = ?", (round_id,)
    ).fetchall()
    return {(r["student"], r["author"]) for r in rows}


def _active_assignments(conn: sqlite3.Connection, round_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM review_assignment WHERE round_id = ? AND state != 'cancelled'"
        " ORDER BY created_at, id",
        (round_id,),
    ).fetchall()


def _eligible(reviewer: str, author: str, avoid: set[tuple[str, str]]) -> bool:
    """评阅资格：不能评自己的卷，且不在有向回避关系内。"""
    return reviewer != author and (reviewer, author) not in avoid


def _paper_snapshot(conn: sqlite3.Connection, method_id: str) -> dict | None:
    row = conn.execute(
        "SELECT snapshot_json FROM submission WHERE method_id = ?"
        " ORDER BY created_at DESC LIMIT 1",
        (method_id,),
    ).fetchone()
    return None if row is None else json.loads(row["snapshot_json"])


# --------------------------------------------------------------------------- #
# 派单重排（在调用方事务内执行）
# --------------------------------------------------------------------------- #
def _cancel_assignment(
    conn: sqlite3.Connection, assignment: sqlite3.Row, reason: str, now: str
) -> None:
    conn.execute(
        "UPDATE review_assignment SET state = 'cancelled', cancel_reason = ?,"
        " cancelled_at = ? WHERE id = ?",
        (reason, now, assignment["id"]),
    )


def _reassign(conn: sqlite3.Connection, round_id: str, now: str) -> None:
    """按当前约束重排派单：最大覆盖名额，并列时最多保留未认领派单。

    - 失去资格的活跃任务（含已认领/已交评语）即时取消，评语随任务退出本轮结果；
    - 仍合格的已认领/已交评语任务钉住不动，继续占用评阅人额度；
    - 被调换的未认领任务取消且不可继续使用；重新获派一律发新任务。
    """
    papers = _round_papers(conn, round_id)
    quotas = _round_students(conn, round_id)
    avoid = _avoidance_set(conn, round_id)
    author_of = {p["id"]: p["author"] for p in papers}

    # 1) 失去资格的活跃任务即时失效。
    kept: list[sqlite3.Row] = []
    for a in _active_assignments(conn, round_id):
        if a["reviewer"] not in quotas or not _eligible(
            a["reviewer"], author_of[a["paper_id"]], avoid
        ):
            _cancel_assignment(conn, a, "lost_eligibility", now)
        else:
            kept.append(a)

    # 2) 已认领/已交评语且仍合格的任务钉住，预先扣减额度与名额。
    pinned = [a for a in kept if a["state"] in (CLAIMED, SUBMITTED)]
    open_asg = [a for a in kept if a["state"] == OPEN]
    pinned_pairs = {(a["reviewer"], a["paper_id"]) for a in pinned}

    rem_quota = dict(quotas)
    rem_slots = {p["id"]: REVIEWERS_PER_PAPER for p in papers}
    for a in pinned:
        rem_quota[a["reviewer"]] -= 1
        rem_slots[a["paper_id"]] -= 1

    keep_edges = {(a["reviewer"], a["paper_id"]) for a in open_asg}
    selected = review.assign_reviewers(
        reviewers=sorted(quotas),
        papers=sorted(author_of),
        quota=rem_quota,
        slots=rem_slots,
        eligible=lambda r, p: (r, p) not in pinned_pairs
        and _eligible(r, author_of[p], avoid),
        keep=keep_edges,
    )

    # 3) 被调换的未认领任务取消（旧任务不可继续使用）。
    for a in open_asg:
        if (a["reviewer"], a["paper_id"]) not in selected:
            _cancel_assignment(conn, a, "reassigned", now)

    # 4) 新派单。同一评阅人再次获派也发新任务，不复用已取消的旧任务。
    for r, p in sorted(selected):
        if (r, p) in keep_edges:
            continue  # 保留的未认领派单，原样不动
        conn.execute(
            "INSERT INTO review_assignment (id, round_id, paper_id, reviewer, state,"
            " created_at) VALUES (?, ?, ?, ?, 'open', ?)",
            (_new_id("ra"), round_id, p, r, now),
        )


# --------------------------------------------------------------------------- #
# 教师端
# --------------------------------------------------------------------------- #
def create_round(
    conn: sqlite3.Connection,
    worksheet_id: str,
    method_ids: list[str],
    quotas: dict[str, int],
) -> dict:
    ws = conn.execute(
        "SELECT id FROM worksheet WHERE id = ?", (worksheet_id,)
    ).fetchone()
    if ws is None:
        raise ApiError(404, "not_found", f"题单不存在: {worksheet_id}")
    if len(set(method_ids)) != len(method_ids):
        raise ApiError(422, "duplicate_method", "入选方法列表存在重复")

    try:
        conn.execute("BEGIN IMMEDIATE")
        picked: list[tuple[str, str]] = []  # (method_id, author)
        seen_authors: set[str] = set()
        for mid in method_ids:
            m = conn.execute(
                "SELECT * FROM method WHERE id = ?", (mid,)
            ).fetchone()
            if m is None:
                raise ApiError(404, "not_found", f"方法不存在: {mid}")
            if m["worksheet_id"] != worksheet_id:
                raise ApiError(
                    422, "worksheet_mismatch",
                    f"方法 {mid} 不属于题单 {worksheet_id}，互评须在同一题单内进行",
                )
            if m["formal"]:
                raise ApiError(
                    422, "formal_paper",
                    f"方法 {mid} 属于正式小测答卷，不能送入同伴互评",
                )
            if m["status"] != "submitted":
                raise ApiError(
                    422, "method_not_submitted",
                    f"方法 {mid} 尚未交卷，只有已交卷方法才能入选互评",
                )
            att = conn.execute(
                "SELECT student FROM attempt WHERE id = ?", (m["attempt_id"],)
            ).fetchone()
            author = att["student"]
            if author in seen_authors:
                raise ApiError(
                    422, "duplicate_author",
                    f"学生 {author} 已有一份方法入选，每位学生至多入选一份",
                )
            seen_authors.add(author)
            picked.append((mid, author))

        authors = {a for _, a in picked}
        if set(quotas) != authors:
            raise ApiError(
                422, "quota_mismatch",
                "评阅上限必须恰好覆盖全部入选学生: "
                + ", ".join(sorted(authors)),
            )

        now = _now()
        round_id = _new_id("rr")
        conn.execute(
            "INSERT INTO review_round (id, worksheet_id, status, created_at)"
            " VALUES (?, ?, 'open', ?)",
            (round_id, worksheet_id, now),
        )
        for mid, author in picked:
            conn.execute(
                "INSERT INTO review_paper (id, round_id, method_id, author, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (_new_id("rp"), round_id, mid, author, now),
            )
        for student, quota in quotas.items():
            conn.execute(
                "INSERT INTO review_quota (round_id, student, quota) VALUES (?, ?, ?)",
                (round_id, student, quota),
            )
        _reassign(conn, round_id, now)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return get_round_detail(conn, round_id)


def list_rounds(conn: sqlite3.Connection, worksheet_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT id, status, created_at, published_at FROM review_round"
        " WHERE worksheet_id = ? ORDER BY created_at, id",
        (worksheet_id,),
    ).fetchall()
    return [
        {
            "id": r["id"],
            "worksheet_id": worksheet_id,
            "status": r["status"],
            "created_at": r["created_at"],
            "published_at": r["published_at"],
        }
        for r in rows
    ]


def get_round_detail(conn: sqlite3.Connection, round_id: str) -> dict:
    """教师视图：配额使用、回避关系、每份卷的派单与缺额、有效评语。"""
    try:
        conn.execute("BEGIN")
        rnd = _get_round(conn, round_id)
        quotas = _round_students(conn, round_id)
        papers = _round_papers(conn, round_id)
        avoid = _avoidance_set(conn, round_id)
        active = _active_assignments(conn, round_id)
        comment_rows = conn.execute(
            "SELECT c.* FROM review_comment c"
            " JOIN review_assignment a ON c.assignment_id = a.id"
            " WHERE a.round_id = ? AND a.state = 'submitted'",
            (round_id,),
        ).fetchall()
        comments_by_asg = {r["assignment_id"]: r for r in comment_rows}

        by_paper: dict[str, list[sqlite3.Row]] = {p["id"]: [] for p in papers}
        assigned_by = {s: 0 for s in quotas}
        submitted_by = {s: 0 for s in quotas}
        for a in active:
            by_paper[a["paper_id"]].append(a)
            assigned_by[a["reviewer"]] += 1
            if a["state"] == SUBMITTED:
                submitted_by[a["reviewer"]] += 1

        paper_views = []
        for p in papers:
            asgs = by_paper[p["id"]]
            valid_comments = sum(1 for a in asgs if a["state"] == SUBMITTED)
            paper_views.append({
                "id": p["id"],
                "method_id": p["method_id"],
                "author": p["author"],
                "required_reviewers": REVIEWERS_PER_PAPER,
                "assigned": len(asgs),
                "missing": max(0, REVIEWERS_PER_PAPER - len(asgs)),
                "valid_comments": valid_comments,
                "assignments": [
                    {
                        "id": a["id"],
                        "reviewer": a["reviewer"],
                        "state": a["state"],
                        "claimed_at": a["claimed_at"],
                        "comment": None
                        if a["id"] not in comments_by_asg
                        else {
                            "content": comments_by_asg[a["id"]]["content"],
                            "created_at": comments_by_asg[a["id"]]["created_at"],
                        },
                    }
                    for a in asgs
                ],
            })

        out = {
            "id": rnd["id"],
            "worksheet_id": rnd["worksheet_id"],
            "status": rnd["status"],
            "created_at": rnd["created_at"],
            "published_at": rnd["published_at"],
            "students": [
                {
                    "student": s,
                    "quota": quotas[s],
                    "assigned": assigned_by[s],
                    "submitted": submitted_by[s],
                }
                for s in sorted(quotas)
            ],
            "avoidances": [
                {"student": s, "author": a} for (s, a) in sorted(avoid)
            ],
            "papers": paper_views,
        }
        conn.commit()
        return out
    except Exception:
        conn.rollback()
        raise


def replace_avoidances(
    conn: sqlite3.Connection, round_id: str, pairs: list[dict[str, str]]
) -> dict:
    """整体替换回避关系，并在同一事务内重排派单。"""
    try:
        conn.execute("BEGIN IMMEDIATE")
        rnd = _get_round(conn, round_id)
        if rnd["status"] != "open":
            raise ApiError(409, "round_published", "本轮已发布，回避关系与派单已冻结")
        students = set(_round_students(conn, round_id))
        seen: set[tuple[str, str]] = set()
        for p in pairs:
            s, a = p["student"], p["author"]
            if s not in students:
                raise ApiError(422, "unknown_student", f"评阅人不在本轮学生内: {s}")
            if a not in students:
                raise ApiError(422, "unknown_student", f"作者不在本轮学生内: {a}")
            if (s, a) in seen:
                raise ApiError(
                    422, "duplicate_avoidance", f"回避关系重复: {s} -> {a}"
                )
            seen.add((s, a))

        now = _now()
        conn.execute(
            "DELETE FROM review_avoidance WHERE round_id = ?", (round_id,)
        )
        for s, a in sorted(seen):
            conn.execute(
                "INSERT INTO review_avoidance (round_id, student, author)"
                " VALUES (?, ?, ?)",
                (round_id, s, a),
            )
        _reassign(conn, round_id, now)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return get_round_detail(conn, round_id)


def publish_round(conn: sqlite3.Connection, round_id: str) -> dict:
    """发布本轮结果：每份卷必须恰好收满两条有效评语，发布后全部冻结。"""
    try:
        conn.execute("BEGIN IMMEDIATE")
        rnd = _get_round(conn, round_id)
        if rnd["status"] != "open":
            raise ApiError(409, "already_published", "本轮已经发布过，不能重复发布")
        papers = _round_papers(conn, round_id)
        counts = {p["id"]: 0 for p in papers}
        rows = conn.execute(
            "SELECT paper_id, COUNT(*) AS c FROM review_assignment"
            " WHERE round_id = ? AND state = 'submitted' GROUP BY paper_id",
            (round_id,),
        ).fetchall()
        for r in rows:
            counts[r["paper_id"]] = r["c"]
        author_of = {p["id"]: p["author"] for p in papers}
        short = [
            f"{author_of[pid]} 的卷还缺 {REVIEWERS_PER_PAPER - c} 条有效评语"
            for pid, c in counts.items()
            if c < REVIEWERS_PER_PAPER
        ]
        if short:
            raise ApiError(
                409, "incomplete_reviews",
                "仍有试卷未收满两条有效评语，不能发布: " + "；".join(short),
            )
        now = _now()
        conn.execute(
            "UPDATE review_round SET status = 'published', published_at = ?"
            " WHERE id = ?",
            (now, round_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return get_round_detail(conn, round_id)


# --------------------------------------------------------------------------- #
# 学生端
# --------------------------------------------------------------------------- #
def _task_public(conn: sqlite3.Connection, a: sqlite3.Row) -> dict[str, Any]:
    paper = conn.execute(
        "SELECT * FROM review_paper WHERE id = ?", (a["paper_id"],)
    ).fetchone()
    comment = conn.execute(
        "SELECT * FROM review_comment WHERE assignment_id = ?", (a["id"],)
    ).fetchone()
    return {
        "id": a["id"],
        "round_id": a["round_id"],
        "state": a["state"],
        "cancel_reason": a["cancel_reason"],
        "created_at": a["created_at"],
        "claimed_at": a["claimed_at"],
        "paper": {
            "id": paper["id"],
            "method_id": paper["method_id"],
            "author": paper["author"],
            "snapshot": _paper_snapshot(conn, paper["method_id"]),
        },
        "comment": None
        if comment is None
        else {
            "content": comment["content"],
            "created_at": comment["created_at"],
        },
    }


def list_my_tasks(conn: sqlite3.Connection, round_id: str, student: str) -> dict:
    try:
        conn.execute("BEGIN")
        rnd = _get_round(conn, round_id)
        rows = conn.execute(
            "SELECT * FROM review_assignment"
            " WHERE round_id = ? AND reviewer = ? AND state != 'cancelled'"
            " ORDER BY created_at, id",
            (round_id, student),
        ).fetchall()
        tasks = [_task_public(conn, r) for r in rows]
        conn.commit()
        return {"round_id": round_id, "status": rnd["status"], "tasks": tasks}
    except Exception:
        conn.rollback()
        raise


def get_task(conn: sqlite3.Connection, task_id: str, student: str) -> dict:
    try:
        conn.execute("BEGIN")
        a = _get_assignment(conn, task_id)
        if a["reviewer"] != student:
            raise ApiError(403, "forbidden", "只能查看本人的互评任务")
        out = _task_public(conn, a)
        conn.commit()
        return out
    except Exception:
        conn.rollback()
        raise


def claim_task(conn: sqlite3.Connection, task_id: str, student: str) -> dict:
    """认领任务。重送同一任务的认领返回既有结果，不多占名额。"""
    try:
        conn.execute("BEGIN IMMEDIATE")
        a = _get_assignment(conn, task_id)
        if a["reviewer"] != student:
            raise ApiError(403, "forbidden", "只能操作本人的互评任务")
        rnd = _get_round(conn, a["round_id"])
        if rnd["status"] != "open":
            raise ApiError(409, "round_closed", "本轮已发布，派单与评语已冻结")
        if a["state"] == CANCELLED:
            raise ApiError(
                409, "task_cancelled", "该任务已失效，不能继续使用；请查看新派单"
            )
        if a["state"] == OPEN:
            conn.execute(
                "UPDATE review_assignment SET state = 'claimed', claimed_at = ?"
                " WHERE id = ?",
                (_now(), task_id),
            )
        # claimed / submitted：重送认领，直接返回既有结果
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return get_task(conn, task_id, student)


def submit_comment(
    conn: sqlite3.Connection,
    task_id: str,
    student: str,
    content: str,
    client_token: str | None,
) -> tuple[dict, bool]:
    """提交评语。返回 (任务视图, 是否新建)。

    同一任务只留一条评语：重送相同内容或相同 client_token 返回既有结果；
    内容不同则拒绝，不多写评语。
    """
    try:
        conn.execute("BEGIN IMMEDIATE")
        a = _get_assignment(conn, task_id)
        if a["reviewer"] != student:
            raise ApiError(403, "forbidden", "只能操作本人的互评任务")
        rnd = _get_round(conn, a["round_id"])
        if rnd["status"] != "open":
            raise ApiError(409, "round_closed", "本轮已发布，派单与评语已冻结")
        if a["state"] == CANCELLED:
            raise ApiError(
                409, "task_cancelled", "该任务已失效，不能继续提交评语；请查看新派单"
            )
        if a["state"] == OPEN:
            raise ApiError(409, "task_not_claimed", "请先认领任务，再提交评语")

        existing = conn.execute(
            "SELECT * FROM review_comment WHERE assignment_id = ?", (task_id,)
        ).fetchone()
        if existing is not None:
            same_token = (
                client_token is not None
                and existing["client_token"] is not None
                and existing["client_token"] == client_token
            )
            if existing["content"] == content or same_token:
                conn.commit()  # 重送同一评语：返回既有结果，不多写
                return get_task(conn, task_id, student), False
            raise ApiError(
                409, "comment_conflict", "该任务已提交过评语，不能重复提交或改写"
            )

        now = _now()
        conn.execute(
            "INSERT INTO review_comment (id, assignment_id, round_id, paper_id,"
            " reviewer, content, client_token, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (_new_id("rc"), task_id, a["round_id"], a["paper_id"], student,
             content, client_token, now),
        )
        conn.execute(
            "UPDATE review_assignment SET state = 'submitted' WHERE id = ?",
            (task_id,),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return get_task(conn, task_id, student), True


def get_my_results(conn: sqlite3.Connection, round_id: str, student: str) -> dict:
    """作者读取自己试卷的发布结果（仅发布后可见）。"""
    try:
        conn.execute("BEGIN")
        rnd = _get_round(conn, round_id)
        paper = conn.execute(
            "SELECT * FROM review_paper WHERE round_id = ? AND author = ?",
            (round_id, student),
        ).fetchone()
        if paper is None:
            raise ApiError(403, "forbidden", "只有本轮作者可以读取自己的发布结果")
        if rnd["status"] != "published":
            raise ApiError(409, "not_published", "本轮尚未发布，评语暂不可见")
        rows = conn.execute(
            "SELECT c.* FROM review_comment c"
            " JOIN review_assignment a ON c.assignment_id = a.id"
            " WHERE a.round_id = ? AND a.paper_id = ? AND a.state = 'submitted'"
            " ORDER BY c.created_at, c.id",
            (round_id, paper["id"]),
        ).fetchall()
        out = {
            "round_id": round_id,
            "status": "published",
            "paper": {
                "id": paper["id"],
                "method_id": paper["method_id"],
                "author": paper["author"],
            },
            "comments": [
                {
                    "reviewer": r["reviewer"],
                    "content": r["content"],
                    "created_at": r["created_at"],
                }
                for r in rows
            ],
        }
        conn.commit()
        return out
    except Exception:
        conn.rollback()
        raise
