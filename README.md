# 面包房进炉核对（FastAPI + SQLite + Docker Compose）

面包房有若干盘面团正在醒发。师傅录入**炉位数**和至多 **10 盘**面团的
**最早/最晚进炉分钟**与**烤制时长**后，服务在指定分钟列出「现在能进炉、
且保证余下盘仍能在各自窗口内进炉」的组合；当下没有安全组合时，给出
**最早可开炉分钟或无解**。确认进炉时按**实际进炉分钟**重新核对，成功后
记录这炉的盘号与**占用截止分钟**，已进炉的盘退出候选；上一炉出炉前
不能开下一炉，确认失败则原记录不变。

- 技术栈：FastAPI + Pydantic v2 + SQLAlchemy 2 + SQLite（单文件，卷持久化）
- 试查入口：Swagger UI <http://127.0.0.1:8000/docs>（根路径 `/` 自动跳转 `/docs`）
- 正确性：精确子集枚举 + 记忆化 DFS（非启发式），`/schedule` 内核为位掩码迭代
  炉次 + 字典序分支限界，仍逐案保证「炉次最少、同炉次逐炉进炉分钟最早」；
  经 200 组随机用例与独立时间步暴力 oracle 对拍，并对新旧求解器做了数千组
  随机对拍；另有 224 项 pytest 与 19 项真实 HTTP 冒烟。
- 交班性能：基准场景（5 炉位 / 10 盘 / 每盘 5 分钟 / earliest 0..9 / latest 60）
  下，四人同时首查 `GET /api/plans/{id}/schedule`，从提交计划到收齐四份约
  **0.03–0.05 秒**（原版单人同流程约 6–7 秒、原版四人并发约 25–28 秒），
  远优于「≤ 原版单人 1.5 倍」的验收线；同状态预览另有进程内缓存 + 单飞合并，
  确认落库后状态指纹变化即自动失效。复现：`python scripts/bench_schedule.py`。

---

## 1. 用 Docker Compose 启动（交付方式）

```bash
# 在本仓库根目录（含 docker-compose.yml / Dockerfile）
docker compose up --build
```

启动后：

- 交互文档：<http://127.0.0.1:8000/docs>
- 健康检查：<http://127.0.0.1:8000/api/health>
- 数据库：容器内 `/data/bakery.db`，由命名卷 `bakery-data` 持久化，
  `docker compose restart` / `up --force-recreate` 不丢记录。

常用命令：

```bash
docker compose logs -f        # 看日志
docker compose ps             # 看健康状态（healthcheck 每 10s 探测 /api/health）
docker compose down           # 停止
docker compose down -v        # 停止并删除数据卷（清空所有计划/炉次）
```

> 本项目在交付沙箱中因无 Docker 守护进程、且 Docker Hub  registry 不可达，
> 未能实际执行 `docker compose up`；已用与 Dockerfile 完全相同的启动命令、
> 按 `requirements.txt` 锁定版本新建干净虚拟环境实跑 uvicorn 并完成全部
> 实测。详见 [REPORT.md](./REPORT.md) 的「实测记录」与「未完成项」。

---

## 2. 本地直接运行（无需 Docker）

要求 Python 3.11+：

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

uvicorn app.main:app --host 0.0.0.0 --port 8000
# 或：python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

数据库默认落在 `./data/bakery.db`（目录自动创建）；可用环境变量
`BAKERY_DATABASE_URL` 覆盖，例如 `sqlite:////tmp/bakery.db`。

跑测试与冒烟：

```bash
pytest -q                                   # 224 项单元/API/对拍/并发回归测试
python scripts/smoke_test.py                # 对已运行服务做 19 项端到端断言
# 也可指定地址：python scripts/smoke_test.py http://127.0.0.1:8000
```

交班性能场景复现（纯标准库；先按上面方式启动服务或 `docker compose up --build`）：

```bash
# 四人同时首查基准计划，打印端到端耗时与排程答案
python scripts/bench_schedule.py http://127.0.0.1:8000 four
# 单人同流程
python scripts/bench_schedule.py http://127.0.0.1:8000 single
# 四人查询与合法确认并发 + 确认后只排余盘的语义校验
python scripts/bench_schedule.py http://127.0.0.1:8000 overlap
# 用 BASELINE_URL 指向原版服务（如另起一份 HEAD 代码在 8001），自动算 1.5 倍比值
BASELINE_URL=http://127.0.0.1:8001 python scripts/bench_schedule.py \
    http://127.0.0.1:8000 compare
```

