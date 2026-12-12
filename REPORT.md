# 完工报告：面包房进炉核对（FastAPI + SQLite + Docker Compose）

日期：2026-12-06　工作目录：`/workspace`（git 分支 `main`，基线提交 `c455ada`）

本报告按要求写清三部分：**实现了什么、实际测了什么、还有什么未完成/受限**。
所有结论均附本环境真实执行的命令与输出摘要；测试与冒烟脚本都在仓库内，可复跑。

---

## 1. 需求逐条落实对照

| 需求（原话要点） | 落实位置 | 状态 |
|---|---|---|
| FastAPI + SQLite 做进炉核对 | `app/main.py`（FastAPI）、`app/db.py`+`app/models.py`（SQLAlchemy 2 + SQLite 文件） | ✅ 已实现并实测 |
| 录入炉位数 + 至多 10 盘的最早/最晚进炉分钟、烤制时长 | `POST /api/plans`，`PlanCreate.capacity`(1..100)、`trays`(1..10)，每盘三参数 + 可选盘号；Pydantic 校验窗口先后、数量 | ✅ |
| 单炉同温；时长相同才可同炉；盘数 ≤ 炉位 | `scheduler.iter_groups` 只枚举「同时长子集且 `bit_count <= capacity`」；试查与确认双重执行 `duration_mismatch`/`capacity_exceeded` | ✅ |
| 按指定分钟列出现在能进炉的组合 | `GET/POST /api/plans/{id}/suggest?minute=` → `safe_combinations` | ✅ |
| 每组都须让余盘仍能在各自窗口内进炉 | 每个候选组都调用精确可行性 DFS：`feasible(余盘, minute+duration)` 为真才返回 | ✅ |
| 有余盘、眼下无组合 → 报最早能开炉分钟或无解 | `earliest_safe_minute` 向前（≥ `max(查询分钟, 烤箱空闲)`）求最早安全首组；无解返回 `null` + `feasible_from_minute=false` + 中文 message | ✅ |
| 确认按实际进炉分钟重新核对 | `service.confirm_batch` 六步：候选状态→炉位→同时长→实际分钟窗口→烤箱串行占用→余盘全局可行性 | ✅ |
| 成功后记这炉盘号与占用截止分钟；已进炉盘退出候选 | 写 `batches`（seq/entry/duration/occupied_until=entry+duration）+ `batch_trays` 关联，`trays.status='loaded'`；计划详情返回 `oven_free_at` 与每盘状态 | ✅ |
| 出炉前不得开下一炉 | 确认要求 `actual_entry_minute >= max(历史炉次 occupied_until)`，否则 `409 oven_busy`（边界相等允许，即截止当分钟可开下一炉） | ✅ |
| 确认失败原记录照旧 | 先完成全部核对再在单事务内写入；进程内 `CONFIRM_LOCK` 串行化；任何 `ConfirmError` 在写入前抛出，路由转 409，无 commit | ✅ 测试断言失败后 batches 为空/炉次数不变 |
| 可启动的 Docker Compose；从 /docs 试查并确认 | `Dockerfile` + `docker-compose.yml`（命名卷持久化、healthcheck、`/docs`）；本机以相同命令实跑 uvicorn，`/docs` 200 并完成完整确认流 | ⚠️ 产物齐备且等价实测通过；**本沙箱无 Docker 守护进程且 Docker Hub 不可达，compose 本身未在本机执行**（见第 4 节） |
| 自测「先烤会耽误余盘」「迟来的确认」 | `tests/test_api.py::test_scenario_a_delay_trap_and_late_confirmation`、`tests/test_scheduler.py` 场景 A，以及 `scripts/smoke_test.py` 场景 A | ✅ 实测通过 |
| 完工前核对实际改动 | 文末第 5 节 `git status`/文件清单核对 | ✅ |

---

## 2. 实现说明

### 2.1 模块划分

