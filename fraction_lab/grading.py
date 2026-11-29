"""正式小测评分纯逻辑（无 IO）：细则校验、勘误合并与冻结卷面评分。

评分模型
========

- 老师为每个空设**整数满分**，并为该空的若干**合法卡片**设 0 到满分之间的分数；
- 按**冻结卷面**评分：只有处于 ``confirmed`` 状态的卡片按细则取分，
  未列入细则的卡片和其他状态（empty/filled/review）一律得零；
- 首次发布后各空满分固定；勘误只修改部分空的卡片给分规则，并以
  **现行细则**为基础合并出新一版细则。
"""
from __future__ import annotations

from typing import Any


class GradingError(ValueError):
    """评分细则或分数非法，由 API 层映射为 422。"""


def check_int(value: Any, what: str) -> int:
    """严格整数校验：布尔与非整数值一律拒绝。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise GradingError(f"{what} 必须是整数，得到 {value!r}")
    return value


def check_score(value: Any, max_score: int, what: str) -> int:
    """校验一个落在 [0, 满分] 的整数分数（细则分值与裁决定分共用）。"""
    score = check_int(value, what)
    if not 0 <= score <= max_score:
        raise GradingError(f"{what} 的分值 {score} 超出 [0, {max_score}] 区间")
    return score


def validate_card_scores(
    blank_cards: dict[str, set[str]],
    maxima: dict[str, int],
    card_scores: Any,
) -> dict[str, dict[str, int]]:
    """校验 {空: {卡片: 分数}} 映射，返回按空补齐的规范形式。

    卡片须属于该空的合法集合；分数须为 [0, 满分] 的整数。
    """
    if not isinstance(card_scores, dict):
        raise GradingError("卡片给分规则必须是 {空: {卡片: 分数}} 的映射")
    unknown = sorted(set(card_scores) - set(blank_cards))
    if unknown:
        raise GradingError(f"给分规则中存在未知空: {unknown}")
    rules: dict[str, dict[str, int]] = {bid: {} for bid in blank_cards}
    for bid, entries in card_scores.items():
        if not isinstance(entries, dict):
            raise GradingError(f"空 {bid} 的给分规则必须是 {{卡片: 分数}} 映射")
        for card, score in entries.items():
            if card not in blank_cards[bid]:
                raise GradingError(
                    f"卡片 {card!r} 不在空 {bid} 的合法卡片集合 {sorted(blank_cards[bid])} 内"
                )
            rules[bid][card] = check_score(score, maxima[bid], f"空 {bid} 卡片 {card!r}")
    return rules


def validate_rubric(
    blank_cards: dict[str, set[str]],
    max_scores: Any,
    card_scores: Any,
) -> tuple[dict[str, int], dict[str, dict[str, int]]]:
    """校验首次发布的完整细则：每空整数满分 + 卡片给分规则。"""
    if not isinstance(max_scores, dict) or not max_scores:
        raise GradingError("必须为每个空给出整数满分 max_scores")
    unknown = sorted(set(max_scores) - set(blank_cards))
    if unknown:
        raise GradingError(f"满分表中存在未知空: {unknown}")
    missing = sorted(set(blank_cards) - set(max_scores))
    if missing:
        raise GradingError(f"以下空缺少满分: {missing}")
    maxima: dict[str, int] = {}
    for bid, value in max_scores.items():
        score = check_int(value, f"空 {bid} 的满分")
        if score < 0:
            raise GradingError(f"空 {bid} 的满分不能为负")
        maxima[bid] = score
    rules = validate_card_scores(blank_cards, maxima, card_scores or {})
    return maxima, rules


def apply_errata(
    blank_cards: dict[str, set[str]],
    maxima: dict[str, int],
    current_rules: dict[str, dict[str, int]],
    changes: Any,
) -> dict[str, dict[str, int]]:
    """以现行细则为基础合并勘误修改，返回新一版细则（满分固定不变）。"""
    delta = validate_card_scores(blank_cards, maxima, changes or {})
    merged = {bid: dict(cards) for bid, cards in current_rules.items()}
    for bid in blank_cards:
        merged.setdefault(bid, {})
    for bid, cards in delta.items():
        merged[bid].update(cards)
    return merged


def score_blank(value: Any, state: str, card_rules: dict[str, int]) -> int:
    """按细则给单个空评分：仅 confirmed 状态的已列卡片取分，其余得零。"""
    if state == "confirmed" and value is not None and value in card_rules:
        return card_rules[value]
    return 0
