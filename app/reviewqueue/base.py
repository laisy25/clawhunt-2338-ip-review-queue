"""复核队列对接点（接口桩先行）。

平台统一复核队列的真实接口尚未发布，本模块用 Protocol 约定三个动作：
``create_review_item`` / ``close_review_item`` / ``get_review_item``。
- ``db_stub``：本地 ``review_tasks`` 表模拟队列（默认，集成测试用它）。
- ``http_stub``：按约定路径 ``POST {base_url}/api/v1/review-items`` 走 HTTP，
  真实接口上线后只需替换 base_url 与字段映射（README「对接点」一节列了映射表）。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy.orm import Session

from ..models import ARTIFACT_KIND_LABELS, ReviewTask


class QueueUnavailable(RuntimeError):
    """队列不可用（网络、5xx、超时）：调用方据此回滚并保留 draft 状态。"""


@dataclass(frozen=True)
class ReviewItemDraft:
    org_id: uuid.UUID
    site_id: uuid.UUID
    project_id: uuid.UUID
    artifact_id: uuid.UUID
    artifact_kind: str
    version: int
    sensitive_flag_count: int
    prompt_version: str
    level: str = "L1"

    @property
    def title(self) -> str:
        label = ARTIFACT_KIND_LABELS.get(self.artifact_kind, self.artifact_kind)
        return f"个人IP产出 · {label} · v{self.version}"

    def payload(self) -> dict:
        """推给平台的复核条目正文：字段名与平台接口一致，便于替换实现。"""
        return {
            "project_id": str(self.project_id),
            "artifact_id": str(self.artifact_id),
            "artifact_kind": self.artifact_kind,
            "artifact_kind_label": ARTIFACT_KIND_LABELS.get(self.artifact_kind, self.artifact_kind),
            "version": self.version,
            "sensitive_flag_count": self.sensitive_flag_count,
            "prompt_version": self.prompt_version,
        }


@dataclass(frozen=True)
class ReviewItemRef:
    review_item_id: uuid.UUID
    external_ref: str | None


class ReviewQueue:
    """复核队列客户端接口（结构化子类型，无需继承）。"""

    def create_review_item(self, session: Session, draft: ReviewItemDraft) -> ReviewItemRef:  # pragma: no cover
        raise NotImplementedError

    def close_review_item(self, session: Session, review_item: ReviewTask, status: str, comment: str | None) -> None:  # pragma: no cover
        raise NotImplementedError
