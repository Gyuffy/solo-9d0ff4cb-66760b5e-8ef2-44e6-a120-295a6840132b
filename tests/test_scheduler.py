"""调度内核的场景测试与独立暴力 oracle 对拍。"""

from __future__ import annotations

import random
import time

import pytest

from app.scheduler import Scheduler, TraySpec


def make_trays(specs: list[tuple[int, int, int, int]]) -> list[TraySpec]:
    """specs: (tray_no, earliest, latest, duration)；内部 id 按顺序 0..n-1。"""
    return [
        TraySpec(id=idx, tray_no=no, earliest=e, latest=l, duration=p)
        for idx, (no, e, l, p) in enumerate(specs)
    ]


def ids(sched: Scheduler):
    return frozenset(sched.trays)


# ---------------------------------------------------------------------------
# 三个关键业务场景（与任务自测要求一一对应）
# ---------------------------------------------------------------------------
SCENARIO_A = [
    (1, 0, 10, 10),  # 长盘 A
    (2, 0, 10, 10),  # 长盘 B
    (3, 0, 3, 5),    # 短窗盘 C
    (4, 0, 3, 5),    # 短窗盘 D
]  # 炉位 2：先烤 {1,2} 会让 {3,4} 错过 [0,3]


SCENARIO_B = [
    (1, 0, 30, 13),  # 宽窗长盘
    (2, 0, 30, 13),
    (3, 10, 12, 5),  # 晚开但窗口很窄的盘
]  # 炉位 2：第 0 分钟无安全组合，最早第 10 分钟先烤盘 3


SCENARIO_C = [
    (1, 0, 4, 10),
    (2, 0, 4, 10),
]  # 炉位 1：两盘都必须在第 4 分钟前开炉、各烤 10 分钟 -> 无解


def test_scenario_a_only_short_pair_is_safe_at_zero():
    sched = Scheduler(make_trays(SCENARIO_A), capacity=2)
    combos = sched.safe_combinations(0, ids(sched), 0)
    groups = [c.group for c in combos]
    assert groups == [(2, 3)]  # 内部 id：盘号 3、4（按 id 排序）
    combo = combos[0]
    assert combo.duration == 5
    assert combo.occupied_until == 5  # 第 0 分钟 + 5


def test_scenario_a_naive_long_pair_is_unsafe():
    sched = Scheduler(make_trays(SCENARIO_A), capacity=2)
    # {盘1,盘2}（内部 id 0,1）在第 0 分钟即时合法，但会耽误余盘
    assert sched.can_enter_at((0, 1), 0, 0) is True
    assert sched.feasible(frozenset({2, 3}), 10) is False
    # 单烤任何长盘同样不安全
    assert sched.feasible(frozenset({1, 2, 3}), 10) is False


def test_scenario_a_boundary_minute_inclusive():
    sched = Scheduler(make_trays(SCENARIO_A), capacity=2)
    # 最晚进炉分钟 3 含端点：第 3 分钟仍可进炉，占用至 8
    combos_at_3 = sched.safe_combinations(3, frozenset({2, 3}), 0)
    assert [c.group for c in combos_at_3] == [(2, 3)]
    # 第 4 分钟窗口已关闭
    assert sched.safe_combinations(4, frozenset({2, 3}), 0) == []


def test_scenario_b_no_combo_but_earliest_is_10():
    sched = Scheduler(make_trays(SCENARIO_B), capacity=2)
    combos = sched.safe_combinations(0, ids(sched), 0)
    assert combos == []
    earliest_t, earliest_combo = sched.earliest_safe_minute(0, ids(sched), 0)
    assert earliest_t == 10
    assert earliest_combo is not None
    assert earliest_combo.group == (2,)  # 盘号 3
    assert earliest_combo.occupied_until == 15
    # 完整可行序列：盘3 @10 -> 盘1,2 @15
    plan = sched.solve(ids(sched), 0)
    assert plan is not None
    assert [(d.tray_ids, d.start_minute, d.occupied_until) for d in plan] == [
        ((2,), 10, 15),
        ((0, 1), 15, 28),
    ]


