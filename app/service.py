"""业务服务层：计划装配、试查建议、确认核对与持久化。

确认流程在一个进程内互斥锁 + 单个事务中完成“全部核对 -> 写入”，
任何一步失败都抛出 :class:`ConfirmError`，由路由转成 409，且不产生
任何炉次/状态变更（原记录照旧）。
"""

from __future__ import annotations

import threading
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import schemas
from .models import Batch, Plan, Tray
from .preview_cache import preview_cache
from .scheduler import Scheduler, SafeCombo, TraySpec

# 单进程内串行化同一进程的确认请求；SQLite 写锁与事务再提供一层保护。
CONFIRM_LOCK = threading.Lock()


class ConfirmError(Exception):
    """确认核对失败。``details`` 会原样放进错误响应的 detail。"""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


# ---------------------------------------------------------------------------
# 读取 / 装配
# ---------------------------------------------------------------------------
def get_plan(db: Session, plan_id: int) -> Plan:
    plan = db.get(Plan, plan_id)
    if plan is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "plan_not_found", "message": f"计划 {plan_id} 不存在"},
        )
    return plan


def oven_free_at(plan: Plan) -> int:
    """烤箱当前空闲时刻 = 所有已确认炉次占用截止的最大值。"""
    return max((b.occupied_until for b in plan.batches), default=0)


def pending_trays(plan: Plan) -> list[Tray]:
    return [t for t in plan.trays if t.status == "pending"]


def build_scheduler(plan: Plan) -> Scheduler:
    specs = [
        TraySpec(
            id=t.id,
            tray_no=t.tray_no,
            earliest=t.earliest_minute,
            latest=t.latest_minute,
            duration=t.duration_minute,
        )
        for t in plan.trays
    ]
    return Scheduler(specs, plan.capacity)


def _batch_out(batch: Batch) -> schemas.BatchOut:
    return schemas.BatchOut(
        id=batch.id,
        seq=batch.seq,
        entry_minute=batch.entry_minute,
        duration_minute=batch.duration_minute,
        occupied_until=batch.occupied_until,
        tray_ids=[t.id for t in batch.trays],
        tray_nos=[t.tray_no for t in sorted(batch.trays, key=lambda x: x.tray_no)],
        created_at=batch.created_at,
    )


def plan_out(plan: Plan) -> schemas.PlanOut:
    loaded = [t for t in plan.trays if t.status == "loaded"]
    return schemas.PlanOut(
        id=plan.id,
        name=plan.name,
        capacity=plan.capacity,
        created_at=plan.created_at,
        oven_free_at=oven_free_at(plan),
        remaining_count=len(plan.trays) - len(loaded),
        loaded_count=len(loaded),
        trays=[
            schemas.TrayOut(
                id=t.id,
                tray_no=t.tray_no,
                earliest_minute=t.earliest_minute,
                latest_minute=t.latest_minute,
                duration_minute=t.duration_minute,
                status=t.status,
            )
            for t in sorted(plan.trays, key=lambda t: t.tray_no)
        ],
        batches=[_batch_out(b) for b in sorted(plan.batches, key=lambda b: b.seq)],
    )


def _combo_out(scheduler: Scheduler, combo: SafeCombo) -> schemas.CombinationOut:
    trays = [scheduler.trays[tid] for tid in combo.group]
    return schemas.CombinationOut(
        tray_ids=list(combo.group),
        tray_nos=[t.tray_no for t in trays],
        duration_minute=combo.duration,
        size=combo.size,
        entry_minute=combo.minute,
        occupied_until=combo.occupied_until,
    )


# ---------------------------------------------------------------------------
# 创建计划
# ---------------------------------------------------------------------------
def create_plan(db: Session, payload: schemas.PlanCreate) -> Plan:
    plan = Plan(name=payload.name, capacity=payload.capacity)
    db.add(plan)
    db.flush()  # 取得 plan.id

    used_numbers: set[int] = {t.tray_no for t in payload.trays if t.tray_no is not None}
    next_auto = 1
    for item in payload.trays:
        tray_no = item.tray_no
        if tray_no is None:
            while next_auto in used_numbers:
                next_auto += 1
            tray_no = next_auto
            used_numbers.add(tray_no)
            next_auto += 1
        db.add(
            Tray(
                plan_id=plan.id,
                tray_no=tray_no,
                earliest_minute=item.earliest_minute,
                latest_minute=item.latest_minute,
                duration_minute=item.duration_minute,
                status="pending",
            )
        )

    db.commit()
    db.refresh(plan)
    return plan


def list_plans(db: Session) -> list[Plan]:
    return list(db.scalars(select(Plan).order_by(Plan.id.desc())).all())


