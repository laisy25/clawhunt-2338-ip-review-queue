"""复核回调签名：HMAC-SHA256 over ``"{ts}.{raw_body}"``，常量时间比较，含时间窗与密钥轮换。

签名头格式（与平台统一复核队列约定，可由平台侧替换为等价实现）::

    X-IP-Signature: t=1764999999,kid=v2,v1=9f2c...（64 位小写十六进制）

- ``t``   签名时刻（Unix 秒，UTC）
- ``kid`` 密钥编号，用于轮换；缺省取配置里的 IP_REVIEW_HMAC_KEY_ID
- ``v1``  hex(HMAC_SHA256(secret, f"{t}." + raw_body))

轮换：调用方传入 ``keys={kid: secret}`` 密钥环。宽限期内同时挂当前密钥与上一把密钥
（``IP_REVIEW_HMAC_SECRET_PREVIOUS`` + ``IP_REVIEW_HMAC_KEY_ID_PREVIOUS``），
平台侧切换 kid 后旧 kid 仍能验通；宽限期结束后移除旧密钥，未知 kid 一律 401。
`kid` 必须与密钥成对匹配，不会「拿 A 的密钥验 B 的编号」。

校验顺序：结构 → 时间窗 → 密钥编号 → 常量时间比对。任一失败都抛 :class:`SignatureError`，
由 API 层统一翻译成 401（不泄漏是「格式错」还是「摘要错」）。
"""

from __future__ import annotations

import hashlib
import hmac
import time
from collections.abc import Mapping
from dataclasses import dataclass

MAX_SIGNATURE_HEADER = 512


class SignatureError(Exception):
    """签名缺失、格式非法、超时窗或摘要不匹配。"""


@dataclass(frozen=True)
class VerifiedSignature:
    timestamp: int
    key_id: str
    digest: str

    def body_sha256(self, raw_body: bytes) -> str:
        return hashlib.sha256(raw_body).hexdigest()


def _parse_header(header: str | None) -> tuple[int, str, str]:
    if not header:
        raise SignatureError("缺少 X-IP-Signature")
    if len(header) > MAX_SIGNATURE_HEADER:
        raise SignatureError("签名头过长")
    fields: dict[str, str] = {}
    for part in header.split(","):
        key, _, value = part.strip().partition("=")
        key = key.strip().lower()
        if not key or not _:
            raise SignatureError("签名头字段格式非法")
        if key in fields:
            raise SignatureError("签名头字段重复")
        fields[key] = value.strip()
    try:
        ts = int(fields["t"])
        digest = fields["v1"]
    except (KeyError, ValueError) as exc:
        raise SignatureError("签名头缺少 t 或 v1") from exc
    if ts <= 0:
        raise SignatureError("签名时间戳非法")
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise SignatureError("v1 摘要必须是 64 位小写十六进制")
    return ts, fields.get("kid", ""), digest


def compute_signature(secret: str, timestamp: int, raw_body: bytes) -> str:
    """测试与联调用的签名器；生产由平台侧用自己的密钥实现同一算法。"""
    mac = hmac.new(
        secret.encode("utf-8"), f"{timestamp}.".encode("utf-8") + raw_body, hashlib.sha256
    )
    return mac.hexdigest()


def build_header(secret: str, timestamp: int, raw_body: bytes, key_id: str = "v1") -> str:
    return f"t={timestamp},kid={key_id},v1={compute_signature(secret, timestamp, raw_body)}"


def verify(
    raw_body: bytes,
    header: str | None,
    *,
    keys: Mapping[str, str],
    default_key_id: str,
    skew_seconds: int = 300,
    now: int | None = None,
) -> VerifiedSignature:
    if not keys:
        raise SignatureError("未配置回调密钥")
    ts, key_id, digest = _parse_header(header)
    now = int(time.time()) if now is None else int(now)
    if abs(now - ts) > skew_seconds:
        raise SignatureError("签名超出时间窗（疑似重放）")
    effective_kid = key_id or default_key_id
    secret = keys.get(effective_kid)
    if not secret:
        raise SignatureError(f"未知密钥编号 {effective_kid!r}")
    expected = compute_signature(secret, ts, raw_body)
    if not hmac.compare_digest(expected, digest):
        raise SignatureError("摘要不匹配")
    return VerifiedSignature(timestamp=ts, key_id=effective_kid, digest=digest)