- `app/scheduler.py` —— 与 Web 无关的精确调度内核（纯 Python，可独立测试）。
  - `TraySpec`：盘的不可变参数（id、盘号、最早/最晚分钟、时长）。
  - `Scheduler.iter_groups`：按烤制时长分组后枚举全部合法子集（非空、≤ 炉位、同时长）。
  - `Scheduler.feasible(remaining, free_at)`：记忆化 DFS。对每个候选组取其**最早规范开炉时刻**
    `t = max(free_at, max(组内 earliest))`，若 `t > min(组内 latest)` 则该组不可行，
    否则递归 `feasible(余盘, t + duration)`。
  - `Scheduler.solve`：在所有可行序列中选**炉次数最少、开炉时刻序列最早**的一条（`/schedule` 预览用）。
  - `Scheduler.safe_combinations(minute, pending, free_at)`：指定分钟即时约束
    （`minute ≥ free_at` 且每盘 `earliest ≤ minute ≤ latest`，闭区间）+ 余盘可行性双过滤。
  - `Scheduler.earliest_safe_minute(query_minute, pending, free_at)`：下界
    `lo = max(query_minute, free_at)`，逐组取 `t = max(lo, max earliest)`，
    找到「组在 t 合法且余盘可行」的最小 t；都不成立返回 `(None, None)`。
- `app/models.py` —— `Plan`（计划：炉位/名称/创建时间）、`Tray`（盘：计划内唯一盘号、
  三参数、`pending/loaded`）、`Batch`（炉次：计划内递增 seq、实际进炉、时长、占用截止）、
  关联表 `batch_trays`（多对多，兼作已进炉证据）。外键 `ON DELETE CASCADE`，
  SQLite 连接开启 `foreign_keys=ON` 与 `busy_timeout`。
- `app/db.py` —— SQLAlchemy 2.0 引擎/会话；`BAKERY_DATABASE_URL` 可配置；
  SQLite 文件父目录自动创建；测试可注入临时库。
- `app/schemas.py` —— Pydantic v2 契约：录入校验（1..10 盘、窗口顺序、盘号唯一、
  分钟非负）、输出模型、试查响应（含 `earliest_start_minute`/`earliest_combination`/
  `feasible_from_minute`/中文 `message`）、确认请求（`tray_nos` 或 `tray_ids` 二选一）。
- `app/service.py` —— 业务装配与确认核对；`ConfirmError(code, message, details)`；
  `confirm_batch` 用全局锁 + 单事务保证「核对全过才写」。
- `app/main.py` —— FastAPI 路由、Swagger `/docs`（默认）、`/` 重定向、CORS、
  `ConfirmError → 409` 处理、`POST /api/demo-plan` 内置剧本 A。

### 2.2 算法正确性要点

1. **规范最早时刻支配所有更晚开法**：对固定炉次序列，每炉尽早开不会违反自己的
   窗口（最早释放已满足），且只会让后续炉次的烤箱空闲更早；而最晚窗口是上界，
   等待不可能帮助满足截止。因此 DFS 只用规范时刻即可判定可行性，不漏解。
2. **枚举完备**：n ≤ 10，`2^10=1024` 个子集；按时长分组枚举恰好覆盖所有
   「同时长、不超炉位」的炉次；DFS 覆盖所有炉次排列/分组选择。
3. **「安全组合」语义精确**：组合 G 在 q 进炉当且仅当即时约束成立且
   `feasible(其余盘, q+p_G)` 为真——这正是「每组都须让余盘仍能在各自窗口内进炉」。
4. **最早分钟语义**：相对指定查询分钟向前看（`t ≥ max(q, 烤箱空闲)`），
   避免把「理论上的过去时刻」误报为现在能开炉；从 q 起无任何安全首组即判无解。
5. **独立 oracle 对拍**：`tests/test_scheduler.py` 用另写的「逐分钟 idle/开炉」
   暴力 DFS（允许任意整数时刻与等待、记忆化）作为参照，对 200 组随机小实例
   （n≤6、炉位 1..3、随机窗口/时长）比较整体可行性、q 时刻安全组合集合、
   最早安全分钟三者，**全部一致**。

### 2.3 关键业务剧本的数值构造

