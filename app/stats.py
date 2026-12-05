"""采纳率统计：approved 数 / 总数，按产出类型分组，供评测与看板使用。

口径：
- 分母 = 该组织（可限站点）未软删除的产出物总数，含 draft / in_review / approved / rejected；
- 分子 = 其中 review_status = approved 的数量；
- 4 类产出即使完全没有数据也返回 0/0 行，前端不需要补空。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import ARTIFACT_KINDS, ARTIFACT_KIND_LABELS, IpArtifact


@dataclass(frozen=True)
class KindAdoption:
    kind: str
    label: str
    total: int
    approved: int
    rejected: int
    in_review: int
    draft: int

    @property
    def adoption_rate(self) -> float:
        return round(self.approved / self.total, 4) if self.total else 0.0


def adoption_rates(
    session: Session, org_id: uuid.UUID, *, site_id: uuid.UUID | None = None
) -> list[KindAdoption]:
    stmt = (
        select(
            IpArtifact.kind,
            func.count().label("total"),
            func.count().filter(IpArtifact.review_status == "approved").label("approved"),
            func.count().filter(IpArtifact.review_status == "rejected").label("rejected"),
            func.count().filter(IpArtifact.review_status == "in_review").label("in_review"),
            func.count().filter(IpArtifact.review_status == "draft").label("draft"),
        )
        .where(IpArtifact.org_id == org_id, IpArtifact.deleted_at.is_(None))
        .group_by(IpArtifact.kind)
    )
    if site_id is not None:
        stmt = stmt.where(IpArtifact.site_id == site_id)
    rows = {row.kind: row for row in session.execute(stmt)}
    out: list[KindAdoption] = []
    for kind in ARTIFACT_KINDS:
        row = rows.get(kind)
        out.append(
            KindAdoption(
                kind=kind,
                label=ARTIFACT_KIND_LABELS[kind],
                total=int(row.total) if row else 0,
                approved=int(row.approved) if row else 0,
                rejected=int(row.rejected) if row else 0,
                in_review=int(row.in_review) if row else 0,
                draft=int(row.draft) if row else 0,
            )
        )
    return out


def totals(rows: list[KindAdoption]) -> dict:
    total = sum(r.total for r in rows)
    approved = sum(r.approved for r in rows)
    return {
        "total": total,
        "approved": approved,
        "adoption_rate": round(approved / total, 4) if total else 0.0,
    }
