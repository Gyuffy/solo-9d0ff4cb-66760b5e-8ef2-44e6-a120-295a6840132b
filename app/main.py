"""FastAPI 应用入口：面包房单炉进炉核对。

启动（本地）：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
启动后打开 http://127.0.0.1:8000/docs 可交互式试查与确认。
"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from . import schemas, service
from .db import configure_database, get_db, init_db

configure_database()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="面包房进炉核对 API",
    version="1.0.0",
    description=(
        "单炉同温、炉位数与至多 10 盘面团的进炉核对服务。\n\n"
        "核心规则：\n"
        "1. 仅烤制时长相同的盘可同炉，每炉盘数不超过炉位数；\n"
        "2. 试查按指定分钟列出**现在能进炉且不耽误余盘窗口**的组合；\n"
        "3. 无组合时返回最早可安全开炉分钟或无解；\n"
        "4. 确认时按实际进炉分钟重新核对窗口、炉位、同温时长、烤箱占用与余盘可行性，"
        "通过后记录炉次盘号与占用截止分钟，已进炉盘退出候选；\n"
        "5. 上一炉出炉（占用截止）前不得开下一炉；确认失败不写入任何记录。\n\n"
        "推荐试查路径：`POST /api/plans` 录入 -> "
        "`GET /api/plans/{id}/suggest?minute=0` 试查 -> "
        "`POST /api/plans/{id}/confirm` 确认。也可直接 "
        "`POST /api/demo-plan` 生成内置的“先烤长盘会耽误短窗盘”演示计划。"
    ),
    lifespan=lifespan,
)

# 本地核对工具：允许任意来源的试查页面/脚本调用（/docs 同源不受影响）。
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.get("/api/health", tags=["meta"], summary="健康检查")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "bakery-oven-check", "version": app.version}


# ---------------------------------------------------------------------------
# 计划录入与状态
# ---------------------------------------------------------------------------
@app.post(
    "/api/plans",
    response_model=schemas.PlanOut,
    status_code=201,
    tags=["plans"],
    summary="录入炉位数与至多 10 盘面团的窗口/时长",
)
def create_plan(payload: schemas.PlanCreate, db: Session = Depends(get_db)):
    plan = service.create_plan(db, payload)
    return service.plan_out(plan)


@app.get(
    "/api/plans",
    response_model=list[schemas.PlanOut],
    tags=["plans"],
    summary="列出全部核对计划",
)
def list_plans(db: Session = Depends(get_db)):
    return [service.plan_out(p) for p in service.list_plans(db)]


@app.get(
    "/api/plans/{plan_id}",
    response_model=schemas.PlanOut,
    tags=["plans"],
    summary="查看计划：每盘状态、已确认炉次与烤箱空闲时刻",
)
def get_plan(plan_id: int, db: Session = Depends(get_db)):
    return service.plan_out(service.get_plan(db, plan_id))


# ---------------------------------------------------------------------------
# 试查
# ---------------------------------------------------------------------------
@app.post(
    "/api/plans/{plan_id}/suggest",
    response_model=schemas.SuggestResponse,
    tags=["planning"],
    summary="按指定分钟试查现在能进炉的安全组合",
)
def suggest_post(
    plan_id: int,
    payload: schemas.SuggestRequest,
    db: Session = Depends(get_db),
):
    return service.suggest(db, plan_id, payload.minute)


@app.get(
    "/api/plans/{plan_id}/suggest",
    response_model=schemas.SuggestResponse,
    tags=["planning"],
    summary="按指定分钟试查（GET 便捷形式，适合 /docs 与浏览器）",
)
def suggest_get(
    plan_id: int,
    minute: int = Query(ge=0, le=1_000_000, description="指定核对分钟"),
    db: Session = Depends(get_db),
):
    return service.suggest(db, plan_id, minute)


@app.get(
    "/api/plans/{plan_id}/schedule",
    response_model=schemas.ScheduleResponse,
    tags=["planning"],
    summary="预览余盘的一条完整可行排程（不落库）",
)
def get_schedule(plan_id: int, db: Session = Depends(get_db)):
    return service.build_schedule(db, plan_id)


# ---------------------------------------------------------------------------
# 确认进炉
# ---------------------------------------------------------------------------
@app.post(
    "/api/plans/{plan_id}/confirm",
    response_model=schemas.ConfirmResponse,
    status_code=201,
    tags=["batches"],
    summary="按实际进炉分钟重新核对并确认一炉",
    responses={
        404: {"description": "计划不存在"},
        409: {
            "description": (
                "核对失败（盘已进炉/超炉位/时长不同/窗口不符/烤箱忙/会耽误余盘）；"
                "失败时原记录不变"
            )
        },
        422: {"description": "请求体参数校验失败"},
    },
)
def confirm_batch(
    plan_id: int,
    payload: schemas.ConfirmRequest,
    db: Session = Depends(get_db),
):
    try:
        batch, plan = service.confirm_batch(db, plan_id, payload)
    except service.ConfirmError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": exc.code, "message": exc.message, **exc.details},
        ) from exc

    return schemas.ConfirmResponse(
        ok=True,
        message=(
            f"第 {batch.seq} 炉已确认：盘号 "
            f"{[t.tray_no for t in sorted(batch.trays, key=lambda t: t.tray_no)]} "
            f"于第 {batch.entry_minute} 分钟进炉，烤制 {batch.duration_minute} 分钟，"
            f"占用截止第 {batch.occupied_until} 分钟。"
        ),
        batch=service._batch_out(batch),
        plan=service.plan_out(plan),
    )


# ---------------------------------------------------------------------------
# 内置演示：先烤长盘会耽误余盘
# ---------------------------------------------------------------------------
DEMO_PLAN_PAYLOAD = schemas.PlanCreate(
    name="演示场景：先烤长盘会耽误短窗盘（炉位 2）",
    capacity=2,
    trays=[
        # 一对 13 分钟？不——这里使用报告中的场景 A：
        # 长盘 1/2：时长 10，窗口 [0,10]，若第 0 分钟同炉，占用到 10，
        # 短窗盘 3/4（时长 5，窗口 [0,3]）将来不及进炉。
        schemas.TrayIn(tray_no=1, earliest_minute=0, latest_minute=10, duration_minute=10),
        schemas.TrayIn(tray_no=2, earliest_minute=0, latest_minute=10, duration_minute=10),
        schemas.TrayIn(tray_no=3, earliest_minute=0, latest_minute=3, duration_minute=5),
        schemas.TrayIn(tray_no=4, earliest_minute=0, latest_minute=3, duration_minute=5),
    ],
)


@app.post(
    "/api/demo-plan",
    response_model=schemas.PlanOut,
    status_code=201,
    tags=["demo"],
    summary="一键创建“先烤会耽误余盘”的演示计划",
)
def create_demo_plan(db: Session = Depends(get_db)):
    return service.plan_out(service.create_plan(db, DEMO_PLAN_PAYLOAD.model_copy(deep=True)))
