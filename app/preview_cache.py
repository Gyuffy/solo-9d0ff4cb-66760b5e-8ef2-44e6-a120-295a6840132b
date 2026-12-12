"""排程预览的进程内共享缓存与同键单飞（single-flight）。

交班场景下四个工位会同时首查**同一份计划、同一完整炉况**的
``GET /api/plans/{id}/schedule``。调度内核虽然已是毫秒级，这里仍把
“同一状态指纹”的并发计算合并为一次：首个请求计算并写入，其余并发请求
在同一把键锁上等待后直接复用结果。

一致性约定（与题目要求一致）：

* 缓存键由计划的**完整调度状态指纹**构成（烤箱空闲时刻 + 每盘 id/状态/
  窗口/时长）。确认成功会把对应盘置为 ``loaded`` 并推高占用截止，指纹
  必然变化，因此确认后才发出的查询只会命中“余盘 + 新占用截止”的新键，
  绝不会拿到确认前的完整排程；
* 与确认重叠的查询读取的是各自请求开始时的数据库快照，命中确认前或确认后
  的键都合法（题目明确允许）；
* 确认失败不产生任何状态变化，旧键继续有效。

本缓存是单进程内优化，与 Dockerfile 单 uvicorn worker、:data:`service.CONFIRM_LOCK`
的部署形态一致；测试每次切换临时数据库时由
:func:`app.db.configure_database` 调用 :func:`reset_preview_cache` 清空。
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from typing import Any, Callable, Hashable, TypeVar

T = TypeVar("T")

_MISSING: Any = object()


class PreviewCache:
    """有界 LRU 的键值缓存；同一键的并发 ``get_or_compute`` 只执行一次工厂。"""

    def __init__(self, max_entries: int = 512) -> None:
        self._values: "OrderedDict[Hashable, Any]" = OrderedDict()
        self._locks: dict[Hashable, threading.Lock] = {}
        self._guard = threading.Lock()
        self._max_entries = max(1, max_entries)

    def reset(self) -> None:
        """清空全部缓存与键锁（数据库重新配置/测试隔离时使用）。"""
        with self._guard:
            self._values.clear()
            self._locks.clear()

    def get_or_compute(self, key: Hashable, factory: Callable[[], T]) -> T:
        cached = self._values.get(key, _MISSING)
        if cached is not _MISSING:
            return cached  # type: ignore[return-value]

        with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._locks[key] = lock

        with lock:
            cached = self._values.get(key, _MISSING)
            if cached is not _MISSING:
                return cached  # type: ignore[return-value]

            value = factory()
            self._values[key] = value
            self._values.move_to_end(key)
            while len(self._values) > self._max_entries:
                self._values.popitem(last=False)
            return value


# 进程级单例：service 层与 db 重置钩子共用。
preview_cache = PreviewCache()


def reset_preview_cache() -> None:
    """供 ``app.db.configure_database`` 在切换数据库时调用。"""
    preview_cache.reset()