- **剧本 A（先烤耽误余盘）**：炉位 2；盘 1/2：窗口 `[0,10]`、时长 10；
  盘 3/4：窗口 `[0,3]`、时长 5。第 0 分钟 `[1,2]` 同炉占用至 10 > 3，
  余盘无解 → 不推荐、确认被拒并返回替代 `[[3,4]]`；唯一安全首炉是 `[3,4]`。
  第 3 分钟（闭区间端点）确认短盘 → 占用截止 8；第 5 分钟抢炉被 `oven_busy` 拒；
  第 8 分钟确认长盘 → 截止 18，全部完成。
- **剧本 B（无组合报最早）**：炉位 2；盘 1/2：`[0,30]`、时长 13；盘 3：
  `[10,12]`、时长 5。第 0 分钟所有长盘组合都会把烤箱占过盘 3 的最晚 12
  （双长盘占至 13）→ 组合为空，最早 `10`（盘 3），其后第 15 分钟长盘同炉。
- **无解剧本 C**：炉位 1，两盘 `[0,4]` 时长 10，串行必有一盘错过 4 →
  `earliest=null`、message 含「无解」。

---

## 3. 实测记录（本环境真实执行）

### 3.1 环境与依赖准备（沙箱初始无 pip/Docker）

- `python3 --version` → Python 3.11.2；无 `fastapi`；无 `pip`/`ensurepip`；
  无 `docker`/`docker-compose`/`podman`，无 `/var/run/docker.sock`；
  `sudo` 不存在（uid 1001）；`https://pypi.org` 与 `files.pythonhosted.org` 可达，
  `https://registry-1.docker.io/v2/` 连接超时。
- 从 PyPI 下载 `pip-26.3-py3-none-any.whl` 解压引导，创建
  `/tmp/bakeryvenv`（含 pytest/httpx，跑测试）与 `/tmp/reqvenv`
  （仅按 `requirements.txt` 安装运行依赖，模拟镜像内 pip 步骤）。
- 全新 venv 执行 `pip install -r requirements.txt` 成功，导入版本：
  `fastapi 0.165.2 / uvicorn 0.55.0 / SQLAlchemy 2.1.10 / pydantic 2.14.4`
  （与 `requirements.txt` 锁定一致）。

### 3.2 自动化测试

命令：`/tmp/bakeryvenv/bin/python -m pytest -q`（在 `/workspace`）

最终结果（CORS 与导入清理后最后一次）：

```
216 passed, 1 warning in 1.53s
```

构成：

- `tests/test_scheduler.py`：6 个手写场景/约束测试 + **200 个随机种子的
  暴力 oracle 对拍参数化用例**（`test_scheduler_matches_bruteforce_oracle[seed0..199]`）；
- `tests/test_api.py`：10 个 API 测试，覆盖 health/docs/OpenAPI/根重定向、
  录入 422 校验（窗口倒置、11 盘、炉位 0、空盘、盘号重复、自动编号不冲突）、
  404、剧本 A 全流程（陷阱拒绝+替代、失败原子性、迟来确认 409、边界 3 分钟成功、
  忙炉 409、第 8 分钟试查/确认、`tray_ids` 选择器成功、重复确认 409、余盘为 0）、
  剧本 B（最早 10、schedule 预览、强确认被拒、两步成功）、无解剧本、
  三类组约束失败不落库、demo 端点、列表。
- 唯一 warning 是 Starlette TestClient 关于 `httpx` 的弃用提示，不影响结果。

测试中曾发现 `solve` 预览按子集枚举顺序返回「长盘拆两炉」的可行解
（2 个失败）；已将 `solve` 改为精确选择**炉次最少**序列，复跑 216 全绿，
剧本 B 预览现在返回 `[盘3@10→15]`、`[盘1,2@15→28]`。

### 3.3 真实 HTTP 服务冒烟（等价容器启动命令）

用运行依赖 venv 执行与 Dockerfile `CMD` 一致的命令：

