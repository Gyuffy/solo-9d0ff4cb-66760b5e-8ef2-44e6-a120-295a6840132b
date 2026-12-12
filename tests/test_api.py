"""API 端到端测试：/docs 资源、录入校验、两类自测场景与确认失败原子性。"""

from __future__ import annotations

import pytest

SCENARIO_A = {
    "name": "A 先烤长盘会耽误余盘",
    "capacity": 2,
    "trays": [
        {"tray_no": 1, "earliest_minute": 0, "latest_minute": 10, "duration_minute": 10},
        {"tray_no": 2, "earliest_minute": 0, "latest_minute": 10, "duration_minute": 10},
        {"tray_no": 3, "earliest_minute": 0, "latest_minute": 3, "duration_minute": 5},
        {"tray_no": 4, "earliest_minute": 0, "latest_minute": 3, "duration_minute": 5},
    ],
}

SCENARIO_B = {
    "name": "B 眼下无组合，最早第10分钟",
    "capacity": 2,
    "trays": [
        {"tray_no": 1, "earliest_minute": 0, "latest_minute": 30, "duration_minute": 13},
        {"tray_no": 2, "earliest_minute": 0, "latest_minute": 30, "duration_minute": 13},
        {"tray_no": 3, "earliest_minute": 10, "latest_minute": 12, "duration_minute": 5},
    ],
}


def create_plan(client, payload):
    r = client.post("/api/plans", json=payload)
    assert r.status_code == 201, r.text
    return r.json()


