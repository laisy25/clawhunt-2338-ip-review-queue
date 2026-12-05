"""流水线 push_review 步骤：把 4 类 AI 产出物推进平台统一复核队列。

原子性：本函数不提交事务；4 类产出物要么全部建成 L1 复核条目并置为 in_review，
要么整体回滚保持 draft。队列不可用时抛 QueueUnavailable，由调用方转 503 并重试，
不会出现「复核条目已建、产出物还停在 draft」的半推状态。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import ARTIFACT_KINDS, ARTIFACT_KIND_LABELS, IpArtifact, IpProject
from .reviewqueue.base import ReviewItemDraft, ReviewQueue

# 虚构示例内容：不含任何真实个人信息/企业信息，仅用于演示产出物结构。
CONTENT_TEMPLATES: dict[str, dict] = {
    "chapter": {
        "title": "第 1 章 · 产业社区怎么从场地走向连接（虚构示例）",
        "blocks": [
            "本节为虚构测试内容，用于演示章节产出的结构。",
            "嘉宾（虚构）：示例嘉宾 A，身份为产业园区运营负责人。",
        ],
        "word_count": 1820,
    },
    "episode_intro": {
        "title": "节目介绍 · 嘉宾 B 谈会员企业协同（虚构示例）",
        "summary": "本段为虚构测试内容，概述本期节目主题与嘉宾背景。",
        "duration_seconds": 95,
    },
    "golden_quotes": {
        "candidates": [
            {"text": "虚构金句示例一：空间只是容器，连接才是内容。", "score": 0.91},
            {"text": "虚构金句示例二：会员企业的痛点，往往在流程缝隙里。", "score": 0.88},
        ],
        "count": 2,
    },
    "cut_script": {
        "segments": [
            {"start_ms": 12000, "end_ms": 31000, "caption": "虚构切片脚本示例：开场 19 秒"},
        ],
        "target_platform": "short_video",
    },
}

# 敏感标记数：由内容侧风控产出，这里给出确定性的虚构值，便于断言。
SENSITIVE_FLAG_SEED: dict[str, int] = {
    "chapter": 2,
    "episode_intro": 0,
    "golden_quotes": 1,
    "cut_script": 0,
}


class PipelineError(RuntimeError):
    """流水线状态非法（例如项目不存在、产出物已被驳回却要强行推送）。"""


@dataclass
class PushReviewItem:
    kind: str
    kind_label: str
    artifact_id: uuid.UUID
    review_item_id: uuid.UUID
    level: str
    created: bool


@dataclass
class PushReviewResult:
    project_id: uuid.UUID
    level: str
    items: list[PushReviewItem] = field(default_factory=list)
    reused: int = 0
    skipped: int = 0

    @property
    def created(self) -> int:
        return sum(1 for item in self.items if item.created)


def latest_artifact(
    session: Session, org_id: uuid.UUID, project_id: uuid.UUID, kind: str
) -> IpArtifact | None:
    stmt = (
        select(IpArtifact)
        .where(
            IpArtifact.org_id == org_id,
            IpArtifact.project_id == project_id,
            IpArtifact.kind == kind,
            IpArtifact.deleted_at.is_(None),
        )
        .order_by(IpArtifact.version.desc())
        .limit(1)
    )
    return session.execute(stmt).scalar_one_or_none()


def ensure_artifact(
    session: Session, project: IpProject, kind: str, *, version: int | None = None
) -> IpArtifact:
    """取最新版本；没有就按内容模板生成一版 draft（流水线生成阶段的等价物）。"""
    current = latest_artifact(session, project.org_id, project.id, kind)
    if current is not None:
        return current
    artifact = IpArtifact(
        org_id=project.org_id,
        site_id=project.site_id,
        project_id=project.id,
        kind=kind,
        version=version or 1,
        prompt_version=project.prompt_version,
        sensitive_flag_count=SENSITIVE_FLAG_SEED.get(kind, 0),
        review_status="draft",
        content=CONTENT_TEMPLATES[kind],
        created_by="pipeline.generate",
    )
    session.add(artifact)
    session.flush()
    return artifact


def push_review(
    session: Session,
    project: IpProject,
    queue: ReviewQueue,
    *,
    level: str = "L1",
    actor: str = "pipeline.push_review",
) -> PushReviewResult:
    """为 4 类产出物各建 1 条复核条目，并把产出物从 draft 推到 in_review。"""
    if project.deleted_at is not None:
        raise PipelineError("项目已删除，不能推送复核")
    result = PushReviewResult(project_id=project.id, level=level)
    for kind in ARTIFACT_KINDS:
        artifact = ensure_artifact(session, project, kind)
        if artifact.review_status in ("approved", "rejected"):
            # 已裁决的产出不重复推送：重新生成会产生新版本，再走一次本步骤。
            result.skipped += 1
            continue
        if artifact.review_status == "in_review" and artifact.review_item_id is not None:
            result.items.append(
                PushReviewItem(
                    kind=kind,
                    kind_label=ARTIFACT_KIND_LABELS[kind],
                    artifact_id=artifact.id,
                    review_item_id=artifact.review_item_id,
                    level=level,
                    created=False,
                )
            )
            result.reused += 1
            continue

        draft = ReviewItemDraft(
            org_id=project.org_id,
            site_id=project.site_id,
            project_id=project.id,
            artifact_id=artifact.id,
            artifact_kind=kind,
            version=artifact.version,
            sensitive_flag_count=artifact.sensitive_flag_count,
            prompt_version=artifact.prompt_version,
            level=level,
        )
        ref = queue.create_review_item(session, draft)
        artifact.review_status = "in_review"
        artifact.review_item_id = ref.review_item_id
        artifact.updated_at = datetime.now(tz=timezone.utc)
        result.items.append(
            PushReviewItem(
                kind=kind,
                kind_label=ARTIFACT_KIND_LABELS[kind],
                artifact_id=artifact.id,
                review_item_id=ref.review_item_id,
                level=level,
                created=True,
            )
        )
    return result


def regenerate_artifact(
    session: Session,
    artifact: IpArtifact,
    *,
    prompt_version: str | None = None,
    actor: str = "workspace.regenerate",
) -> IpArtifact:
    """被驳回的产出可在工作台重新生成：新建 version+1 的 draft，旧版本保留意见。"""
    if artifact.review_status != "rejected":
        raise PipelineError(f"只有被驳回的产出可以重新生成，当前 {artifact.review_status}")
    latest = latest_artifact(session, artifact.org_id, artifact.project_id, artifact.kind)
    base_version = latest.version if latest is not None else artifact.version
    regenerated = IpArtifact(
        org_id=artifact.org_id,
        site_id=artifact.site_id,
        project_id=artifact.project_id,
        kind=artifact.kind,
        version=base_version + 1,
        prompt_version=prompt_version or artifact.prompt_version,
        sensitive_flag_count=artifact.sensitive_flag_count,
        review_status="draft",
        content=artifact.content,
        created_by=actor,
    )
    session.add(regenerated)
    session.flush()
    return regenerated