```
BAKERY_DATABASE_URL='sqlite:////tmp/bakery-final.db' \
  /tmp/reqvenv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

- `GET /api/health` → `{"status":"ok","service":"bakery-oven-check","version":"1.0.0"}`；
  启动日志 `Application startup complete`。
- `GET /docs` → `200`（1024 字节 HTML），`<title>面包房进炉核对 API - Swagger UI</title>`；
  `GET /openapi.json` 列出全部 9 个路径（含 GET+POST suggest、confirm、demo-plan 等）。
- `python scripts/smoke_test.py http://127.0.0.1:8000` →
  **`冒烟结果：19 通过 / 0 失败`**，输出逐条 PASS，关键断言：
  - A：第 0 分钟仅推荐 `[3,4]`；强确认 `[1,2]@0` → 409
    `remaining_infeasible` 且 `safe_alternatives_at_actual_minute=[[3,4]]`；
    失败后 `batches==[]、remaining_count==4`；迟来确认 `[3,4]@4` → 409
    `window_violation` 且记录照旧；`[3,4]@3` → 201 `occupied_until=8`；
    `[1,2]@5` → 409 `oven_busy`；`minute=8` 推荐 `[1,2]`；`[1,2]@8` → 201
    `occupied_until=18`；最终 4 盘 loaded、2 炉。
  - B：`minute=0` 组合数 0、`earliest_start_minute=10`、最早组合 `[3]`；
    `[3]@10` → 截止 15；`[1,2]@15` → 截止 28；3 盘全部 loaded。
- curl 走 `/api/demo-plan` 同构流程留存：demo 计划 4 盘录入成功；
  suggest 返回唯一组合 `tray_nos=[3,4]`、`occupied_until=5`；
  坏确认响应 `HTTP 409 / code=remaining_infeasible / alternatives=[[3,4]]`；
  好确认响应
  `第 1 炉已确认：盘号 [3, 4] 于第 3 分钟进炉，烤制 5 分钟，占用截止第 8 分钟。`
- 直接用 `sqlite3` 检查落库（第一次实跑库 `/tmp/bakery-live.db`）：
  `batches` 行为 `(plan1,seq1,entry3,dur5,until8)`、`(1,2,8,10,18)`、
  `(2,1,10,5,15)`、`(2,2,15,13,28)`；`batch_trays` 关联正确
  （炉 1 关联内部 tray 3/4＝盘号 3/4，炉 2 关联 1/2，炉 3 关联盘 3，炉 4 关联盘 1/2）；
  `trays.status` 全部 `loaded`。证明「记下盘号与占用截止、候选退出」真实持久化。
- 验证结束后已按 PID 停止测试服务器（端口 8000 不再响应）。

### 3.4 容器交付物校验（未能构建的替代检查）

- `python -c "import yaml; yaml.safe_load(open('docker-compose.yml'))"` →
  解析成功：service `bakery-api`、端口 `8000:8000`、卷 `bakery-data`、healthcheck 齐备。
- `Dockerfile` 指令人工核对：`FROM python:3.11-slim` → 先 `COPY requirements.txt`
  利用缓存 → `pip install -r requirements.txt` → `COPY app ./app` →
  `ENV BAKERY_DATABASE_URL=sqlite:////data/bakery.db` → `VOLUME ["/data"]` →
  `CMD ["uvicorn","app.main:app","--host","0.0.0.0","--port","8000"]`，
  与本机实测启动命令一致。
- `.dockerignore` 排除 `.git/__pycache__/.pytest_cache/data/*.db/tests/scripts/docs`，
  镜像只含运行所需 `app/` 与依赖清单。

---

## 4. 未完成项与已知限制（如实说明）

1. **Docker Compose 未在本沙箱实际启动（最重要的环境限制）**：沙箱内没有
   docker 客户端/守护进程（`which docker` 为空、无 `/var/run/docker.sock`、
   无 sudo），且访问 Docker Hub registry 超时，因此无法在这里执行
   `docker compose up --build` 或构建镜像。已完成的等价验证：
   依赖按锁定版本在全新 venv 安装成功、YAML 合法、Dockerfile/Compose 内容
   与实测通过的 uvicorn 启动方式一致、健康检查端点实测 200。
   **请在有 Docker 的环境复跑**：`docker compose up --build`，然后打开
   `http://127.0.0.1:8000/docs` 按 README 第 3 节操作；预期与第 3.3 节一致。
