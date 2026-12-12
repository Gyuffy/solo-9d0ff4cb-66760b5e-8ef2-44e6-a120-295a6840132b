#!/usr/bin/env python3
"""对已启动的服务做端到端冒烟实测（纯标准库，可在容器宿主机直接运行）。

用法：
    python3 scripts/smoke_test.py [BASE_URL]
环境变量 BAKERY_BASE_URL 也可指定，默认 http://127.0.0.1:8000。

覆盖任务要求的两条自测主线：
  1) 先烤会耽误余盘：场景 A 第 0 分钟唯一安全组合是短窗盘 3+4；
     强行确认长盘 1+2 返回 409 且记录不变；迟来的确认（第 4 分钟）失败；
     按边界第 3 分钟确认短盘，第 8 分钟确认长盘，全部完成。
  2) 眼下无组合：场景 B 第 0 分钟无组合，最早第 10 分钟先烤盘 3，
     第 15 分钟再烤长盘 1+2。
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else os.getenv("BAKERY_BASE_URL", "http://127.0.0.1:8000")

PASS = 0
FAIL = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def request(method: str, path: str, body: dict | None = None):
    url = BASE.rstrip("/") + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data is not None else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


def wait_for_health(timeout_s: float = 30.0) -> None:
    deadline = time.time() + timeout_s
    last = None
    while time.time() < deadline:
        try:
            status, body = request("GET", "/api/health")
            if status == 200 and body.get("status") == "ok":
                print(f"服务已就绪：{BASE}（health={body}）")
                return
            last = (status, body)
        except OSError as exc:
            last = str(exc)
        time.sleep(0.5)
    raise SystemExit(f"服务在 {timeout_s}s 内未就绪：{last}")


SCENARIO_A = {
    "name": "冒烟A-先烤长盘耽误余盘",
    "capacity": 2,
    "trays": [
        {"tray_no": 1, "earliest_minute": 0, "latest_minute": 10, "duration_minute": 10},
        {"tray_no": 2, "earliest_minute": 0, "latest_minute": 10, "duration_minute": 10},
        {"tray_no": 3, "earliest_minute": 0, "latest_minute": 3, "duration_minute": 5},
        {"tray_no": 4, "earliest_minute": 0, "latest_minute": 3, "duration_minute": 5},
    ],
}

SCENARIO_B = {
    "name": "冒烟B-无组合报最早开炉",
    "capacity": 2,
    "trays": [
        {"tray_no": 1, "earliest_minute": 0, "latest_minute": 30, "duration_minute": 13},
        {"tray_no": 2, "earliest_minute": 0, "latest_minute": 30, "duration_minute": 13},
        {"tray_no": 3, "earliest_minute": 10, "latest_minute": 12, "duration_minute": 5},
    ],
}


def main() -> int:
    wait_for_health()

    # ---------------- 场景 A ----------------
    print("\n[场景 A] 先烤会耽误余盘 + 迟来的确认 + 串行炉次")
    status, plan = request("POST", "/api/plans", SCENARIO_A)
    check("A 录入计划 201", status == 201, f"status={status} body={plan}")
    pid = plan["id"]

    status, sug = request("GET", f"/api/plans/{pid}/suggest?minute=0")
    check("A 试查 200", status == 200, str(sug))
    nos = [c["tray_nos"] for c in sug.get("combinations", [])]
    check("A 第0分钟仅推荐短盘 [3,4]", nos == [[3, 4]], f"combinations={nos}")

    status, err = request(
        "POST", f"/api/plans/{pid}/confirm",
        {"tray_nos": [1, 2], "actual_entry_minute": 0},
    )
    check("A 强确认长盘被拒 409", status == 409, f"status={status} body={err}")
    check(
        "A 拒绝码 remaining_infeasible 且给替代",
        err.get("detail", {}).get("code") == "remaining_infeasible"
        and [c["tray_nos"] for c in err["detail"].get("safe_alternatives_at_actual_minute", [])] == [[3, 4]],
        str(err),
    )

    status, state = request("GET", f"/api/plans/{pid}")
    check("A 失败后无炉次、余盘4", status == 200 and state["batches"] == [] and state["remaining_count"] == 4,
          str(state))

    status, late = request(
        "POST", f"/api/plans/{pid}/confirm",
        {"tray_nos": [3, 4], "actual_entry_minute": 4},
    )
    check("A 迟来确认(第4分钟>最晚3)被拒", status == 409 and late["detail"]["code"] == "window_violation",
          str(late))
    status, state = request("GET", f"/api/plans/{pid}")
    check("A 迟来失败后记录照旧", state["batches"] == [] and state["remaining_count"] == 4, str(state))

    status, ok = request(
        "POST", f"/api/plans/{pid}/confirm",
        {"tray_nos": [3, 4], "actual_entry_minute": 3},
    )
    check("A 边界第3分钟确认短盘成功", status == 201 and ok["batch"]["occupied_until"] == 8, str(ok))

    status, busy = request(
        "POST", f"/api/plans/{pid}/confirm",
        {"tray_nos": [1, 2], "actual_entry_minute": 5},
    )
    check("A 占用截止前开下一炉被拒 oven_busy",
          status == 409 and busy["detail"]["code"] == "oven_busy", str(busy))

    status, sug8 = request("GET", f"/api/plans/{pid}/suggest?minute=8")
    check("A 第8分钟推荐长盘 [1,2]",
          [c["tray_nos"] for c in sug8.get("combinations", [])] == [[1, 2]], str(sug8))

    status, done = request(
        "POST", f"/api/plans/{pid}/confirm",
        {"tray_nos": [1, 2], "actual_entry_minute": 8},
    )
    check("A 第8分钟确认长盘成功(截止18)",
          status == 201 and done["batch"]["occupied_until"] == 18, str(done))
    status, state = request("GET", f"/api/plans/{pid}")
    check("A 四盘全部进炉、共两炉", state["remaining_count"] == 0 and len(state["batches"]) == 2, str(state))

    # ---------------- 场景 B ----------------
    print("\n[场景 B] 眼下无组合 -> 最早开炉分钟")
    status, plan_b = request("POST", "/api/plans", SCENARIO_B)
    check("B 录入计划 201", status == 201, str(plan_b))
    pid_b = plan_b["id"]

    status, sug_b = request("GET", f"/api/plans/{pid_b}/suggest?minute=0")
    check("B 第0分钟无组合", sug_b.get("combination_count") == 0, str(sug_b))
    check("B 最早开炉=第10分钟且组合[3]",
          sug_b.get("earliest_start_minute") == 10
          and sug_b["earliest_combination"]["tray_nos"] == [3],
          str(sug_b))

    status, c3 = request(
        "POST", f"/api/plans/{pid_b}/confirm",
        {"tray_nos": [3], "actual_entry_minute": 10},
    )
    check("B 第10分钟确认盘3成功(截止15)",
          status == 201 and c3["batch"]["occupied_until"] == 15, str(c3))

    status, c12 = request(
        "POST", f"/api/plans/{pid_b}/confirm",
        {"tray_nos": [1, 2], "actual_entry_minute": 15},
    )
    check("B 第15分钟确认长盘对成功(截止28)",
          status == 201 and c12["batch"]["occupied_until"] == 28, str(c12))

    status, state_b = request("GET", f"/api/plans/{pid_b}")
    check("B 三盘全部进炉", state_b["remaining_count"] == 0 and len(state_b["batches"]) == 2, str(state_b))

    print(f"\n冒烟结果：{PASS} 通过 / {FAIL} 失败")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
