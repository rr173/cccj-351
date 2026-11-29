"""正式小测：计时与时间轴纯函数（无 IO）。

计时模型
========

每份正式答卷有两个持久化时刻：``first_entry_at``（首次入场的服务端时刻）
与 ``collected_at``（收卷时刻）。个人可用时长为 ``duration_seconds`` 的墙钟时间，
但**停表区间不计入消耗**：

    已消耗 = (now - first_entry_at) - |停表并集 ∩ [first_entry_at, now]|

停表有两种作用域：全班（``student IS NULL``）与单人。只要还有任一适用于该学生的
未解除停表，这段时间就不消耗个人时长。重叠停表天然取并集，因此不会重复增加时长。

入场时刻也按同一模型判定：停表区间一律裁剪到 ``[first_entry_at, now]``，所以
学生入场之前的停表时间不计入，入场瞬间若正处于停表中，则从入场起就被停表覆盖。

到期时刻 = ``first_entry_at + duration + 截至 now 的停表覆盖总长``。
停表期间剩余时长不变，因此到期时刻随停表顺延；所有量都由库里的墙钟时刻重算，
服务重启后仍按实际经过时间计时。

到期结算使用 ``expiry_at(now)`` 作为冻结时刻，而不是访问时刻：
即使到期后长时间无人访问或服务离线，之后查询得到的 ``collected_at`` 仍是
实际到期时刻。停表不可能“复活”已到期的卷，因为到期结算发生在停表创建之前。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional


def utcnow() -> datetime:
    """统一时钟入口，便于测试或运维替换。"""
    return datetime.now(timezone.utc)


def parse_ts(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def to_ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


@dataclass(frozen=True)
class Interval:
    start: datetime
    end: Optional[datetime]  # None = 尚未解除

    def covers_until(self, now: datetime) -> datetime:
        return now if self.end is None else min(self.end, now)


def covered_seconds(intervals: Iterable[Interval], start: datetime, now: datetime) -> float:
    """停表并集在 ``[start, now]`` 上的覆盖总秒数。"""
    spans: list[tuple[datetime, datetime]] = []
    joined = list(intervals)
    for iv in joined:
        s = max(iv.start, start)
        e = iv.covers_until(now)
        if e > s:
            spans.append((s, e))
    if not spans:
        return 0.0
    spans.sort()
    total = 0.0
    cur_s, cur_e = spans[0]
    for s, e in spans[1:]:
        if s <= cur_e:
            cur_e = max(cur_e, e)
        else:
            total += (cur_e - cur_s).total_seconds()
            cur_s, cur_e = s, e
    total += (cur_e - cur_s).total_seconds()
    return total


def is_paused(intervals: Iterable[Interval], now: datetime) -> bool:
    return any(iv.end is None and iv.start <= now for iv in intervals)


@dataclass
class PaperClock:
    first_entry_at: datetime
    duration_seconds: float
    intervals: list[Interval]

    def paused_seconds(self, now: datetime) -> float:
        return covered_seconds(self.intervals, self.first_entry_at, now)

    def is_paused(self, now: datetime) -> bool:
        return is_paused(self.intervals, now)

    def elapsed_seconds(self, now: datetime) -> float:
        live = max(0.0, (now - self.first_entry_at).total_seconds())
        return max(0.0, live - self.paused_seconds(now))

    def remaining_seconds(self, now: datetime) -> float:
        return max(0.0, self.duration_seconds - self.elapsed_seconds(now))

    def expiry_at(self, now: datetime) -> datetime:
        """按现存停表区间计算的（实际）到期时刻。"""
        total = self.paused_seconds(now)
        return self.first_entry_at + timedelta(seconds=self.duration_seconds + total)

    def is_expired(self, now: datetime) -> bool:
        return self.elapsed_seconds(now) >= self.duration_seconds


def entry_allowed(entry_start: datetime, entry_end: datetime, now: datetime) -> bool:
    return entry_start <= now < entry_end