2. **Swagger UI 静态资源依赖 CDN**：FastAPI 默认 `/docs` 的 UI 脚本/样式从
   公网 CDN 加载；本沙箱 `GET /docs` 的 HTML 与 `/openapi.json` 正常，
   但在完全离线的浏览器里 Swagger 界面可能样式不全（不影响 API 与
   `scripts/smoke_test.py`/curl 调用）。如需离线可用，可后续挂载本地
   swagger-ui 静态资源或改用 `redoc`。
3. **产品形态边界**：按题目以 `/docs` 为试查入口，未提供独立前端页面；
   无登录/多租户/权限；设计为单实例、单 uvicorn worker（确认路径有进程内锁
   + SQLite 事务/写锁），不支持多副本水平扩展。
4. **时间建模**：题目以「分钟」为单位，实现使用非负整数分钟与闭区间端点
   （最晚分钟当分钟仍可进炉，占用截止当分钟可开下一炉）；未支持小数分钟、
   跨天/班次时钟与停机维护。
5. **数据规模**：需求限定至多 10 盘；精确枚举在该规模下毫秒级（216 测试
   约 1.5s 含 TestClient 启动）。若未来放宽到几十上百盘，需要换成 CP-SAT/
   分支限界等方法，当前 DFS 不保证可扩展。
6. **Git 提交**：用户未要求提交，故全部交付物目前为工作区未跟踪文件
   （`git status` 可见），未创建 commit；如需我可以按规范提交到 `main`
   （当前就在默认分支，按惯例会先开分支或按你的指示处理）。
7. 测试产生的 `__pycache__/`、`.pytest_cache/` 与本地空 `data/` 均已被
   `.gitignore` 忽略；实测数据库写在 `/tmp`，未污染仓库。

---

## 5. 完工前实际改动核对

`git status --short`（交付物全部为新增，基线仓库原本无任何跟踪文件）：

```
?? .dockerignore
?? .gitignore
?? Dockerfile
?? README.md
?? REPORT.md
?? app/
?? docker-compose.yml
?? requirements.txt
?? scripts/
?? tests/
```

仓库文件（排除 `.git` 与缓存）：

```
.dockerignore  .gitignore  Dockerfile  README.md  REPORT.md  docker-compose.yml
requirements.txt
app/__init__.py  app/db.py  app/main.py  app/models.py  app/schemas.py
app/service.py  app/scheduler.py
scripts/smoke_test.py
tests/conftest.py  tests/test_api.py  tests/test_scheduler.py
```

复跑入口：

```bash
# 测试（任意含 fastapi/pytest/httpx 的 Python 3.11 环境）
python -m pytest -q
# 端到端冒烟：先启动服务（本地 uvicorn 或 docker compose），再
python scripts/smoke_test.py http://127.0.0.1:8000
# 容器交付
docker compose up --build
```

**结论**：题目要求的核对逻辑（安全组合试查、最早开炉/无解、按实际分钟
重新确认、炉次与占用截止落库、候选退出、串行占用、失败原子性）均已实现，
并通过 216 项自动化测试（含 200 组暴力对拍）与 19 项真实 HTTP 冒烟，
两个指定自测剧本（先烤耽误余盘、迟来确认）均按预期被系统拦截/引导；
Docker Compose 产物齐备，唯一未在本环境完成的是因沙箱无 Docker/Registry
网络而无法实际 `compose up`，已在第 4 节明确标注并给出复跑方式。

---

## 6. 第二轮：`GET /api/plans/{id}/schedule` 交班四人并发提速（2026-12-12）

本轮任务：同机新建基准计划（5 炉位、10 盘、每盘 5 分钟、最早进炉分钟
依次 0..9、最晚均 60），四人同时首查 `/schedule`，从提交计划到收齐四份
结果的耗时不得超过**原版单人同流程**的 1.5 倍；排程最优口径与确认重叠
一致性语义不变。

### 6.1 瓶颈实测与定位（本环境真实数据）

