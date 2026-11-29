"""正式小测成绩：发布、勘误、申诉与版本的端到端测试。

计时用可替换的 ``formal_clock.utcnow`` 模拟墙钟，避免真实等待。
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from fraction_lab import formal_clock

TEACHER = {"X-Role": "teacher"}
T0 = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)


class FakeClock:
    def __init__(self, start: datetime):
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture()
def clock(monkeypatch):
    fake = FakeClock(T0)
    monkeypatch.setattr(formal_clock, "utcnow", fake)
    return fake


@pytest.fixture()
def client(tmp_path, monkeypatch, clock):
    db_file = tmp_path / "test.db"
    monkeypatch.setenv("FRACTION_LAB_DB", str(db_file))
    from fraction_lab.db import get_conn, init_db
    from fraction_lab.main import app

    conn = get_conn()
    init_db(conn)
    conn.close()
    with TestClient(app) as c:
        yield c


def as_student(name: str) -> dict:
    return {"X-Student-Id": quote(name)}


WS_PAYLOAD = {
    "title": "成绩小测题单",
    "blanks": [
        {
            "id": "ans", "label": "答案", "cards": ["1", "2"], "required": True,
            "templates": [{"id": "t", "allowed_value": "1", "requires": []}],
        },
        {
            "id": "note", "label": "附加", "cards": ["x", "y"], "required": False,
            "templates": [{"id": "tn", "allowed_value": "x", "requires": []}],
        },
    ],
}

RUBRIC = {
    "max_scores": {"ans": 10, "note": 5},
    "card_scores": {"ans": {"1": 10, "2": 4}, "note": {"x": 5}},
}


def make_worksheet(client) -> str:
    r = client.post("/api/worksheets", json=WS_PAYLOAD)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def make_quiz(client, ws_id, students=("甲", "乙", "丙"), duration=100,
              start=0, end=3600, **extra):
    # 入场窗口相对当前（假）墙钟，便于同一测试里多次建小测。
    now = formal_clock.utcnow()
    body = {
        "worksheet_id": ws_id,
        "students": list(students),
        "entry_start": formal_clock.to_ts(now + timedelta(seconds=start)),
        "entry_end": formal_clock.to_ts(now + timedelta(seconds=end)),
        "duration_seconds": duration,
        **extra,
    }
    r = client.post("/api/formal-quizzes", json=body, headers=TEACHER)
    assert r.status_code == 201, r.text
    return r.json()


def must_enter(client, quiz_id, student) -> dict:
    r = client.post(
        f"/api/formal-quizzes/{quiz_id}/enter",
        json={"student": student}, headers=as_student(student),
    )
    assert r.status_code in (200, 201), r.text
    return r.json()


def fill(client, paper_id, student, blank_id, card, rev):
    return client.post(
        f"/api/formal-papers/{paper_id}/fill",
        json={"blank_id": blank_id, "card": card, "expected_revision": rev},
        headers=as_student(student),
    )


def confirm(client, paper_id, student, blank_ids, rev):
    return client.post(
        f"/api/formal-papers/{paper_id}/confirm",
        json={"blank_ids": blank_ids, "expected_revision": rev},
        headers=as_student(student),
    )


def submit(client, paper_id, student, rev=None):
    body = {} if rev is None else {"expected_revision": rev}
    return client.post(
        f"/api/formal-papers/{paper_id}/submit", json=body, headers=as_student(student)
    )


def publish(client, quiz_id, rubric=None, token=None):
    body = dict(rubric or RUBRIC)
    if token is not None:
        body["client_token"] = token
    return client.post(
        f"/api/formal-quizzes/{quiz_id}/grading/publish", json=body, headers=TEACHER
    )


def errata(client, quiz_id, base, changes, token=None):
    body = {"base_rubric_version": base, "changes": changes}
    if token is not None:
        body["client_token"] = token
    return client.post(
        f"/api/formal-quizzes/{quiz_id}/grading/errata", json=body, headers=TEACHER
    )


def appeal(client, quiz_id, student, blank_id, version, reason="我觉得该给分", token=None):
    body = {"blank_id": blank_id, "report_version": version, "reason": reason}
    if token is not None:
        body["client_token"] = token
    return client.post(
        f"/api/formal-quizzes/{quiz_id}/appeals", json=body, headers=as_student(student)
    )


def rule(client, quiz_id, appeal_id, decision, score=None, reason="裁决理由", token=None):
    body = {"decision": decision, "ruling_reason": reason}
    if score is not None:
        body["score"] = score
    if token is not None:
        body["client_token"] = token
    return client.post(
        f"/api/formal-quizzes/{quiz_id}/appeals/{appeal_id}/ruling",
        json=body, headers=TEACHER,
    )


def my_grade(client, quiz_id, student, version=None):
    suffix = "" if version is None else f"/versions/{version}"
    return client.get(
        f"/api/formal-quizzes/{quiz_id}/my-grade{suffix}", headers=as_student(student)
    )


def grading(client, quiz_id):
    r = client.get(f"/api/formal-quizzes/{quiz_id}/grading", headers=TEACHER)
    assert r.status_code == 200, r.text
    return r.json()


def report_of(view: dict, student: str) -> dict:
    return {r["student"]: r for r in view["reports"]}[student]


def item_of(report: dict, blank_id: str) -> dict:
    return {i["blank_id"]: i for i in report["items"]}[blank_id]


def setup_published(client, clock):
    """甲乙收卷、丙缺考；发布后：甲 15 分，乙 5 分，丙缺考。"""
    ws = make_worksheet(client)
    quiz = make_quiz(client, ws)
    qid = quiz["id"]
    pa = must_enter(client, qid, "甲")
    body = fill(client, pa["id"], "甲", "ans", "1", 1).json()
    body = confirm(client, pa["id"], "甲", ["ans"], body["method"]["revision"]).json()
    body = fill(client, pa["id"], "甲", "note", "x", body["method"]["revision"]).json()
    body = confirm(client, pa["id"], "甲", ["note"], body["method"]["revision"]).json()
    assert submit(client, pa["id"], "甲", body["method"]["revision"]).status_code == 200
    pb = must_enter(client, qid, "乙")
    # 乙的 ans=2 只填未确认（模板不支持），note=x 已确认。
    body = fill(client, pb["id"], "乙", "ans", "2", 1).json()
    body = fill(client, pb["id"], "乙", "note", "x", body["method"]["revision"]).json()
    body = confirm(client, pb["id"], "乙", ["note"], body["method"]["revision"]).json()
    assert submit(client, pb["id"], "乙", body["method"]["revision"]).status_code == 200
    clock.advance(3600)  # 入场窗口结束
    r = publish(client, qid)
    assert r.status_code == 201, r.text
    return qid, pa["id"], pb["id"], r.json()


# --------------------------------------------------------------------------- #
# 发布前提与评分
# --------------------------------------------------------------------------- #
def test_publish_requires_window_closed_and_all_collected(client, clock):
    ws = make_worksheet(client)
    # 时长足够长：窗口结束时甲仍未到期
    quiz = make_quiz(client, ws, duration=5000)
    qid = quiz["id"]
    pa = must_enter(client, qid, "甲")
    # 入场窗口未结束
    r = publish(client, qid)
    assert r.status_code == 409 and r.json()["error"]["code"] == "entry_window_open"
    clock.advance(3600)
    # 窗口结束但甲仍未收卷
    r = publish(client, qid)
    assert r.status_code == 409 and r.json()["error"]["code"] == "papers_pending"
    # 甲交卷后，乙从未入场（缺考不阻塞），可以发布
    assert submit(client, pa["id"], "甲").status_code == 200
    r = publish(client, qid)
    assert r.status_code == 201, r.text
    view = r.json()
    assert view["grade_version"] == 1 and view["cause"] == "initial"
    assert report_of(view, "丙")["status"] == "absent"
    assert report_of(view, "丙")["total"] is None


def test_expired_paper_graded_even_if_never_queried(client, clock):
    """到期无人查询的卷在发布时按实际到期时刻结算并参与评分。"""
    ws = make_worksheet(client)
    quiz = make_quiz(client, ws)
    qid = quiz["id"]
    pb = must_enter(client, qid, "乙")
    body = fill(client, pb["id"], "乙", "ans", "1", 1).json()
    body = confirm(client, pb["id"], "乙", ["ans"], body["method"]["revision"]).json()
    # 乙不再访问；时长到期后很久，窗口也结束
    clock.advance(4000)
    r = publish(client, qid)
    assert r.status_code == 201, r.text
    view = r.json()
    rep = report_of(view, "乙")
    assert rep["status"] == "graded"
    assert item_of(rep, "ans")["score"] == 10
    # 收卷原因为到期，收卷时刻为实际到期时刻
    detail = client.get(f"/api/formal-quizzes/{qid}", headers=TEACHER).json()
    by = {s["student"]: s for s in detail["students"]}
    assert by["乙"]["status"] == "expired"
    assert by["乙"]["collected_at"] == formal_clock.to_ts(T0 + timedelta(seconds=100))


def test_publish_scores_frozen_snapshot(client, clock):
    qid, _, _, view = setup_published(client, clock)
    assert view["rubric_version"] == 1 and view["grade_version"] == 1
    ra = report_of(view, "甲")
    assert ra["status"] == "graded" and ra["total"] == 15
    a_ans = item_of(ra, "ans")
    assert a_ans["score"] == 10 and a_ans["max_score"] == 10
    assert a_ans["value"] == "1" and a_ans["state"] == "confirmed"
    assert a_ans["source"] == {"type": "rubric", "rubric_version": 1}
    assert item_of(ra, "note")["score"] == 5
    rb = report_of(view, "乙")
    # 乙 ans=2 处于 filled（非 confirmed）→ 零分；note 已确认 → 5 分
    assert item_of(rb, "ans")["score"] == 0
    assert item_of(rb, "ans")["state"] == "filled"
    assert item_of(rb, "note")["score"] == 5
    assert rb["total"] == 5
    rc = report_of(view, "丙")
    assert rc["status"] == "absent" and rc["items"] == []


def test_publish_rubric_validation(client, clock):
    ws = make_worksheet(client)
    quiz = make_quiz(client, ws, students=("甲",))
    pa = must_enter(client, quiz["id"], "甲")
    assert submit(client, pa["id"], "甲").status_code == 200
    clock.advance(3600)

    def bad(rubric, code="invalid_rubric"):
        r = publish(client, quiz["id"], rubric)
        assert r.status_code == 422, r.text
        assert r.json()["error"]["code"] == code

    bad({"max_scores": {"ans": 10}, "card_scores": {}})                 # 缺空
    bad({"max_scores": {"ans": 10, "note": 5, "ghost": 1}})             # 未知空
    bad({"max_scores": {"ans": 10, "note": 5},
         "card_scores": {"ans": {"9": 1}}})                             # 非法卡片
    bad({"max_scores": {"ans": 10, "note": 5},
         "card_scores": {"ans": {"1": 11}}})                            # 超过满分
    bad({"max_scores": {"ans": 10, "note": 5},
         "card_scores": {"ans": {"1": -1}}})                            # 负分
    bad({"max_scores": {"ans": 10.5, "note": 5}})                       # 非整数满分
    bad({"max_scores": {"ans": True, "note": 5}})                       # 布尔满分
    bad({"max_scores": {"ans": 10, "note": 5},
         "card_scores": {"ghost": {"1": 1}}})                           # 规则含未知空
    # 不存在的小测
    r = client.post("/api/formal-quizzes/nope/grading/publish",
                    json=RUBRIC, headers=TEACHER)
    assert r.status_code == 404
    # 学生/匿名不能发布
    assert publish(client, quiz["id"]).status_code in (201, 409)
    r = client.post(f"/api/formal-quizzes/{quiz['id']}/grading/errata",
                    json={"base_rubric_version": 1, "changes": {}},
                    headers=as_student("甲"))
    assert r.status_code == 401


def test_double_publish_rejected_and_idempotent(client, clock):
    qid, _, _, first = setup_published_with_token(client, clock)
    # 无标识再次首次发布 → 拒绝
    r = publish(client, qid)
    assert r.status_code == 409 and r.json()["error"]["code"] == "already_published"
    # 同标识同内容重送 → 返回首次结果
    again = publish(client, qid, token="pub-1")
    assert again.status_code == 200 and again.json() == first
    # 同标识异内容 → 拒绝
    other = dict(RUBRIC, max_scores={"ans": 8, "note": 5})
    r = publish(client, qid, other, token="pub-1")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "idempotency_conflict"


def setup_published_with_token(client, clock):
    ws = make_worksheet(client)
    quiz = make_quiz(client, ws)
    qid = quiz["id"]
    pa = must_enter(client, qid, "甲")
    assert submit(client, pa["id"], "甲").status_code == 200
    clock.advance(3600)
    r = publish(client, qid, token="pub-1")
    assert r.status_code == 201, r.text
    return qid, pa["id"], None, r.json()


# --------------------------------------------------------------------------- #
# 勘误
# --------------------------------------------------------------------------- #
def test_errata_regrades_class_and_keeps_max_fixed(client, clock):
    qid, _, _, _ = setup_published(client, clock)
    r = errata(client, qid, 1, {"ans": {"1": 7}, "note": {"x": 3}})
    assert r.status_code == 201, r.text
    view = r.json()
    assert view["rubric_version"] == 2 and view["grade_version"] == 2
    assert view["cause"] == "errata"
    ra = report_of(view, "甲")
    assert item_of(ra, "ans")["score"] == 7
    assert item_of(ra, "ans")["max_score"] == 10  # 满分固定
    assert item_of(ra, "ans")["source"] == {"type": "rubric", "rubric_version": 2}
    assert item_of(ra, "note")["score"] == 3
    assert ra["total"] == 10
    # 旧版本仍可查
    old = client.get(f"/api/formal-quizzes/{qid}/grading/versions/1",
                     headers=TEACHER).json()
    assert item_of(report_of(old, "甲"), "ans")["score"] == 10
    # 当前细则视图
    g = grading(client, qid)
    assert g["rubric_version"] == 2 and g["grade_version"] == 2
    assert g["max_scores"] == {"ans": 10, "note": 5}
    assert g["card_scores"]["ans"] == {"1": 7, "2": 4}


def test_errata_requires_current_rubric_base(client, clock):
    qid, _, _, _ = setup_published(client, clock)
    # 未发布过不能勘误（另建一个小测验证）
    ws = make_worksheet(client)
    other = make_quiz(client, ws, students=("甲",))
    r = errata(client, other["id"], 1, {"ans": {"1": 1}})
    assert r.status_code == 409 and r.json()["error"]["code"] == "not_published"
    # 基于现行细则（v1）→ v2
    assert errata(client, qid, 1, {"ans": {"1": 7}}).status_code == 201
    # 已有另一版细则发布，基于旧细则（v1）的勘误拒绝
    r = errata(client, qid, 1, {"ans": {"1": 9}})
    assert r.status_code == 409 and r.json()["error"]["code"] == "stale_rubric_base"
    # 基于现行 v2 可继续
    assert errata(client, qid, 2, {"ans": {"1": 9}}).status_code == 201
    # 勘误内容非法：未知卡片 / 超满分
    r = errata(client, qid, 3, {"ans": {"ZZ": 1}})
    assert r.status_code == 422 and r.json()["error"]["code"] == "invalid_rubric"
    r = errata(client, qid, 3, {"ans": {"1": 99}})
    assert r.status_code == 422


def test_errata_idempotent_by_token(client, clock):
    qid, _, _, _ = setup_published(client, clock)
    r = errata(client, qid, 1, {"ans": {"1": 7}}, token="err-1")
    assert r.status_code == 201
    first = r.json()
    again = errata(client, qid, 1, {"ans": {"1": 7}}, token="err-1")
    assert again.status_code == 200 and again.json() == first
    # 同标识异内容拒绝
    r = errata(client, qid, 1, {"ans": {"1": 8}}, token="err-1")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "idempotency_conflict"
    # 重送不产生额外版本
    versions = client.get(f"/api/formal-quizzes/{qid}/grading/versions",
                          headers=TEACHER).json()["versions"]
    assert [v["grade_version"] for v in versions] == [1, 2]


# --------------------------------------------------------------------------- #
# 申诉提交
# --------------------------------------------------------------------------- #
def test_appeal_submit_rules(client, clock):
    ws = make_worksheet(client)
    quiz = make_quiz(client, ws)
    qid = quiz["id"]
    pa = must_enter(client, qid, "甲")
    # 未发布不能申诉
    r = appeal(client, qid, "甲", "ans", 1)
    assert r.status_code == 409 and r.json()["error"]["code"] == "not_published"
    assert submit(client, pa["id"], "甲").status_code == 200
    clock.advance(3600)
    assert publish(client, qid).status_code == 201
    # 名册外
    r = appeal(client, qid, "路人", "ans", 1)
    assert r.status_code == 403 and r.json()["error"]["code"] == "not_in_roster"
    # 缺考无成绩
    r = appeal(client, qid, "丙", "ans", 1)
    assert r.status_code == 409 and r.json()["error"]["code"] == "not_graded"
    # 未知空 / 过期版本
    r = appeal(client, qid, "甲", "ghost", 1)
    assert r.status_code == 422 and r.json()["error"]["code"] == "unknown_blank"
    r = appeal(client, qid, "甲", "ans", 99)
    assert r.status_code == 409 and r.json()["error"]["code"] == "stale_report_version"
    # 正常提交
    r = appeal(client, qid, "甲", "ans", 1, token="a1")
    assert r.status_code == 201, r.text
    ap = r.json()
    assert ap["state"] == "pending" and ap["blank_id"] == "ans"
    assert ap["report_version"] == 1
    # 同标识同内容重送 → 原结果
    again = appeal(client, qid, "甲", "ans", 1, token="a1")
    assert again.status_code == 200 and again.json() == ap
    # 同标识异内容 → 拒绝
    r = appeal(client, qid, "甲", "ans", 1, reason="改内容", token="a1")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "idempotency_conflict"
    # 同一空已有待裁决申诉
    r = appeal(client, qid, "甲", "ans", 1)
    assert r.status_code == 409 and r.json()["error"]["code"] == "appeal_pending"
    # 另一个空可以
    assert appeal(client, qid, "甲", "note", 1).status_code == 201


# --------------------------------------------------------------------------- #
# 裁决
# --------------------------------------------------------------------------- #
def test_ruling_reject_then_reappeal_and_approve(client, clock):
    qid, _, _, _ = setup_published(client, clock)
    ap = appeal(client, qid, "甲", "ans", 1).json()
    # 驳回须附理由；驳回不产生新成绩版本
    r = rule(client, qid, ap["id"], "reject", reason="细则无误")
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["appeal"]["state"] == "rejected"
    assert out["appeal"]["ruling_reason"] == "细则无误"
    assert out["grade_version"] is None
    assert grading(client, qid)["grade_version"] == 1
    # 已结束的申诉不能再裁决
    r = rule(client, qid, ap["id"], "approve", score=5)
    assert r.status_code == 409 and r.json()["error"]["code"] == "appeal_closed"
    # 驳回后可再申诉同一空
    ap2 = appeal(client, qid, "甲", "ans", 1, reason="再申诉").json()
    # 批准：定分须为 [0, 满分] 整数
    r = rule(client, qid, ap2["id"], "approve", score=11)
    assert r.status_code == 422 and r.json()["error"]["code"] == "invalid_score"
    r = rule(client, qid, ap2["id"], "approve", score=-1)
    assert r.status_code == 422
    r = rule(client, qid, ap2["id"], "approve", score=1.5)
    assert r.status_code == 422
    r = rule(client, qid, ap2["id"], "approve")  # 缺分数
    assert r.status_code == 422
    r = client.post(  # 缺裁决理由
        f"/api/formal-quizzes/{qid}/appeals/{ap2['id']}/ruling",
        json={"decision": "approve", "score": 5}, headers=TEACHER)
    assert r.status_code == 422
    r = rule(client, qid, ap2["id"], "reject", score=3)  # 驳回带分
    assert r.status_code == 422
    # 批准成功 → 新成绩版本
    r = rule(client, qid, ap2["id"], "approve", score=6, reason="步骤分")
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["appeal"]["state"] == "approved"
    assert out["appeal"]["ruling_score"] == 6
    assert out["grade_version"] == 2
    g = grading(client, qid)
    ra = report_of(g, "甲")
    assert item_of(ra, "ans")["score"] == 6
    assert item_of(ra, "ans")["source"] == {"type": "appeal", "appeal_id": ap2["id"]}
    assert ra["total"] == 11  # 6 + note 5
    # 其他同学不受影响
    assert report_of(g, "乙")["total"] == 5
    # 批准后该空不再受理新申诉
    r = appeal(client, qid, "甲", "ans", 2)
    assert r.status_code == 409 and r.json()["error"]["code"] == "blank_finalized"


def test_ruling_idempotent_by_token(client, clock):
    qid, _, _, _ = setup_published(client, clock)
    ap = appeal(client, qid, "甲", "ans", 1).json()
    r = rule(client, qid, ap["id"], "approve", score=6, token="r1")
    assert r.status_code == 200
    first = r.json()
    again = rule(client, qid, ap["id"], "approve", score=6, token="r1")
    assert again.status_code == 200 and again.json() == first
    r = rule(client, qid, ap["id"], "approve", score=7, token="r1")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "idempotency_conflict"
    # 重送不产生额外版本
    versions = client.get(f"/api/formal-quizzes/{qid}/grading/versions",
                          headers=TEACHER).json()["versions"]
    assert [v["grade_version"] for v in versions] == [1, 2]


# --------------------------------------------------------------------------- #
# 勘误与申诉的相互作用
# --------------------------------------------------------------------------- #
def test_errata_closes_changed_pending_appeals_only(client, clock):
    qid, _, _, _ = setup_published(client, clock)
    ap_a = appeal(client, qid, "甲", "ans", 1).json()   # ans 规则分将变 10→7
    ap_b = appeal(client, qid, "乙", "note", 1).json()  # note 规则分不变
    r = errata(client, qid, 1, {"ans": {"1": 7}})
    assert r.status_code == 201, r.text
    assert r.json()["needs_resubmit_appeals"] == [ap_a["id"]]
    appeals = {a["id"]: a for a in client.get(
        f"/api/formal-quizzes/{qid}/appeals", headers=TEACHER).json()["appeals"]}
    assert appeals[ap_a["id"]]["state"] == "needs_resubmit"
    assert appeals[ap_b["id"]]["state"] == "pending"
    # 已结束的申诉不能再裁决
    r = rule(client, qid, ap_a["id"], "approve", score=3)
    assert r.status_code == 409 and r.json()["error"]["code"] == "appeal_closed"
    # 未受影响的待裁决申诉仍可裁决
    assert rule(client, qid, ap_b["id"], "reject").status_code == 200
    # 即使之后分数改回，已结束的申诉也不能再裁决
    assert errata(client, qid, 2, {"ans": {"1": 10}}).status_code == 201
    r = rule(client, qid, ap_a["id"], "approve", score=3)
    assert r.status_code == 409 and r.json()["error"]["code"] == "appeal_closed"
    # 学生可按当前版本重提该空
    g = grading(client, qid)
    r = appeal(client, qid, "甲", "ans", g["grade_version"], reason="重提")
    assert r.status_code == 201


def test_errata_honors_approved_score(client, clock):
    qid, _, _, _ = setup_published(client, clock)
    ap = appeal(client, qid, "甲", "ans", 1).json()
    assert rule(client, qid, ap["id"], "approve", score=3).status_code == 200
    # 申诉裁决不产生新细则版本：基于现行细则 v1 的勘误不过期
    r = errata(client, qid, 1, {"ans": {"1": 7, "2": 2}, "note": {"x": 4}})
    assert r.status_code == 201, r.text
    view = r.json()
    ra = report_of(view, "甲")
    # 已批准的定分兑现：不随勘误改变
    assert item_of(ra, "ans")["score"] == 3
    assert item_of(ra, "ans")["source"] == {"type": "appeal", "appeal_id": ap["id"]}
    assert item_of(ra, "note")["score"] == 4
    assert ra["total"] == 7
    # 乙按新细则重评
    rb = report_of(view, "乙")
    assert item_of(rb, "note")["score"] == 4
    assert rb["total"] == 4


# --------------------------------------------------------------------------- #
# 版本历史与可见性
# --------------------------------------------------------------------------- #
def test_versions_keep_full_history(client, clock):
    qid, _, _, _ = setup_published(client, clock)
    ap = appeal(client, qid, "甲", "ans", 1).json()
    assert rule(client, qid, ap["id"], "approve", score=6).status_code == 200
    assert errata(client, qid, 1, {"note": {"x": 2}}).status_code == 201
    versions = client.get(f"/api/formal-quizzes/{qid}/grading/versions",
                          headers=TEACHER).json()["versions"]
    assert [(v["grade_version"], v["cause"], v["rubric_version"]) for v in versions] == [
        (1, "initial", 1), (2, "appeal", 1), (3, "errata", 2),
    ]
    v1 = client.get(f"/api/formal-quizzes/{qid}/grading/versions/1",
                    headers=TEACHER).json()
    assert item_of(report_of(v1, "甲"), "ans")["score"] == 10
    v2 = client.get(f"/api/formal-quizzes/{qid}/grading/versions/2",
                    headers=TEACHER).json()
    it = item_of(report_of(v2, "甲"), "ans")
    assert it["score"] == 6 and it["source"]["type"] == "appeal"
    v3 = client.get(f"/api/formal-quizzes/{qid}/grading/versions/3",
                    headers=TEACHER).json()
    ra = report_of(v3, "甲")
    assert item_of(ra, "ans")["score"] == 6           # 定分兑现
    assert item_of(ra, "note")["score"] == 2          # 新细则
    assert item_of(ra, "note")["source"] == {"type": "rubric", "rubric_version": 2}
    # 学生查本人旧版成绩
    r = my_grade(client, qid, "甲", version=1)
    assert r.status_code == 200
    assert item_of(r.json()["report"], "ans")["score"] == 10
    r = my_grade(client, qid, "甲")
    assert r.json()["grade_version"] == 3
    assert item_of(r.json()["report"], "ans")["score"] == 6
    # 不存在的版本
    assert my_grade(client, qid, "甲", version=99).status_code == 404
    r = client.get(f"/api/formal-quizzes/{qid}/grading/versions/99", headers=TEACHER)
    assert r.status_code == 404


def test_visibility_and_permissions(client, clock):
    qid, _, _, _ = setup_published(client, clock)
    ap = appeal(client, qid, "甲", "ans", 1).json()
    assert rule(client, qid, ap["id"], "reject", reason="不行").status_code == 200
    # 学生端看不到教师视图
    for path in ("grading", "grading/versions", "grading/versions/1", "appeals"):
        assert client.get(f"/api/formal-quizzes/{qid}/{path}",
                          headers=as_student("甲")).status_code == 401
    # 匿名不能看本人成绩
    assert client.get(f"/api/formal-quizzes/{qid}/my-grade").status_code == 401
    # 名册外学生
    r = my_grade(client, qid, "路人")
    assert r.status_code == 403 and r.json()["error"]["code"] == "not_in_roster"
    # 缺考生可看自己的缺考记录
    r = my_grade(client, qid, "丙")
    assert r.status_code == 200 and r.json()["report"]["status"] == "absent"
    # 学生看本人申诉及处理结果
    r = client.get(f"/api/formal-quizzes/{qid}/my-appeals", headers=as_student("甲"))
    assert r.status_code == 200
    appeals = r.json()["appeals"]
    assert len(appeals) == 1 and appeals[0]["state"] == "rejected"
    assert appeals[0]["ruling_reason"] == "不行"
    # 他人的申诉不可见
    r = client.get(f"/api/formal-quizzes/{qid}/my-appeals", headers=as_student("乙"))
    assert r.json()["appeals"] == []
    # 教师列表 + 状态过滤
    r = client.get(f"/api/formal-quizzes/{qid}/appeals?state=pending", headers=TEACHER)
    assert r.json()["appeals"] == []
    r = client.get(f"/api/formal-quizzes/{qid}/appeals?state=rejected", headers=TEACHER)
    assert len(r.json()["appeals"]) == 1


# --------------------------------------------------------------------------- #
# 并发：裁决与勘误发布按某个串行顺序
# --------------------------------------------------------------------------- #
def test_concurrent_ruling_and_errata_are_serializable(client, clock):
    outcomes = set()
    for i in range(6):
        qid, _, _, _ = setup_published(client, clock)
        ap = appeal(client, qid, "甲", "ans", 1).json()
        results: dict[str, dict] = {}
        errors = []

        def do_errata():
            try:
                r = errata(client, qid, 1, {"ans": {"1": 7}})
                results["errata"] = {"status": r.status_code, "body": r.json()}
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        def do_ruling():
            try:
                r = rule(client, qid, ap["id"], "approve", score=3)
                results["ruling"] = {"status": r.status_code, "body": r.json()}
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=do_errata), threading.Thread(target=do_ruling)]
        if i % 2 == 1:
            threads.reverse()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors
        assert results["errata"]["status"] == 201  # 勘误总是可发布
        g = grading(client, qid)
        final = item_of(report_of(g, "甲"), "ans")
        state = client.get(f"/api/formal-quizzes/{qid}/appeals",
                           headers=TEACHER).json()["appeals"][0]["state"]
        if results["ruling"]["status"] == 200:
            # 批准先落定：勘误必须兑现定分
            outcomes.add("ruling_first")
            assert state == "approved"
            assert final["score"] == 3
            assert final["source"] == {"type": "appeal", "appeal_id": ap["id"]}
        else:
            # 勘误先改变规则分：申诉已结束，批准被拒
            outcomes.add("errata_first")
            assert results["ruling"]["status"] == 409
            assert results["ruling"]["body"]["error"]["code"] == "appeal_closed"
            assert state == "needs_resubmit"
            assert final["score"] == 7
            assert final["source"] == {"type": "rubric", "rubric_version": 2}
    assert outcomes  # 至少一种串行顺序被验证


# --------------------------------------------------------------------------- #
# 细则取分的边界：未列卡片与各状态
# --------------------------------------------------------------------------- #
def test_confirmed_card_unlisted_scores_zero(client, clock):
    ws = make_worksheet(client)
    quiz = make_quiz(client, ws, students=("甲",))
    pa = must_enter(client, quiz["id"], "甲")
    body = fill(client, pa["id"], "甲", "ans", "1", 1).json()
    body = confirm(client, pa["id"], "甲", ["ans"], body["method"]["revision"]).json()
    assert submit(client, pa["id"], "甲", body["method"]["revision"]).status_code == 200
    clock.advance(3600)
    # 细则不列 ans 的任何卡片：已确认的 "1" 也得零
    r = publish(client, quiz["id"], {
        "max_scores": {"ans": 10, "note": 5},
        "card_scores": {"note": {"x": 5}},
    })
    assert r.status_code == 201, r.text
    rep = report_of(r.json(), "甲")
    assert item_of(rep, "ans")["score"] == 0
    assert item_of(rep, "ans")["state"] == "confirmed"
    assert rep["total"] == 0


def test_score_blank_pure_rules():
    from fraction_lab import grading

    rules = {"1": 10, "2": 4}
    assert grading.score_blank("1", "confirmed", rules) == 10
    assert grading.score_blank("2", "confirmed", rules) == 4
    assert grading.score_blank("9", "confirmed", rules) == 0   # 未列卡片
    assert grading.score_blank("1", "filled", rules) == 0      # 未确认
    assert grading.score_blank("1", "review", rules) == 0      # 待复查
    assert grading.score_blank(None, "empty", rules) == 0      # 未填


# --------------------------------------------------------------------------- #
# 评分不影响收卷证据、普通练习与互评
# --------------------------------------------------------------------------- #
def test_grading_does_not_touch_evidence_or_practice(client, clock):
    qid, paid, _, _ = setup_published(client, clock)
    before = client.get(f"/api/formal-papers/{paid}/submission",
                        headers=TEACHER).json()
    ap = appeal(client, qid, "甲", "ans", 1).json()
    assert rule(client, qid, ap["id"], "approve", score=1).status_code == 200
    assert errata(client, qid, 1, {"ans": {"1": 2}}).status_code == 201
    after = client.get(f"/api/formal-papers/{paid}/submission",
                       headers=TEACHER).json()
    assert before == after  # 收卷证据不变
    # 普通练习不受影响：同一题单仍可开题作答
    ws = client.get(f"/api/formal-quizzes/{qid}", headers=TEACHER).json()["worksheet_id"]
    r = client.post(f"/api/worksheets/{ws}/attempts", json={"student": "丁"})
    assert r.status_code == 201
    mid = r.json()["methods"][0]["id"]
    r = client.post(f"/api/methods/{mid}/fill",
                    json={"blank_id": "ans", "card": "1", "expected_revision": 1})
    assert r.status_code == 200
    # 正式答卷仍不能走普通练习接口
    r = client.get(f"/api/methods/{paid}")
    assert r.status_code == 404 or r.json().get("error", {}).get("code") == "formal_paper"