def test_scenario_c_is_unsolvable():
    sched = Scheduler(make_trays(SCENARIO_C), capacity=1)
    assert sched.feasible(ids(sched), 0) is False
    assert sched.solve(ids(sched), 0) is None
    assert sched.safe_combinations(0, ids(sched), 0) == []
    t, combo = sched.earliest_safe_minute(0, ids(sched), 0)
    assert t is None and combo is None


def test_same_duration_required_and_capacity_enforced():
    trays = make_trays([(1, 0, 10, 5), (2, 0, 10, 5), (3, 0, 10, 7)])
    sched = Scheduler(trays, capacity=2)
    groups = list(sched.iter_groups(ids(sched)))
    # 同时长 5 的盘 1/2 可成组；时长 7 的盘 3 只能单独
    group_set = {g for g, _ in groups}
    assert (0, 1) in group_set
    assert (2,) in group_set
    assert (0, 2) not in group_set  # 时长不同
    assert (0, 1, 2) not in group_set  # 时长不同且超容
    # 容量 1 时连同时长的两盘也不能同炉
    sched1 = Scheduler(trays, capacity=1)
    assert (0, 1) not in {g for g, _ in sched1.iter_groups(ids(sched1))}


def test_oven_busy_moves_earliest_and_blocks_now():
    trays = make_trays(SCENARIO_B)
    sched = Scheduler(trays, capacity=2)
    # 已有炉次占用到 12：第 0 分钟查询时烤箱忙，且最早安全开炉不早于 12；
    # 盘3 窗口 [10,12]，12 仍可进，之后长盘 12+5=17? 盘3 时长5 -> 结束17，
    # 长盘窗口到 30，可行。
    combos = sched.safe_combinations(0, ids(sched), oven_free_at=12)
    assert combos == []
    t, combo = sched.earliest_safe_minute(0, ids(sched), oven_free_at=12)
    assert t == 12 and combo.group == (2,)


# ---------------------------------------------------------------------------
# 独立暴力 oracle：逐分钟空闲/开炉 DFS，允许任意整数时刻与等待
# ---------------------------------------------------------------------------
def oracle_feasible(trays: list[TraySpec], capacity: int, mask: int, t: int) -> bool:
    """时间步暴力：状态 (剩余盘掩码, 当前烤箱空闲分钟 t)。"""
    n = len(trays)
    full = (1 << n) - 1
    max_latest = max(trays[i].latest for i in range(n))

    from functools import lru_cache

    @lru_cache(maxsize=None)
    def dfs(rem: int, now: int) -> bool:
        if rem == 0:
            return True
        if now > max_latest:
            return False
        members_idx = [i for i in range(n) if rem & (1 << i)]
        # 枚举所有合法组（同时长、不超容），在 now 立刻开炉
        by_dur: dict[int, list[int]] = {}
        for i in members_idx:
            by_dur.setdefault(trays[i].duration, []).append(i)
        for dur, mem in by_dur.items():
            m = len(mem)
            for gm in range(1, 1 << m):
                if gm.bit_count() > capacity:
                    continue
                group = [mem[k] for k in range(m) if gm & (1 << k)]
                if all(trays[i].earliest <= now <= trays[i].latest for i in group):
                    new_mask = rem
                    for i in group:
                        new_mask ^= 1 << i
                    if dfs(new_mask, now + dur):
                        return True
        # 等待一分钟
        return dfs(rem, now + 1)

    return dfs(mask if mask is not None else full, t)


def oracle_safe_groups_at(trays, capacity, q, free_at):
    n = len(trays)
    result = set()
    if q < free_at:
        return result
    for gm in range(1, 1 << n):
        if gm.bit_count() > capacity:
            continue
        group = [i for i in range(n) if gm & (1 << i)]
        durs = {trays[i].duration for i in group}
        if len(durs) != 1:
            continue
        if not all(trays[i].earliest <= q <= trays[i].latest for i in group):
            continue
        rem = ((1 << n) - 1) ^ gm
        if oracle_feasible(trays, capacity, rem, q + next(iter(durs))):
            result.add(tuple(group))
    return result


