#!/usr/bin/env python3
"""交班性能场景的复现/验收脚本（纯标准库，可直接在宿主机或容器外运行）。

复刻题目中的实测场景：
  * 5 个炉位、10 盘，每盘烤制 5 分钟；
  * 各盘最早进炉分钟依次为 0..9，最晚均为 60；
  * 四个工位同时首查 ``GET /api/plans/{id}/schedule``；
  * 计时口径：从提交（POST /api/plans）开始，到收齐四份排程响应为止。

用法：
    python scripts/bench_schedule.py [BASE_URL] [MODE]

    BASE_URL 默认 http://127.0.0.1:8000（也可用环境变量 BAKERY_BASE_URL）。
    MODE:
      four     （默认）新建基准计划并四人同时首查，打印端到端耗时与答案；
      single   单人同流程（提交计划 + 一次 schedule），打印耗时与答案；
      overlap  四人并发查询期间并发确认一组合法盘，并校验确认后的查询只排余盘；
      compare  额外用环境变量 BASELINE_URL 指向**原版**服务，测其单人同流程，
               计算 新版四人耗时 / 原版单人耗时，对照 1.5 倍验收线。

示例：
    python scripts/bench_schedule.py http://127.0.0.1:8000 four
    BASELINE_URL=http://127.0.0.1:8001 python scripts/bench_schedule.py \
        http://127.0.0.1:8000 compare
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("--") else os.getenv(
    "BAKERY_BASE_URL", "http://127.0.0.1:8000"
)
MODE = sys.argv[2] if len(sys.argv) > 2 else "four"
BASELINE_URL = os.getenv("BASELINE_URL", "")

PAYLOAD = {
    "name": "交班四工位同看排炉表-性能验收",
    "capacity": 5,
    "trays": [
        {"tray_no": i + 1, "earliest_minute": i, "latest_minute": 60, "duration_minute": 5}
        for i in range(10)  # 最早进炉分钟依次 0..9
    ],
}
EXPECTED = [
    ([1, 2, 3, 4, 5], 4, 9),
    ([6, 7, 8, 9, 10], 9, 14),
]


def request(method: str, path: str, body: dict | None = None, base: str | None = None,
             timeout: float = 120.0):
    url = (base or BASE).rstrip("/") + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data is not None else {},
    )
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}, time.perf_counter() - started
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = {"raw": raw}
        return exc.code, parsed, time.perf_counter() - started


def wait_for_health(base: str | None = None, timeout_s: float = 30.0) -> None:
    target = base or BASE
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            status, body, _ = request("GET", "/api/health", base=target, timeout=5)
            if status == 200 and body.get("status") == "ok":
                return
        except OSError:
            pass
        time.sleep(0.2)
    raise SystemExit(f"服务在 {timeout_s}s 内未就绪：{target}")


def create_bench_plan(base: str | None = None) -> int:
    status, plan, _ = request("POST", "/api/plans", PAYLOAD, base=base)
    if status != 201:
        raise SystemExit(f"创建基准计划失败：HTTP {status} {plan}")
    return plan["id"]


def triples(body: dict) -> list:
    return [
        (item["tray_nos"], item["entry_minute"], item["occupied_until"])
        for item in body.get("schedule", [])
    ]


def check_answer(body: dict, label: str) -> bool:
    got = triples(body)
    ok = body.get("feasible") is True and got == EXPECTED
    print(f"  [答案校验-{label}] {'PASS' if ok else 'FAIL'}：{got}")
    if not ok:
        print("    期望：", EXPECTED)
    return ok


def measure_single(base: str | None = None, verify: bool = True) -> dict:
    """提交计划 + 一次 schedule；计时从提交前到收齐响应。"""
    wait_for_health(base)
    started = time.perf_counter()
    pid = create_bench_plan(base)
    create_total = time.perf_counter() - started
    status, body, query_dt = request("GET", f"/api/plans/{pid}/schedule", base=base)
    total = time.perf_counter() - started
    print(f"[single] {base or BASE} pid={pid} HTTP {status}")
    print(f"  提交计划→收齐排程 total={total:.3f}s（建计划 {create_total*1000:.1f}ms，"
          f"schedule 请求 {query_dt*1000:.1f}ms）")
    ok = check_answer(body, "单人") if verify and status == 200 else False
    return {"total": total, "query": query_dt, "ok": ok, "pid": pid}


def measure_four(base: str | None = None, verify: bool = True) -> dict:
    """新建计划后四个线程同时首查；计时从提交计划前到四份结果全部收齐。"""
    wait_for_health(base)
    results: list[tuple[int, dict, float] | None] = [None] * 4

    def worker(index: int, pid: int) -> None:
        status, body, dt = request("GET", f"/api/plans/{pid}/schedule", base=base)
        results[index] = (status, body, dt)

    started = time.perf_counter()
    pid = create_bench_plan(base)
    plan_submitted = time.perf_counter()
    threads = [threading.Thread(target=worker, args=(i, pid)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    total = time.perf_counter() - started
    after_create = time.perf_counter() - plan_submitted

    print(f"[four] {base or BASE} pid={pid}：从提交计划到收齐四份 total={total:.3f}s"
          f"（建计划后到收齐 {after_create:.3f}s）")
    all_ok = True
    for i, result in enumerate(results):
        if result is None:
            print(f"  查询{i+1}: 无结果（线程异常）")
            all_ok = False
            continue
        status, body, dt = result
        ok = status == 200 and (not verify or triples(body) == EXPECTED)
        all_ok &= ok
        print(f"  查询{i+1}: HTTP {status} {dt*1000:7.1f}ms  "
              f"{'OK' if ok else 'BAD'}  {triples(body)}")
    if verify:
        print(f"  [答案校验-四人] {'PASS' if all_ok else 'FAIL'}")
    return {"total": total, "ok": all_ok, "pid": pid,
            "latencies": [r[2] for r in results if r]}


def measure_overlap(base: str | None = None) -> int:
    """4 个 schedule 与 1 个合法确认并发；再校验确认后的查询只排余盘。"""
    wait_for_health(base)
    pid = create_bench_plan(base)
    results: list[tuple[int, dict] | None] = [None] * 4
    barrier = threading.Barrier(5)

    def query(index: int) -> None:
        barrier.wait()
        status, body, _dt = request("GET", f"/api/plans/{pid}/schedule", base=base)
        results[index] = (status, body)

    def confirmer() -> None:
        barrier.wait()
        status, body, dt = request(
            "POST", f"/api/plans/{pid}/confirm",
            {"tray_nos": [1, 2, 3, 4, 5], "actual_entry_minute": 4},
            base=base,
        )
        print(f"[overlap] 并发确认 [1..5]@4 -> HTTP {status} {dt*1000:.1f}ms")
        if status != 201:
            print("  确认响应：", json.dumps(body, ensure_ascii=False)[:800])

    threads = [threading.Thread(target=query, args=(i,)) for i in range(4)]
    confirm_thread = threading.Thread(target=confirmer)
    confirm_thread.start()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    confirm_thread.join()

    overlap_ok = True
    for i, result in enumerate(results):
        if result is None:
            overlap_ok = False
            continue
        status, body = result
        print(f"  重叠查询{i+1}: HTTP {status}  {triples(body)}")
        # 重叠查询允许按确认前（完整 10 盘）或确认后（余 5 盘）炉况排，二者皆合法。
        got = triples(body)
        if got not in (EXPECTED, [([6, 7, 8, 9, 10], 9, 14)]):
            overlap_ok = False

    status, body, dt = request("GET", f"/api/plans/{pid}/schedule", base=base)
    post = triples(body)
    post_ok = (
        status == 200 and body.get("feasible") is True
        and post == [([6, 7, 8, 9, 10], 9, 14)]
        and all(entry >= 9 for _nos, entry, _until in post)
    )
    print(f"[overlap] 确认后新查询（{dt*1000:.1f}ms）：{post}")
    print(f"  [overlap] 语义校验 {'PASS' if overlap_ok and post_ok else 'FAIL'}")
    return 0 if overlap_ok and post_ok else 1


def main() -> int:
    if MODE == "single":
        result = measure_single()
        return 0 if result["ok"] else 1
    if MODE == "overlap":
        return measure_overlap()
    if MODE == "compare":
        fast = measure_four()
        if not BASELINE_URL:
            print("compare 模式需要环境变量 BASELINE_URL 指向原版服务（如 http://127.0.0.1:8001）")
            return 2
        baseline = measure_single(base=BASELINE_URL, verify=False)
        ratio = fast["total"] / baseline["total"] if baseline["total"] > 0 else float("inf")
        print("-" * 72)
        print(f"验收口径：新版四人端到端 {fast['total']:.3f}s / 原版单人同流程 "
              f"{baseline['total']:.3f}s = {ratio:.2f}（要求 <= 1.50）")
        passed = ratio <= 1.5 and fast["ok"]
        print(f"结论：{'PASS ✅ 满足 1.5 倍提速要求' if passed else 'FAIL ❌ 未达标'}")
        return 0 if passed else 1
    # 默认 four
    result = measure_four()
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
