"""复核队列本地桩：写 ``review_tasks`` 表，模拟平台建条目。"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.orm import Session

from ..models import ReviewTask
from .base import QueueUnavailable, ReviewItemDraft, ReviewItemRef


class DbStubQueue:
    mode = "db_stub"

    def __init__(self, external_prefix: str = "stub") -> None:
        self._prefix = external_prefix

    def create_review_item(self, session: Session, draft: ReviewItemDraft) -> ReviewItemRef:
        task = ReviewTask(
            org_id=draft.org_id,
            site_id=draft.site_id,
            artifact_id=draft.artifact_id,
            level=draft.level,
            status="pending",
            payload=draft.payload(),
            external_ref=f"{self._prefix}-{draft.artifact_kind}-v{draft.version}",
            pushed_at=datetime.now(tz=timezone.utc),
            created_by="pipeline.push_review",
        )
        session.add(task)
        try:
            session.flush()
        except Exception as exc:  # 唯一约束冲突等：转成队列错误，由调用方回滚
            raise QueueUnavailable(f"建立复核条目失败: {exc}") from exc
        return ReviewItemRef(review_item_id=task.id, external_ref=task.external_ref)

    def close_review_item(
        self, session: Session, review_item: ReviewTask, status: str, comment: str | None
    ) -> None:
        review_item.status = status
        review_item.comment = comment
        review_item.closed_at = datetime.now(tz=timezone.utc)
        session.flush()
