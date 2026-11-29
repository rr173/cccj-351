"""正式小测端到端测试：入场、停表、收卷与隔离。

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
    "title": "正式小测题单",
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


def make_worksheet(client) -> str:
    r = client.post("/api/worksheets", json=WS_PAYLOAD)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def iso(seconds: float = 0) -> str:
    return (T0 + timedelta(seconds=seconds)).isoformat()


def make_quiz(client, ws_id, students=("甲", "乙", "丙"), duration=100,
              start=0, end=3600, **extra):
    body = {
        "worksheet_id": ws_id,
        "students": list(students),
        "entry_start": iso(start),
        "entry_end": iso(end),
        "duration_seconds": duration,
        **extra,
    }
    r = client.post("/api/formal-quizzes", json=body, headers=TEACHER)
    assert r.status_code == 201, r.text
    return r.json()


def enter(client, quiz_id, student):
    r = client.post(
        f"/api/formal-quizzes/{quiz_id}/enter",
        json={"student": student}, headers=as_student(student),
    )
    return r


def must_enter(client, quiz_id, student) -> dict:
    r = enter(client, quiz_id, student)
    assert r.status_code in (200, 201), r.text
    return r.json()


def paper(client, paper_id, student) -> dict:
    r = client.get(f"/api/formal-papers/{paper_id}", headers=as_student(student))
    assert r.status_code == 200, r.text
    return r.json()


def fill(client, paper_id, student, blank_id, card, rev):
    return client.post(
        f"/api/formal-papers/{paper_id}/fill",
        json={"blank_id": blank_id, "card": card, "expected_revision": rev},
        headers=as_student(student),
    )


def confirm(client, paper_id, student, blank_ids, rev, updates=None):
    body = {"blank_ids": blank_ids, "expected_revision": rev}
    if updates:
        body["updates"] = updates
    return client.post(
        f"/api/formal-papers/{paper_id}/confirm", json=body, headers=as_student(student)
    )


def submit(client, paper_id, student, rev=None):
    body = {} if rev is None else {"expected_revision": rev}
    return client.post(
        f"/api/formal-papers/{paper_id}/submit", json=body, headers=as_student(student)
    )


def pause(client, quiz_id, student=None, token=None):
    body = {}
    if student is not None:
        body["student"] = student
    if token is not None:
        body["client_token"] = token
    return client.post(
        f"/api/formal-quizzes/{quiz_id}/pauses", json=body, headers=TEACHER
    )


def resume(client, quiz_id, pause_id):
    return client.post(
        f"/api/formal-quizzes/{quiz_id}/pauses/{pause_id}/resolve",
        json={}, headers=TEACHER,
    )


def econf(paper_body: dict) -> dict:
    return {e["blank_id"]: e for e in paper_body["method"]["entries"]}


# --------------------------------------------------------------------------- #
# 建小测与入场
# --------------------------------------------------------------------------- #
def test_teacher_only_and_validation(client):
    ws = make_worksheet(client)
    body = {"worksheet_id": ws, "students": ["甲"], "entry_start": iso(0),
            "entry_end": iso(100), "duration_seconds": 50}
    assert client.post("/api/formal-quizzes", json=body).status_code == 401
    assert client.post(
        "/api/formal-quizzes", json=body, headers={"X-Role": "student"}
    ).status_code == 403
    # 空名册 / 重复学生 / 时间窗非法
    bad = dict(body, students=[])
    assert client.post("/api/formal-quizzes", json=bad, headers=TEACHER).status_code == 422
    bad = dict(body, students=["甲", "甲"])
    r = client.post("/api/formal-quizzes", json=bad, headers=TEACHER)
    assert r.status_code == 422 and r.json()["error"]["code"] == "duplicate_student"
    bad = dict(body, entry_start=iso(100), entry_end=iso(0))
    r = client.post("/api/formal-quizzes", json=bad, headers=TEACHER)
    assert r.status_code == 422 and r.json()["error"]["code"] == "invalid_window"
    # 不存在题单
    bad = dict(body, worksheet_id="nope")
    assert client.post("/api/formal-quizzes", json=bad, headers=TEACHER).status_code == 404


def test_enter_window_and_roster(client, clock):
    ws = make_worksheet(client)
    quiz = make_quiz(client, ws, start=100, end=200)
    # 入场前
    r = enter(client, quiz["id"], "甲")
    assert r.status_code == 409 and r.json()["error"]["code"] == "entry_not_open"
    clock.advance(100)
    # 名册外学生
    r = enter(client, quiz["id"], "路人")
    assert r.status_code == 403 and r.json()["error"]["code"] == "not_in_roster"
    # 缺身份头 / 身份与请求体不符
    r = client.post(f"/api/formal-quizzes/{quiz['id']}/enter", json={"student": "甲"})
    assert r.status_code == 401
    r = client.post(
        f"/api/formal-quizzes/{quiz['id']}/enter",
        json={"student": "乙"}, headers=as_student("甲"),
    )
    assert r.status_code == 403
    # 入场结束时刻起拒绝
    p = must_enter(client, quiz["id"], "甲")
    assert p["status"] == "in_progress" and p["student"] == "甲"
    clock.advance(100)
    r = enter(client, quiz["id"], "乙")
    assert r.status_code == 409 and r.json()["error"]["code"] == "entry_closed"


def test_reenter_returns_same_paper_and_restarts_no_timer(client, clock):
    ws = make_worksheet(client)
    quiz = make_quiz(client, ws)
    first = must_enter(client, quiz["id"], "甲")
    clock.advance(30)
    again = must_enter(client, quiz["id"], "甲")
    assert again["id"] == first["id"]
    assert again["method"]["id"] == first["method"]["id"]
    # 计时以首次入场为准，不因重送重置。
    assert again["elapsed_seconds"] == pytest.approx(30, abs=0.01)
    assert again["first_entry_at"] == first["first_entry_at"]


def test_students_only_see_their_own_paper(client):
    ws = make_worksheet(client)
    quiz = make_quiz(client, ws)
    mine = must_enter(client, quiz["id"], "甲")
    theirs = must_enter(client, quiz["id"], "乙")
    r = client.get(f"/api/formal-papers/{mine['id']}", headers=as_student("乙"))
    assert r.status_code == 403
    r = fill(client, theirs["id"], "甲", "ans", "1", 1)
    assert r.status_code == 403


# --------------------------------------------------------------------------- #
# 作答沿用演算规则，且与普通练习/互评隔离
# --------------------------------------------------------------------------- #
def test_formal_paper_uses_existing_rules(client):
    ws = make_worksheet(client)
    quiz = make_quiz(client, ws)
    p = must_enter(client, quiz["id"], "甲")
    pid = p["id"]
    r = fill(client, pid, "甲", "ans", "1", 1)
    assert r.status_code == 200, r.text
    body = r.json()
    assert econf(body)["ans"]["state"] == "filled"
    # 非卡片拒绝
    r = fill(client, pid, "甲", "ans", "自由文本", body["method"]["revision"])
    assert r.status_code == 409
    body = confirm(client, pid, "甲", ["ans"], body["method"]["revision"]).json()
    assert econf(body)["ans"]["state"] == "confirmed"
    # 提前交卷无需必填全确认；按当时状态冻结
    r = submit(client, pid, "甲", body["method"]["revision"])
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "submitted"
    assert out["collect_reason"] == "submitted"
    assert out["collected_at"] == formal_clock.to_ts(clock_now(client))
    entries = {e["blank_id"]: e for e in out["submission"]["snapshot"]["entries"]}
    assert entries["ans"]["state"] == "confirmed"
    assert entries["note"]["state"] == "empty"  # 未完成的空一并冻结


def clock_now(_client):
    # 测试里的 FakeClock 被注入到 formal_clock，直接读它。
    return formal_clock.utcnow()


def test_formal_methods_hidden_from_practice_and_review(client):
    ws = make_worksheet(client)
    quiz = make_quiz(client, ws)
    p = must_enter(client, quiz["id"], "甲")
    mid = p["method"]["id"]
    pid = p["id"]
    # 普通练习接口不能看到正式答卷
    assert client.get(f"/api/worksheets/{ws}/attempts").json()["attempts"] == []
    # 普通练习接口不能改写正式答卷
    r = client.post(
        f"/api/methods/{mid}/fill",
        json={"blank_id": "ans", "card": "1", "expected_revision": 1},
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "formal_paper"
    r = client.post(f"/api/methods/{mid}/submit", json={"expected_revision": 1})
    assert r.status_code == 409 and r.json()["error"]["code"] == "formal_paper"
    r = client.post(
        f"/api/methods/{mid}/branch",
        json={"name": "x", "source_blank_id": "ans", "expected_revision": 1},
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "formal_paper"
    # 完成并交卷后，普通互评也不能收录
    body = fill(client, pid, "甲", "ans", "1", 1).json()
    body = confirm(client, pid, "甲", ["ans"], body["method"]["revision"]).json()
    assert submit(client, pid, "甲", body["method"]["revision"]).status_code == 200
    r = client.post(
        f"/api/worksheets/{ws}/review-rounds",
        json={"method_ids": [mid], "quotas": {"甲": 0}},
        headers=TEACHER,
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "formal_paper"


# --------------------------------------------------------------------------- #
# 停表 / 解除 / 幂等
# --------------------------------------------------------------------------- #
def test_pause_blocks_writes_but_allows_read_and_is_idempotent(client, clock):
    ws = make_worksheet(client)
    quiz = make_quiz(client, ws)
    p = must_enter(client, quiz["id"], "甲")
    pid = p["id"]
    clock.advance(10)
    r = pause(client, quiz["id"], token="p1")
    assert r.status_code == 201, r.text
    pause_id = r.json()["id"]
    assert r.json()["scope"] == "class" and r.json()["active"] is True
    # 重送同一次停表（同 token 或同作用域）返回既有结果
    again = pause(client, quiz["id"], token="p1")
    assert again.status_code == 200 and again.json()["id"] == pause_id
    again2 = pause(client, quiz["id"])
    assert again2.status_code == 200 and again2.json()["id"] == pause_id
    # 可查看
    body = paper(client, pid, "甲")
    assert body["paused"] is True
    # 填写/确认/交卷被拒
    r = fill(client, pid, "甲", "ans", "1", 1)
    assert r.status_code == 409 and r.json()["error"]["code"] == "paper_paused"
    r = confirm(client, pid, "甲", ["ans"], 1)
    assert r.status_code == 409
    r = submit(client, pid, "甲")
    assert r.status_code == 409 and r.json()["error"]["code"] == "paper_paused"
    # 停表期间时长不消耗
    clock.advance(500)
    body = paper(client, pid, "甲")
    assert body["remaining_seconds"] == pytest.approx(90, abs=0.01)
    assert body["paused"] is True
    # 解除后可继续；重复解除返回既有结果
    r = resume(client, quiz["id"], pause_id)
    assert r.status_code == 200 and r.json()["active"] is False
    first_resolved = r.json()["resolved_at"]
    r2 = resume(client, quiz["id"], pause_id)
    assert r2.json()["resolved_at"] == first_resolved
    body = paper(client, pid, "甲")
    assert body["paused"] is False
    assert body["remaining_seconds"] == pytest.approx(90, abs=0.01)
    assert fill(client, pid, "甲", "ans", "1", 1).status_code == 200


def test_individual_pause_only_affects_that_student(client, clock):
    ws = make_worksheet(client)
    quiz = make_quiz(client, ws)
    a = must_enter(client, quiz["id"], "甲")
    b = must_enter(client, quiz["id"], "乙")
    clock.advance(20)
    r = pause(client, quiz["id"], student="甲", token="s1")
    assert r.status_code == 201 and r.json()["scope"] == "student"
    clock.advance(30)
    pa, pb = paper(client, a["id"], "甲"), paper(client, b["id"], "乙")
    assert pa["paused"] is True and pa["remaining_seconds"] == pytest.approx(80, abs=0.01)
    assert pb["paused"] is False and pb["remaining_seconds"] == pytest.approx(50, abs=0.01)
    # 乙仍可写
    assert fill(client, b["id"], "乙", "ans", "1", 1).status_code == 200


def test_overlapping_pauses_do_not_add_time(client, clock):
    ws = make_worksheet(client)
    quiz = make_quiz(client, ws, duration=100)
    p = must_enter(client, quiz["id"], "甲")
    pid = p["id"]
    clock.advance(10)
    c1 = pause(client, quiz["id"]).json()["id"]          # 全班 [10, ...]
    clock.advance(20)
    s2 = pause(client, quiz["id"], student="甲").json()["id"]  # 个人 [30, ...]
    clock.advance(20)
    resume(client, quiz["id"], c1)                       # 全班 50 解除，个人仍停
    body = paper(client, pid, "甲")
    assert body["paused"] is True
    clock.advance(20)
    resume(client, quiz["id"], s2)
    # 墙钟 70s，停表并集 [10,70] = 60s，消耗 10s，剩 90s。
    body = paper(client, pid, "甲")
    assert body["paused"] is False
    assert body["remaining_seconds"] == pytest.approx(90, abs=0.01)
    assert body["expires_at"] == formal_clock.to_ts(
        T0 + timedelta(seconds=100 + 60)
    )


def test_entry_during_pause_ignores_pre_entry_time(client, clock):
    ws = make_worksheet(client)
    quiz = make_quiz(client, ws, duration=100)
    pause_id = pause(client, quiz["id"]).json()["id"]  # 于 T0 停表
    clock.advance(40)
    p = must_enter(client, quiz["id"], "甲")
    assert p["paused"] is True
    clock.advance(60)  # 停表中入场后过了 60s
    body = paper(client, p["id"], "甲")
    assert body["remaining_seconds"] == pytest.approx(100, abs=0.01)
    assert body["elapsed_seconds"] == pytest.approx(0, abs=0.01)
    resume(client, quiz["id"], pause_id)
    clock.advance(30)
    body = paper(client, p["id"], "甲")
    # 从入场起只消耗解除后的 30s；入场前的 40s 停表不计。
    assert body["remaining_seconds"] == pytest.approx(70, abs=0.01)


def test_pause_started_before_entry_and_resolved_before_entry_ignored(client, clock):
    ws = make_worksheet(client)
    quiz = make_quiz(client, ws, duration=100)
    pause_id = pause(client, quiz["id"]).json()["id"]
    clock.advance(30)
    resume(client, quiz["id"], pause_id)
    p = must_enter(client, quiz["id"], "甲")  # 入场前停表已解除
    clock.advance(25)
    body = paper(client, p["id"], "甲")
    assert body["paused"] is False
    assert body["remaining_seconds"] == pytest.approx(75, abs=0.01)


def test_deadline_shifted_even_if_pause_outlasts_it(client, clock):
    ws = make_worksheet(client)
    quiz = make_quiz(client, ws, duration=100)
    p = must_enter(client, quiz["id"], "甲")
    clock.advance(50)
    pid_pause = pause(client, quiz["id"]).json()["id"]
    # 停表持续 500s，即使原时长只有 100s 也不会在停表中到期。
    clock.advance(500)
    assert paper(client, p["id"], "甲")["status"] == "in_progress"
    resume(client, quiz["id"], pid_pause)
    clock.advance(49)
    body = paper(client, p["id"], "甲")
    assert body["status"] == "in_progress"
    assert body["remaining_seconds"] == pytest.approx(1, abs=0.01)
    clock.advance(2)
    got = paper(client, p["id"], "甲")
    assert got["status"] == "expired"
    assert got["collected_at"] == formal_clock.to_ts(
        T0 + timedelta(seconds=100 + 500)
    )


# --------------------------------------------------------------------------- #
# 自动收卷与幂等
# --------------------------------------------------------------------------- #
def test_timeout_auto_collects_whole_paper_at_expiry(client, clock):
    ws = make_worksheet(client)
    quiz = make_quiz(client, ws, duration=100)
    p = must_enter(client, quiz["id"], "甲")
    pid = p["id"]
    body = fill(client, pid, "甲", "ans", "1", 1).json()
    assert econf(body)["note"]["state"] == "empty"
    # 到期后（无人访问期间已过很久）查询：按实际到期时刻冻结
    clock.advance(250)
    got = paper(client, pid, "甲")
    assert got["status"] == "expired"
    assert got["collect_reason"] == "timeout"
    expiry = formal_clock.to_ts(T0 + timedelta(seconds=100))
    assert got["collected_at"] == expiry
    assert got["submission"]["collected_at"] == expiry
    snap = {e["blank_id"]: e for e in got["submission"]["snapshot"]["entries"]}
    assert snap["ans"]["value"] == "1" and snap["ans"]["state"] == "filled"
    assert snap["note"]["state"] == "empty"
    assert got["remaining_seconds"] == 0
    # 到期后拒绝新作答，且提交返回同一份结果
    r = fill(client, pid, "甲", "note", "x", got["method"]["revision"])
    assert r.status_code == 409 and r.json()["error"]["code"] == "paper_collected"
    r = submit(client, pid, "甲")
    assert r.status_code == 200
    assert r.json()["collect_reason"] == "timeout"
    assert r.json()["collected_at"] == expiry
    again = paper(client, pid, "甲")
    assert again["submission"]["submission_id"] == got["submission"]["submission_id"]
    assert econf(again)["note"]["state"] == "empty"  # 未被到期后写入污染


def test_pause_cannot_revive_expired_paper(client, clock):
    ws = make_worksheet(client)
    quiz = make_quiz(client, ws, duration=100)
    p = must_enter(client, quiz["id"], "甲")
    clock.advance(120)
    # 到期后教师才发起停表：必须先按到期时刻收卷，停表不能恢复。
    r = pause(client, quiz["id"], token="late")
    assert r.status_code == 201
    got = paper(client, p["id"], "甲")
    assert got["status"] == "expired"
    assert got["collect_reason"] == "timeout"
    assert got["collected_at"] == formal_clock.to_ts(T0 + timedelta(seconds=100))
    r = fill(client, p["id"], "甲", "ans", "1", got["method"]["revision"])
    assert r.status_code == 409 and r.json()["error"]["code"] == "paper_collected"


def test_pause_before_expiry_extends_deadline(client, clock):
    ws = make_worksheet(client)
    quiz = make_quiz(client, ws, duration=100)
    p = must_enter(client, quiz["id"], "甲")
    clock.advance(50)
    pid_pause = pause(client, quiz["id"]).json()["id"]
    clock.advance(1000)  # 停表中远超原到期时刻
    got = paper(client, p["id"], "甲")
    assert got["status"] == "in_progress"
    assert got["remaining_seconds"] == pytest.approx(50, abs=0.01)
    assert fill(client, p["id"], "甲", "ans", "1", got["method"]["revision"]).status_code == 409
    resume(client, quiz["id"], pid_pause)
    clock.advance(49)
    assert paper(client, p["id"], "甲")["status"] == "in_progress"
    clock.advance(2)
    got = paper(client, p["id"], "甲")
    assert got["status"] == "expired"
    # 实际到期 = 入场 + 100s 时长 + 1000s 停表
    assert got["collected_at"] == formal_clock.to_ts(
        T0 + timedelta(seconds=100 + 1000)
    )


def test_early_submit_is_idempotent(client, clock):
    ws = make_worksheet(client)
    quiz = make_quiz(client, ws)
    p = must_enter(client, quiz["id"], "甲")
    first = submit(client, p["id"], "甲")
    assert first.status_code == 200
    sid = first.json()["submission"]["submission_id"]
    clock.advance(10)
    again = submit(client, p["id"], "甲")
    assert again.status_code == 200
    assert again.json()["submission"]["submission_id"] == sid
    assert again.json()["collected_at"] == first.json()["collected_at"]
    # 已交卷后停表不改变结果
    pause(client, quiz["id"])
    assert paper(client, p["id"], "甲")["status"] == "submitted"
    r = fill(client, p["id"], "甲", "ans", "1", 1)
    assert r.status_code == 409 and r.json()["error"]["code"] == "paper_collected"


# --------------------------------------------------------------------------- #
# 教师视图：名册进度与收卷面
# --------------------------------------------------------------------------- #
def test_teacher_progress_and_collected_papers(client, clock):
    ws = make_worksheet(client)
    quiz = make_quiz(client, ws)
    qid = quiz["id"]
    must_enter(client, qid, "甲")
    b = must_enter(client, qid, "乙")
    clock.advance(10)
    submit(client, b["id"], "乙")
    clock.advance(5)
    r = client.get(f"/api/formal-quizzes/{qid}", headers=TEACHER)
    assert r.status_code == 200
    detail = r.json()
    by = {s["student"]: s for s in detail["students"]}
    assert [s["student"] for s in detail["students"]] == ["甲", "乙", "丙"]
    assert by["丙"]["status"] == "not_entered" and by["丙"]["entered"] is False
    assert by["甲"]["status"] == "in_progress" and by["甲"]["remaining_seconds"] == pytest.approx(85, abs=0.01)
    assert by["乙"]["status"] == "submitted"
    assert detail["counts"] == {
        "roster": 3, "entered": 2, "in_progress": 1, "submitted": 1, "expired": 0,
    }
    # 收卷面可读（教师）
    assert len(detail["collected_papers"]) == 1
    cp = detail["collected_papers"][0]
    assert cp["student"] == "乙" and cp["submission"]["reason"] == "submitted"
    # 单卷教师视图
    r = client.get(f"/api/formal-quizzes/{qid}/papers/甲", headers=TEACHER)
    assert r.status_code == 200 and r.json()["student"] == "甲"
    # 教师可读任意收卷面；学生只能读本人
    sub_url = f"/api/formal-papers/{b['id']}/submission"
    assert client.get(sub_url, headers=TEACHER).status_code == 200
    assert client.get(sub_url, headers=as_student("乙")).status_code == 200
    r = client.get(sub_url, headers=as_student("甲"))
    assert r.status_code == 403
    assert client.get(sub_url).status_code == 401
    # 学生端不能教学接口
    assert client.get(f"/api/formal-quizzes/{qid}").status_code == 401


def test_create_quiz_idempotent_by_token(client):
    ws = make_worksheet(client)
    body = {
        "worksheet_id": ws, "students": ["甲"],
        "entry_start": iso(0), "entry_end": iso(100),
        "duration_seconds": 50, "client_token": "quiz-1",
    }
    first = client.post("/api/formal-quizzes", json=body, headers=TEACHER)
    assert first.status_code == 201
    again = client.post("/api/formal-quizzes", json=body, headers=TEACHER)
    assert again.status_code == 200
    assert again.json()["id"] == first.json()["id"]
    assert len(client.get("/api/formal-quizzes", headers=TEACHER).json()["quizzes"]) == 1


# --------------------------------------------------------------------------- #
# 持久化：重启后按实际经过时间计时
# --------------------------------------------------------------------------- #
def test_timing_survives_reconnect(client, clock):
    ws = make_worksheet(client)
    quiz = make_quiz(client, ws, duration=100)
    p = must_enter(client, quiz["id"], "甲")
    clock.advance(40)
    pause_id = pause(client, quiz["id"]).json()["id"]
    clock.advance(60)
    # 重新读取（模拟重连/重启后重新装载）都一致
    for _ in range(3):
        body = paper(client, p["id"], "甲")
        assert body["paused"] is True
        assert body["remaining_seconds"] == pytest.approx(60, abs=0.01)
    resume(client, quiz["id"], pause_id)
    clock.advance(59)
    assert paper(client, p["id"], "甲")["status"] == "in_progress"
    clock.advance(2)
    assert paper(client, p["id"], "甲")["status"] == "expired"


def test_offline_expiry_collected_at_actual_deadline(tmp_path, monkeypatch, clock):
    """到期发生在服务离线期间：重启后查询得到按实际到期时刻冻结的同一份卷。"""
    db_file = tmp_path / "restart.db"
    monkeypatch.setenv("FRACTION_LAB_DB", str(db_file))
    from fraction_lab.db import get_conn, init_db
    from fraction_lab.main import app

    conn = get_conn(); init_db(conn); conn.close()

    with TestClient(app) as c:
        ws = make_worksheet(c)
        quiz = make_quiz(c, ws, duration=100)
        p = must_enter(c, quiz["id"], "甲")
        pid = p["id"]
        rev = fill(c, pid, "甲", "ans", "1", 1).json()["method"]["revision"]
        # 停表 50s 后解除，再“离线”很久才重启查询
        clock.advance(40)
        pause_id = pause(c, quiz["id"]).json()["id"]
        clock.advance(300)
        resume(c, quiz["id"], pause_id)
        clock.advance(1000)

    # 模拟服务重启：新建应用连接读同一数据库（无人访问期间已远超到期）。
    with TestClient(app) as c2:
        got = paper(c2, pid, "甲")
        assert got["status"] == "expired"
        assert got["collect_reason"] == "timeout"
        # 到期 = 入场 + 100s 时长 + 300s 停表
        expected = formal_clock.to_ts(T0 + timedelta(seconds=100 + 300))
        assert got["collected_at"] == expected
        assert got["submission"]["collected_at"] == expected
        snap = {e["blank_id"]: e for e in got["submission"]["snapshot"]["entries"]}
        assert snap["ans"]["value"] == "1"
        # 再次查询/重送交卷仍是同一份
        again = paper(c2, pid, "甲")
        assert again["submission"]["submission_id"] == got["submission"]["submission_id"]
        assert submit(c2, pid, "甲").json()["collected_at"] == expected
        assert rev == 2


# --------------------------------------------------------------------------- #
# 并发：停表、作答、收卷按某个串行顺序
# --------------------------------------------------------------------------- #
def test_concurrent_pause_and_writes_are_serializable(client, clock):
    ws = make_worksheet(client)
    quiz = make_quiz(client, ws, duration=60)
    students = ["甲", "乙", "丙"]
    papers = {s: must_enter(client, quiz["id"], s) for s in students}
    errors = []

    def teacher():
        try:
            for i in range(5):
                r = pause(client, quiz["id"], token=f"c{i}")
                assert r.status_code in (200, 201), r.text
                r = resume(client, quiz["id"], r.json()["id"])
                assert r.status_code == 200, r.text
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    def student(name):
        try:
            rev = 1
            for _ in range(5):
                r = fill(client, papers[name]["id"], name, "ans", "1", rev)
                assert r.status_code in (200, 409), r.text
                if r.status_code == 200:
                    rev = r.json()["method"]["revision"]
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=teacher)]
    threads += [threading.Thread(target=student, args=(s,)) for s in students]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    for s in students:
        got = paper(client, papers[s]["id"], s)
        assert got["status"] in ("in_progress", "expired", "submitted")
        if got["status"] == "expired":
            assert got["collect_reason"] == "timeout"