@pytest.mark.parametrize("seed", range(200))
def test_scheduler_matches_bruteforce_oracle(seed):
    rng = random.Random(seed)
    n = rng.randint(1, 6)
    capacity = rng.randint(1, 3)
    trays = []
    for no in range(1, n + 1):
        earliest = rng.randint(0, 3)
        latest = earliest + rng.randint(0, 6)
        duration = rng.randint(1, 4)
        trays.append(TraySpec(id=no - 1, tray_no=no, earliest=earliest,
                              latest=latest, duration=duration))
    sched = Scheduler(trays, capacity)
    all_ids = frozenset(t.id for t in trays)
    free_at = rng.randint(0, 2)
    q = rng.randint(0, 8)

    # 整体可行性
    assert sched.feasible(all_ids, free_at) == oracle_feasible(
        trays, capacity, (1 << n) - 1, free_at
    )

    # 指定分钟的安全组合集合
    engine_groups = {c.group for c in sched.safe_combinations(q, all_ids, free_at)}
    oracle_groups = oracle_safe_groups_at(trays, capacity, q, free_at)
    assert engine_groups == oracle_groups, (
        f"seed={seed} q={q} free={free_at} trays={[(t.earliest,t.latest,t.duration) for t in trays]} "
        f"engine={engine_groups} oracle={oracle_groups}"
    )

    # 最早安全开炉分钟
    eng_t, _ = sched.earliest_safe_minute(q, all_ids, free_at)
    lo = max(q, free_at)
    max_latest = max(t.latest for t in trays)
    ora_t = None
    for t in range(lo, max_latest + 1):
        if oracle_safe_groups_at(trays, capacity, t, free_at):
            ora_t = t
            break
    assert eng_t == ora_t, (
        f"seed={seed} earliest mismatch engine={eng_t} oracle={ora_t} "
        f"trays={[(t.earliest,t.latest,t.duration) for t in trays]}"
    )


# ---------------------------------------------------------------------------
# 交班性能场景：5 炉位 / 10 盘 / 每盘 5 分钟 / earliest=0..9 / latest=60
# 四个工位同时首查同一份排炉表；旧无界 DP 单次要约 6 秒，新内核须毫秒级
# 且答案仍满足“炉次最少 + 逐炉进炉分钟字典序最早”。
# ---------------------------------------------------------------------------
SHIFT_HANDOVER_TRAYS = [
    # (tray_no, earliest, latest, duration)：最早进炉分钟依次 0..9
    (i + 1, i, 60, 5)
    for i in range(10)
]


def test_shift_handover_benchmark_optimal_schedule_and_speed():
    sched = Scheduler(make_trays(SHIFT_HANDOVER_TRAYS), capacity=5)
    all_ids = ids(sched)

    started = time.perf_counter()
    plan = sched.solve(all_ids, 0)
    elapsed = time.perf_counter() - started

    assert plan is not None
    # 最少炉次 = ceil(10/5) = 2；首炉必须收纳最早的 5 盘（earliest 0..4），
    # 其规范开炉时刻 = max(0, 4) = 4；烤箱占用至 9，次炉 earliest 最大为 9，
    # 故次炉第 9 分钟进炉、占用至 14。
    assert [(d.tray_ids, d.start_minute, d.occupied_until) for d in plan] == [
        ((0, 1, 2, 3, 4), 4, 9),
        ((5, 6, 7, 8, 9), 9, 14),
    ]
    # 宽松的回归上界：防止退回到枚举全部状态的旧 DP（该实例约 6s）。
    assert elapsed < 1.0, f"solve 耗时 {elapsed:.3f}s，性能回退"


