"""AC2：签名错误回调 401；重复回调不重复改状态。

另外覆盖：驳回意见保留、工作台重新生成、采纳率统计口径、跨组织隔离。
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from app.models import IpArtifact, ReviewCallbackEvent, ReviewTask
from tests.support import (
    TEST_HMAC_SECRET,
    callback_payload,
    items_by_kind,
    new_delivery_id,
    post_callback,
    push_review,
    requires_pg,
)

pytestmark = requires_pg


def _push(client, tenant, project) -> dict[str, dict]:
    return items_by_kind(push_review(client, tenant, project))


def _body(items: dict[str, dict], kind: str, org_id: str, decision: str, comment: str | None = None) -> dict:
    return callback_payload(items[kind]["review_item_id"], org_id, decision, comment)


def _artifact(session, kind: str) -> IpArtifact:
    return session.execute(select(IpArtifact).where(IpArtifact.kind == kind)).scalar_one()


def test_bad_signature_returns_401_and_changes_nothing(client, tenant, project, session):
    items = _push(client, tenant, project)
    body = _body(items, "chapter", tenant["X-Org-Id"], "approved")

    wrong_secret = post_callback(
        client, body, secret="wrong-secret-ffffffffffffffffffffffffffff", delivery_id=new_delivery_id()
    )
    assert wrong_secret.status_code == 401
    assert wrong_secret.json()["code"] == "invalid_signature"

    # 缺少签名头
    missing = client.post("/api/ip/review-callbacks", json=body)
    assert missing.status_code == 401

    # 超时窗（重放）
    stale = post_callback(
        client, body, delivery_id=new_delivery_id(), timestamp=1  # 1970 年，必然超出 300s 窗口
    )
    assert stale.status_code == 401

    # 未知密钥编号
    unknown_kid = post_callback(
        client, body, delivery_id=new_delivery_id(), key_id="rotated-key-9"
    )
    assert unknown_kid.status_code == 401

    # 状态完全没动：仍是 in_review、无回调流水
    artifact = _artifact(session, "chapter")
    assert artifact.review_status == "in_review"
    assert session.execute(select(ReviewCallbackEvent)).scalars().all() == []


def test_approved_callback_writes_back_status(client, tenant, project, session):
    items = _push(client, tenant, project)
    body = _body(items, "golden_quotes", tenant["X-Org-Id"], "approved", "金句可用，注意去掉嘉宾单位名")
    resp = post_callback(
        client, body, secret=TEST_HMAC_SECRET, delivery_id=new_delivery_id()
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] == "applied"
    assert data["review_status"] == "approved"
    assert data["review_item_status"] == "approved"

    artifact = _artifact(session, "golden_quotes")
    assert artifact.review_status == "approved"
    assert artifact.review_comment == "金句可用，注意去掉嘉宾单位名"
    assert artifact.reviewed_at is not None

    task = session.get(ReviewTask, uuid.UUID(items["golden_quotes"]["review_item_id"]))
    assert task.status == "approved"
    assert task.closed_at is not None

    event = session.execute(select(ReviewCallbackEvent)).scalar_one()
    assert event.outcome == "applied"
    assert event.decision == "approved"

    # 采纳率：1/4 已通过
    rates = client.get("/api/ip/adoption-rates", headers=tenant)
    assert rates.status_code == 200
    data = rates.json()
    assert data["overall"] == {"total": 4, "approved": 1, "adoption_rate": 0.25}
    quote_row = next(row for row in data["kinds"] if row["kind"] == "golden_quotes")
    assert quote_row["total"] == 1 and quote_row["approved"] == 1 and quote_row["adoption_rate"] == 1.0


def test_duplicate_callback_does_not_change_state_twice(client, tenant, project, session):
    items = _push(client, tenant, project)
    org = tenant["X-Org-Id"]
    delivery = new_delivery_id()
    body = _body(items, "episode_intro", org, "rejected", "开场 15 秒内没点到嘉宾身份，请重写")

    first = post_callback(client, body, delivery_id=delivery)
    assert first.status_code == 200
    assert first.json()["status"] == "applied"

    artifact = _artifact(session, "episode_intro")
    reviewed_at = artifact.reviewed_at
    comment = artifact.review_comment
    assert artifact.review_status == "rejected"
    assert comment == "开场 15 秒内没点到嘉宾身份，请重写"

    # 同一 delivery 重投：不重复修改状态
    second = post_callback(client, body, delivery_id=delivery)
    assert second.status_code == 200
    assert second.json()["status"] == "duplicate"

    session.expire_all()
    artifact = _artifact(session, "episode_intro")
    assert artifact.review_status == "rejected"
    assert artifact.review_comment == comment
    assert artifact.reviewed_at == reviewed_at, "重复回调不能刷新 reviewed_at"

    # 只留一条回调流水
    events = session.execute(select(ReviewCallbackEvent)).scalars().all()
    assert len(events) == 1

    # 已裁决后再来一条「approved」（不同 delivery）：按重复处理，不翻案
    override = _body(items, "episode_intro", org, "approved", "改成通过")
    third = post_callback(client, override, delivery_id=new_delivery_id())
    assert third.status_code == 200
    assert third.json()["status"] == "duplicate"
    session.expire_all()
    artifact = _artifact(session, "episode_intro")
    assert artifact.review_status == "rejected"
    assert artifact.review_comment == comment


def test_rejected_artifact_can_be_regenerated_and_repushed(client, tenant, project, session):
    items = _push(client, tenant, project)
    org = tenant["X-Org-Id"]
    body = _body(items, "cut_script", org, "rejected", "切片起点切在句中，需吸附到句子边界")
    resp = post_callback(client, body, delivery_id=new_delivery_id())
    assert resp.status_code == 200

    artifact = _artifact(session, "cut_script")
    assert artifact.review_status == "rejected"
    assert artifact.review_comment == "切片起点切在句中，需吸附到句子边界"

    regen = client.post(
        f"/api/ip/artifacts/{artifact.id}/regenerate?prompt_version=ip-v2", headers=tenant
    )
    assert regen.status_code == 200, regen.text
    new = regen.json()
    assert new["version"] == 2
    assert new["review_status"] == "draft"
    assert new["prompt_version"] == "ip-v2"
    assert new["previous_comment"] == "切片起点切在句中，需吸附到句子边界"

    # 再跑 push_review：只给重新生成的 v2 建新条目，其余 3 类（仍在复核中）复用原条目
    result = push_review(client, tenant, project)
    assert result["created"] == 1
    assert result["reused"] == 3
    assert result["skipped"] == 0
    created_kind = [item["kind"] for item in result["items"] if item["created"]]
    assert created_kind == ["cut_script"]

    session.expire_all()
    latest = session.execute(
        select(IpArtifact)
        .where(IpArtifact.kind == "cut_script")
        .order_by(IpArtifact.version.desc())
    ).scalars().first()
    assert latest.version == 2
    assert latest.review_status == "in_review"
    assert latest.prompt_version == "ip-v2"


def test_callback_without_delivery_header_uses_body_digest_idempotency(client, tenant, project, session):
    """平台未带 X-IP-Delivery 时退化为报文 sha256 幂等键：同一报文重投只结算一次。

    sha256 碰撞概率可忽略；正文任何改动都会换一个幂等键，但条目已结算，
    后续投递一律按 duplicate 处理，不会二次结算（见上一个用例）。
    """
    items = _push(client, tenant, project)
    body = _body(items, "cut_script", tenant["X-Org-Id"], "approved", "切片可用")
    first = post_callback(client, body)          # 不带 delivery_id
    assert first.status_code == 200
    assert first.json()["status"] == "applied"
    second = post_callback(client, body)         # 同一报文重投
    assert second.status_code == 200
    assert second.json()["status"] == "duplicate"
    assert second.json()["delivery_id"] == first.json()["delivery_id"]

    events = session.execute(select(ReviewCallbackEvent)).scalars().all()
    assert len(events) == 1
    session.expire_all()
    assert _artifact(session, "cut_script").review_status == "approved"


def test_previous_key_accepted_during_rotation_grace(client, tenant, project, settings):
    """密钥轮换宽限期：旧 kid 仍可验通，但 kid 与密钥必须成对匹配。"""
    from fastapi.testclient import TestClient

    from app.api import create_app, get_settings
    from app.config import Settings

    old_secret = "old-secret-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    new_secret = "new-secret-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    rotated = Settings(
        database_url=settings.database_url,
        hmac_secret=new_secret,
        hmac_key_id="v2",
        hmac_secret_previous=old_secret,
        hmac_key_id_previous="v1",
        callback_skew_seconds=300,
        review_level="L1",
        queue_mode="db_stub",
    )
    items = _push(client, tenant, project)
    body = _body(items, "chapter", tenant["X-Org-Id"], "approved", "轮换期内旧密钥签的回调")

    app = create_app(rotated)
    app.dependency_overrides[get_settings] = lambda: rotated
    with TestClient(app) as rotated_client:
        old_ok = post_callback(
            rotated_client, body, secret=old_secret, key_id="v1", delivery_id=new_delivery_id()
        )
        assert old_ok.status_code == 200, old_ok.text
        assert old_ok.json()["status"] == "applied"

        # 用新密钥却声称是旧 kid：kid 与密钥不配对，拒绝
        crossed = post_callback(
            rotated_client,
            _body(items, "episode_intro", tenant["X-Org-Id"], "approved", "跨 key 混用"),
            secret=new_secret,
            key_id="v1",
            delivery_id=new_delivery_id(),
        )
        assert crossed.status_code == 401
        assert crossed.json()["code"] == "invalid_signature"

        new_ok = post_callback(
            rotated_client,
            _body(items, "episode_intro", tenant["X-Org-Id"], "approved", "新密钥"),
            secret=new_secret,
            key_id="v2",
            delivery_id=new_delivery_id(),
        )
        assert new_ok.status_code == 200, new_ok.text


def test_settled_artifacts_are_not_repushed(client, tenant, project, session):
    """已裁决的产出不会被流水线二次推送；只有重新生成的新版本才回到队列。"""
    items = _push(client, tenant, project)
    org = tenant["X-Org-Id"]
    for kind, decision, comment in (
        ("chapter", "approved", "可用"),
        ("golden_quotes", "rejected", "引用未授权，请重写"),
    ):
        resp = post_callback(
            client, _body(items, kind, org, decision, comment), delivery_id=new_delivery_id()
        )
        assert resp.status_code == 200, resp.text

    again = push_review(client, tenant, project)
    assert again["created"] == 0
    assert again["reused"] == 2
    assert again["skipped"] == 2
    assert len(session.execute(select(ReviewTask)).scalars().all()) == 4
    session.expire_all()
    assert _artifact(session, "golden_quotes").review_status == "rejected"
    assert _artifact(session, "chapter").review_status == "approved"


def test_rejected_callback_requires_comment(client, tenant, project):
    items = _push(client, tenant, project)
    body = _body(items, "chapter", tenant["X-Org-Id"], "rejected")
    resp = post_callback(client, body, delivery_id=new_delivery_id())
    assert resp.status_code == 422
    assert resp.json()["code"] == "invalid_payload"


def test_callback_for_other_org_is_404(client, tenant, project):
    items = _push(client, tenant, project)
    body = _body(items, "chapter", str(uuid.uuid4()), "approved")
    resp = post_callback(client, body, delivery_id=new_delivery_id())
    assert resp.status_code == 404
    assert resp.json()["code"] == "review_item_not_found"


def test_adoption_rate_mixed_decisions(client, tenant, project, session):
    items = _push(client, tenant, project)
    org = tenant["X-Org-Id"]
    plan = {
        "chapter": ("approved", "可用"),
        "episode_intro": ("approved", "改写后可用"),
        "golden_quotes": ("rejected", "涉及未授权引用，请重写"),
    }
    for kind, (decision, comment) in plan.items():
        resp = post_callback(
            client, _body(items, kind, org, decision, comment), delivery_id=new_delivery_id()
        )
        assert resp.status_code == 200, resp.text

    data = client.get("/api/ip/adoption-rates", headers=tenant).json()
    assert data["overall"]["total"] == 4
    assert data["overall"]["approved"] == 2
    assert data["overall"]["adoption_rate"] == 0.5
    rows = {row["kind"]: row for row in data["kinds"]}
    assert rows["chapter"]["adoption_rate"] == 1.0
    assert rows["episode_intro"]["adoption_rate"] == 1.0
    assert rows["golden_quotes"]["adoption_rate"] == 0.0
    assert rows["cut_script"]["total"] == 1 and rows["cut_script"]["approved"] == 0
    assert rows["cut_script"]["adoption_rate"] == 0.0
    assert len(rows) == 4
