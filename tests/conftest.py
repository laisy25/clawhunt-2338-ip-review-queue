"""集成测试夹具：真实 PostgreSQL 16（Alembic 迁移建表）+ TestClient。

连接串由 TEST_PG_DSN 提供；未设置时各测试模块整体 skip（workflow 里由 PG 服务注入）。
本仓库 evidence/tests.txt 是 PostgreSQL 16.9 上的实跑结果。
"""

from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.api import create_app, get_settings  # noqa: E402
from app.config import Settings  # noqa: E402
from tests.support import DSN, TEST_HMAC_SECRET, TEST_KEY_ID  # noqa: E402

TABLES = "review_callback_events, review_tasks, ip_artifacts, ip_projects"


@pytest.fixture(scope="session")
def engine():
    assert DSN, "TEST_PG_DSN 未设置"
    eng = create_engine(DSN, future=True)
    with eng.begin() as conn:
        conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", DSN.replace("%", "%%"))
    os.environ["IP_DATABASE_URL"] = DSN
    command.upgrade(cfg, "head")
    yield eng
    eng.dispose()


@pytest.fixture(autouse=True)
def clean_db(engine):
    """每个用例前清空业务表；autouse 保证在其他夹具（建项目）之前执行。"""
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {TABLES} CASCADE"))
    yield


@pytest.fixture()
def session(engine) -> Session:
    maker = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    sess = maker()
    try:
        yield sess
    finally:
        sess.close()


@pytest.fixture()
def settings() -> Settings:
    return Settings(
        database_url=DSN,
        hmac_secret=TEST_HMAC_SECRET,
        hmac_key_id=TEST_KEY_ID,
        callback_skew_seconds=300,
        review_level="L1",
        queue_mode="db_stub",
    )


@pytest.fixture()
def client(settings) -> TestClient:
    app = create_app(settings)
    app.dependency_overrides[get_settings] = lambda: settings
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def tenant() -> dict[str, str]:
    return {"X-Org-Id": str(uuid.uuid4()), "X-Site-Id": str(uuid.uuid4())}


@pytest.fixture()
def project(client, tenant) -> dict:
    resp = client.post(
        "/api/ip/projects",
        headers=tenant,
        json={"title": "虚构项目 · 产业社区访谈", "guest_name": "虚构嘉宾 A", "prompt_version": "ip-v1"},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()
