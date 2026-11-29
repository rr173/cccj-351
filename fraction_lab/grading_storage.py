"""正式小测成绩：发布、勘误、申诉与版本的事务服务。

串行化约定与 formal_storage 一致：所有写操作在 ``BEGIN IMMEDIATE`` 事务内完成，
时刻统一取事务内的一次 ``formal_clock.utcnow()``。因此发布、勘误与裁决并发时，
成绩与申诉状态一起反映某个串行顺序：

- 同一空的勘误先改变规则分：该空的待裁决申诉在勘误事务内结束（需重提），
  之后的批准会因申诉已结束而被拒；
- 批准先落定：定分已写入成绩，之后的勘误重评必须兑现该定分。

评分只读收卷冻结快照（``formal_submission``），不改写任何收卷证据，
也不触碰普通练习与同伴互评的数据。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from . import formal_clock, formal_storage, grading, storage
from .schemas import ApiError

# 成绩版本成因
CAUSE_INITIAL = "initial"
CAUSE_ERRATA = "errata"
CAUSE_APPEAL = "appeal"

# 申诉状态机：pending -> approved | rejected | needs_resubmit（均为终态）
APPEAL_PENDING = "pending"
APPEAL_APPROVED = "approved"
APPEAL_REJECTED = "rejected"
APPEAL_NEEDS_RESUBMIT = "needs_resubmit"

TEACHER_CALLER = "teacher"


# --------------------------------------------------------------------------- #
# 装载辅助
# --------------------------------------------------------------------------- #
def _rubric_row(
    conn: sqlite3.Connection, quiz_id: str, version: int | None = None
) -> sqlite3.Row | None:
    if version is None:
        return conn.execute(
            "SELECT * FROM formal_rubric WHERE quiz_id = ?"
            " ORDER BY version DESC LIMIT 1",
            (quiz_id,),
        ).fetchone()
    return conn.execute(
        "SELECT * FROM formal_rubric WHERE quiz_id = ? AND version = ?",
        (quiz_id, version),
    ).fetchone()


def _grade_version_row(
    conn: sqlite3.Connection, quiz_id: str, version: int | None = None
) -> sqlite3.Row | None:
    if version is None:
        return conn.execute(
            "SELECT * FROM formal_grade_version WHERE quiz_id = ?"
            " ORDER BY version DESC LIMIT 1",
            (quiz_id,),
        ).fetchone()
    return conn.execute(
        "SELECT * FROM formal_grade_version WHERE quiz_id = ? AND version = ?",
        (quiz_id, version),
    ).fetchone()


def _reports(conn: sqlite3.Connection, version_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM formal_grade_report WHERE version_id = ? ORDER BY student",
        (version_id,),
    ).fetchall()


def _report_for(
    conn: sqlite3.Connection, version_id: str, student: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM formal_grade_report WHERE version_id = ? AND student = ?",
        (version_id, student),
    ).fetchone()


def _approved_appeals(conn: sqlite3.Connection, quiz_id: str) -> dict[tuple[str, str], sqlite3.Row]:
    rows = conn.execute(
        "SELECT * FROM formal_appeal WHERE quiz_id = ? AND state = ?",
        (quiz_id, APPEAL_APPROVED),
    ).fetchall()
    return {(r["student"], r["blank_id"]): r for r in rows}


def _pending_appeals(conn: sqlite3.Connection, quiz_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM formal_appeal WHERE quiz_id = ? AND state = ?"
        " ORDER BY created_at, id",
        (quiz_id, APPEAL_PENDING),
    ).fetchall()


def _snapshot_entries(
    conn: sqlite3.Connection, quiz_id: str, student: str
) -> list[dict] | None:
    """该生收卷冻结快照的 entries；未入场（缺考）返回 None。"""
    row = conn.execute(
        "SELECT snapshot_json FROM formal_submission WHERE quiz_id = ? AND student = ?",
        (quiz_id, student),
    ).fetchone()
    if row is None:
        return None
    return json.loads(row["snapshot_json"])["entries"]


def _blank_cards(schema) -> dict[str, set[str]]:
    return {bid: set(blank.cards) for bid, blank in schema.blanks.items()}


# --------------------------------------------------------------------------- #
# 幂等：同一调用者在同一小测内重送同标识同内容返回原操作结果，异内容拒绝
# --------------------------------------------------------------------------- #
def _fingerprint(payload: dict) -> str:
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _idempotent_lookup(
    conn: sqlite3.Connection, quiz_id: str, caller: str,
    token: str | None, fingerprint: str,
) -> dict | None:
    if token is None:
        return None
    row = conn.execute(
        "SELECT * FROM formal_idempotency WHERE quiz_id = ? AND caller = ?"
        " AND client_token = ?",
        (quiz_id, caller, token),
    ).fetchone()
    if row is None:
        return None
    if row["request_hash"] != fingerprint:
        raise ApiError(
            409, "idempotency_conflict",
            "请求标识已被同一调用者在本小测内用于不同内容；请更换标识或重送原内容",
        )
    return json.loads(row["result_json"])


def _idempotent_store(
    conn: sqlite3.Connection, quiz_id: str, caller: str,
    token: str | None, fingerprint: str, result: dict,
) -> None:
    if token is None:
        return
    conn.execute(
        "INSERT INTO formal_idempotency (quiz_id, caller, client_token, request_hash,"
        " result_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (quiz_id, caller, token, fingerprint,
         json.dumps(result, ensure_ascii=False),
         formal_clock.to_ts(formal_clock.utcnow())),
    )


# --------------------------------------------------------------------------- #
# 视图
# --------------------------------------------------------------------------- #
def _report_public(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "student": row["student"],
        "status": row["status"],
        "total": row["total"],
        "items": json.loads(row["items_json"]),
    }


def _version_brief(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "grade_version": row["version"],
        "cause": row["cause"],
        "rubric_version": row["rubric_version"],
        "ref_id": row["ref_id"],
        "created_at": row["created_at"],
    }


def _version_view(conn: sqlite3.Connection, quiz_id: str, row: sqlite3.Row) -> dict[str, Any]:
    out = _version_brief(row)
    out["quiz_id"] = quiz_id
    out["reports"] = [_report_public(r) for r in _reports(conn, row["id"])]
    return out


def _appeal_public(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "quiz_id": row["quiz_id"],
        "student": row["student"],
        "blank_id": row["blank_id"],
        "report_version": row["report_version"],
        "reason": row["reason"],
        "state": row["state"],
        "ruling_score": row["ruling_score"],
        "ruling_reason": row["ruling_reason"],
        "ruled_at": row["ruled_at"],
        "created_at": row["created_at"],
    }


# --------------------------------------------------------------------------- #
# 评分与版本写入
# --------------------------------------------------------------------------- #
def _build_items(
    schema,
    entries: list[dict],
    maxima: dict[str, int],
    rules: dict[str, dict[str, int]],
    approved: dict[str, sqlite3.Row],
    rubric_version: int,
) -> list[dict]:
    """按冻结卷面逐空评分；已有批准裁决的空兑现定分并引用该次裁决。"""
    by_blank = {e.get("blank_id"): e for e in entries}
    items: list[dict] = []
    for bid in schema.blanks:
        entry = by_blank.get(bid) or {}
        value, state = entry.get("value"), entry.get("state")
        if bid in approved:
            appeal = approved[bid]
            items.append({
                "blank_id": bid,
                "value": value,
                "state": state,
                "score": appeal["ruling_score"],
                "max_score": maxima[bid],
                "source": {"type": "appeal", "appeal_id": appeal["id"]},
            })
        else:
            items.append({
                "blank_id": bid,
                "value": value,
                "state": state,
                "score": grading.score_blank(value, state, rules.get(bid, {})),
                "max_score": maxima[bid],
                "source": {"type": "rubric", "rubric_version": rubric_version},
            })
    return items


def _write_version(
    conn: sqlite3.Connection,
    quiz_id: str,
    cause: str,
    rubric_version: int,
    ref_id: str | None,
    reports: dict[str, dict],
    ts: str,
) -> sqlite3.Row:
    """落一个新的成绩版本与全班成绩单（reports 须覆盖名册全体）。返回版本行。"""
    current = _grade_version_row(conn, quiz_id)
    version = 1 if current is None else current["version"] + 1
    version_id = storage._new_id("fgv")
    conn.execute(
        "INSERT INTO formal_grade_version (id, quiz_id, version, cause, rubric_version,"
        " ref_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (version_id, quiz_id, version, cause, rubric_version, ref_id, ts),
    )
    for student, rep in reports.items():
        conn.execute(
            "INSERT INTO formal_grade_report (id, version_id, quiz_id, student, status,"
            " total, items_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (storage._new_id("fgr"), version_id, quiz_id, student, rep["status"],
             rep["total"], json.dumps(rep["items"], ensure_ascii=False), ts),
        )
    return _grade_version_row(conn, quiz_id, version)


def _grade_reports(
    conn: sqlite3.Connection,
    quiz_id: str,
    schema,
    maxima: dict[str, int],
    rules: dict[str, dict[str, int]],
    rubric_version: int,
) -> dict[str, dict]:
    """按名册逐生评分：已收卷按冻结快照评分，未入场记缺考；批准的裁决兑现定分。"""
    approved = _approved_appeals(conn, quiz_id)
    reports: dict[str, dict] = {}
    for r in formal_storage._roster(conn, quiz_id):
        student = r["student"]
        entries = _snapshot_entries(conn, quiz_id, student)
        if entries is None:
            reports[student] = {"status": "absent", "total": None, "items": []}
            continue
        student_approved = {
            blank: ap for (s, blank), ap in approved.items() if s == student
        }
        items = _build_items(
            schema, entries, maxima, rules, student_approved, rubric_version
        )
        reports[student] = {
            "status": "graded",
            "total": sum(i["score"] for i in items),
            "items": items,
        }
    return reports


# --------------------------------------------------------------------------- #
# 教师端：首次发布
# --------------------------------------------------------------------------- #
def publish_grades(
    conn: sqlite3.Connection, quiz_id: str, payload: dict, caller: str = TEACHER_CALLER
) -> tuple[dict, bool]:
    """首次发布成绩。返回 (视图, 是否新建)；同标识同内容重送返回首次结果。

    前提：入场窗口已结束，且所有入场学生均已收卷（先到期的卷在本事务内
    按实际到期时刻结算收卷，即使此前无人查询）。未入场者记缺考。
    """
    token = payload.get("client_token")
    fingerprint = _fingerprint({
        "op": "publish",
        "max_scores": payload.get("max_scores"),
        "card_scores": payload.get("card_scores") or {},
    })
    try:
        conn.execute("BEGIN IMMEDIATE")
        quiz = formal_storage._get_quiz(conn, quiz_id)
        replay = _idempotent_lookup(conn, quiz_id, caller, token, fingerprint)
        if replay is not None:
            conn.commit()
            return replay, False
        if _rubric_row(conn, quiz_id) is not None:
            raise ApiError(409, "already_published", "成绩已首次发布；如需修正请提交勘误")

        now = formal_clock.utcnow()
        entry_end = formal_clock.parse_ts(quiz["entry_end"])
        if now < entry_end:
            raise ApiError(409, "entry_window_open", "入场窗口尚未结束，不能发布成绩")
        # 先到期的卷按实际到期时刻收卷，再检查是否全部收齐。
        formal_storage._settle_quiz_in_tx(conn, quiz, now)
        pending = conn.execute(
            "SELECT COUNT(*) AS c FROM formal_paper WHERE quiz_id = ? AND status = ?",
            (quiz_id, formal_storage.IN_PROGRESS),
        ).fetchone()["c"]
        if pending:
            raise ApiError(
                409, "papers_pending",
                f"仍有 {pending} 份已入场答卷未收卷，不能发布成绩",
            )

        schema = storage._load_schema(conn, quiz["worksheet_id"])
        try:
            maxima, rules = grading.validate_rubric(
                _blank_cards(schema),
                payload.get("max_scores"),
                payload.get("card_scores") or {},
            )
        except grading.GradingError as exc:
            raise ApiError(422, "invalid_rubric", str(exc))

        ts = formal_clock.to_ts(now)
        rubric_id = storage._new_id("frb")
        conn.execute(
            "INSERT INTO formal_rubric (id, quiz_id, version, kind, max_json, rules_json,"
            " base_version, created_at) VALUES (?, ?, 1, ?, ?, ?, NULL, ?)",
            (rubric_id, quiz_id, CAUSE_INITIAL,
             json.dumps(maxima, ensure_ascii=False),
             json.dumps(rules, ensure_ascii=False), ts),
        )
        reports = _grade_reports(conn, quiz_id, schema, maxima, rules, 1)
        version_row = _write_version(
            conn, quiz_id, CAUSE_INITIAL, 1, rubric_id, reports, ts
        )
        result = _version_view(conn, quiz_id, version_row)
        _idempotent_store(conn, quiz_id, caller, token, fingerprint, result)
        conn.commit()
        return result, True
    except Exception:
        conn.rollback()
        raise


# --------------------------------------------------------------------------- #
# 教师端：勘误（以现行细则为基础修改部分空的给分规则，一次向全班发布）
# --------------------------------------------------------------------------- #
def create_errata(
    conn: sqlite3.Connection, quiz_id: str, payload: dict, caller: str = TEACHER_CALLER
) -> tuple[dict, bool]:
    """发布勘误。返回 (视图, 是否新建)。

    - 满分自首次发布后固定，勘误只改卡片给分规则；
    - 须基于现行细则版本：已有另一版细则发布时拒绝基于旧细则的勘误；
      申诉裁决不产生新细则版本，因此不会使勘误过期；
    - 已批准的裁决定分在新一版成绩中继续兑现；
    - 待裁决申诉所针对的空按细则算出的分数改变时，该申诉结束并标为
      需重提（终态，即使之后分数改回也不能再裁决）；其余待裁决申诉继续有效。
    """
    token = payload.get("client_token")
    fingerprint = _fingerprint({
        "op": "errata",
        "base_rubric_version": payload.get("base_rubric_version"),
        "changes": payload.get("changes") or {},
    })
    try:
        conn.execute("BEGIN IMMEDIATE")
        quiz = formal_storage._get_quiz(conn, quiz_id)
        replay = _idempotent_lookup(conn, quiz_id, caller, token, fingerprint)
        if replay is not None:
            conn.commit()
            return replay, False
        current = _rubric_row(conn, quiz_id)
        if current is None:
            raise ApiError(409, "not_published", "尚未首次发布成绩，不能提交勘误")
        base = payload.get("base_rubric_version")
        if base != current["version"]:
            raise ApiError(
                409, "stale_rubric_base",
                f"勘误须基于现行细则版本 {current['version']}，本请求基于 {base}；"
                "已有另一版细则发布，请按最新细则重新提交",
            )

        now = formal_clock.utcnow()
        # 防御性结算：首次发布后入场窗口已关闭，不会再来新卷。
        formal_storage._settle_quiz_in_tx(conn, quiz, now)
        schema = storage._load_schema(conn, quiz["worksheet_id"])
        maxima = json.loads(current["max_json"])
        current_rules = json.loads(current["rules_json"])
        try:
            new_rules = grading.apply_errata(
                _blank_cards(schema), maxima, current_rules, payload.get("changes") or {}
            )
        except grading.GradingError as exc:
            raise ApiError(422, "invalid_rubric", str(exc))

        ts = formal_clock.to_ts(now)
        new_rubric_version = current["version"] + 1
        rubric_id = storage._new_id("frb")
        conn.execute(
            "INSERT INTO formal_rubric (id, quiz_id, version, kind, max_json, rules_json,"
            " base_version, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (rubric_id, quiz_id, new_rubric_version, CAUSE_ERRATA,
             json.dumps(maxima, ensure_ascii=False),
             json.dumps(new_rules, ensure_ascii=False),
             current["version"], ts),
        )

        # 待裁决申诉：所针对的空按细则算出的分数改变 → 结束并标为需重提。
        closed: list[str] = []
        for appeal in _pending_appeals(conn, quiz_id):
            entries = _snapshot_entries(conn, quiz_id, appeal["student"]) or []
            entry = next(
                (e for e in entries if e.get("blank_id") == appeal["blank_id"]), {}
            )
            value, state = entry.get("value"), entry.get("state")
            old_score = grading.score_blank(
                value, state, current_rules.get(appeal["blank_id"], {})
            )
            new_score = grading.score_blank(
                value, state, new_rules.get(appeal["blank_id"], {})
            )
            if old_score != new_score:
                conn.execute(
                    "UPDATE formal_appeal SET state = ? WHERE id = ?",
                    (APPEAL_NEEDS_RESUBMIT, appeal["id"]),
                )
                closed.append(appeal["id"])

        reports = _grade_reports(
            conn, quiz_id, schema, maxima, new_rules, new_rubric_version
        )
        version_row = _write_version(
            conn, quiz_id, CAUSE_ERRATA, new_rubric_version, rubric_id, reports, ts
        )
        result = _version_view(conn, quiz_id, version_row)
        result["needs_resubmit_appeals"] = closed
        _idempotent_store(conn, quiz_id, caller, token, fingerprint, result)
        conn.commit()
        return result, True
    except Exception:
        conn.rollback()
        raise


# --------------------------------------------------------------------------- #
# 学生端：申诉
# --------------------------------------------------------------------------- #
def submit_appeal(
    conn: sqlite3.Connection, quiz_id: str, student: str, payload: dict
) -> tuple[dict, bool]:
    """学生对本人当前成绩单上的一个空提交申诉。返回 (视图, 是否新建)。"""
    token = payload.get("client_token")
    fingerprint = _fingerprint({
        "op": "appeal",
        "blank_id": payload.get("blank_id"),
        "report_version": payload.get("report_version"),
        "reason": payload.get("reason"),
    })
    try:
        conn.execute("BEGIN IMMEDIATE")
        quiz = formal_storage._get_quiz(conn, quiz_id)
        replay = _idempotent_lookup(conn, quiz_id, student, token, fingerprint)
        if replay is not None:
            conn.commit()
            return replay, False
        roster = {r["student"] for r in formal_storage._roster(conn, quiz_id)}
        if student not in roster:
            raise ApiError(403, "not_in_roster", f"学生 {student} 不在本次小测名册内")
        version_row = _grade_version_row(conn, quiz_id)
        if version_row is None:
            raise ApiError(409, "not_published", "成绩尚未发布，不能提交申诉")
        schema = storage._load_schema(conn, quiz["worksheet_id"])
        blank_id = payload["blank_id"]
        if blank_id not in schema.blanks:
            raise ApiError(422, "unknown_blank", f"未知空: {blank_id}")
        if payload["report_version"] != version_row["version"]:
            raise ApiError(
                409, "stale_report_version",
                f"申诉须基于当前成绩版本 {version_row['version']}，"
                f"本请求基于 {payload['report_version']}；请查看最新成绩单后重提",
            )
        report = _report_for(conn, version_row["id"], student)
        if report is None or report["status"] != "graded":
            raise ApiError(409, "not_graded", "缺考无成绩，不能提交申诉")
        approved = conn.execute(
            "SELECT id FROM formal_appeal WHERE quiz_id = ? AND student = ?"
            " AND blank_id = ? AND state = ?",
            (quiz_id, student, blank_id, APPEAL_APPROVED),
        ).fetchone()
        if approved is not None:
            raise ApiError(
                409, "blank_finalized",
                "该空已有批准的裁决定分，以此为准，不再受理新申诉",
            )
        pending = conn.execute(
            "SELECT id FROM formal_appeal WHERE quiz_id = ? AND student = ?"
            " AND blank_id = ? AND state = ?",
            (quiz_id, student, blank_id, APPEAL_PENDING),
        ).fetchone()
        if pending is not None:
            raise ApiError(409, "appeal_pending", "该空已有一宗待裁决申诉")

        ts = formal_clock.to_ts(formal_clock.utcnow())
        appeal_id = storage._new_id("fap")
        conn.execute(
            "INSERT INTO formal_appeal (id, quiz_id, student, blank_id, report_version,"
            " reason, state, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (appeal_id, quiz_id, student, blank_id, payload["report_version"],
             payload["reason"], APPEAL_PENDING, ts),
        )
        row = conn.execute(
            "SELECT * FROM formal_appeal WHERE id = ?", (appeal_id,)
        ).fetchone()
        result = _appeal_public(row)
        _idempotent_store(conn, quiz_id, student, token, fingerprint, result)
        conn.commit()
        return result, True
    except Exception:
        conn.rollback()
        raise


# --------------------------------------------------------------------------- #
# 教师端：裁决（驳回或定分；批准产生新成绩版本）
# --------------------------------------------------------------------------- #
def rule_appeal(
    conn: sqlite3.Connection, quiz_id: str, appeal_id: str,
    payload: dict, caller: str = TEACHER_CALLER,
) -> tuple[dict, bool]:
    """裁决一宗待裁决申诉。返回 (视图, 是否新裁决)。

    批准即更新该生正式成绩（产生新成绩版本），此后该空以定分为准；
    驳回不产生成绩版本。两种裁决都须附理由。
    """
    token = payload.get("client_token")
    decision = payload["decision"]
    fingerprint = _fingerprint({
        "op": "ruling",
        "appeal_id": appeal_id,
        "decision": decision,
        "score": payload.get("score"),
        "ruling_reason": payload.get("ruling_reason"),
    })
    try:
        conn.execute("BEGIN IMMEDIATE")
        quiz = formal_storage._get_quiz(conn, quiz_id)
        replay = _idempotent_lookup(conn, quiz_id, caller, token, fingerprint)
        if replay is not None:
            conn.commit()
            return replay, False
        appeal = conn.execute(
            "SELECT * FROM formal_appeal WHERE id = ?", (appeal_id,)
        ).fetchone()
        if appeal is None or appeal["quiz_id"] != quiz_id:
            raise ApiError(404, "not_found", f"申诉不存在: {appeal_id}")
        if appeal["state"] != APPEAL_PENDING:
            raise ApiError(
                409, "appeal_closed",
                f"申诉已结束（状态 {appeal['state']}），不能再裁决",
            )
        rubric = _rubric_row(conn, quiz_id)
        maxima = json.loads(rubric["max_json"])
        if decision == "approve":
            try:
                score: int | None = grading.check_score(
                    payload.get("score"), maxima[appeal["blank_id"]],
                    f"空 {appeal['blank_id']} 的裁决定分",
                )
            except grading.GradingError as exc:
                raise ApiError(422, "invalid_score", str(exc))
        else:
            if payload.get("score") is not None:
                raise ApiError(422, "invalid_score", "驳回裁决不能携带分数")
            score = None

        ts = formal_clock.to_ts(formal_clock.utcnow())
        new_state = APPEAL_APPROVED if decision == "approve" else APPEAL_REJECTED
        conn.execute(
            "UPDATE formal_appeal SET state = ?, ruling_score = ?, ruling_reason = ?,"
            " ruled_at = ? WHERE id = ?",
            (new_state, score, payload["ruling_reason"], ts, appeal_id),
        )

        new_version = None
        if decision == "approve":
            # 以当前成绩版本为基础，仅更新该生该空为定分并引用本次裁决。
            version_row = _grade_version_row(conn, quiz_id)
            reports: dict[str, dict] = {}
            for rep in _reports(conn, version_row["id"]):
                items = json.loads(rep["items_json"])
                total = rep["total"]
                if rep["student"] == appeal["student"] and rep["status"] == "graded":
                    for item in items:
                        if item["blank_id"] == appeal["blank_id"]:
                            item["score"] = score
                            item["source"] = {"type": "appeal", "appeal_id": appeal_id}
                    total = sum(i["score"] for i in items)
                reports[rep["student"]] = {
                    "status": rep["status"], "total": total, "items": items,
                }
            new_version = _write_version(
                conn, quiz_id, CAUSE_APPEAL, rubric["version"], appeal_id, reports, ts
            )

        appeal = conn.execute(
            "SELECT * FROM formal_appeal WHERE id = ?", (appeal_id,)
        ).fetchone()
        result = {
            "appeal": _appeal_public(appeal),
            "grade_version": None if new_version is None else new_version["version"],
        }
        _idempotent_store(conn, quiz_id, caller, token, fingerprint, result)
        conn.commit()
        return result, True
    except Exception:
        conn.rollback()
        raise


# --------------------------------------------------------------------------- #
# 查询：教师看全班，学生看本人
# --------------------------------------------------------------------------- #
def get_grading(conn: sqlite3.Connection, quiz_id: str) -> dict:
    """教师视图：当前细则、当前成绩版本的全班成绩单与申诉统计。"""
    try:
        conn.execute("BEGIN")
        quiz = formal_storage._get_quiz(conn, quiz_id)
        rubric = _rubric_row(conn, quiz_id)
        version_row = _grade_version_row(conn, quiz_id)
        out: dict[str, Any] = {
            "quiz_id": quiz_id,
            "published": rubric is not None,
            "rubric_version": None if rubric is None else rubric["version"],
            "grade_version": None if version_row is None else version_row["version"],
            "max_scores": None if rubric is None else json.loads(rubric["max_json"]),
            "card_scores": None if rubric is None else json.loads(rubric["rules_json"]),
            "reports": [],
            "appeals": {"pending": 0, "approved": 0, "rejected": 0, "needs_resubmit": 0},
        }
        if version_row is not None:
            out["reports"] = [_report_public(r) for r in _reports(conn, version_row["id"])]
        for row in conn.execute(
            "SELECT state, COUNT(*) AS c FROM formal_appeal WHERE quiz_id = ?"
            " GROUP BY state",
            (quiz_id,),
        ).fetchall():
            out["appeals"][row["state"]] = row["c"]
        conn.commit()
        return out
    except Exception:
        conn.rollback()
        raise


def list_versions(conn: sqlite3.Connection, quiz_id: str) -> dict:
    formal_storage._get_quiz(conn, quiz_id)
    rows = conn.execute(
        "SELECT * FROM formal_grade_version WHERE quiz_id = ? ORDER BY version",
        (quiz_id,),
    ).fetchall()
    return {"quiz_id": quiz_id, "versions": [_version_brief(r) for r in rows]}


def get_version(conn: sqlite3.Connection, quiz_id: str, version: int) -> dict:
    """教师视图：指定成绩版本的全班成绩单（分项、总分与分数来源）。"""
    try:
        conn.execute("BEGIN")
        formal_storage._get_quiz(conn, quiz_id)
        row = _grade_version_row(conn, quiz_id, version)
        if row is None:
            raise ApiError(404, "not_found", f"成绩版本不存在: {version}")
        out = _version_view(conn, quiz_id, row)
        conn.commit()
        return out
    except Exception:
        conn.rollback()
        raise


def list_appeals(
    conn: sqlite3.Connection, quiz_id: str, state: str | None = None
) -> dict:
    """教师视图：本小测全部申诉（可按状态过滤）。"""
    formal_storage._get_quiz(conn, quiz_id)
    if state is None:
        rows = conn.execute(
            "SELECT * FROM formal_appeal WHERE quiz_id = ? ORDER BY created_at, id",
            (quiz_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM formal_appeal WHERE quiz_id = ? AND state = ?"
            " ORDER BY created_at, id",
            (quiz_id, state),
        ).fetchall()
    return {"quiz_id": quiz_id, "appeals": [_appeal_public(r) for r in rows]}


def get_my_grade(
    conn: sqlite3.Connection, quiz_id: str, student: str, version: int | None = None
) -> dict:
    """学生视图：本人已发布成绩；version 缺省为当前版本，可查阅本人旧版成绩。"""
    try:
        conn.execute("BEGIN")
        quiz = formal_storage._get_quiz(conn, quiz_id)
        roster = {r["student"] for r in formal_storage._roster(conn, quiz_id)}
        if student not in roster:
            raise ApiError(403, "not_in_roster", f"学生 {student} 不在本次小测名册内")
        version_row = _grade_version_row(conn, quiz_id, version)
        if version_row is None:
            if version is None:
                raise ApiError(404, "not_published", "成绩尚未发布")
            raise ApiError(404, "not_found", f"成绩版本不存在: {version}")
        report = _report_for(conn, version_row["id"], student)
        out = {
            "quiz_id": quiz_id,
            "student": student,
            "grade_version": version_row["version"],
            "rubric_version": version_row["rubric_version"],
            "cause": version_row["cause"],
            "report": _report_public(report),
        }
        conn.commit()
        return out
    except Exception:
        conn.rollback()
        raise


def list_my_appeals(conn: sqlite3.Connection, quiz_id: str, student: str) -> dict:
    """学生视图：本人申诉及处理结果。"""
    formal_storage._get_quiz(conn, quiz_id)
    roster = {r["student"] for r in formal_storage._roster(conn, quiz_id)}
    if student not in roster:
        raise ApiError(403, "not_in_roster", f"学生 {student} 不在本次小测名册内")
    rows = conn.execute(
        "SELECT * FROM formal_appeal WHERE quiz_id = ? AND student = ?"
        " ORDER BY created_at, id",
        (quiz_id, student),
    ).fetchall()
    return {"quiz_id": quiz_id, "appeals": [_appeal_public(r) for r in rows]}
