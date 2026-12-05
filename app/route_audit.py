"""路由清单审计（AC3）：确认模块内没有「不经复核即可对外发送产出」的接口。

两条硬规则：
1. 每条 /api/ip 路由必须在 ROUTE_REGISTRY 里显式登记（新增接口不会悄悄溜过去）；
2. 路径/方法不得命中对外发布/发送类动词（publish / send / broadcast / dispatch /
   notify / forward / outbound / share），唯一例外是入站回调与显式登记的导出接口。

导出接口（/artifacts/{id}/export）必须带 ``publish_gated`` 标记，即内部强制
``approved + 嘉宾已确认`` 双条件（app.export.require_publishable）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from fastapi import FastAPI
from fastapi.routing import APIRoute

FORBIDDEN_PATTERN = re.compile(
    r"(publish|send|broadcast|dispatch|notify|forward|outbound|share[-_]?external|webhook[-_]?out)",
    re.IGNORECASE,
)

# FastAPI 自带的文档路由，不属于业务面。
IGNORED_PATHS = frozenset({"/openapi.json", "/docs", "/redoc", "/docs/oauth2-redirect"})

PREFIX = "/api/ip"


@dataclass(frozen=True)
class RouteInfo:
    method: str
    path: str
    name: str
    registered: bool
    gated: bool


@dataclass
class AuditReport:
    routes: list[RouteInfo] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.violations

    def by_path(self, path_suffix: str) -> list[RouteInfo]:
        return [r for r in self.routes if r.path.endswith(path_suffix)]


def _iter_api_routes(app: FastAPI):
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        if route.path in IGNORED_PATHS:
            continue
        if not route.path.startswith(PREFIX):
            continue
        methods = sorted(m for m in (route.methods or {"GET"}) if m != "HEAD")
        for method in methods:
            yield route, method


def audit_routes(app: FastAPI, registry: dict[tuple[str, str], dict]) -> AuditReport:
    report = AuditReport()
    seen_keys: set[tuple[str, str]] = set()
    for route, method in _iter_api_routes(app):
        key = (method, route.path)
        seen_keys.add(key)
        entry = registry.get(key)
        gated = bool(getattr(route.endpoint, "__publish_gated__", False))
        report.routes.append(
            RouteInfo(
                method=method,
                path=route.path,
                name=getattr(route.endpoint, "__name__", "?"),
                registered=entry is not None,
                gated=gated,
            )
        )
        if entry is None:
            report.violations.append(f"未登记路由：{method} {route.path}（须先登记到 ROUTE_REGISTRY 并说明用途）")
        elif entry.get("intent") in (None, ""):
            report.violations.append(f"登记项缺用途说明：{method} {route.path}")
        if FORBIDDEN_PATTERN.search(route.path) and not (entry and entry.get("allow_forbidden")):
            report.violations.append(
                f"疑似对外发布/发送接口：{method} {route.path}（命中 {FORBIDDEN_PATTERN.pattern}）"
            )
        if entry is not None and entry.get("gated") and not gated:
            report.violations.append(f"导出接口缺少 approved+嘉宾确认 强制校验：{method} {route.path}")
        if gated and entry is not None and not entry.get("gated"):
            report.violations.append(f"内部标记 publish_gated 但未在登记表声明：{method} {route.path}")

    for key, entry in registry.items():
        if key not in seen_keys:
            report.violations.append(f"登记表里的路由实际不存在：{key[0]} {key[1]}")

    export_routes = report.by_path("/export")
    if not export_routes:
        report.violations.append("找不到发布稿导出接口 /export，无法确认「只有 approved+嘉宾确认可导出」")
    return report