用与 Dockerfile `CMD` 相同的 uvicorn 命令分别跑改动前（HEAD 原样，
`git archive HEAD` 解到 `/tmp/bench/orig-app` 起在 8001）与改动后服务，
并以纯标准库脚本 `scripts/bench_schedule.py` 复现：

| 指标 | 原版（HEAD） | 提速后 |
|---|---|---|
| 内核 `Scheduler.solve` 基准实例单次 | ≈ 6.0 s（cProfile：465,163 次 DFS 调用、481,973 次 `iter_groups`、约 1,760,494 次组内 max/min 生成） | ≈ 3–5 ms（约千次级位运算/递归） |
| 单人同流程（提交+一次 schedule，HTTP 端到端） | 6.0–6.1 s（题目实测约 7 s） | 0.019 s（query 9–12 ms） |
| 四人同时首查，提交计划→收齐四份 | **24.8 s**（各请求 21.3–24.8 s，GIL 下近似串行，与题目约 28 s 同形） | **0.033–0.038 s**（各请求 20–24 ms） |
| 验收比值（新版四人 / 原版单人 6.104 s） | — | **0.01**，远优于 ≤ 1.50 |

根因：旧 `solve` 的记忆化 DP 以 `(frozenset(剩余盘), 烤箱空闲时刻)` 为键，
为了求根状态的最优解，会把所有可达状态（含大量由路径产生的不同 `free_at`）
的最优后缀全部算完，并为每条边拼接/复制完整方案列表；基准实例窗口极宽、
时长统一，导致状态空间与常数开销同时爆炸。

### 6.2 改动内容（保持公开契约与最优口径）

1. **`app/scheduler.py` 新增 `solve_optimal()` 精确快核，`Scheduler.solve`
   改为薄适配**（返回类型仍是 `list[BatchDecision] | None`，
   `feasible/safe_combinations/earliest_safe_minute/iter_groups` 全部不动，
   确认路径行为不变）：
   - 内部改用 10 位整数位掩码表示剩余盘与炉组，预计算每个合法炉组的
     `(mask, duration, max_earliest, min_latest, size)`；
   - 炉次下界 `Σ_d ceil(该时长类盘数 / capacity)`，外层从下界逐 k 迭代，
     第一个存在**恰好 k 炉**方案的 k 即最少炉次；
   - 固定 k 内记忆化 DFS 求字典序最早进炉分钟序列：候选组按规范开炉时刻
     `max(free_at, max earliest)` 升序，已有最优首炉后截断首炉更晚的候选，
     同首炉再比较后缀元组；
   - 根上先用位掩码 `can_any` 可行性 DFS（记忆化、大组优先）快速拒绝无解；
     并利用「更早烤箱空闲支配更晚空闲」的单调性，对 `(rem,k)` 的失败
     `free_at` 做支配剪枝。所有剪枝均有完备性论证（规范最早开法支配一切
     更晚开法；枚举覆盖全部合法组与划分），最优目标
     `(炉次数, 逐炉进炉分钟元组)` 与旧实现逐字一致。
2. **新增 `app/preview_cache.py`**：有界 LRU（默认 512 键）+ 每键
   `threading.Lock` 双检的单飞缓存。`app/service.py` 的 `build_schedule`
   先读计划并计算状态指纹 `(plan_id, capacity, oven_free_at,
   (tray_id,status,earliest,latest,duration) 排序元组)`，同指纹的四个并发
   首查只执行一次求解与响应装配，其余等待后复用同一 `ScheduleResponse`
   （纯 Pydantic 数据，无 ORM 引用跨会话）。
3. **缓存一致性**：确认成功会改盘状态并推高 `oven_free_at`，指纹必变，
   确认后发出的查询只会命中「余盘 + 实际占用截止」新键；确认失败不写库、
   旧键继续有效；与确认重叠的查询按各自请求快照命中确认前/后键均合法
   （题目明确允许）。`app/db.py::configure_database` 切换数据库时调用
   `reset_preview_cache()`，保证 pytest 每用例临时库之间不串缓存。