基准场景的最优排程固定为：第 4 分钟烤盘号 1–5（占用至 9），第 9 分钟烤
盘号 6–10（占用至 14），共 2 炉。

---

## 3. 从 /docs 试查并确认进炉（两个自测剧本）

打开 `/docs`，可直接用「Try it out」按下面顺序操作；也可以用 curl。

### 剧本 A：先烤会耽误余盘（必须排除的陷阱组合）

炉位 `2`，4 盘：

| 盘号 | 最早进炉 | 最晚进炉 | 时长 | 说明 |
|----|----|----|----|----|
| 1 | 0 | 10 | 10 | 宽窗长盘 |
| 2 | 0 | 10 | 10 | 宽窗长盘 |
| 3 | 0 | 3 | 5 | 短窗短盘 |
| 4 | 0 | 3 | 5 | 短窗短盘 |

第 0 分钟若先烤长盘 `[1,2]`（占用到第 10 分钟），短盘 `[3,4]` 的最晚
进炉是第 3 分钟，必然被耽误。因此试查只应返回 `[3,4]`。

```bash
B=http://127.0.0.1:8000

# 1) 录入计划
curl -X POST $B/api/plans -H 'Content-Type: application/json' -d '{
  "name": "剧本A-先烤长盘会耽误余盘",
  "capacity": 2,
  "trays": [
    {"tray_no":1,"earliest_minute":0,"latest_minute":10,"duration_minute":10},
    {"tray_no":2,"earliest_minute":0,"latest_minute":10,"duration_minute":10},
    {"tray_no":3,"earliest_minute":0,"latest_minute":3, "duration_minute":5},
    {"tray_no":4,"earliest_minute":0,"latest_minute":3, "duration_minute":5}
  ]}'
# 记下返回的 id，下面用 PID=1 举例（也可先 GET /api/plans 查）
PID=1

# 2) 第 0 分钟试查：combinations 只有盘号 [3,4]
curl "$B/api/plans/$PID/suggest?minute=0"

# 3) 强确认陷阱组合 [1,2] @0 -> 409 remaining_infeasible，
#    响应 detail.safe_alternatives_at_actual_minute 给出 [[3,4]]
curl -i -X POST "$B/api/plans/$PID/confirm" -H 'Content-Type: application/json' \
  -d '{"tray_nos":[1,2],"actual_entry_minute":0}'

# 4) 迟来的确认：建议在第 0 分钟，却在第 4 分钟确认 [3,4]
#    -> 409 window_violation（4 > 最晚 3），记录不变
curl -i -X POST "$B/api/plans/$PID/confirm" -H 'Content-Type: application/json' \
  -d '{"tray_nos":[3,4],"actual_entry_minute":4}'

# 5) 边界时刻第 3 分钟确认 [3,4]（含端点）-> 201，占用截止 3+5=8
curl -X POST "$B/api/plans/$PID/confirm" -H 'Content-Type: application/json' \
  -d '{"tray_nos":[3,4],"actual_entry_minute":3}'

# 6) 第 5 分钟抢开下一炉 -> 409 oven_busy（上一炉占用至 8，出炉前不得开炉）
curl -i -X POST "$B/api/plans/$PID/confirm" -H 'Content-Type: application/json' \
  -d '{"tray_nos":[1,2],"actual_entry_minute":5}'

# 7) 第 8 分钟（= 占用截止）试查并确认 [1,2] -> 201，占用截止 18
curl "$B/api/plans/$PID/suggest?minute=8"
curl -X POST "$B/api/plans/$PID/confirm" -H 'Content-Type: application/json' \
  -d '{"tray_nos":[1,2],"actual_entry_minute":8}'
```

也可以直接 `POST /api/demo-plan` 一键创建等价演示计划（返回的计划 id 见响应）。

### 剧本 B：眼下无组合 -> 报最早能开炉的分钟

炉位 `2`，3 盘：

| 盘号 | 最早 | 最晚 | 时长 |
|----|----|----|----|
| 1 | 0 | 30 | 13 |
| 2 | 0 | 30 | 13 |
| 3 | 10 | 12 | 5 |

