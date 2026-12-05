"""本地演示：建项目 → push_review → 打印 4 条 L1 复核条目与采纳率。

用法（真实 PostgreSQL 上跑）::

    export IP_DATABASE_URL=postgresql+psycopg://postgres@127.0.0.1:5441/ip_review
    export IP_REVIEW_HMAC_SECRET=dev-secret-please-rotate-0123456789abcdef
    python -m scripts.run_pipeline
"""

from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.config import load_settings  # noqa: E402
from app.db import get_sessionmaker  # noqa: E402
from app.models import IpProject  # noqa: E402
from app.pipeline import push_review  # noqa: E402
from app.reviewqueue import build_queue  # noqa: E402
from app.stats import adoption_rates, totals  # noqa: E402


def main() -> int:
    settings = load_settings()
    session = get_sessionmaker(settings.database_url)()
    org_id, site_id = uuid.uuid4(), uuid.uuid4()
    project = IpProject(
        org_id=org_id,
        site_id=site_id,
        title="虚构演示项目 · 产业社区访谈",
        guest_name="虚构嘉宾 A",
        prompt_version="ip-v1",
        created_by="demo",
    )
    session.add(project)
    session.flush()
    result = push_review(session, project, build_queue(settings), level=settings.review_level)
    session.commit()
    print(f"项目 {project.id} 推送完成：新建 {result.created} 条、复用 {result.reused} 条、跳过 {result.skipped} 条")
    for item in result.items:
        print(f"  - {item.kind:<14} {item.kind_label:<6} {item.level} 复核条目 {item.review_item_id}")
    rows = adoption_rates(session, org_id)
    print("采纳率：", totals(rows), [(r.kind, r.adoption_rate) for r in rows])
    session.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
