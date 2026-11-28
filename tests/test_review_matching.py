"""互评派单匹配（review.assign_reviewers）的纯函数单元测试。"""
from __future__ import annotations

from fraction_lab import review


def test_max_coverage_respects_quota_and_slots():
    sel = review.assign_reviewers(
        reviewers=["r1", "r2"],
        papers=["p1", "p2"],
        quota={"r1": 1, "r2": 1},
        slots={"p1": 2, "p2": 2},
        eligible=lambda r, p: True,
        keep=set(),
    )
    # 总额度 2，最多覆盖 2 个名额
    assert len(sel) == 2
    # 每人不超额、每卷不超名额、同一人不重复评同一卷
    for r in ("r1", "r2"):
        assert sum(1 for x, _ in sel if x == r) <= 1
    for p in ("p1", "p2"):
        assert sum(1 for _, y in sel if y == p) <= 2
    assert len(sel) == len(set(sel))


def test_ineligible_edges_are_never_used():
    sel = review.assign_reviewers(
        reviewers=["r1", "r2"],
        papers=["p1"],
        quota={"r1": 2, "r2": 2},
        slots={"p1": 2},
        eligible=lambda r, p: r != "r1",
        keep=set(),
    )
    assert sel == {("r2", "p1")}  # 缺额允许，不合格的一律不派


def test_tie_break_prefers_keeping_open_assignments():
    # 两种方案覆盖相同（2），必须保留旧派单 (r1, p1)。
    sel = review.assign_reviewers(
        reviewers=["r1", "r2"],
        papers=["p1", "p2"],
        quota={"r1": 1, "r2": 1},
        slots={"p1": 1, "p2": 1},
        eligible=lambda r, p: True,
        keep={("r1", "p1")},
    )
    assert sel == {("r1", "p1"), ("r2", "p2")}


def test_forced_swap_when_capacity_shrinks():
    # r1 的额度已被钉住任务占满（调用方预先扣减为 0），旧派单只能让给 r2。
    sel = review.assign_reviewers(
        reviewers=["r1", "r2"],
        papers=["p1"],
        quota={"r1": 0, "r2": 1},
        slots={"p1": 1},
        eligible=lambda r, p: True,
        keep={("r1", "p1")},
    )
    assert sel == {("r2", "p1")}


def test_chain_swap_keeps_maximum_open_assignments():
    # r1 失去对 p1 的资格：最优解需要 r2 补 p1、r3 补 p2 的链式调换，
    # 但仍应保留未被波及的旧派单 (r2, p2) -> 不行，r2 得去 p1；
    # 验证结果覆盖最大且 (r3, p2) 之外的旧边尽量保留。
    sel = review.assign_reviewers(
        reviewers=["r1", "r2", "r3"],
        papers=["p1", "p2"],
        quota={"r1": 1, "r2": 1, "r3": 1},
        slots={"p1": 1, "p2": 1},
        eligible=lambda r, p: not (r == "r1" and p == "p1"),
        keep={("r1", "p1"), ("r2", "p2")},
    )
    assert len(sel) == 2
    assert ("r1", "p1") not in sel
    # 保留 (r2, p2) 的方案 (r1->p2? 不行，p2 只能一人) —— 最优为
    # {r1->p2, r2->p1} 或 {r3->p1, r2->p2}：后者保留一条旧边，费用更低。
    assert ("r2", "p2") in sel
