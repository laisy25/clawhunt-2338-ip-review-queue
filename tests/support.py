"""测试公共件：PG 连接参数、HMAC 签名器与常用调用封装（无副作用，不建连接）。"""

from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any

import pytest

from app.signature import build_header

DSN = os.environ.get("TEST_PG_DSN") or os.environ.get("IP_DATABASE_URL")
TEST_HMAC_SECRET = "test-secret-0123456789abcdef0123456789abcdef"
TEST_KEY_ID = "test-key-1"

requires_pg = pytest.mark.skipif(
    not DSN, reason="需要 TEST_PG_DSN 指向真实 PostgreSQL 16（本仓库在 16.9 上实跑）"
)


def encode_body(body: dict[str, Any]) -> bytes:
    """签名与发送必须用同一份字节，否则摘要对不上。"""
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def signed_headers(
    body: dict[str, Any],
    *,
    secret: str = TEST_HMAC_SECRET,
    delivery_id: str | None = None,
    timestamp: int | None = None,
    key_id: str = TEST_KEY_ID,
) -> dict[str, str]:
    raw = encode_body(body)
    ts = int(time.time()) if timestamp is None else timestamp
    headers = {
        "Content-Type": "application/json",
        "X-IP-Signature": build_header(secret, ts, raw, key_id=key_id),
    }
    if delivery_id is not None:
        headers["X-IP-Delivery"] = delivery_id
    return headers


def post_callback(
    client,
    body: dict[str, Any],
    *,
    secret: str = TEST_HMAC_SECRET,
    delivery_id: str | None = None,
    timestamp: int | None = None,
    key_id: str = TEST_KEY_ID,
):
    headers = signed_headers(
        body, secret=secret, delivery_id=delivery_id, timestamp=timestamp, key_id=key_id
    )
    return client.post("/api/ip/review-callbacks", content=encode_body(body), headers=headers)


def push_review(client, tenant: dict[str, str], project: dict, expect: int = 200):
    resp = client.post(
        f"/api/ip/projects/{project['project_id']}/pipeline/push-review", headers=tenant
    )
    assert resp.status_code == expect, resp.text
    return resp.json()


def items_by_kind(push_result: dict) -> dict[str, dict]:
    return {item["kind"]: item for item in push_result["items"]}


def callback_payload(review_item_id: str, org_id: str, decision: str, comment: str | None = None) -> dict:
    body: dict[str, Any] = {
        "review_item_id": review_item_id,
        "org_id": org_id,
        "decision": decision,
    }
    if comment is not None:
        body["comment"] = comment
    return body


def new_delivery_id() -> str:
    return f"dlv-{uuid.uuid4().hex[:16]}"
