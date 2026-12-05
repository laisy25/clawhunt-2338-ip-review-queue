"""复核队列对接实现的选择入口（配置驱动，业务代码只依赖 ReviewQueue 接口）。"""

from __future__ import annotations

from ..config import Settings
from .base import (
    QueueUnavailable,
    ReviewItemDraft,
    ReviewItemRef,
    ReviewQueue,
)
from .db_stub import DbStubQueue
from .http_stub import HttpStubQueue

__all__ = [
    "QueueUnavailable",
    "ReviewItemDraft",
    "ReviewItemRef",
    "ReviewQueue",
    "DbStubQueue",
    "HttpStubQueue",
    "build_queue",
]


def build_queue(settings: Settings) -> ReviewQueue:
    if settings.queue_mode == "http_stub":
        return HttpStubQueue(settings.queue_base_url, settings.queue_timeout_seconds)
    return DbStubQueue()
