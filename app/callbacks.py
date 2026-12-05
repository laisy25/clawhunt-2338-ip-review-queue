"""复核结果回调：校验 HMAC 签名、幂等去重、回写 review_status。

状态机
    draft --push_review--> in_review --approved--> approved
                                   \\--rejected--> rejected（保留复核意见）
被驳回的产出只能通过 regenerate 生成新版本回到 draft，不会原地改回 draft。

幂等
    以 (org_id, review_item_id, delivery_id) 唯一；delivery_id 取 ``X-IP-Delivery``，
    缺失时退化为请求体 sha256（平台重投同一报文同样只生效一次）。
    结算前对 review_tasks 行加 ``FOR UPDATE``：并发重复回调串行化，
    唯一约束作为第二道保险。已结算的条目再收到回调只记流水、不改状态，返回 duplicate。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .config import Settings
from .models import IpArtifact, ReviewCallbackEvent, ReviewTask
from .signature import SignatureError, verify


class CallbackError(Exception):
    """回调被拒绝；带 HTTP 状态码与机器可读 code。"""

    status_code = 400
    code = "invalid_request"

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class InvalidSignature(CallbackError):
    status_code = 401
    code = "invalid_signature"


class InvalidPayload(CallbackError):
    status_code = 422
    code = "invalid_payload"


class ReviewItemNotFound(CallbackError):
    status_code = 404
    code = "review_item_not_found"


@dataclass(frozen=True)
class CallbackResult:
    status: str                 # applied | duplicate
    artifact_id: uuid.UUID | None
    review_status: str | None
    review_item_status: str
    delivery_id: str
    decision: str


@dataclass(frozen=True)
class CallbackPayload:
    review_item_id: uuid.UUID
    org_id: uuid.UUID
    decision: str
    comment: str | None


def _parse_payload(raw_body: bytes) -> CallbackPayload:
    try:
        data = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InvalidPayload("请求体不是合法 JSON") from exc
    if not isinstance(data, dict):
        raise InvalidPayload("请求体必须是 JSON 对象")
    try:
        review_item_id = uuid.UUID(str(data["review_item_id"]))
        org_id = uuid.UUID(str(data["org_id"]))
    except (KeyError, ValueError) as exc:
        raise InvalidPayload("review_item_id / org_id 必须是 UUID") from exc
    decision = str(data.get("decision", "")).strip().lower()
    if decision not in {"approved", "rejected"}:
        raise InvalidPayload("decision 只能是 approved 或 rejected")
    comment = data.get("comment")
    if comment is not None and not isinstance(comment, str):
        raise InvalidPayload("comment 必须是字符串")
    if comment is not None and len(comment) > 4000:
        raise InvalidPayload("comment 超长（>4000 字符）")
    if decision == "rejected" and not (comment or "").strip():
        # 驳回必须带意见，否则工作台无法据此重新生成。
        raise InvalidPayload("驳回必须填写复核意见")
    return CallbackPayload(
        review_item_id=review_item_id,
        org_id=org_id,
        decision=decision,
        comment=(comment or "").strip() or None,
    )


def _delivery_id(signature_header: str | None, raw_body: bytes) -> str:
    """X-IP-Delivery 优先；缺失时用报文摘要，保证同一报文重复投递仍幂等。"""
    return hashlib.sha256(raw_body).hexdigest()


def handle_callback(
    session: Session,
    *,
    raw_body: bytes,
    signature_header: str | None,
    settings: Settings,
    delivery_id_header: str | None = None,
    now: int | None = None,
) -> CallbackResult:
    try:
        verified = verify(
            raw_body,
            signature_header,
            secret=settings.hmac_secret,
            expected_key_id=settings.hmac_key_id,
            skew_seconds=settings.callback_skew_seconds,
            now=now,
        )
    except SignatureError as exc:
        raise InvalidSignature(str(exc)) from exc

    payload = _parse_payload(raw_body)
    delivery_id = (delivery_id_header or "").strip() or _delivery_id(signature_header, raw_body)
    if len(delivery_id) > 120:
        raise InvalidPayload("X-IP-Delivery 过长（>120 字符）")

    task = session.execute(
        select(ReviewTask)
        .where(
            ReviewTask.id == payload.review_item_id,
            ReviewTask.org_id == payload.org_id,
            ReviewTask.deleted_at.is_(None),
        )
        .with_for_update()
    ).scalar_one_or_none()
    if task is None:
        raise ReviewItemNotFound("复核条目不存在或不属于该组织")

    seen = session.execute(
        select(ReviewCallbackEvent.id).where(
            ReviewCallbackEvent.org_id == payload.org_id,
            ReviewCallbackEvent.review_item_id == payload.review_item_id,
            ReviewCallbackEvent.delivery_id == delivery_id,
        )
    ).first()
    if seen is not None:
        return CallbackResult(
            status="duplicate",
            artifact_id=task.artifact_id,
            review_status=_artifact_status(session, task.artifact_id),
            review_item_status=task.status,
            delivery_id=delivery_id,
            decision=payload.decision,
        )

    artifact = (
        session.get(IpArtifact, task.artifact_id)
        if task.artifact_id is not None
        else None
    )
    already_settled = task.status != "pending" or (
        artifact is not None and artifact.review_status not in ("in_review",)
    )
    outcome = "duplicate" if already_settled else "applied"
    settled_task_status = task.status
    settled_artifact_status = artifact.review_status if artifact is not None else None
    settled_artifact_id = task.artifact_id

    event = ReviewCallbackEvent(
        org_id=payload.org_id,
        site_id=task.site_id,
        review_item_id=payload.review_item_id,
        artifact_id=task.artifact_id,
        delivery_id=delivery_id,
        decision=payload.decision,
        signature_ts=verified.timestamp,
        key_id=verified.key_id,
        body_sha256=verified.body_sha256(raw_body),
        outcome=outcome,
        comment=payload.comment,
        created_by="platform.review-callback",
    )
    try:
        # 保存点隔离：并发重复投递撞唯一约束时只回滚这一条 INSERT，
        # 不拖垮外层事务里已建的复核条目/产出物更新。
        with session.begin_nested():
            session.add(event)
    except IntegrityError:
        return CallbackResult(
            status="duplicate",
            artifact_id=settled_artifact_id,
            review_status=settled_artifact_status,
            review_item_status=settled_task_status,
            delivery_id=delivery_id,
            decision=payload.decision,
        )

    if outcome == "duplicate":
        return CallbackResult(
            status="duplicate",
            artifact_id=settled_artifact_id,
            review_status=settled_artifact_status,
            review_item_status=settled_task_status,
            delivery_id=delivery_id,
            decision=payload.decision,
        )

    settled_at = datetime.now(tz=timezone.utc)
    task.status = payload.decision
    task.comment = payload.comment
    task.closed_at = settled_at
    if artifact is not None:
        artifact.review_status = payload.decision
        artifact.review_comment = payload.comment
        artifact.reviewed_at = settled_at
        artifact.updated_at = settled_at
    session.flush()
    return CallbackResult(
        status="applied",
        artifact_id=task.artifact_id,
        review_status=artifact.review_status if artifact else None,
        review_item_status=task.status,
        delivery_id=delivery_id,
        decision=payload.decision,
    )


def _artifact_status(session: Session, artifact_id: uuid.UUID | None) -> str | None:
    if artifact_id is None:
        return None
    artifact = session.get(IpArtifact, artifact_id)
    return artifact.review_status if artifact else None