# ---------------------------------------------------------------------------
# 试查
# ---------------------------------------------------------------------------
def suggest(db: Session, plan_id: int, minute: int) -> schemas.SuggestResponse:
    plan = get_plan(db, plan_id)
    free_at = oven_free_at(plan)
    pending = pending_trays(plan)
    pending_ids = frozenset(t.id for t in pending)
    scheduler = build_scheduler(plan)

    combos = scheduler.safe_combinations(minute, pending_ids, free_at)
    earliest_minute, earliest_combo = scheduler.earliest_safe_minute(
        minute, pending_ids, free_at
    )

    combo_outs = [_combo_out(scheduler, c) for c in combos]
    earliest_out = _combo_out(scheduler, earliest_combo) if earliest_combo is not None else None

    if not pending:
        message = "全部盘均已进炉，没有候选盘；如需继续核对请新建计划。"
    elif combos:
        numbers = "、".join(str(c.tray_nos) for c in combo_outs)
        message = (
            f"第 {minute} 分钟烤箱空闲，有 {len(combo_outs)} 个现在可进炉的安全组合"
            f"（盘号：{numbers}）；每个组合都已验证余盘仍能在各自窗口内进炉。"
        )
    elif earliest_minute is not None:
        assert earliest_combo is not None
        message = (
            f"第 {minute} 分钟眼下没有既满足窗口/炉位又不耽误余盘的组合；"
            f"最早可在第 {earliest_minute} 分钟开炉"
            f"（组合盘号 {earliest_out.tray_nos}，占用至第 {earliest_combo.occupied_until} 分钟）。"
        )
    else:
        message = (
            f"尚有 {len(pending)} 盘未进炉，但从第 {minute} 分钟起不存在任何可行安排"
            "（无解）：请放宽窗口、调整烤制时长分组、增加炉位或检查已确认炉次。"
        )

    return schemas.SuggestResponse(
        plan_id=plan.id,
        minute=minute,
        oven_free_at=free_at,
        oven_busy=minute < free_at,
        remaining_count=len(pending),
        combinations=combo_outs,
        combination_count=len(combo_outs),
        earliest_start_minute=earliest_minute,
        earliest_combination=earliest_out,
        feasible_from_minute=earliest_minute is not None,
        message=message,
    )


def schedule_state_key(plan: Plan) -> tuple:
    """排程输入的完整状态指纹。

    调度结果只取决于 ``capacity``、烤箱空闲时刻与各盘（id/状态/窗口/时长）；
    确认落库会改变盘状态与 ``oven_free_at``，故指纹随之变化，缓存不会把
    确认前的排程误发给确认后的查询。
    """
    return (
        plan.id,
        plan.capacity,
        oven_free_at(plan),
        tuple(
            sorted(
                (
                    t.id,
                    t.status,
                    t.earliest_minute,
                    t.latest_minute,
                    t.duration_minute,
                )
                for t in plan.trays
            )
        ),
    )


def _compute_schedule_response(plan: Plan) -> schemas.ScheduleResponse:
    free_at = oven_free_at(plan)
    pending_ids = frozenset(t.id for t in pending_trays(plan))
    scheduler = build_scheduler(plan)
    decisions = scheduler.solve(pending_ids, free_at)

    if decisions is None:
        return schemas.ScheduleResponse(
            plan_id=plan.id,
            feasible=False,
            oven_free_at=free_at,
            schedule=[],
            message="余盘在现有窗口、时长与炉位约束下无解。",
        )

    tray_no_by_id = {t.id: t.tray_no for t in plan.trays}
    items = [
        schemas.ScheduleItem(
            seq=idx,
            tray_ids=list(d.tray_ids),
            tray_nos=[tray_no_by_id[tid] for tid in d.tray_ids],
            entry_minute=d.start_minute,
            duration_minute=d.duration_minute,
            occupied_until=d.occupied_until,
        )
        for idx, d in enumerate(decisions, start=1)
    ]
    return schemas.ScheduleResponse(
        plan_id=plan.id,
        feasible=True,
        oven_free_at=free_at,
        schedule=items,
        message="这是一条满足全部窗口与串行炉次约束的可行排程（仅预览，不落库）。",
    )


def build_schedule(db: Session, plan_id: int) -> schemas.ScheduleResponse:
    plan = get_plan(db, plan_id)
    # 同状态的并发首查（四个工位）由预览缓存单飞合并：只计算一次，其余复用。
    return preview_cache.get_or_compute(
        schedule_state_key(plan), lambda: _compute_schedule_response(plan)
    )


