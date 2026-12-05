"""AC3：路由清单检查脚本确认模块内没有「不经复核即可对外发送产出」的接口。

同时验证导出接口的双重门禁（approved + 嘉宾已确认）。
"""

from __future__ import annotations

import uuid

import pytest
from fastapi import FastAPI
from sqlalchemy import select

from app.api import ROUTE_REGISTRY, create_app
from app.models import IpArtifact
from app.route_audit import audit_routes
from tests.support import callback_payload, new_delivery_id, post_callback, push_review, requires_pg

pytestmark = requires_pg


def _register_fake(app: FastAPI, path: str, method: str = "POST") -> None:
    @app.post(path, include_in_schema=False)
    def fake_publish_endpoint():  # pragma: no cover - 只用于负向用例
        return {"sent": True}


def test_real_app_has_no_publish_or_send_route():
    app = create_app()
    report = audit_routes(app, ROUTE_REGISTRY)
    assert report.violations == [], "\n".join(report.violations)
    paths = {f"{r.method} {r.path}" for r in report.routes}
    assert "POST /api/ip/review-callbacks" in paths  # 入站回调：只接收，不发送
    assert "POST /api/ip/artifacts/{artifact_id}/export" in paths
    export_route = report.by_path("/export")[0]
    assert export_route.gated, "导出接口必须带 approved+嘉宾确认 门禁标记"


@pytest.mark.parametrize(
    "bad_path",
    [
        "/api/ip/artifacts/{artifact_id}/publish",
        "/api/ip/projects/{project_id}/send-to-guest",
        "/api/ip/artifacts/{artifact_id}/dispatch-external",
    ],
)
def test_injected_publish_route_is_reported(bad_path: str):
    app = create_app()
    _register_fake(app, bad_path)
    report = audit_routes(app, ROUTE_REGISTRY)
    assert not report.ok
    joined = "\n".join(report.violations)
    assert "未登记路由" in joined
    assert "疑似对外发布/发送接口" in joined


def test_injected_route_with_registry_entry_still_blocked():
    """即使有人把发布接口登记进表，只要带 allow_forbidden=False 也必须被拦。"""
    app = create_app()
    _register_fake(app, "/api/ip/artifacts/{artifact_id}/publish")
    registry = dict(ROUTE_REGISTRY)
    registry[("POST", "/api/ip/artifacts/{artifact_id}/publish")] = {
        "intent": "（违规演示）直接把产出发给嘉宾",
    }
    report = audit_routes(app, registry)
    assert any("疑似对外发布/发送接口" in v for v in report.violations)


def test_export_requires_approved_and_guest_confirmation(client, tenant, project, session):
    push = push_review(client, tenant, project)
    item = next(i for i in push["items"] if i["kind"] == "chapter")
    artifact_id = item["artifact_id"]

    # 1) 还在复核中 → 403 not_approved
    early = client.post(f"/api/ip/artifacts/{artifact_id}/export", headers=tenant)
    assert early.status_code == 403
    assert early.json()["code"] == "not_approved"

    # 2) 复核通过但嘉宾未确认 → 403 guest_not_confirmed
    body = callback_payload(item["review_item_id"], tenant["X-Org-Id"], "approved", "章节内容可用")
    resp = post_callback(client, body, delivery_id=new_delivery_id())
    assert resp.status_code == 200, resp.text
    still_blocked = client.post(f"/api/ip/artifacts/{artifact_id}/export", headers=tenant)
    assert still_blocked.status_code == 403
    assert still_blocked.json()["code"] == "guest_not_confirmed"

    # 3) 嘉宾确认后才可导出发布稿
    confirm = client.post(f"/api/ip/artifacts/{artifact_id}/guest-confirm", headers=tenant)
    assert confirm.status_code == 200
    ok = client.post(f"/api/ip/artifacts/{artifact_id}/export", headers=tenant)
    assert ok.status_code == 200, ok.text
    payload = ok.json()
    assert payload["kind"] == "chapter"
    assert payload["sha256"] and len(payload["sha256"]) == 64
    assert "虚构项目" in payload["text"]
    assert "AI 辅助生成" in payload["text"]
    assert payload["already_exported"] is False

    # 重复导出同一内容幂等：不再刷新导出台账时间
    session.expire_all()
    first_exported_at = session.get(IpArtifact, __import__("uuid").UUID(artifact_id)).exported_at
    again = client.post(f"/api/ip/artifacts/{artifact_id}/export", headers=tenant)
    assert again.status_code == 200
    assert again.json()["already_exported"] is True
    assert again.json()["sha256"] == payload["sha256"]
    session.expire_all()
    assert session.get(IpArtifact, __import__("uuid").UUID(artifact_id)).exported_at == first_exported_at


def test_tenant_headers_required(client):
    resp = client.get("/api/ip/adoption-rates")
    assert resp.status_code == 400