第 0 分钟所有当下组合（长盘单烤/双烤）都会堵住盘 3 的窄窗口
`[10,12]`，故 `combinations=[]`，而 `earliest_start_minute=10`
（第 10 分钟先烤盘 3，占用到 15；第 15 分钟再同炉烤 1+2，占用到 28）。

```bash
curl -X POST $B/api/plans -H 'Content-Type: application/json' -d '{
  "capacity": 2,
  "trays": [
    {"tray_no":1,"earliest_minute":0,"latest_minute":30,"duration_minute":13},
    {"tray_no":2,"earliest_minute":0,"latest_minute":30,"duration_minute":13},
    {"tray_no":3,"earliest_minute":10,"latest_minute":12,"duration_minute":5}
  ]}'
curl "$B/api/plans/2/suggest?minute=0"     # earliest_start_minute = 10
curl "$B/api/plans/2/schedule"             # 一条最少炉次的可行排程预览
```

### 无解示例

炉位 `1`，两盘均为 `[0,4]`、时长 `10`：任一单盘都无法让另一盘在第 4
分钟前开炉，试查返回 `combinations=[]`、`earliest_start_minute=null`，
`message` 含「无解」；确认单盘也会被 `remaining_infeasible` 拒绝。

---

## 4. API 一览

| 方法/路径 | 说明 |
|----|----|
| `GET /` | 跳转 `/docs` |
| `GET /api/health` | 健康检查 |
| `POST /api/plans` | 录入 `{capacity, trays[1..10]}`，盘号可省略自动编号 |
| `GET /api/plans` | 列出全部计划（含盘状态与炉次） |
| `GET /api/plans/{id}` | 计划详情：每盘窗口/状态、炉次、`oven_free_at` |
| `GET /api/plans/{id}/suggest?minute=N` | 指定分钟试查（GET，便于 /docs/浏览器） |
| `POST /api/plans/{id}/suggest` | 同上，请求体 `{"minute": N}` |
| `GET /api/plans/{id}/schedule` | 余盘的一条最少炉次可行排程（仅预览不落库） |
| `POST /api/plans/{id}/confirm` | 确认一炉 `{tray_nos? 或 tray_ids?, actual_entry_minute}` |
| `POST /api/demo-plan` | 一键创建剧本 A 演示计划 |

确认失败统一返回 `409`，`detail.code` 取值：
`plan_not_found`(404)、`unknown_tray_no`、`unknown_tray_id`、
`tray_selector_mismatch`、`tray_already_loaded`、`capacity_exceeded`、
`duration_mismatch`、`window_violation`、`oven_busy`、
`remaining_infeasible`（后两者的 `details` 带当前空闲时刻/违规明细/
实际分钟下的安全替代组合）。请求体格式错误为 `422`。

---

## 5. 目录结构

```
.
├── app/
│   ├── main.py        # FastAPI 路由、CORS、/docs、异常->409
│   ├── schemas.py     # Pydantic 契约与校验
│   ├── models.py      # Plan / Tray / Batch / batch_trays（SQLAlchemy）
│   ├── db.py          # 引擎/会话/建表/SQLite PRAGMA
│   ├── service.py     # 录入、试查装配、确认六步核对与原子落库、排程缓存装配
│   ├── scheduler.py   # 精确调度内核（子集枚举+记忆化 DFS；/schedule 位掩码迭代
│   │                  #   炉次 + 字典序分支限界 solve_optimal）
│   └── preview_cache.py # /schedule 状态指纹缓存 + 同键单飞（四工位并发合并）
├── tests/
│   ├── conftest.py    # 每用例临时 SQLite + TestClient
│   ├── test_scheduler.py  # 场景测试 + 200 组暴力 oracle 对拍 + 性能/tie-break
│   ├── test_api.py        # API 全流程/失败原子性/校验
│   └── test_schedule_perf.py # 四人并发首查、确认后缓存失效、单飞合并
├── scripts/
│   ├── smoke_test.py       # 对运行中服务的 19 项端到端冒烟（纯标准库）
│   └── bench_schedule.py  # 交班性能场景复现 / 1.5 倍验收对比（纯标准库）
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── .dockerignore / .gitignore
├── README.md
└── REPORT.md          # 实现说明、实测记录、未完成项
```