# ---------------------------------------------------------------------------
# 确认进炉（核心核对）
# ---------------------------------------------------------------------------
def _resolve_chosen(plan: Plan, req: schemas.ConfirmRequest) -> list[Tray]:
    by_no = {t.tray_no: t for t in plan.trays}
    by_id = {t.id: t for t in plan.trays}
    chosen: dict[int, Tray] = {}

    if req.tray_nos:
        missing = [n for n in req.tray_nos if n not in by_no]
        if missing:
            raise ConfirmError(
                "unknown_tray_no",
                f"盘号不存在：{missing}",
                {"unknown_tray_nos": missing},
            )
        for no in req.tray_nos:
            chosen[by_no[no].id] = by_no[no]

    if req.tray_ids:
        missing = [i for i in req.tray_ids if i not in by_id]
        if missing:
            raise ConfirmError(
                "unknown_tray_id",
                f"盘内部 id 不存在：{missing}",
                {"unknown_tray_ids": missing},
            )
        for tid in req.tray_ids:
            chosen[by_id[tid].id] = by_id[tid]

    if req.tray_nos and req.tray_ids:
        nos_via_ids = {by_id[i].tray_no for i in req.tray_ids}
        if set(req.tray_nos) != nos_via_ids:
            raise ConfirmError(
                "tray_selector_mismatch",
                "tray_nos 与 tray_ids 指向的盘集合不一致",
            )

    return list(chosen.values())


def confirm_batch(db: Session, plan_id: int, req: schemas.ConfirmRequest) -> tuple[Batch, Plan]:
    """按实际进炉分钟重新核对并落库；失败时不写任何记录。"""
    with CONFIRM_LOCK:
        plan = get_plan(db, plan_id)
        chosen = _resolve_chosen(plan, req)
        actual = req.actual_entry_minute

        # 1) 候选状态：已进炉的盘退出候选，不能重复确认。
        already = [t.tray_no for t in chosen if t.status != "pending"]
        if already:
            raise ConfirmError(
                "tray_already_loaded",
                f"盘号 {sorted(already)} 已进炉，已退出候选，不能再次确认",
                {"already_loaded_tray_nos": sorted(already)},
            )

        # 2) 炉位约束。
        if len(chosen) > plan.capacity:
            raise ConfirmError(
                "capacity_exceeded",
                f"本炉 {len(chosen)} 盘超过炉位数 {plan.capacity}",
                {"size": len(chosen), "capacity": plan.capacity},
            )

        # 3) 同温同时长约束。
        durations = {t.duration_minute for t in chosen}
        if len(durations) > 1:
            raise ConfirmError(
                "duration_mismatch",
                "只有烤制时长相同的盘才能同炉",
                {
                    "durations": sorted(durations),
                    "tray_durations": {str(t.tray_no): t.duration_minute for t in chosen},
                },
            )
        duration = durations.pop()

        # 4) 每盘窗口（按实际进炉分钟，端点含）。
        window_violations = [
            {
                "tray_no": t.tray_no,
                "earliest_minute": t.earliest_minute,
                "latest_minute": t.latest_minute,
                "actual_entry_minute": actual,
                "reason": (
                    "before_earliest" if actual < t.earliest_minute else "after_latest"
                ),
            }
            for t in chosen
            if not (t.earliest_minute <= actual <= t.latest_minute)
        ]
        if window_violations:
            raise ConfirmError(
                "window_violation",
                "实际进炉分钟不在部分盘的最早/最晚进炉窗口内（迟来或过早的确认）",
                {"violations": window_violations},
            )

        # 5) 单炉串行：上一炉出炉前不得开下一炉。
        free_at = oven_free_at(plan)
        if actual < free_at:
            raise ConfirmError(
                "oven_busy",
                f"上一炉占用至第 {free_at} 分钟（出炉截止），第 {actual} 分钟不能开下一炉",
                {"oven_free_at": free_at, "actual_entry_minute": actual},
            )

        # 6) 全局核对：承诺本炉后，余盘必须仍能在各自窗口内进炉。
        chosen_ids = {t.id for t in chosen}
        remaining_ids = frozenset(
            t.id for t in plan.trays if t.status == "pending" and t.id not in chosen_ids
        )
        scheduler = build_scheduler(plan)
        occupied_until = actual + duration
        if not scheduler.feasible(remaining_ids, occupied_until):
            alternatives = [
                _combo_out(scheduler, c).model_dump()
                for c in scheduler.safe_combinations(actual, frozenset(
                    t.id for t in plan.trays if t.status == "pending"
                ), free_at)
            ]
            raise ConfirmError(
                "remaining_infeasible",
                "按该实际分钟确认这一炉会耽误余盘：余盘无法全部在各自窗口内进炉",
                {
                    "requested_tray_nos": sorted(t.tray_no for t in chosen),
                    "actual_entry_minute": actual,
                    "occupied_until": occupied_until,
                    "remaining_count": len(remaining_ids),
                    "safe_alternatives_at_actual_minute": alternatives,
                },
            )

        # 7) 全部通过 -> 原子写入炉次与盘状态。
        seq = max((b.seq for b in plan.batches), default=0) + 1
        batch = Batch(
            plan_id=plan.id,
            seq=seq,
            entry_minute=actual,
            duration_minute=duration,
            occupied_until=occupied_until,
        )
        db.add(batch)
        db.flush()
        for tray in chosen:
            tray.status = "loaded"
            batch.trays.append(tray)
        db.commit()
        db.refresh(batch)
        db.refresh(plan)
        return batch, plan