def test_shift_handover_schedule_is_repeatable():
    """同一内核重复求解结果一致（每次请求新建 Scheduler，结果也必须稳定）。"""
    expected = [
        ((0, 1, 2, 3, 4), 4, 9),
        ((5, 6, 7, 8, 9), 9, 14),
    ]
    for _ in range(5):
        sched = Scheduler(make_trays(SHIFT_HANDOVER_TRAYS), capacity=5)
        plan = sched.solve(ids(sched), 0)
        assert [(d.tray_ids, d.start_minute, d.occupied_until) for d in plan] == expected


def test_lexicographic_tiebreak_picks_earlier_first_batch():
    """炉次相同时，首炉进炉分钟更小的方案胜出（capacity=2，4 盘等时长）。"""
    trays = make_trays([
        (1, 0, 60, 5),   # 内部 id 0：早窗
        (2, 0, 60, 5),   # 内部 id 1：早窗
        (3, 10, 60, 5),  # 内部 id 2：晚窗
        (4, 10, 60, 5),  # 内部 id 3：晚窗
    ])
    sched = Scheduler(trays, capacity=2)
    plan = sched.solve(ids(sched), 0)
    assert plan is not None
    # 2 炉为最少；先烤两个早窗盘 @0（占用至 5），再烤两个晚窗盘：
    # 规范时刻 max(5, 10)=10。交叉分组会把首炉推到第 10 分钟，更差。
    assert [(d.tray_ids, d.start_minute, d.occupied_until) for d in plan] == [
        ((0, 1), 0, 5),
        ((2, 3), 10, 15),
    ]


def test_fast_solver_matches_bruteforce_optimal_score():
    """对新内核追加一轮 n<=8 的独立暴力最优分数对拍（字典序目标）。"""
    rng = random.Random(99173)
    for seed in range(120):
        n = rng.randint(1, 8)
        capacity = rng.randint(1, 3)
        trays = []
        for no in range(1, n + 1):
            earliest = rng.randint(0, 5)
            latest = earliest + rng.randint(0, 8)
            duration = rng.randint(1, 5)
            trays.append(TraySpec(id=no - 1, tray_no=no, earliest=earliest,
                                 latest=latest, duration=duration))
        sched = Scheduler(trays, capacity)
        all_ids = frozenset(t.id for t in trays)
        free_at = rng.randint(0, 3)
        plan = sched.solve(all_ids, free_at)

        best_score = _bruteforce_optimal_score(trays, capacity, free_at)
        if best_score is None:
            assert plan is None, f"seed={seed} 应有无解"
        else:
            assert plan is not None
            got = (len(plan), tuple(d.start_minute for d in plan))
            assert got == best_score, (
                f"seed={seed} got={got} oracle={best_score} "
                f"trays={[(t.earliest, t.latest, t.duration) for t in trays]}"
            )


def _bruteforce_optimal_score(trays, capacity, free_at):
    """独立穷举所有有序分组序列，返回最优 (炉数, 进炉分钟元组) 或 None。"""
    n = len(trays)
    groups = []
    by_dur: dict[int, list[int]] = {}
    for i, t in enumerate(trays):
        by_dur.setdefault(t.duration, []).append(i)
    for duration, members in by_dur.items():
        m = len(members)
        for gm in range(1, 1 << m):
            if gm.bit_count() > capacity:
                continue
            mask = 0
            for k in range(m):
                if gm & (1 << k):
                    mask |= 1 << members[k]
            groups.append((mask, duration))
    full = (1 << n) - 1
    best = None

    def dfs(rem, now, starts):
        nonlocal best
        if rem == 0:
            score = (len(starts), tuple(starts))
            if best is None or score < best:
                best = score
            return
        for mask, duration in groups:
            if (mask & rem) != mask:
                continue
            members = [i for i in range(n) if mask & (1 << i)]
            start = max(now, max(trays[i].earliest for i in members))
            if start > min(trays[i].latest for i in members):
                continue
            dfs(rem ^ mask, start + duration, starts + [start])

    dfs(full, free_at, [])
    return best
