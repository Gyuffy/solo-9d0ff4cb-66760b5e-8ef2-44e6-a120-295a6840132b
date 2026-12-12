"""pytest 公共夹具：每个测试用独立临时 SQLite 数据库。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.db import configure_database, init_db
from app.main import app


@pytest.fixture()
def client(tmp_path):
    configure_database(f"sqlite:///{tmp_path / 'bakery_test.db'}")
    init_db()
    with TestClient(app) as test_client:
        yield test_client
