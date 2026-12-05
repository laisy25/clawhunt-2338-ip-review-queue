"""配置：全部来自环境变量，缺关键项直接启动失败（不落任何默认密钥）。

对接点说明见 README「环境变量」一节。本模块不读 .env、不读数据库里的配置表，
避免密钥随备份/快照外泄。
"""

from __future__ import annotations

import os
from dataclasses import dataclass


class ConfigError(RuntimeError):
    """配置缺失或非法。"""


@dataclass(frozen=True)
class Settings:
    database_url: str
    hmac_secret: str
    hmac_key_id: str
    callback_skew_seconds: int = 300
    review_level: str = "L1"
    queue_mode: str = "db_stub"          # db_stub | http_stub
    queue_base_url: str = ""
    queue_timeout_seconds: float = 5.0
    hmac_secret_previous: str = ""        # 轮换宽限期内的上一把密钥
    hmac_key_id_previous: str = ""

    def hmac_keys(self) -> dict[str, str]:
        """密钥环：kid → secret。上一把只在宽限期内存在，与自己的 kid 成对匹配。"""
        keys = {self.hmac_key_id: self.hmac_secret}
        if self.hmac_secret_previous:
            keys[self.hmac_key_id_previous or f"{self.hmac_key_id}-prev"] = self.hmac_secret_previous
        return keys


def _int_env(env: dict[str, str], key: str, default: int) -> int:
    raw = env.get(key)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{key} 必须是整数，实际 {raw!r}") from exc
    if value <= 0:
        raise ConfigError(f"{key} 必须为正数，实际 {value}")
    return value


def _float_env(env: dict[str, str], key: str, default: float) -> float:
    raw = env.get(key)
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{key} 必须是数字，实际 {raw!r}") from exc
    if value <= 0:
        raise ConfigError(f"{key} 必须为正数，实际 {value}")
    return value


def load_settings(env: dict[str, str] | None = None) -> Settings:
    env = dict(os.environ if env is None else env)
    url = env.get("IP_DATABASE_URL") or env.get("DATABASE_URL")
    if not url:
        raise ConfigError("缺少 IP_DATABASE_URL（或 DATABASE_URL），拒绝启动")

    secret = env.get("IP_REVIEW_HMAC_SECRET")
    if not secret:
        raise ConfigError("缺少 IP_REVIEW_HMAC_SECRET，复核回调无法校验签名，拒绝启动")
    if len(secret) < 32:
        raise ConfigError("IP_REVIEW_HMAC_SECRET 至少 32 字符，防止被离线穷举")

    key_id = env.get("IP_REVIEW_HMAC_KEY_ID") or "v1"
    previous_secret = (env.get("IP_REVIEW_HMAC_SECRET_PREVIOUS") or "").strip()
    previous_key_id = (env.get("IP_REVIEW_HMAC_KEY_ID_PREVIOUS") or "").strip()
    if previous_secret:
        if len(previous_secret) < 32:
            raise ConfigError("IP_REVIEW_HMAC_SECRET_PREVIOUS 至少 32 字符")
        if not previous_key_id:
            raise ConfigError("配置了上一把密钥就必须同时给 IP_REVIEW_HMAC_KEY_ID_PREVIOUS")
        if previous_key_id == key_id:
            raise ConfigError("新旧密钥编号不能相同，否则无法区分轮换阶段")
    elif previous_key_id:
        raise ConfigError("只给 IP_REVIEW_HMAC_KEY_ID_PREVIOUS 而不给密钥，配置不完整")
    mode = (env.get("IP_REVIEW_QUEUE_MODE") or "db_stub").strip().lower()
    if mode not in {"db_stub", "http_stub"}:
        raise ConfigError(f"IP_REVIEW_QUEUE_MODE 只能是 db_stub / http_stub，实际 {mode!r}")
    base_url = (env.get("IP_REVIEW_QUEUE_BASE_URL") or "").strip()
    if mode == "http_stub" and not base_url:
        raise ConfigError("IP_REVIEW_QUEUE_MODE=http_stub 时必须给 IP_REVIEW_QUEUE_BASE_URL")

    return Settings(
        database_url=url,
        hmac_secret=secret,
        hmac_key_id=key_id,
        callback_skew_seconds=_int_env(env, "IP_REVIEW_CALLBACK_SKEW_SECONDS", 300),
        review_level=(env.get("IP_REVIEW_LEVEL") or "L1").strip() or "L1",
        queue_mode=mode,
        queue_base_url=base_url,
        queue_timeout_seconds=_float_env(env, "IP_REVIEW_QUEUE_TIMEOUT_SECONDS", 5.0),
        hmac_secret_previous=previous_secret,
        hmac_key_id_previous=previous_key_id,
    )
