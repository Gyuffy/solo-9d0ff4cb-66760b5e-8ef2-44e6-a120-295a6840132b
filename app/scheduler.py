"""面包房单炉进炉核对的精确调度内核。

时间模型（全部为同一时钟下的整数分钟）：

* 每盘面团有最早进炉分钟 ``earliest``（释放时刻）、最晚进炉分钟
  ``latest``（窗口截止）和烤制时长 ``duration``。
* 只有烤制时长相同的盘才能同炉；每炉盘数不得超过炉位数 ``capacity``。
* 单炉串行：一炉在第 ``t`` 分钟进炉、时长 ``p``，则烤箱占用到
  ``occupied_until = t + p``（占用截止分钟，即出炉时刻）。下一炉的
  实际进炉分钟必须 ``>= occupied_until``。
* 对一组已选定顺序的炉次，每炉最早可开时刻是确定的：
  ``max(烤箱空闲时刻, 本组各盘最早进炉分钟)``。推迟开炉只会让后续炉次
  更晚，不可能帮助满足任何最晚窗口，因此在最多 10 盘的规模下，用枚举
  子集 + 记忆化 DFS 即可得到**精确**的可行性结论，而不是启发式近似。

对外三个核心问题：

1. :meth:`Scheduler.safe_combinations` —— 指定分钟 ``minute`` 现在能进炉、
   且承诺该组合后余盘仍能全部在各自窗口内进炉的全部组合；
2. :meth:`Scheduler.earliest_safe_minute` —— 当下无安全组合时，最早可安全
   开炉的分钟（相对指定分钟向前看），无解返回 ``None``；
3. :meth:`Scheduler.feasible` —— 给定余盘与烤箱空闲时刻，是否存在完整
   可行排程（确认时按实际进炉分钟重新核对用）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence


@dataclass(frozen=True, slots=True)
class TraySpec:
    """调度所用的一盘面团的不可变视图。"""

    id: int
    tray_no: int
    earliest: int
    latest: int
    duration: int


@dataclass(frozen=True, slots=True)
class BatchDecision:
    """一个已确定的炉次（求解结果中的一步）。"""

    tray_ids: tuple[int, ...]
    start_minute: int
    duration_minute: int
    occupied_until: int

    @property
    def size(self) -> int:
        return len(self.tray_ids)


@dataclass(frozen=True, slots=True)
class SafeCombo:
    """在指定分钟可进炉且对余盘安全的组合。"""

    group: tuple[int, ...]
    minute: int
    duration: int
    occupied_until: int

    @property
    def size(self) -> int:
        return len(self.group)


class Scheduler:
    """精确求解器。盘数上限 10，子集枚举规模很小。"""

    def __init__(self, trays: Sequence[TraySpec], capacity: int):
        if capacity < 1:
            raise ValueError("炉位数 capacity 必须 >= 1")
        self.trays: dict[int, TraySpec] = {t.id: t for t in trays}
        self.capacity = capacity
        self._feasible_memo: dict[tuple[frozenset[int], int], bool] = {}

    # ------------------------------------------------------------------
    # 组合枚举
    # ------------------------------------------------------------------
    def iter_groups(self, remaining: Iterable[int]):
        """枚举所有结构合法的炉次子集。

        合法 = 非空、盘数 <= 炉位、组内烤制时长完全相同。
        产出 ``(按 id 排序的盘 id 元组, 烤制时长)``。
        """
        by_duration: dict[int, list[int]] = {}
        for tray_id in remaining:
            by_duration.setdefault(self.trays[tray_id].duration, []).append(tray_id)

        for duration, members in by_duration.items():
            members.sort()
            m = len(members)
            for mask in range(1, 1 << m):
                if mask.bit_count() > self.capacity:
                    continue
                group = tuple(members[i] for i in range(m) if mask & (1 << i))
                yield group, duration

    # ------------------------------------------------------------------
    # 单组在某分钟的即时约束
    # ------------------------------------------------------------------
    def can_enter_at(self, group: tuple[int, ...], minute: int, oven_free_at: int) -> bool:
        """该组在 ``minute`` 进炉是否满足烤箱空闲与每盘窗口（含端点）。"""
        if minute < oven_free_at:
            return False
        for tray_id in group:
            tray = self.trays[tray_id]
            if not (tray.earliest <= minute <= tray.latest):
                return False
        return True

    # ------------------------------------------------------------------
    # 完整可行性（精确 DFS + 记忆化）
    # ------------------------------------------------------------------
    def feasible(self, remaining: Iterable[int], oven_free_at: int) -> bool:
        """余盘 ``remaining`` 在烤箱于 ``oven_free_at`` 空闲时能否全部排下。"""
        remaining_set = frozenset(remaining)
        if not remaining_set:
            return True

        key = (remaining_set, oven_free_at)
        cached = self._feasible_memo.get(key)
        if cached is not None:
            return cached

        for group, duration in self.iter_groups(remaining_set):
            # 该组的最早（也是对后续最有利的）开炉时刻。
            start = max(
                oven_free_at,
                max(self.trays[tid].earliest for tid in group),
            )
            # 最早开炉都晚于组内某盘的最晚进炉，则此组不可行。
            if start > min(self.trays[tid].latest for tid in group):
                continue
            if self.feasible(remaining_set.difference(group), start + duration):
                self._feasible_memo[key] = True
                return True

        self._feasible_memo[key] = False
        return False

    def solve(
        self, remaining: Iterable[int], oven_free_at: int
    ) -> list[BatchDecision] | None:
        """返回一条**炉次最少**（其次开炉时刻序列最早）的可行序列；无解 None。

        每个状态枚举全部合法组并记忆化，在所有可行序列中按
        ``(炉次数, 各炉开炉分钟序列)`` 取最优，因此长盘会优先同炉。
        """
        memo: dict[tuple[frozenset[int], int], list[BatchDecision] | None] = {}

        def dfs(rem: frozenset[int], free_at: int) -> list[BatchDecision] | None:
            if not rem:
                return []
            key = (rem, free_at)
            if key in memo:
                return memo[key]

            best_score: tuple[int, tuple[int, ...]] | None = None
            best_plan: list[BatchDecision] | None = None

            for group, duration in self.iter_groups(rem):
                start = max(
                    free_at,
                    max(self.trays[tid].earliest for tid in group),
                )
                if start > min(self.trays[tid].latest for tid in group):
                    continue
                tail = dfs(rem.difference(group), start + duration)
                if tail is None:
                    continue
                candidate = [
                    BatchDecision(
                        tray_ids=group,
                        start_minute=start,
                        duration_minute=duration,
                        occupied_until=start + duration,
                    )
                ] + tail
                score = (len(candidate), tuple(d.start_minute for d in candidate))
                if best_score is None or score < best_score:
                    best_score = score
                    best_plan = candidate

            memo[key] = best_plan
            return best_plan

        return dfs(frozenset(remaining), oven_free_at)

    # ------------------------------------------------------------------
    # 面向 API 的两个规划问题
    # ------------------------------------------------------------------
    def safe_combinations(
        self,
        minute: int,
        pending_ids: Iterable[int],
        oven_free_at: int,
    ) -> list[SafeCombo]:
        """列出 ``minute`` 当下可进炉、且余盘仍可行的全部组合。"""
        pending_set = frozenset(pending_ids)
        combos: list[SafeCombo] = []
        for group, duration in self.iter_groups(pending_set):
            if not self.can_enter_at(group, minute, oven_free_at):
                continue
            remainder = pending_set.difference(group)
            if self.feasible(remainder, minute + duration):
                combos.append(
                    SafeCombo(
                        group=group,
                        minute=minute,
                        duration=duration,
                        occupied_until=minute + duration,
                    )
                )
        combos.sort(key=lambda c: (c.duration, c.group))
        return combos

    def earliest_safe_minute(
        self,
        query_minute: int,
        pending_ids: Iterable[int],
        oven_free_at: int,
    ) -> tuple[int | None, SafeCombo | None]:
        """最早可安全开炉分钟。

        在 ``t >= max(query_minute, oven_free_at)`` 的范围内，找最小的
        ``t``，使存在一个组在 ``t`` 进炉且余盘可行。对每个候选组，其最早
        合法时刻为 ``max(下界, 组内最早进炉)``；更早开炉对余盘只会更有利，
        因此逐组取该规范时刻即可精确得到答案。

        返回 ``(分钟, 达成该分钟的组合)``；完全无解返回 ``(None, None)``。
        """
        pending_set = frozenset(pending_ids)
        lower_bound = max(query_minute, oven_free_at)
        best: tuple[int, tuple[int, ...], int] | None = None

        for group, duration in self.iter_groups(pending_set):
            start = max(lower_bound, max(self.trays[tid].earliest for tid in group))
            if start > min(self.trays[tid].latest for tid in group):
                continue
            if not self.feasible(pending_set.difference(group), start + duration):
                continue
            if best is None or start < best[0]:
                best = (start, group, duration)

        if best is None:
            return None, None

        start, group, duration = best
        return start, SafeCombo(
            group=group,
            minute=start,
            duration=duration,
            occupied_until=start + duration,
        )
