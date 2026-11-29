"""正式小测计时纯函数测试。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fraction_lab.formal_clock import (
    Interval,
    PaperClock,
    covered_seconds,
    entry_allowed,
    is_paused,
)

T0 = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def test_no_pause_elapsed_is_wall_clock():
    c = PaperClock(first_entry_at=T0, duration_seconds=100, intervals=[])
    assert c.elapsed_seconds(at(30)) == 30
    assert c.remaining_seconds(at(30)) == 70
    assert c.expiry_at(at(30)) == at(100)
    assert not c.is_expired(at(99.9))
    assert c.is_expired(at(100))


def test_pause_freezes_remaining_and_shifts_expiry():
    c = PaperClock(
        first_entry_at=T0,
        duration_seconds=100,
        intervals=[Interval(at(20), at(50))],
    )
    assert c.paused_seconds(at(60)) == 30
    assert c.elapsed_seconds(at(60)) == 30  # 60s 墙钟 - 30s 停表
    assert c.remaining_seconds(at(60)) == 70
    assert c.expiry_at(at(60)) == at(130)  # 顺延 30s


def test_open_pause_does_not_consume():
    c = PaperClock(
        first_entry_at=T0,
        duration_seconds=100,
        intervals=[Interval(at(20), None)],
    )
    assert c.is_paused(at(500))
    assert c.elapsed_seconds(at(500)) == 20
    assert c.remaining_seconds(at(500)) == 80
    assert not c.is_expired(at(10_000))


def test_overlapping_pauses_take_union_not_sum():
    # 全班 [10,40] 与个人 [20,60] 重叠：并集 [10,60] = 50s，而非 30+40=70s。
    c = PaperClock(
        first_entry_at=T0,
        duration_seconds=100,
        intervals=[Interval(at(10), at(40)), Interval(at(20), at(60))],
    )
    assert covered_seconds(c.intervals, c.first_entry_at, at(100)) == 50
    assert c.elapsed_seconds(at(100)) == 50
    assert c.remaining_seconds(at(100)) == 50


def test_pause_before_entry_does_not_count():
    # 学生 40s 才入场；入学前的停表 [0,30] 不计入个人时长。
    c = PaperClock(
        first_entry_at=at(40),
        duration_seconds=100,
        intervals=[Interval(at(0), at(30)), Interval(at(50), at(70))],
    )
    assert c.paused_seconds(at(100)) == 20  # 只有 [50,70]
    assert c.elapsed_seconds(at(100)) == 60 - 20


def test_pause_starting_after_now_is_ignored():
    c = PaperClock(
        first_entry_at=T0,
        duration_seconds=100,
        intervals=[Interval(at(80), None)],
    )
    assert not c.is_paused(at(10))
    assert c.elapsed_seconds(at(10)) == 10


def test_entry_window_half_open():
    assert entry_allowed(T0, at(100), T0)
    assert entry_allowed(T0, at(100), at(99.999))
    assert not entry_allowed(T0, at(100), at(100))
    assert not entry_allowed(T0, at(100), at(-1))


def test_is_paused_union_helper():
    assert is_paused([Interval(at(0), None)], at(5))
    assert not is_paused([Interval(at(0), at(4))], at(5))
    assert not is_paused([Interval(at(6), None)], at(5))
