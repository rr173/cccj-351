"""端到端规则测试。运行：PYTHONPATH=.pylibs python -m pytest -q"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "test.db"
    monkeypatch.setenv("FRACTION_LAB_DB", str(db_file))
    # 延迟导入，确保环境变量先生效。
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
def make_attempt(client, worksheet_payload=None):
    payload = worksheet_payload or _seed_payload()
    r = client.post("/api/worksheets", json=payload)
    assert r.status_code == 201, r.text
    ws_id = r.json()["id"]
    r = client.post(f"/api/worksheets/{ws_id}/attempts", json={"student": "张同学"})
    assert r.status_code == 201, r.text
    att = r.json()
    return ws_id, att, att["methods"][0]["id"]


def entry_map(method: dict) -> dict:
    return {e["blank_id"]: e for e in method["entries"]}


def fill(client, method_id, blank_id, card, rev):
    r = client.post(
        f"/api/methods/{method_id}/fill",
        json={"blank_id": blank_id, "card": card, "expected_revision": rev},
    )
    assert r.status_code == 200, r.text
    return r.json()


def confirm(client, method_id, blank_ids, rev, updates=None):
    body = {"blank_ids": blank_ids, "expected_revision": rev}
    if updates:
        body["updates"] = updates
    r = client.post(f"/api/methods/{method_id}/confirm", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _seed_payload():
    # 与 seed.py 保持一致的内联副本，避免测试依赖脚本副作用。
    from seed import WORKSHEET

    return WORKSHEET


# --------------------------------------------------------------------------- #
# 1. 有限集合：非法卡片拒绝（不识别自然语言/自由文本）
# --------------------------------------------------------------------------- #
def test_fill_rejects_card_outside_finite_set(client):
    _, _, mid = make_attempt(client)
    r = client.post(
        f"/api/methods/{mid}/fill",
        json={"blank_id": "num", "card": "分子是一", "expected_revision": 1},
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "engine" or "允许集合" in r.json()["error"]["message"]


def test_unknown_blank_rejected(client):
    _, _, mid = make_attempt(client)
    r = client.post(
        f"/api/methods/{mid}/fill",
        json={"blank_id": "nope", "card": "1", "expected_revision": 1},
    )
    assert r.status_code == 422


# --------------------------------------------------------------------------- #
# 2. 基础模板起点 + 显式确认才能作前提；未确认不能推出下游
# --------------------------------------------------------------------------- #
def test_base_templates_start_chain_and_confirmation_is_explicit(client):
    _, _, mid = make_attempt(client)
    m = fill(client, mid, "num", "1", 1)
    assert entry_map(m)["num"]["state"] == "filled"
    # 已填未确认不能作为前提：eq_num 尚空，确认应失败。
    r = client.post(
        f"/api/methods/{mid}/confirm",
        json={"blank_ids": ["eq_num"], "expected_revision": m["revision"]},
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "blank_empty"

    # 基础模板无先修空，可作为起点显式确认。
    m = confirm(client, mid, ["num"], m["revision"])
    assert entry_map(m)["num"]["state"] == "confirmed"
    assert entry_map(m)["num"]["confirmed_template_id"] == "t_num_base"


def test_full_chain_method_a_then_submit(client):
    _, _, mid = make_attempt(client)
    rev = 1
    for bid, card in [("num", "1"), ("den", "2"), ("k", "2")]:
        m = fill(client, mid, bid, card, rev)
        rev = m["revision"]
        m = confirm(client, mid, [bid], rev)
        rev = m["revision"]
    # 组整体确认：eq_num/eq_den 同时提交，各自由已确认外部步骤推出。
    m = fill(client, mid, "eq_num", "2", rev)
    rev = m["revision"]
    m = fill(client, mid, "eq_den", "4", rev)
    rev = m["revision"]
    m = confirm(client, mid, ["eq_num", "eq_den"], rev)
    rev = m["revision"]
    m = fill(client, mid, "conclusion", "2/4", rev)
    rev = m["revision"]
    m = confirm(client, mid, ["conclusion"], rev)
    rev = m["revision"]

    r = client.post(f"/api/methods/{mid}/submit", json={"expected_revision": rev})
    assert r.status_code == 200, r.text
    m = r.json()
    assert m["status"] == "submitted"

    r = client.get(f"/api/methods/{mid}/submission")
    assert r.status_code == 200
    snap = r.json()["snapshot"]
    assert {e["blank_id"]: e["value"] for e in snap["entries"]}["conclusion"] == "2/4"


def test_submit_blocked_when_required_blank_unconfirmed(client):
    _, _, mid = make_attempt(client)
    r = client.post(f"/api/methods/{mid}/submit", json={"expected_revision": 1})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "required_blanks_unconfirmed"


# --------------------------------------------------------------------------- #
# 3. 循环不能自证；但必须能追溯到外部已确认空或基础模板
# --------------------------------------------------------------------------- #
def test_circular_group_cannot_self_justify(client):
    # p 为外部基础空；a/b 互相引用且各自无基础模板，构成纯循环。
    payload = {
        "title": "循环题单",
        "blanks": [
            {
                "id": "p", "label": "外部前提", "cards": ["z"], "required": False,
                "templates": [{"id": "tp_base", "allowed_value": "z", "requires": []}],
            },
            {
                "id": "a", "label": "A", "cards": ["x"], "required": True,
                "templates": [
                    {"id": "ta_cyc", "allowed_value": "x",
                     "requires": [{"blank_id": "b", "allowed_values": ["y"]}]},
                    {"id": "ta_from_p", "allowed_value": "x",
                     "requires": [{"blank_id": "p", "allowed_values": ["z"]}]},
                ],
            },
            {
                "id": "b", "label": "B", "cards": ["y"], "required": True,
                "templates": [
                    {"id": "tb_cyc", "allowed_value": "y",
                     "requires": [{"blank_id": "a", "allowed_values": ["x"]}]},
                ],
            },
        ],
    }
    _, _, mid = make_attempt(client, payload)
    m = fill(client, mid, "a", "x", 1)
    rev = m["revision"]
    m = fill(client, mid, "b", "y", rev)
    rev = m["revision"]
    # p 未确认；a<->b 互相引用的组提交必须失败（循环不能自证）。
    r = client.post(
        f"/api/methods/{mid}/confirm",
        json={"blank_ids": ["a", "b"], "expected_revision": rev},
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "ungrounded_confirmation"

    # 确认外部基础空 p 后：a 可由 p 落地，b 再由已确认的 a 推出。
    m = fill(client, mid, "p", "z", rev)
    rev = m["revision"]
    m = confirm(client, mid, ["p"], rev)
    rev = m["revision"]
    m = confirm(client, mid, ["a", "b"], rev)
    em = entry_map(m)
    assert em["a"]["state"] == "confirmed"
    assert em["b"]["state"] == "confirmed"
    assert em["a"]["confirmed_template_id"] == "ta_from_p"


# --------------------------------------------------------------------------- #
# 4. 纠正 -> 级联待复查（保留原答、不可作前提、恢复需重新确认）
# --------------------------------------------------------------------------- #
def test_correction_cascades_to_review_and_requires_reconfirm(client):
    _, _, mid = make_attempt(client)
    rev = 1
    for bid, card in [("num", "1"), ("den", "2"), ("k", "2")]:
        m = fill(client, mid, bid, card, rev); rev = m["revision"]
        m = confirm(client, mid, [bid], rev); rev = m["revision"]
    m = fill(client, mid, "eq_num", "2", rev); rev = m["revision"]
    m = confirm(client, mid, ["eq_num"], rev); rev = m["revision"]
    m = fill(client, mid, "eq_den", "4", rev); rev = m["revision"]
    m = confirm(client, mid, ["eq_den"], rev); rev = m["revision"]
    m = fill(client, mid, "conclusion", "2/4", rev); rev = m["revision"]
    m = confirm(client, mid, ["conclusion"], rev); rev = m["revision"]
    assert entry_map(m)["conclusion"]["state"] == "confirmed"

    # 纠正前提 k：2 -> 3。下游 eq_num/eq_den/conclusion 全部失去依据。
    m = fill(client, mid, "k", "3", rev)
    em = entry_map(m)
    for bid in ("eq_num", "eq_den", "conclusion"):
        assert em[bid]["state"] == "review", bid
        assert em[bid]["confirmed_template_id"] is None
    # 原答仍然展示。
    assert em["conclusion"]["value"] == "2/4"
    rev = m["revision"]

    # 待复查不能作前提：尝试确认一个依赖 review 空的新结论必然失败。
    m = fill(client, mid, "conclusion", "3/6", rev)
    rev = m["revision"]
    r = client.post(
        f"/api/methods/{mid}/confirm",
        json={"blank_ids": ["conclusion"], "expected_revision": rev},
    )
    assert r.status_code == 409

    # 即使把 k 改回 2 使取值条件恢复，review 也不会自动确认；
    # 且被改过的 k 自身回到 filled，必须先重新确认 k，再逐级重新请求确认。
    m = fill(client, mid, "k", "2", rev)
    rev = m["revision"]
    assert entry_map(m)["k"]["state"] == "filled"
    assert entry_map(m)["eq_num"]["state"] == "review"
    m = confirm(client, mid, ["k"], rev)
    rev = m["revision"]
    m = confirm(client, mid, ["eq_num", "eq_den"], rev)
    rev = m["revision"]
    # conclusion 当前是试探性的 3/6，与恢复后前提支持的 2/4 模板不符，需填回再确认。
    m = fill(client, mid, "conclusion", "2/4", rev)
    rev = m["revision"]
    m = confirm(client, mid, ["conclusion"], rev)
    assert entry_map(m)["conclusion"]["state"] == "confirmed"


def test_alternative_template_keeps_confirmation_when_still_supported(client):
    payload = {
        "title": "双模板保留题单",
        "blanks": [
            {"id": "p1", "label": "前提一", "cards": ["on", "off"], "required": False,
             "templates": [{"id": "tp1", "allowed_value": "on", "requires": []}]},
            {"id": "p2", "label": "前提二", "cards": ["on", "off"], "required": False,
             "templates": [{"id": "tp2", "allowed_value": "on", "requires": []}]},
            {"id": "c", "label": "结论", "cards": ["yes"], "required": True,
             "templates": [
                 {"id": "tc1", "allowed_value": "yes",
                  "requires": [{"blank_id": "p1", "allowed_values": ["on"]}]},
                 {"id": "tc2", "allowed_value": "yes",
                  "requires": [{"blank_id": "p2", "allowed_values": ["on"]}]},
             ]},
        ],
    }
    _, _, mid = make_attempt(client, payload)
    m = fill(client, mid, "p1", "on", 1); rev = m["revision"]
    m = confirm(client, mid, ["p1"], rev); rev = m["revision"]
    m = fill(client, mid, "p2", "on", rev); rev = m["revision"]
    m = confirm(client, mid, ["p2"], rev); rev = m["revision"]
    m = fill(client, mid, "c", "yes", rev); rev = m["revision"]
    m = confirm(client, mid, ["c"], rev)
    assert entry_map(m)["c"]["confirmed_template_id"] == "tc1"
    rev = m["revision"]

    # p1 被改掉：tc1 失效，但 tc2 仍由已确认的 p2 支持 -> 确认保留。
    m = fill(client, mid, "p1", "off", rev)
    assert entry_map(m)["c"]["state"] == "confirmed"
    # 再破坏 p2，此时两套模板都失去支持 -> 转待复查，原答保留。
    rev = m["revision"]
    m = fill(client, mid, "p2", "off", rev)
    assert entry_map(m)["c"]["state"] == "review"
    assert entry_map(m)["c"]["value"] == "yes"


# --------------------------------------------------------------------------- #
# 5. 分支：快照继承、彼此独立、兄弟可见不可引用
# --------------------------------------------------------------------------- #
def test_branch_inherits_snapshot_and_methods_are_independent(client):
    ws_id, att, mid = make_attempt(client)
    rev = 1
    for bid, card in [("num", "1"), ("den", "2"), ("k", "2")]:
        m = fill(client, mid, bid, card, rev); rev = m["revision"]
        m = confirm(client, mid, [bid], rev); rev = m["revision"]

    r = client.post(
        f"/api/methods/{mid}/branch",
        json={"name": "方法乙（乘3）", "source_blank_id": "k", "expected_revision": rev},
    )
    assert r.status_code == 201, r.text
    child = r.json()
    cid = child["id"]
    # 快照继承：分支时刻已确认步骤在新方法内仍为 confirmed。
    em = entry_map(child)
    for bid in ("num", "den", "k"):
        assert em[bid]["state"] == "confirmed"
    assert em["conclusion"]["state"] == "empty"

    # 分支只能从已确认步骤创建。
    r = client.post(
        f"/api/methods/{cid}/branch",
        json={"name": "非法分支", "source_blank_id": "conclusion", "expected_revision": 1},
    )
    assert r.status_code == 422

    # 两条方法彼此独立：子方法改 k=3 不影响父方法。
    m = fill(client, cid, "k", "3", 1)
    assert entry_map(m)["k"]["state"] == "filled"
    parent = client.get(f"/api/methods/{mid}").json()
    assert entry_map(parent)["k"]["value"] == "2"
    assert entry_map(parent)["k"]["state"] == "confirmed"

    # 同一 attempt 下兄弟方法可见（GET 尝试详情包含两条方法）。
    detail = client.get(f"/api/attempts/{att['id']}").json()
    ids = {m["id"] for m in detail["methods"]}
    assert {mid, cid} <= ids

    # 子方法完成方法乙并交卷。
    rev = m["revision"]
    m = confirm(client, cid, ["k"], rev); rev = m["revision"]
    m = fill(client, cid, "eq_num", "3", rev); rev = m["revision"]
    m = fill(client, cid, "eq_den", "6", rev); rev = m["revision"]
    m = confirm(client, cid, ["eq_num", "eq_den"], rev); rev = m["revision"]
    m = fill(client, cid, "conclusion", "3/6", rev); rev = m["revision"]
    m = confirm(client, cid, ["conclusion"], rev); rev = m["revision"]
    r = client.post(f"/api/methods/{cid}/submit", json={"expected_revision": rev})
    assert r.status_code == 200
    # 父方法仍开放，且未被子方法的填写污染。
    parent = client.get(f"/api/methods/{mid}").json()
    assert parent["status"] == "open"
    assert entry_map(parent)["eq_num"]["state"] == "empty"


def test_sibling_confirmations_cannot_be_referenced_across_methods(client):
    _, _, mid_a = make_attempt(client)
    # 父方法确认 num。
    m = fill(client, mid_a, "num", "1", 1)
    rev = m["revision"]
    m = confirm(client, mid_a, ["num"], rev)
    rev = m["revision"]
    r = client.post(
        f"/api/methods/{mid_a}/branch",
        json={"name": "方法乙", "source_blank_id": "num", "expected_revision": rev},
    )
    mid_b = r.json()["id"]

    # 方法乙确认 den，然后尝试在父方法里引用 den——父方法没有该确认，必须失败。
    m = fill(client, mid_b, "den", "2", 1)
    rev_b = m["revision"]
    confirm(client, mid_b, ["den"], rev_b)

    parent = client.get(f"/api/methods/{mid_a}").json()
    rev = parent["revision"]
    m = fill(client, mid_a, "k", "2", rev); rev = m["revision"]
    m = confirm(client, mid_a, ["k"], rev); rev = m["revision"]
    m = fill(client, mid_a, "eq_den", "4", rev); rev = m["revision"]
    # 父方法的 den 从未确认，尽管兄弟方法已确认：跨方法引用被拒绝。
    r = client.post(
        f"/api/methods/{mid_a}/confirm",
        json={"blank_ids": ["eq_den"], "expected_revision": rev},
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "ungrounded_confirmation"


# --------------------------------------------------------------------------- #
# 6. 交卷冻结 + 草稿分支不改变原交卷
# --------------------------------------------------------------------------- #
def test_submitted_method_is_frozen_and_draft_branch_preserves_it(client):
    _, _, mid = make_attempt(client)
    rev = 1
    for bid, card in [("num", "1"), ("den", "2"), ("k", "2"),
                      ("eq_num", "2"), ("eq_den", "4"), ("conclusion", "2/4")]:
        m = fill(client, mid, bid, card, rev); rev = m["revision"]
        m = confirm(client, mid, [bid], rev)
        rev = m["revision"]
    r = client.post(f"/api/methods/{mid}/submit", json={"expected_revision": rev})
    assert r.status_code == 200
    frozen_rev = r.json()["revision"]

    # 冻结后任何写入都被拒绝。
    r = client.post(
        f"/api/methods/{mid}/fill",
        json={"blank_id": "num", "card": "2", "expected_revision": frozen_rev},
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "method_frozen"
    r = client.post(
        f"/api/methods/{mid}/confirm",
        json={"blank_ids": ["num"], "expected_revision": frozen_rev},
    )
    assert r.status_code == 409

    # 从已交卷方法分草稿：强制 is_draft，继承快照，原交卷内容不变。
    r = client.post(
        f"/api/methods/{mid}/branch",
        json={"name": "交卷后的修改草稿", "source_blank_id": "conclusion",
              "expected_revision": frozen_rev},
    )
    assert r.status_code == 201
    draft = r.json()
    assert draft["is_draft"] is True
    assert entry_map(draft)["conclusion"]["state"] == "confirmed"

    m = fill(client, draft["id"], "k", "3", 1)
    assert entry_map(m)["eq_num"]["state"] == "review"

    original = client.get(f"/api/methods/{mid}").json()
    assert original["status"] == "submitted"
    assert entry_map(original)["k"]["value"] == "2"
    snap = client.get(f"/api/methods/{mid}/submission").json()["snapshot"]
    assert snap["revision"] == frozen_rev - 1


# --------------------------------------------------------------------------- #
# 7. 乐观锁：两个终端改同一方法，陈旧 revision 不得混入
# --------------------------------------------------------------------------- #
def test_optimistic_revision_blocks_stale_terminal(client):
    _, _, mid = make_attempt(client)
    # 终端 A 与 B 同时基于 revision=1。
    r_a = client.post(
        f"/api/methods/{mid}/fill",
        json={"blank_id": "num", "card": "1", "expected_revision": 1},
    )
    assert r_a.status_code == 200
    assert r_a.json()["revision"] == 2
    # 终端 B 拿旧 revision 写入 -> 冲突，落库内容不被覆盖。
    r_b = client.post(
        f"/api/methods/{mid}/fill",
        json={"blank_id": "num", "card": "2", "expected_revision": 1},
    )
    assert r_b.status_code == 409
    assert r_b.json()["error"]["code"] == "revision_conflict"
    m = client.get(f"/api/methods/{mid}").json()
    assert entry_map(m)["num"]["value"] == "1"
    assert m["revision"] == 2

    # 同值重复填写不产生新版本。
    r = client.post(
        f"/api/methods/{mid}/fill",
        json={"blank_id": "num", "card": "1", "expected_revision": 2},
    )
    assert r.json()["revision"] == 2


def test_review_entry_must_be_reconfirmed_before_serving_as_premise(client):
    # 端到端：review 空在事件流中留痕，且重新确认后产生 confirm 事件。
    _, _, mid = make_attempt(client)
    rev = 1
    for bid, card in [("num", "1"), ("den", "2"), ("k", "2")]:
        m = fill(client, mid, bid, card, rev); rev = m["revision"]
        m = confirm(client, mid, [bid], rev); rev = m["revision"]
    m = fill(client, mid, "eq_num", "2", rev); rev = m["revision"]
    confirm(client, mid, ["eq_num"], rev)
    events = client.get(f"/api/methods/{mid}/events").json()["events"]
    kinds = [e["kind"] for e in events]
    assert "confirm" in kinds

    m = fill(client, mid, "k", "3", rev + 1)
    events = client.get(f"/api/methods/{mid}/events").json()["events"]
    inv = [e for e in events if e["kind"] == "invalidate"]
    assert any(e["blank_id"] == "eq_num" and e["detail"]["retained_answer"] == "2" for e in inv)


# --------------------------------------------------------------------------- #
# 8. 教师题单定义校验
# --------------------------------------------------------------------------- #
def test_teacher_schema_validation(client):
    # 模板允许值不在卡片集合内 -> 拒绝。
    bad = {
        "title": "坏题单",
        "blanks": [
            {"id": "a", "label": "A", "cards": ["x"], "required": True,
             "templates": [{"id": "t", "allowed_value": "z", "requires": []}]},
        ],
    }
    r = client.post("/api/worksheets", json=bad)
    assert r.status_code == 409

    # 先修空引用不存在的空 -> 拒绝。
    bad2 = {
        "title": "坏题单2",
        "blanks": [
            {"id": "a", "label": "A", "cards": ["x"], "required": True,
             "templates": [{"id": "t", "allowed_value": "x",
                            "requires": [{"blank_id": "ghost", "allowed_values": ["x"]}]}]},
        ],
    }
    r = client.post("/api/worksheets", json=bad2)
    assert r.status_code == 409
