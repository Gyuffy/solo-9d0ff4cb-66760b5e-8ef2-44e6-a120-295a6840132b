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


def solve_optimal(
    trays_by_id: dict[int, TraySpec],
    capacity: int,
    remaining_ids: Sequence[int],
    oven_free_at: int,
) -> list[tuple[tuple[int, ...], int, int]] | None:
    """快速精确求最优排程的内核（位掩码 + 迭代炉次 + 记忆化字典序 DFS）。

    返回 ``[(组内盘 id 元组（按 id 升序）, 进炉分钟, 烤制时长), ...]``（按炉序）；
    无解返回 ``None``。最优口径与 :meth:`Scheduler.solve` 的旧实现完全一致：
    先最小化炉次数，炉次相同则最小化逐炉进炉分钟序列（字典序，第一个不同处
    取较早者）。

    与旧的“对所有状态无界 DP”相比，这里用三处结构把 n<=10 的搜索压到毫秒级：

    1. 外层按“各时长类别 ``ceil(盘数/炉位)`` 之和”的炉次下界逐 k 迭代，
       固定 k 的 DFS 带 ``k < 下界`` / ``k > 盘数`` 剪枝，基准场景
       （5 炉位 10 盘等时长）在 k=2 即定案；
    2. 候选炉组按规范开炉时刻排序，一旦当前最优首炉时刻已确定，首炉更晚的
       候选直接截断；同首炉时刻再比较后缀字典序；
    3. 根上先用位掩码可行性 DFS 拒绝无解；失败状态关于烤箱空闲时刻单调
       （更早空闲支配更晚空闲），记录失败下界做支配剪枝。

    所有剪枝都不改变完备性：规范最早开炉时刻支配一切更晚开法（见模块头），
    枚举覆盖全部合法炉组与全部炉次划分。
    """
    ids = tuple(sorted(set(remaining_ids)))
    n = len(ids)
    if n == 0:
        return []

    specs = [trays_by_id[tid] for tid in ids]

    # 每个烤制时长类别占用的本地位掩码（炉组不可跨时长）。
    class_masks: dict[int, int] = {}
    members_by_duration: dict[int, list[int]] = {}
    for local_idx, tray in enumerate(specs):
        members_by_duration.setdefault(tray.duration, []).append(local_idx)
        class_masks[tray.duration] = (
            class_masks.get(tray.duration, 0) | (1 << local_idx)
        )

    # 预计算全部结构合法炉组（相对 ids 的本地位掩码）：
    # (mask, duration, max_earliest, min_latest, size)
    groups: list[tuple[int, int, int, int, int]] = []
    for duration, members in members_by_duration.items():
        m = len(members)
        for member_mask in range(1, 1 << m):
            size = member_mask.bit_count()
            if size > capacity:
                continue
            group_mask = 0
            max_earliest = -10**18
            min_latest = 10**18
            for k in range(m):
                if member_mask & (1 << k):
                    local_idx = members[k]
                    group_mask |= 1 << local_idx
                    earliest = specs[local_idx].earliest
                    latest = specs[local_idx].latest
                    if earliest > max_earliest:
                        max_earliest = earliest
                    if latest < min_latest:
                        min_latest = latest
            groups.append(
                (group_mask, duration, max_earliest, min_latest, size)
            )

    def batch_lower_bound(rem_mask: int) -> int:
        """覆盖 rem 至少需要的炉次数（按时长类别分别计 ceil(盘数/炉位)）。"""
        total = 0
        for class_mask in class_masks.values():
            count = (rem_mask & class_mask).bit_count()
            total += (count + capacity - 1) // capacity
        return total

    full_mask = (1 << n) - 1

    # ---- 位掩码可行性 DFS（任意炉数 + 记忆化）：无解快速拒绝 / 分支剪枝 ----
    feasible_memo: dict[tuple[int, int], bool] = {}

    def can_any(rem_mask: int, free_at: int) -> bool:
        if rem_mask == 0:
            return True
        key = (rem_mask, free_at)
        cached = feasible_memo.get(key)
        if cached is not None or key in feasible_memo:
            return cached

        candidates: list[tuple[int, int, int, int]] = []
        for group_mask, duration, max_earliest, min_latest, size in groups:
            if (group_mask & rem_mask) != group_mask:
                continue
            start = max(free_at, max_earliest)
            if start > min_latest:
                continue
            candidates.append((size, start, group_mask, duration))
        # 大组、早开炉优先：有解实例通常第一条路径即成功。
        candidates.sort(key=lambda item: (-item[0], item[1]))

        for _size, start, group_mask, duration in candidates:
            if can_any(rem_mask ^ group_mask, start + duration):
                feasible_memo[key] = True
                return True
        feasible_memo[key] = False
        return False

    if not can_any(full_mask, oven_free_at):
        return None

    # ---- 固定恰好 k 炉的字典序最优 DFS ----
    # memo[(rem, free_at, k)] = 最优后缀步序列（每步 (mask, start, duration)）或 None
    best_memo: dict[tuple[int, int, int], tuple[tuple[int, int, int], ...] | None] = {}
    # 失败支配：(rem,k) 在 free_at=f 失败，则任何 free_at' >= f 同样失败；
    # 记录已知最小失败 f。
    fail_floor: dict[tuple[int, int], int] = {}

    def best_k(
        rem_mask: int, free_at: int, k: int
    ) -> tuple[tuple[int, int, int], ...] | None:
        if k == 0:
            return () if rem_mask == 0 else None
        if rem_mask == 0:
            return None

        key = (rem_mask, free_at, k)
        if key in best_memo:
            return best_memo[key]

        if k < batch_lower_bound(rem_mask) or k > rem_mask.bit_count():
            best_memo[key] = None
            return None

        known_floor = fail_floor.get((rem_mask, k))
        if known_floor is not None and free_at >= known_floor:
            best_memo[key] = None
            return None

        if not can_any(rem_mask, free_at):
            fail_floor[(rem_mask, k)] = (
                min(known_floor, free_at) if known_floor is not None else free_at
            )
            best_memo[key] = None
            return None

        candidates: list[tuple[int, int, int]] = []
        for group_mask, duration, max_earliest, min_latest, _size in groups:
            if (group_mask & rem_mask) != group_mask:
                continue
            start = max(free_at, max_earliest)
            if start > min_latest:
                continue
            candidates.append((start, group_mask, duration))
        candidates.sort(key=lambda item: item[0])

        best_steps: tuple[tuple[int, int, int], ...] | None = None
        best_starts: tuple[int, ...] | None = None

        for start, group_mask, duration in candidates:
            # 候选按首炉时刻升序；已有更优首炉时，首炉更晚的候选必败。
            if best_starts is not None and start > best_starts[0]:
                break
            tail = best_k(rem_mask ^ group_mask, start + duration, k - 1)
            if tail is None:
                continue
            candidate_steps = ((group_mask, start, duration),) + tail
            starts = tuple(step[1] for step in candidate_steps)
            if best_starts is None or starts < best_starts:
                best_steps = candidate_steps
                best_starts = starts

        if best_steps is None:
            fail_floor[(rem_mask, k)] = (
                min(known_floor, free_at) if known_floor is not None else free_at
            )
        best_memo[key] = best_steps
        return best_steps

    minimum_k = batch_lower_bound(full_mask)
    for k in range(minimum_k, n + 1):
        steps = best_k(full_mask, oven_free_at, k)
        if steps is None:
            continue
        rendered: list[tuple[tuple[int, ...], int, int]] = []
        for group_mask, start, duration in steps:
            group_ids = tuple(
                ids[local_idx]
                for local_idx in range(n)
                if group_mask & (1 << local_idx)
            )
            rendered.append((group_ids, start, duration))
        return rendered

    return None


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

        最优口径：在所有可行序列中按 ``(炉次数, 各炉开炉分钟序列)`` 取字典序
        最小，因此长盘会优先同炉、同炉次下逐炉进炉分钟尽早（第一个不同处
        取较早方案）。搜索由 :func:`solve_optimal` 的位掩码迭代 DFS 完成，
        精确枚举而非启发式近似。
        """
        rendered = solve_optimal(self.trays, self.capacity, remaining, oven_free_at)
        if rendered is None:
            return None
        return [
            BatchDecision(
                tray_ids=group_ids,
                start_minute=start,
                duration_minute=duration,
                occupied_until=start + duration,
            )
            for group_ids, start, duration in rendered
        ]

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
