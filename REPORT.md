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
