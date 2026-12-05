"""AC1：一次完整流水线为 4 类产出各创建 1 条 L1 复核条目（复核队列用桩）。"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.models import ARTIFACT_KINDS, IpArtifact, ReviewTask
from app.reviewqueue.base import QueueUnavailable
from tests.support import items_by_kind, push_review, requires_pg

pytestmark = requires_pg


def test_push_review_creates_four_l1_items(client, tenant, project, session):
    result = push_review(client, tenant, project)

    assert result["level"] == "L1"
    assert result["created"] == 4
    assert result["reused"] == 0
    assert result["skipped"] == 0

    by_kind = items_by_kind(result)
    assert set(by_kind) == set(ARTIFACT_KINDS), "4 类产出物必须各 1 条"
    assert all(item["created"] for item in by_kind.values())
    assert all(item["level"] == "L1" for item in by_kind.values())

    tasks = session.execute(select(ReviewTask)).scalars().all()
    assert len(tasks) == 4
    assert {task.level for task in tasks} == {"L1"}
    assert {task.status for task in tasks} == {"pending"}

    for task in tasks:
        payload = task.payload
        assert payload["project_id"] == project["project_id"]
        assert payload["artifact_kind"] in ARTIFACT_KINDS
        assert payload["version"] == 1
        assert isinstance(payload["sensitive_flag_count"], int)
        assert payload["prompt_version"] == "ip-v1"
        assert payload["artifact_id"] == str(task.artifact_id)

    artifacts = session.execute(select(IpArtifact)).scalars().all()
    assert len(artifacts) == 4
    task_ids = {task.id for task in tasks}
    for artifact in artifacts:
        assert artifact.review_status == "in_review"
        assert artifact.review_item_id in task_ids
        assert artifact.prompt_version == "ip-v1"

    # 每类产出恰好一条：kind → 复核条目 id 唯一
    assert len({str(a.review_item_id) for a in artifacts}) == 4
    assert {a.kind for a in artifacts} == set(ARTIFACT_KINDS)


def test_push_review_twice_does_not_duplicate_review_items(client, tenant, project, session):
    first = push_review(client, tenant, project)
    second = push_review(client, tenant, project)

    assert first["created"] == 4
    assert second["created"] == 0
    assert second["reused"] == 4
    assert second["skipped"] == 0

    first_ids = {item["kind"]: item["review_item_id"] for item in first["items"]}
    second_ids = {item["kind"]: item["review_item_id"] for item in second["items"]}
    assert first_ids == second_ids, "重跑流水线必须复用已有复核条目"

    tasks = session.execute(select(ReviewTask)).scalars().all()
    assert len(tasks) == 4


def test_push_review_is_atomic_when_queue_fails(client, tenant, project, session, monkeypatch):
    """队列中途失败：整体回滚，产出物留在 draft，不产生孤儿复核条目。"""

    import app.api as api_module

    class FlakyQueue:
        def __init__(self) -> None:
            self.calls = 0

        def create_review_item(self, session_, draft):
            self.calls += 1
            if self.calls == 3:
                raise QueueUnavailable("模拟队列 503")
            from app.reviewqueue.db_stub import DbStubQueue

            return DbStubQueue().create_review_item(session_, draft)

    monkeypatch.setattr(api_module, "build_queue", lambda _settings: FlakyQueue())

    resp = client.post(
        f"/api/ip/projects/{project['project_id']}/pipeline/push-review", headers=tenant
    )
    assert resp.status_code == 503, resp.text
    assert resp.json()["code"] == "queue_unavailable"

    assert session.execute(select(ReviewTask)).scalars().all() == []
    assert session.execute(select(IpArtifact)).scalars().all() == [], "回滚后不应留下半成品产出物"


def test_push_review_rejects_unknown_project(client, tenant):
    import uuid

    resp = client.post(f"/api/ip/projects/{uuid.uuid4()}/pipeline/push-review", headers=tenant)
    assert resp.status_code == 404
    assert resp.json()["code"] == "project_not_found"
