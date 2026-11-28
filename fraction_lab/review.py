"""互评派单匹配：纯函数，无 IO。

建模为最小费用最大流：

    源 -> 评阅人      容量 = 剩余额度，费用 0
    评阅人 -> 试卷    容量 1，仅资格允许的边；
                      现有未认领派单费用 0（优先保留），新派单费用 1
    试卷 -> 汇        容量 = 剩余名额，费用 0

最大流保证“覆盖尽可能多的评阅名额”；在所有最大流中费用最小，
等价于保留数量最多的未认领派单。已认领/已交评语的任务由调用方
预先钉住（扣减额度与名额），不参与本匹配。
"""
from __future__ import annotations

from typing import Callable


def assign_reviewers(
    reviewers: list[str],
    papers: list[str],
    quota: dict[str, int],
    slots: dict[str, int],
    eligible: Callable[[str, str], bool],
    keep: set[tuple[str, str]],
) -> set[tuple[str, str]]:
    """返回被选中的 (评阅人, 试卷) 边集合（不含调用方已钉住的任务）。

    reviewers / papers 建议传入排序后的列表，保证结果确定。
    quota / slots 为扣除钉住任务后的剩余容量。
    keep 为现有未认领派单对应的 (评阅人, 试卷) 边。
    """
    n, m = len(reviewers), len(papers)
    src, sink = 0, n + m + 1
    graph: list[list[list]] = [[] for _ in range(n + m + 2)]

    def add_edge(frm: int, to: int, cap: int, cost: int) -> None:
        graph[frm].append([to, cap, cost, len(graph[to])])
        graph[to].append([frm, 0, -cost, len(graph[frm]) - 1])

    for i, r in enumerate(reviewers):
        if quota.get(r, 0) > 0:
            add_edge(src, 1 + i, quota[r], 0)

    pair_edges: list[tuple[str, str, int, int]] = []
    for i, r in enumerate(reviewers):
        if quota.get(r, 0) <= 0:
            continue
        for j, p in enumerate(papers):
            if slots.get(p, 0) <= 0:
                continue
            if not eligible(r, p):
                continue
            cost = 0 if (r, p) in keep else 1
            add_edge(1 + i, 1 + n + j, 1, cost)
            pair_edges.append((r, p, 1 + i, len(graph[1 + i]) - 1))

    for j, p in enumerate(papers):
        if slots.get(p, 0) > 0:
            add_edge(1 + n + j, sink, slots[p], 0)

    _min_cost_max_flow(graph, src, sink)

    selected: set[tuple[str, str]] = set()
    for r, p, node, idx in pair_edges:
        if graph[node][idx][1] == 0:  # 容量 1 用尽 => 该边有流量
            selected.add((r, p))
    return selected


def _min_cost_max_flow(graph: list[list[list]], src: int, sink: int) -> None:
    """SSP：每次沿费用最小的增广路增广，得到最小费用最大流。

    残量网络含负费用反向边（用于“换边保留旧派单”），
    故用 Bellman-Ford 求最短路而非 Dijkstra。
    """
    n = len(graph)
    inf = float("inf")
    while True:
        dist = [inf] * n
        prev_v = [-1] * n
        prev_e = [-1] * n
        dist[src] = 0
        for _ in range(n):
            updated = False
            for v in range(n):
                if dist[v] == inf:
                    continue
                for i, e in enumerate(graph[v]):
                    if e[1] > 0 and dist[e[0]] > dist[v] + e[2]:
                        dist[e[0]] = dist[v] + e[2]
                        prev_v[e[0]] = v
                        prev_e[e[0]] = i
                        updated = True
            if not updated:
                break
        if dist[sink] == inf:
            return
        d = inf
        v = sink
        while v != src:
            d = min(d, graph[prev_v[v]][prev_e[v]][1])
            v = prev_v[v]
        v = sink
        while v != src:
            e = graph[prev_v[v]][prev_e[v]]
            e[1] -= d
            graph[v][e[3]][1] += d
            v = prev_v[v]
