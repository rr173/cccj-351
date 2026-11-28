"""同伴互评端到端测试。运行：PYTHONPATH=.pylibs python -m pytest -q"""
from __future__ import annotations

import threading
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

TEACHER = {"X-Role": "teacher"}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "test.db"
    monkeypatch.setenv("FRACTION_LAB_DB", str(db_file))
    from fraction_lab.db import get_conn, init_db
    from fraction_lab.main import app

    conn = get_conn()
    init_db(conn)
    conn.close()
    with TestClient(app) as c:
        yield c


# --------------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------------- #
WS_PAYLOAD = {
    "title": "互评测试题单",
    "blanks": [
        {
            "id": "ans",
            "label": "答案",
            "cards": ["1", "2", "3"],
            "required": True,
            "templates": [{"id": "t_base", "allowed_value": "1", "requires": []}],
        }
    ],
}


def make_worksheet(client) -> str:
    r = client.post("/api/worksheets", json=WS_PAYLOAD)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def submit_method(client, ws_id: str, student: str) -> str:
    """走完 填->确认->交卷，返回已交卷方法 id。"""
    r = client.post(f"/api/worksheets/{ws_id}/attempts", json={"student": student})
    assert r.status_code == 201, r.text
    mid = r.json()["methods"][0]["id"]
    r = client.post(
        f"/api/methods/{mid}/fill",
        json={"blank_id": "ans", "card": "1", "expected_revision": 1},
    )
    assert r.status_code == 200, r.text
    r = client.post(
        f"/api/methods/{mid}/confirm",
        json={"blank_ids": ["ans"], "expected_revision": 2},
    )
    assert r.status_code == 200, r.text
    r = client.post(f"/api/methods/{mid}/submit", json={"expected_revision": 3})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "submitted"
    return mid


def make_round(client, students, quota=2):
    """建题单 + 每名学生交一份卷 + 建互评轮，返回 (ws_id, round_detail)。"""
    ws_id = make_worksheet(client)
    method_ids = [submit_method(client, ws_id, s) for s in students]
    r = client.post(
        f"/api/worksheets/{ws_id}/review-rounds",
        json={"method_ids": method_ids, "quotas": {s: quota for s in students}},
        headers=TEACHER,
    )
    assert r.status_code == 201, r.text
    return ws_id, r.json()


def as_student(name: str) -> dict:
    # 身份头按百分号编码携带 UTF-8 学生标识（纯 ASCII 可原样）。
    return {"X-Student-Id": quote(name)}


def my_tasks(client, round_id: str, student: str) -> list[dict]:
    r = client.get(
        f"/api/review-rounds/{round_id}/my-tasks", headers=as_student(student)
    )
    assert r.status_code == 200, r.text
    return r.json()["tasks"]


def claim(client, task_id: str, student: str) -> dict:
    r = client.post(f"/api/review-tasks/{task_id}/claim", headers=as_student(student))
    assert r.status_code == 200, r.text
    return r.json()


def comment(client, task_id: str, student: str, content: str, token=None) -> dict:
    body = {"content": content}
    if token is not None:
        body["client_token"] = token
    r = client.post(
        f"/api/review-tasks/{task_id}/comment", json=body, headers=as_student(student)
    )
    assert r.status_code in (200, 201), r.text
    return r.json()


def paper_of(detail: dict, author: str) -> dict:
    return next(p for p in detail["papers"] if p["author"] == author)


def get_round(client, round_id: str) -> dict:
    r = client.get(f"/api/review-rounds/{round_id}", headers=TEACHER)
    assert r.status_code == 200, r.text
    return r.json()


def put_avoidances(client, round_id: str, pairs) -> dict:
    r = client.put(
        f"/api/review-rounds/{round_id}/avoidances",
        json={"avoidances": pairs},
        headers=TEACHER,
    )
    assert r.status_code == 200, r.text
    return r.json()