def test_health_docs_and_root_redirect(client):
    r = client.get("/api/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"

    r = client.get("/docs")
    assert r.status_code == 200 and "swagger" in r.text.lower()

    r = client.get("/", follow_redirects=False)
    assert r.status_code in (302, 307) and r.headers["location"] == "/docs"

    r = client.get("/openapi.json")
    assert r.status_code == 200 and "/api/plans/{plan_id}/confirm" in r.json()["paths"]


def test_create_plan_validation(client):
    bad_window = {
        "capacity": 2,
        "trays": [{"earliest_minute": 9, "latest_minute": 3, "duration_minute": 5}],
    }
    assert client.post("/api/plans", json=bad_window).status_code == 422

    too_many = {
        "capacity": 2,
        "trays": [
            {"tray_no": i, "earliest_minute": 0, "latest_minute": 10, "duration_minute": 5}
            for i in range(1, 12)
        ],
    }
    assert client.post("/api/plans", json=too_many).status_code == 422

    assert client.post("/api/plans", json={"capacity": 0, "trays": SCENARIO_A["trays"]}).status_code == 422
    assert client.post("/api/plans", json={"capacity": 2, "trays": []}).status_code == 422

    dup_no = {
        "capacity": 2,
        "trays": [
            {"tray_no": 1, "earliest_minute": 0, "latest_minute": 10, "duration_minute": 5},
            {"tray_no": 1, "earliest_minute": 0, "latest_minute": 10, "duration_minute": 5},
        ],
    }
    assert client.post("/api/plans", json=dup_no).status_code == 422

    # 省略盘号时自动编号且不与显式盘号冲突
    auto = create_plan(
        client,
        {
            "capacity": 2,
            "trays": [
                {"tray_no": 5, "earliest_minute": 0, "latest_minute": 10, "duration_minute": 5},
                {"earliest_minute": 0, "latest_minute": 10, "duration_minute": 5},
            ],
        },
    )
    nos = sorted(t["tray_no"] for t in auto["trays"])
    assert nos == [1, 5]


def test_plan_not_found(client):
    assert client.get("/api/plans/999").status_code == 404
    r = client.post("/api/plans/999/suggest", json={"minute": 0})
    assert r.status_code == 404
    r = client.post("/api/plans/999/confirm", json={"tray_nos": [1], "actual_entry_minute": 0})
    assert r.status_code == 404


def test_scenario_a_delay_trap_and_late_confirmation(client):
    plan = create_plan(client, SCENARIO_A)
    pid = plan["id"]

    # 第 0 分钟试查：唯一安全组合是短窗盘 3+4；长盘 1+2 被排除
    r = client.get(f"/api/plans/{pid}/suggest?minute=0")
    assert r.status_code == 200, r.text
    sug = r.json()
    assert sug["combination_count"] == 1
    assert sug["combinations"][0]["tray_nos"] == [3, 4]
    assert sug["combinations"][0]["occupied_until"] == 5
    assert sug["earliest_start_minute"] == 0

    # POST 体形式同样可用
    r = client.post(f"/api/plans/{pid}/suggest", json={"minute": 0})
    assert r.status_code == 200 and r.json()["combination_count"] == 1

    # 自测点 1：确认“先烤长盘 1+2”会耽误余盘 -> 409，且给出安全替代
    r = client.post(
        f"/api/plans/{pid}/confirm",
        json={"tray_nos": [1, 2], "actual_entry_minute": 0},
    )
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["code"] == "remaining_infeasible"
    alt_nos = [c["tray_nos"] for c in detail["safe_alternatives_at_actual_minute"]]
    assert alt_nos == [[3, 4]]

    # 失败后原记录照旧：无炉次、四盘仍候选
    state = client.get(f"/api/plans/{pid}").json()
    assert state["batches"] == []
    assert state["remaining_count"] == 4
    assert all(t["status"] == "pending" for t in state["trays"])
    assert state["oven_free_at"] == 0

    # 自测点 2：迟来的确认（建议在第 0 分钟，实际第 4 分钟，晚于最晚 3）-> 409
    r = client.post(
        f"/api/plans/{pid}/confirm",
        json={"tray_nos": [3, 4], "actual_entry_minute": 4},
    )
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "window_violation"
    state = client.get(f"/api/plans/{pid}").json()
    assert state["batches"] == [] and state["remaining_count"] == 4

    # 边界：第 3 分钟（= 最晚进炉）确认短盘 -> 成功，占用截止 8
    r = client.post(
        f"/api/plans/{pid}/confirm",
        json={"tray_nos": [3, 4], "actual_entry_minute": 3},
    )
    assert r.status_code == 201, r.text
    body = r.json()
    batch = body["batch"]
    assert batch["seq"] == 1
    assert batch["tray_nos"] == [3, 4]
    assert batch["entry_minute"] == 3
    assert batch["duration_minute"] == 5
    assert batch["occupied_until"] == 8

    state = client.get(f"/api/plans/{pid}").json()
    assert state["loaded_count"] == 2 and state["remaining_count"] == 2
    assert state["oven_free_at"] == 8
    loaded = {t["tray_no"]: t["status"] for t in state["trays"]}
    assert loaded[3] == "loaded" and loaded[4] == "loaded"
    assert loaded[1] == "pending" and loaded[2] == "pending"

    # 出炉前不得开下一炉：第 5 分钟确认长盘 -> 409 oven_busy
    r = client.post(
        f"/api/plans/{pid}/confirm",
        json={"tray_nos": [1, 2], "actual_entry_minute": 5},
    )
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "oven_busy"
    assert client.get(f"/api/plans/{pid}").json()["batches"][0]["seq"] == 1

    # 第 8 分钟（= 占用截止）试查：长盘 1+2 现在安全
    sug = client.get(f"/api/plans/{pid}/suggest?minute=8").json()
    assert sug["oven_busy"] is False
    assert [c["tray_nos"] for c in sug["combinations"]] == [[1, 2]]

    # 第 7 分钟查询时烤箱仍忙 -> 无组合
    sug_busy = client.get(f"/api/plans/{pid}/suggest?minute=7").json()
    assert sug_busy["oven_busy"] is True and sug_busy["combinations"] == []

    # 第 8 分钟确认长盘（用内部 tray_ids 选择器）-> 成功，全部进炉
    long_ids = [t["id"] for t in state["trays"] if t["tray_no"] in (1, 2)]
    r = client.post(
        f"/api/plans/{pid}/confirm",
        json={"tray_ids": long_ids, "actual_entry_minute": 8},
    )
    assert r.status_code == 201, r.text
    assert r.json()["batch"]["tray_nos"] == [1, 2]
    assert r.json()["batch"]["occupied_until"] == 18

    state = client.get(f"/api/plans/{pid}").json()
    assert state["remaining_count"] == 0 and state["loaded_count"] == 4
    assert len(state["batches"]) == 2

    # 已进炉的盘退出候选：重复确认 -> 409，记录仍为两炉
    r = client.post(
        f"/api/plans/{pid}/confirm",
        json={"tray_nos": [1], "actual_entry_minute": 9},
    )
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "tray_already_loaded"
    assert len(client.get(f"/api/plans/{pid}").json()["batches"]) == 2

    # 余盘为 0 时试查给出空列表与说明
    final_sug = client.get(f"/api/plans/{pid}/suggest?minute=20").json()
    assert final_sug["combinations"] == [] and final_sug["earliest_start_minute"] is None


def test_scenario_b_wait_for_tight_tray(client):
    plan = create_plan(client, SCENARIO_B)
    pid = plan["id"]

    sug = client.get(f"/api/plans/{pid}/suggest?minute=0").json()
    assert sug["combination_count"] == 0
    assert sug["feasible_from_minute"] is True
    assert sug["earliest_start_minute"] == 10
    assert sug["earliest_combination"]["tray_nos"] == [3]

    # 完整排程预览
    sched = client.get(f"/api/plans/{pid}/schedule").json()
    assert sched["feasible"] is True
    assert [(i["tray_nos"], i["entry_minute"], i["occupied_until"]) for i in sched["schedule"]] == [
        ([3], 10, 15),
        ([1, 2], 15, 28),
    ]

    # 第 0 分钟强行确认任何长盘都会被全局核对拒绝
    r = client.post(f"/api/plans/{pid}/confirm", json={"tray_nos": [1, 2], "actual_entry_minute": 0})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "remaining_infeasible"

    # 按建议第 10 分钟确认窄窗盘
    r = client.post(f"/api/plans/{pid}/confirm", json={"tray_nos": [3], "actual_entry_minute": 10})
    assert r.status_code == 201, r.text
    assert r.json()["batch"]["occupied_until"] == 15

    # 第 15 分钟确认长盘对
    r = client.post(f"/api/plans/{pid}/confirm", json={"tray_nos": [1, 2], "actual_entry_minute": 15})
    assert r.status_code == 201, r.text
    assert r.json()["batch"]["occupied_until"] == 28

    state = client.get(f"/api/plans/{pid}").json()
    assert state["remaining_count"] == 0


def test_impossible_plan_reports_no_solution(client):
    plan = create_plan(
        client,
        {
            "capacity": 1,
            "trays": [
                {"tray_no": 1, "earliest_minute": 0, "latest_minute": 4, "duration_minute": 10},
                {"tray_no": 2, "earliest_minute": 0, "latest_minute": 4, "duration_minute": 10},
            ],
        },
    )
    pid = plan["id"]
    sug = client.get(f"/api/plans/{pid}/suggest?minute=0").json()
    assert sug["combinations"] == []
    assert sug["earliest_start_minute"] is None
    assert sug["feasible_from_minute"] is False
    assert "无解" in sug["message"]

    sched = client.get(f"/api/plans/{pid}/schedule").json()
    assert sched["feasible"] is False and sched["schedule"] == []

    # 确认单盘也会被全局可行性拦下（第二盘无法安排）
    r = client.post(f"/api/plans/{pid}/confirm", json={"tray_nos": [1], "actual_entry_minute": 0})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "remaining_infeasible"
    assert client.get(f"/api/plans/{pid}").json()["batches"] == []


def test_group_constraint_failures_do_not_write(client):
    plan = create_plan(client, SCENARIO_A)
    pid = plan["id"]

    # 混合时长同炉
    r = client.post(
        f"/api/plans/{pid}/confirm",
        json={"tray_nos": [1, 3], "actual_entry_minute": 0},
    )
    assert r.status_code == 409 and r.json()["detail"]["code"] == "duration_mismatch"

    # 超炉位（容量 2，选 3 盘）
    r = client.post(
        f"/api/plans/{pid}/confirm",
        json={"tray_nos": [1, 2, 3], "actual_entry_minute": 0},
    )
    assert r.status_code == 409 and r.json()["detail"]["code"] == "capacity_exceeded"

    # 不存在的盘号
    r = client.post(
        f"/api/plans/{pid}/confirm",
        json={"tray_nos": [99], "actual_entry_minute": 0},
    )
    assert r.status_code == 409 and r.json()["detail"]["code"] == "unknown_tray_no"

    # 两个选择器指向不一致集合
    state = client.get(f"/api/plans/{pid}").json()
    id_of_1 = state["trays"][0]["id"]
    r = client.post(
        f"/api/plans/{pid}/confirm",
        json={"tray_nos": [1, 2], "tray_ids": [id_of_1], "actual_entry_minute": 0},
    )
    assert r.status_code == 409 and r.json()["detail"]["code"] == "tray_selector_mismatch"

    # 全部失败后仍无炉次
    assert client.get(f"/api/plans/{pid}").json()["batches"] == []


def test_demo_plan_endpoint(client):
    r = client.post("/api/demo-plan")
    assert r.status_code == 201
    plan = r.json()
    assert plan["capacity"] == 2 and len(plan["trays"]) == 4
    sug = client.get(f"/api/plans/{plan['id']}/suggest?minute=0").json()
    assert sug["combinations"][0]["tray_nos"] == [3, 4]


def test_list_plans(client):
    create_plan(client, SCENARIO_A)
    create_plan(client, SCENARIO_B)
    r = client.get("/api/plans")
    assert r.status_code == 200 and len(r.json()) == 2
