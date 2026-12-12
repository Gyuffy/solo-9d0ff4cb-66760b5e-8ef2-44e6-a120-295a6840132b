"""``GET /api/plans/{id}/schedule`` 提速后的并发与状态一致性回归。

覆盖交班场景：
* 同一份 5 炉位 / 10 盘基准计划，四个线程同时首查，四份结果一致且快速；
* 预览缓存按计划状态指纹失效：确认一组合法盘后，新查询只排余盘，
  下一炉不早于实际占用截止分钟；
* 缓存单飞：同一键的并发工厂只执行一次。
"""

from __future__ import annotations

import threading
import time

from app.preview_cache import PreviewCache

SHIFT_PAYLOAD = {
    "name": "交班四工位同看排炉表-回归",
    "capacity": 5,
    "trays": [
        {"tray_no": i + 1, "earliest_minute": i, "latest_minute": 60, "duration_minute": 5}
        for i in range(10)  # earliest 依次 0..9
    ],
}

EXPECTED_SCHEDULE = [
    ([1, 2, 3, 4, 5], 4, 9),
    ([6, 7, 8, 9, 10], 9, 14),
]


def _schedule_triples(body: dict):
    return [
        (item["tray_nos"], item["entry_minute"], item["occupied_until"])
        for item in body["schedule"]
    ]


def test_four_concurrent_first_queries_all_return_optimal_schedule(client):
    created = client.post("/api/plans", json=SHIFT_PAYLOAD)
    assert created.status_code == 201, created.text
    pid = created.json()["id"]

    results: list[dict | None] = [None] * 4
    statuses: list[int | None] = [None] * 4
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        try:
            resp = client.get(f"/api/plans/{pid}/schedule")
            statuses[index] = resp.status_code
            results[index] = resp.json()
        except BaseException as exc:  # noqa: BLE001 - 汇总到主线程断言
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    started = time.perf_counter()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    elapsed = time.perf_counter() - started

    assert not errors, errors
    assert all(status == 200 for status in statuses), statuses
    for body in results:
        assert body is not None and body["feasible"] is True
        assert _schedule_triples(body) == EXPECTED_SCHEDULE
    # 旧实现在 GIL 下四份串行化约 24s；新实现应在秒级以内（宽松上界防回归）。
    assert elapsed < 5.0, f"四人并发首查耗时 {elapsed:.3f}s"


def test_schedule_after_confirmation_only_schedules_remaining(client):
    created = client.post("/api/plans", json=SHIFT_PAYLOAD)
    pid = created.json()["id"]

    before = client.get(f"/api/plans/{pid}/schedule")
    assert before.status_code == 200
    assert _schedule_triples(before.json()) == EXPECTED_SCHEDULE

    # 师傅在查表期间/之后确认一组合法盘 [1..5] @4（与预览首炉一致）。
    confirm = client.post(
        f"/api/plans/{pid}/confirm",
        json={"tray_nos": [1, 2, 3, 4, 5], "actual_entry_minute": 4},
    )
    assert confirm.status_code == 201, confirm.text
    assert confirm.json()["batch"]["occupied_until"] == 9

    # 确认成功后才发出的查询：缓存键随状态变化，只排余盘 6..10，
    # 且下一炉进炉分钟 >= 实际占用截止 9。
    after = client.get(f"/api/plans/{pid}/schedule")
    assert after.status_code == 200
    body = after.json()
    assert body["feasible"] is True
    assert body["oven_free_at"] == 9
    triples = _schedule_triples(body)
    assert triples == [([6, 7, 8, 9, 10], 9, 14)]
    assert all(entry >= 9 for _nos, entry, _until in triples)

    # 计划详情与之一致：5 盘 loaded、5 盘 pending、1 个已确认炉次。
    state = client.get(f"/api/plans/{pid}").json()
    assert state["remaining_count"] == 5
    assert state["loaded_count"] == 5
    assert len(state["batches"]) == 1


def test_failed_confirmation_keeps_cached_full_schedule_valid(client):
    created = client.post("/api/plans", json=SHIFT_PAYLOAD)
    pid = created.json()["id"]
    first = client.get(f"/api/plans/{pid}/schedule").json()
    assert _schedule_triples(first) == EXPECTED_SCHEDULE

    # 非法确认：第 60 分钟才确认 [1..5]（各盘最晚恰为 60，即时窗口合法），
    # 但本炉占用至 65，余盘 [6..10] 最晚 60 再无可能进炉 -> 409
    # remaining_infeasible；记录不变，旧状态指纹的完整排程缓存仍正确。
    bad = client.post(
        f"/api/plans/{pid}/confirm",
        json={"tray_nos": [1, 2, 3, 4, 5], "actual_entry_minute": 60},
    )
    assert bad.status_code == 409
    assert bad.json()["detail"]["code"] == "remaining_infeasible"
    again = client.get(f"/api/plans/{pid}/schedule")
    assert again.status_code == 200
    assert _schedule_triples(again.json()) == EXPECTED_SCHEDULE
    state = client.get(f"/api/plans/{pid}").json()
    assert state["batches"] == [] and state["remaining_count"] == 10


def test_preview_cache_singleflight_runs_factory_once():
    cache = PreviewCache(max_entries=8)
    calls = 0
    call_lock = threading.Lock()
    barrier = threading.Barrier(8)

    def factory() -> str:
        nonlocal calls
        with call_lock:
            calls += 1
        time.sleep(0.05)  # 放大并发窗口，确保其余线程在工厂执行期间等待
        return "same-value"

    outcomes: list[str | None] = [None] * 8

    def worker(index: int) -> None:
        barrier.wait()
        outcomes[index] = cache.get_or_compute("key-1", factory)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert outcomes == ["same-value"] * 8
    assert calls == 1
    # 第二次直接命中缓存，不再调用工厂。
    assert cache.get_or_compute("key-1", factory) == "same-value"
    assert calls == 1

    cache.reset()
    assert cache.get_or_compute("key-1", factory) == "same-value"
    assert calls == 2