# --------------------------------------------------------------------------- #
# 建轮校验
# --------------------------------------------------------------------------- #
def test_create_round_requires_teacher(client):
    ws_id = make_worksheet(client)
    mid = submit_method(client, ws_id, "甲")
    body = {"method_ids": [mid], "quotas": {"甲": 1}}
    r = client.post(f"/api/worksheets/{ws_id}/review-rounds", json=body)
    assert r.status_code == 401
    r = client.post(
        f"/api/worksheets/{ws_id}/review-rounds", json=body,
        headers={"X-Role": "student"},
    )
    assert r.status_code == 403


def test_create_round_validation(client):
    ws_id = make_worksheet(client)
    # 未交卷方法不能入选
    r = client.post(f"/api/worksheets/{ws_id}/attempts", json={"student": "甲"})
    open_mid = r.json()["methods"][0]["id"]
    done_mid = submit_method(client, ws_id, "乙")
    r = client.post(
        f"/api/worksheets/{ws_id}/review-rounds",
        json={"method_ids": [open_mid], "quotas": {"甲": 1}},
        headers=TEACHER,
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "method_not_submitted"

    # 每位学生至多入选一份
    mid2 = submit_method(client, ws_id, "乙")
    r = client.post(
        f"/api/worksheets/{ws_id}/review-rounds",
        json={"method_ids": [done_mid, mid2], "quotas": {"乙": 1}},
        headers=TEACHER,
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "duplicate_author"

    # 配额必须恰好覆盖入选学生
    r = client.post(
        f"/api/worksheets/{ws_id}/review-rounds",
        json={"method_ids": [done_mid], "quotas": {"丙": 1}},
        headers=TEACHER,
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "quota_mismatch"

    # 跨题单方法拒绝
    other_ws = make_worksheet(client)
    r = client.post(
        f"/api/worksheets/{other_ws}/review-rounds",
        json={"method_ids": [done_mid], "quotas": {"乙": 1}},
        headers=TEACHER,
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "worksheet_mismatch"

    # 负数配额被模型层拒绝
    r = client.post(
        f"/api/worksheets/{ws_id}/review-rounds",
        json={"method_ids": [done_mid], "quotas": {"乙": -1}},
        headers=TEACHER,
    )
    assert r.status_code == 422


# --------------------------------------------------------------------------- #
# 覆盖与缺额
# --------------------------------------------------------------------------- #
def test_full_coverage_and_no_self_review(client):
    _, detail = make_round(client, ["甲", "乙", "丙", "丁"], quota=2)
    rid = detail["id"]
    assert len(detail["papers"]) == 4
    for p in detail["papers"]:
        assert p["assigned"] == 2 and p["missing"] == 0
        reviewers = {a["reviewer"] for a in p["assignments"]}
        assert p["author"] not in reviewers  # 不能评自己的卷
        assert len(reviewers) == 2  # 两位不同同学
    for s in detail["students"]:
        assert s["assigned"] <= s["quota"]  # 不超过评阅上限
    # 学生只能看到自己的任务
    tasks = my_tasks(client, rid, "甲")
    assert len(tasks) == 2
    assert all(t["paper"]["author"] != "甲" for t in tasks)
    assert all(t["paper"]["snapshot"] is not None for t in tasks)  # 冻结卷快照


def test_shortfall_is_visible(client):
    # 只有两名学生：每份卷至多一名合格评阅人，必然缺额。
    _, detail = make_round(client, ["甲", "乙"], quota=2)
    for p in detail["papers"]:
        assert p["assigned"] == 1
        assert p["missing"] == 1


def test_zero_quota_gets_no_tasks(client):
    ws_id = make_worksheet(client)
    mids = [submit_method(client, ws_id, s) for s in ["甲", "乙", "丙"]]
    r = client.post(
        f"/api/worksheets/{ws_id}/review-rounds",
        json={"method_ids": mids, "quotas": {"甲": 2, "乙": 2, "丙": 0}},
        headers=TEACHER,
    )
    assert r.status_code == 201, r.text
    detail = r.json()
    assert my_tasks(client, detail["id"], "丙") == []
    # 丙的卷只能由甲、乙评；甲的卷只能由乙评（丙额度 0）→ 缺额可见。
    assert paper_of(detail, "甲")["missing"] == 1
    assert paper_of(detail, "丙")["missing"] == 0


# --------------------------------------------------------------------------- #
# 回避关系与重派
# --------------------------------------------------------------------------- #
def test_avoidance_cancels_and_refills(client):
    _, detail = make_round(client, ["甲", "乙", "丙", "丁"], quota=2)
    rid = detail["id"]
    # 选一个现存派单 (reviewer -> author)，加回避后它必须消失且名额被补上。
    target = detail["papers"][0]["assignments"][0]
    author = detail["papers"][0]["author"]
    reviewer = target["reviewer"]
    detail = put_avoidances(client, rid, [{"student": reviewer, "author": author}])
    p = paper_of(detail, author)
    assert p["missing"] == 0  # 覆盖不降
    assert all(a["reviewer"] != reviewer for a in p["assignments"])
    assert {"student": reviewer, "author": author} in [
        {"student": x["student"], "author": x["author"]} for x in detail["avoidances"]
    ]
    # 旧任务已失效，不能继续
    r = client.post(f"/api/review-tasks/{target['id']}/claim", headers=as_student(reviewer))
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "task_cancelled"


def test_unclaimed_tasks_kept_when_tie(client):
    """同覆盖下优先保留未认领派单：不触及现有派单的回避不应引起任何调换。"""
    _, detail = make_round(client, ["甲", "乙", "丙", "丁"], quota=1)
    rid = detail["id"]
    before = {
        a["id"]
        for p in detail["papers"]
        for a in p["assignments"]
    }
    # 找一对 (学生, 作者)：该学生当前没有评这位作者的卷，且不是作者本人。
    assigned_pairs = {
        (a["reviewer"], p["author"])
        for p in detail["papers"]
        for a in p["assignments"]
    }
    students = ["甲", "乙", "丙", "丁"]
    pair = next(
        (s, a)
        for s in students
        for a in students
        if s != a and (s, a) not in assigned_pairs
    )
    detail = put_avoidances(client, rid, [{"student": pair[0], "author": pair[1]}])
    after = {
        a["id"]
        for p in detail["papers"]
        for a in p["assignments"]
    }
    assert before == after  # 全部保留，无一调换


def test_reassigned_same_reviewer_gets_new_task(client):
    """被取消的旧任务不可复用：恢复资格后重新获派必须发新任务。"""
    _, detail = make_round(client, ["甲", "乙"], quota=2)
    rid = detail["id"]
    # 甲的卷只有乙能评（共两人）。记下乙评甲卷的任务。
    task_id = paper_of(detail, "甲")["assignments"][0]["id"]
    reviewer = paper_of(detail, "甲")["assignments"][0]["reviewer"]
    assert reviewer == "乙"
    # 回避：乙不能评甲 -> 任务取消，甲的卷缺 2
    detail = put_avoidances(client, rid, [{"student": "乙", "author": "甲"}])
    assert paper_of(detail, "甲")["missing"] == 2
    r = client.post(f"/api/review-tasks/{task_id}/claim", headers=as_student("乙"))
    assert r.status_code == 409
    # 解除回避 -> 重新派给乙，但必须是新任务
    detail = put_avoidances(client, rid, [])
    new_assignments = paper_of(detail, "甲")["assignments"]
    assert len(new_assignments) == 1
    assert new_assignments[0]["reviewer"] == "乙"
    assert new_assignments[0]["id"] != task_id
    # 旧任务依然是死的
    r = client.post(f"/api/review-tasks/{task_id}/claim", headers=as_student("乙"))
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "task_cancelled"


def test_claimed_and_commented_tasks_are_pinned(client):
    """已认领/已交评语且仍合格的任务在重排后原样保留并继续占额度。"""
    _, detail = make_round(client, ["甲", "乙", "丙", "丁"], quota=2)
    rid = detail["id"]
    tasks = my_tasks(client, rid, "甲")
    t_claim, t_comment = tasks[0], tasks[1]
    claim(client, t_claim["id"], "甲")
    claim(client, t_comment["id"], "甲")
    comment(client, t_comment["id"], "甲", "这一步的模板选得很巧")
    # 加一条与甲无关的回避，触发重排
    victim = next(
        p for p in detail["papers"]
        if p["author"] not in ("甲", t_claim["paper"]["author"], t_comment["paper"]["author"])
    )
    other = next(
        s["student"] for s in detail["students"]
        if s["student"] not in ("甲", victim["author"])
    )
    detail = put_avoidances(client, rid, [{"student": other, "author": victim["author"]}])
    # 甲的两个任务原样保留
    mine = {t["id"]: t for t in my_tasks(client, rid, "甲")}
    assert mine[t_claim["id"]]["state"] == "claimed"
    assert mine[t_comment["id"]]["state"] == "submitted"
    assert mine[t_comment["id"]]["comment"]["content"] == "这一步的模板选得很巧"
    # 甲的额度仍被占满
    me = next(s for s in detail["students"] if s["student"] == "甲")
    assert me["assigned"] == 2


def test_claimed_task_losing_eligibility_is_cancelled(client):
    """已认领任务失去资格即时失效；已交评语随任务退出本轮结果。"""
    _, detail = make_round(client, ["甲", "乙", "丙"], quota=2)
    rid = detail["id"]
    # 乙认领并评论甲的卷
    task = next(t for t in my_tasks(client, rid, "乙") if t["paper"]["author"] == "甲")
    claim(client, task["id"], "乙")
    comment(client, task["id"], "乙", "给甲的评语")
    detail = get_round(client, rid)
    assert paper_of(detail, "甲")["valid_comments"] == 1
    # 回避：乙不能评甲 -> 任务取消，评语退出结果
    detail = put_avoidances(client, rid, [{"student": "乙", "author": "甲"}])
    p = paper_of(detail, "甲")
    assert p["valid_comments"] == 0
    assert all(a["reviewer"] != "乙" for a in p["assignments"])
    r = client.post(f"/api/review-tasks/{task['id']}/claim", headers=as_student("乙"))
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "task_cancelled"


# --------------------------------------------------------------------------- #
# 认领与评语（幂等）
# --------------------------------------------------------------------------- #
def test_claim_is_idempotent(client):
    _, detail = make_round(client, ["甲", "乙", "丙"], quota=2)
    rid = detail["id"]
    task = my_tasks(client, rid, "甲")[0]
    first = claim(client, task["id"], "甲")
    again = claim(client, task["id"], "甲")
    assert first["state"] == again["state"] == "claimed"
    assert first["claimed_at"] == again["claimed_at"]
    # 不多占名额
    me = next(s for s in get_round(client, rid)["students"] if s["student"] == "甲")
    assert me["assigned"] == 2


def test_comment_requires_claim_and_is_idempotent(client):
    _, detail = make_round(client, ["甲", "乙", "丙"], quota=2)
    rid = detail["id"]
    task = my_tasks(client, rid, "甲")[0]
    # 未认领不能交评语
    r = client.post(
        f"/api/review-tasks/{task['id']}/comment",
        json={"content": "太早了"},
        headers=as_student("甲"),
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "task_not_claimed"

    claim(client, task["id"], "甲")
    r = client.post(
        f"/api/review-tasks/{task['id']}/comment",
        json={"content": "推导完整", "client_token": "tok-1"},
        headers=as_student("甲"),
    )
    assert r.status_code == 201, r.text
    assert r.json()["state"] == "submitted"
    # 重送同一评语（同 token 或同内容）-> 既有结果，不多写
    for body in ({"content": "推导完整", "client_token": "tok-1"},
                 {"content": "推导完整"},
                 {"content": "别的内容", "client_token": "tok-1"}):
        r = client.post(
            f"/api/review-tasks/{task['id']}/comment", json=body, headers=as_student("甲")
        )
        assert r.status_code == 200, r.text
        assert r.json()["comment"]["content"] == "推导完整"
    # 不同内容且无凭据 -> 拒绝改写
    r = client.post(
        f"/api/review-tasks/{task['id']}/comment",
        json={"content": "想改评语"},
        headers=as_student("甲"),
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "comment_conflict"
    # 仍然只有一条评语
    p = paper_of(get_round(client, rid), task["paper"]["author"])
    assert p["valid_comments"] == 1


def test_students_cannot_touch_others_tasks(client):
    _, detail = make_round(client, ["甲", "乙", "丙"], quota=2)
    rid = detail["id"]
    task = my_tasks(client, rid, "甲")[0]
    r = client.post(f"/api/review-tasks/{task['id']}/claim", headers=as_student("乙"))
    assert r.status_code == 403
    r = client.get(f"/api/review-tasks/{task['id']}", headers=as_student("乙"))
    assert r.status_code == 403
    r = client.post(
        f"/api/review-tasks/{task['id']}/comment",
        json={"content": "越权"},
        headers=as_student("乙"),
    )
    assert r.status_code == 403
    # 缺少身份头
    r = client.post(f"/api/review-tasks/{task['id']}/claim")
    assert r.status_code == 401


# --------------------------------------------------------------------------- #
# 发布
# --------------------------------------------------------------------------- #
def _fill_all_comments(client, rid: str, students) -> None:
    for s in students:
        for t in my_tasks(client, rid, s):
            claim(client, t["id"], s)
            comment(client, t["id"], s, f"{s} 的评语 for {t['paper']['author']}")


def test_publish_requires_two_comments_per_paper(client):
    students = ["甲", "乙", "丙"]
    _, detail = make_round(client, students, quota=2)
    rid = detail["id"]
    r = client.post(f"/api/review-rounds/{rid}/publish", headers=TEACHER)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "incomplete_reviews"

    _fill_all_comments(client, rid, students)
    r = client.post(f"/api/review-rounds/{rid}/publish", headers=TEACHER)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "published"
    # 重复发布拒绝
    r = client.post(f"/api/review-rounds/{rid}/publish", headers=TEACHER)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "already_published"


def test_author_reads_results_only_after_publish(client):
    students = ["甲", "乙", "丙"]
    _, detail = make_round(client, students, quota=2)
    rid = detail["id"]
    r = client.get(f"/api/review-rounds/{rid}/my-results", headers=as_student("甲"))
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "not_published"

    _fill_all_comments(client, rid, students)
    client.post(f"/api/review-rounds/{rid}/publish", headers=TEACHER)

    r = client.get(f"/api/review-rounds/{rid}/my-results", headers=as_student("甲"))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["paper"]["author"] == "甲"
    assert len(body["comments"]) == 2
    assert {c["reviewer"] for c in body["comments"]} == {"乙", "丙"}
    assert all(c["content"] for c in body["comments"])  # 完整评语发还作者
    # 非作者不能读
    r = client.get(f"/api/review-rounds/{rid}/my-results", headers=as_student("路人"))
    assert r.status_code == 403


def test_round_frozen_after_publish(client):
    students = ["甲", "乙", "丙"]
    _, detail = make_round(client, students, quota=2)
    rid = detail["id"]
    _fill_all_comments(client, rid, students)
    client.post(f"/api/review-rounds/{rid}/publish", headers=TEACHER)

    task = my_tasks(client, rid, "甲")[0]
    r = client.post(f"/api/review-tasks/{task['id']}/claim", headers=as_student("甲"))
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "round_closed"
    r = client.post(
        f"/api/review-tasks/{task['id']}/comment",
        json={"content": "晚了"},
        headers=as_student("甲"),
    )
    assert r.status_code == 409
    r = client.put(
        f"/api/review-rounds/{rid}/avoidances",
        json={"avoidances": [{"student": "甲", "author": "乙"}]},
        headers=TEACHER,
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "round_published"
    # 结果仍可读，原交卷保持原样
    assert get_round(client, rid)["status"] == "published"
    method_id = paper_of(get_round(client, rid), "甲")["method_id"]
    m = client.get(f"/api/methods/{method_id}").json()
    assert m["status"] == "submitted"
    snap = client.get(f"/api/methods/{method_id}/submission").json()["snapshot"]
    assert {e["blank_id"]: e["value"] for e in snap["entries"]}["ans"] == "1"


def test_invalidated_comment_blocks_publish(client):
    """失去资格的评语退出本轮结果：发布不得把它算进去；补位完成后才可发布。"""
    students = ["甲", "乙", "丙", "丁"]
    # 配额 3 > 每卷两评所需，留出补位余量。
    _, detail = make_round(client, students, quota=3)
    rid = detail["id"]
    _fill_all_comments(client, rid, students)
    # 选一条已交评语的派单 (评阅人 -> 作者)，加回避使其失效。
    victim = next(
        a for p in get_round(client, rid)["papers"] for a in p["assignments"]
        if a["state"] == "submitted"
    )
    author = next(
        p["author"] for p in get_round(client, rid)["papers"]
        if any(a["id"] == victim["id"] for a in p["assignments"])
    )
    detail = put_avoidances(
        client, rid, [{"student": victim["reviewer"], "author": author}]
    )
    p = paper_of(detail, author)
    assert p["valid_comments"] == 1  # 失效评语退出本轮结果
    r = client.post(f"/api/review-rounds/{rid}/publish", headers=TEACHER)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "incomplete_reviews"
    # 服务自动补位：新评阅人完成评语后即可发布
    backup = next(a for a in p["assignments"] if a["state"] == "open")
    claim(client, backup["id"], backup["reviewer"])
    comment(client, backup["id"], backup["reviewer"], "补位评语")
    r = client.post(f"/api/review-rounds/{rid}/publish", headers=TEACHER)
    assert r.status_code == 200, r.text
    # 作者只能读到两条有效评语，失效的不在内
    r = client.get(f"/api/review-rounds/{rid}/my-results", headers=as_student(author))
    comments = r.json()["comments"]
    assert len(comments) == 2
    assert all(c["reviewer"] != victim["reviewer"] for c in comments)


# --------------------------------------------------------------------------- #
# 并发：回避修改与认领/交评语并发时，结果须符合某个串行先后
# --------------------------------------------------------------------------- #
def test_concurrent_avoidance_and_claims_are_serializable(client):
    students = ["甲", "乙", "丙", "丁"]
    _, detail = make_round(client, students, quota=2)
    rid = detail["id"]

    errors = []

    def teacher_flip():
        try:
            for i in range(6):
                    pairs = [] if i % 2 else [{"student": "丁", "author": "甲"}]
                    r = client.put(
                        f"/api/review-rounds/{rid}/avoidances",
                        json={"avoidances": pairs},
                        headers=TEACHER,
                    )
                    assert r.status_code == 200, r.text
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    def student_work(name):
        try:
            for _ in range(6):
                for t in my_tasks(client, rid, name):
                    r = client.post(
                        f"/api/review-tasks/{t['id']}/claim", headers=as_student(name)
                    )
                    assert r.status_code in (200, 409), r.text
                    if r.status_code == 200:
                        rc = client.post(
                            f"/api/review-tasks/{t['id']}/comment",
                            json={"content": f"{name} 已阅"},
                            headers=as_student(name),
                        )
                        assert rc.status_code in (200, 201, 409), rc.text
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=teacher_flip)]
    threads += [threading.Thread(target=student_work, args=(s,)) for s in students]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors

    # 最终状态必须自洽：回避关系与派单同属一个串行点。
    final = get_round(client, rid)
    avoided = {(a["student"], a["author"]) for a in final["avoidances"]}
    for p in final["papers"]:
        reviewers = [a["reviewer"] for a in p["assignments"]]
        assert len(reviewers) == len(set(reviewers))  # 两位不同同学
        for rv in reviewers:
            assert rv != p["author"]
            assert (rv, p["author"]) not in avoided  # 新回避不配旧派单
    for s in final["students"]:
        assert s["assigned"] <= s["quota"]
