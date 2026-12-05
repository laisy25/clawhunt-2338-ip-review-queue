"""业务表模型：统一含 id(UUID)/org_id/site_id/created_at/created_by/updated_at/deleted_at。

金额不涉及；软删除用 deleted_at（查询一律过滤 deleted_at IS NULL）。
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PgUUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# 个人 IP 内容助手的 4 类 AI 产出物
ARTIFACT_KINDS: tuple[str, ...] = ("chapter", "episode_intro", "golden_quotes", "cut_script")

ARTIFACT_KIND_LABELS: dict[str, str] = {
    "chapter": "章节",
    "episode_intro": "节目介绍",
    "golden_quotes": "金句候选集",
    "cut_script": "切片脚本",
}

REVIEW_STATUSES: tuple[str, ...] = ("draft", "in_review", "approved", "rejected")
REVIEW_TASK_STATUSES: tuple[str, ...] = ("pending", "approved", "rejected", "cancelled")


NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class AuditMixin:
    id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    org_id: Mapped[uuid.UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    site_id: Mapped[uuid.UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    created_by: Mapped[str] = mapped_column(String(64), nullable=False, default="system")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class IpProject(Base, AuditMixin):
    __tablename__ = "ip_projects"

    title: Mapped[str] = mapped_column(String(200), nullable=False)
    guest_name: Mapped[str] = mapped_column(String(120), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(40), nullable=False, default="ip-v1")
    guest_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="active")

    __table_args__ = (
        CheckConstraint("status in ('active', 'archived')", name="ip_projects_status_chk"),
        Index("ix_ip_projects_org_status", "org_id", "status"),
    )


class IpArtifact(Base, AuditMixin):
    __tablename__ = "ip_artifacts"

    project_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("ip_projects.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    prompt_version: Mapped[str] = mapped_column(String(40), nullable=False)
    sensitive_flag_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    review_status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft")
    review_item_id: Mapped[uuid.UUID | None] = mapped_column(PgUUID(as_uuid=True))
    review_comment: Mapped[str | None] = mapped_column(Text)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    content: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    guest_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    exported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    export_sha256: Mapped[str | None] = mapped_column(String(64))

    __table_args__ = (
        UniqueConstraint("org_id", "project_id", "kind", "version", name="uq_ip_artifact_version"),
        CheckConstraint(
            "kind in ('chapter', 'episode_intro', 'golden_quotes', 'cut_script')",
            name="ip_artifacts_kind_chk",
        ),
        CheckConstraint(
            "review_status in ('draft', 'in_review', 'approved', 'rejected')",
            name="ip_artifacts_review_status_chk",
        ),
        CheckConstraint("version >= 1", name="ip_artifacts_version_chk"),
        CheckConstraint("sensitive_flag_count >= 0", name="ip_artifacts_sensitive_chk"),
        Index("ix_ip_artifacts_org_status", "org_id", "review_status"),
        Index("ix_ip_artifacts_project", "org_id", "project_id"),
    )


class ReviewTask(Base, AuditMixin):
    """平台统一复核队列条目的本地桩（AC1 要求复核队列用桩）。

    真实对接时由 reviewqueue.http_stub 调平台 ``POST /api/v1/review-items``；
    桩表字段与平台接口一一对应，便于后续替换（见 README 对接点）。
    """

    __tablename__ = "review_tasks"

    artifact_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("ip_artifacts.id", ondelete="CASCADE"), nullable=False
    )
    level: Mapped[str] = mapped_column(String(8), nullable=False, default="L1")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    external_ref: Mapped[str | None] = mapped_column(String(120))
    pushed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    comment: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        UniqueConstraint("org_id", "artifact_id", name="uq_review_task_artifact"),
        CheckConstraint("level in ('L1', 'L2')", name="review_tasks_level_chk"),
        CheckConstraint(
            "status in ('pending', 'approved', 'rejected', 'cancelled')",
            name="review_tasks_status_chk",
        ),
        Index("ix_review_tasks_org_status", "org_id", "status"),
        Index("ix_review_tasks_external_ref", "org_id", "external_ref"),
    )


class ReviewCallbackEvent(Base, AuditMixin):
    """回调投递流水：delivery_id 唯一，用于幂等与审计留痕。"""

    __tablename__ = "review_callback_events"

    review_item_id: Mapped[uuid.UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    artifact_id: Mapped[uuid.UUID | None] = mapped_column(PgUUID(as_uuid=True))
    delivery_id: Mapped[str] = mapped_column(String(120), nullable=False)
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    signature_ts: Mapped[int] = mapped_column(Integer, nullable=False)
    key_id: Mapped[str] = mapped_column(String(32), nullable=False)
    body_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    outcome: Mapped[str] = mapped_column(String(24), nullable=False)
    comment: Mapped[str | None] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "org_id", "review_item_id", "delivery_id", name="uq_review_callback_delivery"
        ),
        CheckConstraint("decision in ('approved', 'rejected')", name="review_cb_decision_chk"),
        CheckConstraint(
            "outcome in ('applied', 'duplicate')",
            name="review_cb_outcome_chk",
        ),
        Index("ix_review_callback_events_item", "org_id", "review_item_id"),
    )