4. **新增 `scripts/bench_schedule.py`**（纯标准库）：`single/four/overlap/
   compare` 四种模式，`compare` 可用 `BASELINE_URL` 指向原版服务自动计算
   1.5 倍比值；README 增补复现命令与目录说明。
5. **测试**：`tests/test_scheduler.py` 增加基准实例精确答案+<1s 速度回归、
   重复性、字典序 tie-break、120 组新内核 vs 独立暴力最优分数对拍；
   新增 `tests/test_schedule_perf.py`（四人并发首查一致且 <5s、确认后缓存
   失效只排余盘且首炉 ≥ 占用截止、失败确认后旧缓存仍正确、缓存单飞
   工厂只执行一次）。

### 6.3 本轮实测与对拍记录

- `pytest -q`：**224 passed**（原 216 全部保持通过 + 新增 8 项），约 2.8 s。
- `scripts/smoke_test.py http://127.0.0.1:8000`：**19 通过 / 0 失败**。
- 新旧求解器分数对拍（比较 `(炉次数, 进炉分钟元组)`，并校验候选方案
  合法、覆盖全部盘）：候选快核 4000 组随机（n≤10，含 394 组 n≤7 独立
  暴力 oracle）**0 不一致**；集成后的 `Scheduler.solve` 再对 2500 组
  随机 vs HEAD 旧实现 **0 不一致**，另加 120 组暴力最优对拍通过。
- n=10 性能扫描 3000 组（紧窗/混合时长/极宽等对抗分布）：总 79 s，
  最差 686 ms（多为需穷尽证明的无解紧窗实例），p99.9 ≈ 460 ms；
  验收基准 W 稳定在约 3–5 ms/次。
- 真实 HTTP：`bench_schedule.py compare`（新版 8000 vs `git archive HEAD`
  原版 8001）：新版四人 **0.038 s**、答案
  `[盘1-5@4→9, 盘6-10@9→14]`；原版单人 **6.104 s**；比值 **0.01 ≤ 1.5**，
  脚本结论 PASS（`four` 模式另测 0.033/0.035 s，系统自带 `python3` 亦可运行）。
- 重叠/并发：`overlap` 模式（4 查询与 `[1..5]@4` 确认经 Barrier 同时发出）
  确认 20–36 ms 成功、重叠查询返回确认前完整炉况（允许），确认后新查询
  精确返回 `[6..10]@9→14` 且首炉 ≥ 占用截止 9，语义 PASS；
  压测 32 个并发 `/schedule` 同计划 182 ms 全部正确；10 轮
  （每轮 4 查 + 2 确认、10 轮线程并发）0.91 s 无异常，落库状态一致。
- 容器：本沙箱仍无 `docker`/`dockerd`/`/var/run/docker.sock`，未能
  `docker compose up`；已用与 Dockerfile `CMD` 完全一致的
  `uvicorn app.main:app --host 0.0.0.0 --port 8000`（按
  `requirements.txt` 锁定版本的干净 venv）完成全部实测；`docker-compose.yml`
  YAML 解析通过，`Dockerfile` 的 `COPY app ./app` 会自动包含新增
  `app/preview_cache.py`，无需改镜像/Compose。

### 6.4 改动文件清单（本轮）

- 修改：`app/scheduler.py`（新增 `solve_optimal`，重写 `Scheduler.solve` 适配）、
  `app/service.py`（状态指纹 + 缓存装配，抽出 `_compute_schedule_response`）、
  `app/db.py`（切库清缓存）、`README.md`、`REPORT.md`、
  `tests/test_scheduler.py`（+4 测试与暴力最优 oracle）。
- 新增：`app/preview_cache.py`、`tests/test_schedule_perf.py`（4 测试）、
  `scripts/bench_schedule.py`。
- 未改动 API 契约、数据库结构、Dockerfile、docker-compose.yml 与既有
  确认/试查语义；所有原有 216 项测试与 19 项冒烟保持通过。
- 说明：本轮未执行 git commit（用户未要求）；沙箱内用于对拍/压测的
  临时脚本与原版检出均在 `/tmp/bench`，不污染仓库。
