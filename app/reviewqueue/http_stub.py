"""复核队列 HTTP 桩：按约定契约调平台接口，真实接口上线后只换 base_url。

约定（可在不改变本模块业务语义的前提下调整字段映射）::

    POST {base_url}/api/v1/review-items
      headers: X-Api-Key: $IP_REVIEW_QUEUE_TOKEN（可选）, Idempotency-Key: <org>:<artifact>:<version>
      body:    {"org_id","site_id","level","title","source":"ip-content-assistant","payload":{...}}
      -> 201 {"id": "<uuid>", "external_ref": "..."}

    POST {base_url}/api/v1/review-items/{id}/close
      body:    {"status": "approved"|"rejected", "comment": "..."}

失败（超时/5xx/结构不符）一律抛 QueueUnavailable，流水线把该产出物留在 draft，
下一轮 push_review 重试——不产生「半推」的 in_review 状态。
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone

import httpx
from sqlalchemy.orm import Session

from ..models import ReviewTask
from .base import QueueUnavailable, ReviewItemDraft, ReviewItemRef


class HttpStubQueue:
    mode = "http_stub"

    def __init__(self, base_url: str, timeout_seconds: float = 5.0, token: str | None = None) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._token = token if token is not None else os.environ.get("IP_REVIEW_QUEUE_TOKEN", "")

    def _headers(self, idempotency_key: str) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Idempotency-Key": idempotency_key}
        if self._token:
            headers["X-Api-Key"] = self._token
        return headers

    def _post(self, path: str, body: dict, idempotency_key: str) -> dict:
        try:
            resp = httpx.post(
                f"{self._base_url}{path}",
                json=body,
                headers=self._headers(idempotency_key),
                timeout=self._timeout,
            )
        except httpx.HTTPError as exc:
            raise QueueUnavailable(f"复核队列网络失败: {exc}") from exc
        if resp.status_code >= 500 or resp.status_code == 429:
            raise QueueUnavailable(f"复核队列返回 {resp.status_code}，稍后重试")
        if resp.status_code >= 400:
            raise QueueUnavailable(f"复核队列拒绝请求 {resp.status_code}: {resp.text[:200]}")
        try:
            return resp.json()
        except ValueError as exc:
            raise QueueUnavailable("复核队列响应不是 JSON") from exc

    def create_review_item(self, session: Session, draft: ReviewItemDraft) -> ReviewItemRef:
        body = {
            "org_id": str(draft.org_id),
            "site_id": str(draft.site_id),
            "level": draft.level,
            "title": draft.title,
            "source": "ip-content-assistant",
            "payload": draft.payload(),
        }
        key = f"{draft.org_id}:{draft.artifact_id}:{draft.version}"
        data = self._post("/api/v1/review-items", body, key)
        try:
            review_item_id = uuid.UUID(str(data["id"]))
        except (KeyError, ValueError) as exc:
            raise QueueUnavailable("复核队列响应缺少合法 id") from exc
        external_ref = str(data.get("external_ref") or data["id"])
        task = ReviewTask(
            id=review_item_id,
            org_id=draft.org_id,
            site_id=draft.site_id,
            artifact_id=draft.artifact_id,
            level=draft.level,
            status="pending",
            payload=draft.payload(),
            external_ref=external_ref,
            pushed_at=datetime.now(tz=timezone.utc),
            created_by="pipeline.push_review",
        )
        session.add(task)
        session.flush()
        return ReviewItemRef(review_item_id=review_item_id, external_ref=external_ref)

    def close_review_item(
        self, session: Session, review_item: ReviewTask, status: str, comment: str | None
    ) -> None:
        self._post(
            f"/api/v1/review-items/{review_item.external_ref or review_item.id}/close",
            {"status": status, "comment": comment or ""},
            f"close:{review_item.id}:{status}",
        )
        review_item.status = status
        review_item.comment = comment
        review_item.closed_at = datetime.now(tz=timezone.utc)
        session.flush()
