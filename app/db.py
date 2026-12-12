"""SQLite / SQLAlchemy 基础设施。

数据库地址由环境变量 ``BAKERY_DATABASE_URL`` 控制，默认使用项目目录下的
``data/bakery.db``；Docker Compose 中通过卷挂载到 ``/data/bakery.db``。
"""

from __future__ import annotations

import os
from typing import Optional

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .preview_cache import reset_preview_cache

DEFAULT_DATABASE_URL = "sqlite:///./data/bakery.db"


class Base(DeclarativeBase):
    """所有 ORM 模型的声明基类。"""


engine: Optional[Engine] = None
SessionLocal: Optional[sessionmaker[Session]] = None


def _prepare_sqlite_file(url: str) -> None:
    """确保 SQLite 文件的父目录存在（容器卷/本地 data 目录）。"""
    if not url.startswith("sqlite:///"):
        return
    path = url[len("sqlite:///"):]
    if path in ("", ":memory:") or path.startswith(":memory:"):
        return
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)


def configure_database(url: Optional[str] = None) -> Engine:
    """（重新）配置全局引擎与会话工厂。测试可传入临时 SQLite 路径。"""
    global engine, SessionLocal

    url = url or os.getenv("BAKERY_DATABASE_URL", DEFAULT_DATABASE_URL)

    # 数据库（可能是测试临时库）切换后，清空与计划状态绑定的排程预览缓存，
    # 避免跨库/跨用例的缓存键串用。
    reset_preview_cache()

    if url.startswith("sqlite"):
        _prepare_sqlite_file(url)
        engine = create_engine(
            url,
            connect_args={"check_same_thread": False, "timeout": 30},
            future=True,
        )

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_conn, _record):  # noqa: ANN001
            cursor = dbapi_conn.cursor()
            try:
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA busy_timeout=30000")
            finally:
                cursor.close()
    else:
        engine = create_engine(url, future=True)

    SessionLocal = sessionmaker(
        bind=engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
        future=True,
    )
    return engine


def init_db() -> None:
    """创建全部表（幂等）。"""
    if engine is None:
        configure_database()
    from . import models  # noqa: F401  确保模型已注册到 Base.metadata

    Base.metadata.create_all(engine)


def get_db():
    """FastAPI 依赖：提供一个请求级会话。"""
    if SessionLocal is None:
        configure_database()
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
