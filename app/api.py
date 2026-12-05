"""FastAPI 应用装配：只暴露「产出物 → 复核 → 导出」这条链路。

多租户：所有业务接口从 ``X-Org-Id`` / ``X-Site-Id`` 取上下文（由平台网关注入），
查询一律带 org_id 过滤；跨组织的 id 一律 404，不泄漏存在性。
复核回调例外：走 HMAC 签名（载荷里带 org_id），不使用网关头。
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .callbacks import CallbackError, handle_callback
from .config import Settings, load_settings
from .db import get_sessionmaker
from .export import ExportDenied, export_publish_draft
from .models import ARTIFACT_KIND_LABELS, IpArtifact, IpProject
from .pipeline import (
    PipelineError,
    push_review,
    regenerate_artifact,
)
from .reviewqueue import QueueUnavailable, build_queue
from .route_audit import audit_routes
from .stats import adoption_rates, totals

# 路由登记表：每条 /api/ip 路由都必须在这里出现（route_audit 双向核对）。
ROUTE_REGISTRY: dict[tuple[str, str], dict] = {
    ("GET", "/api/ip/healthz"): {"intent": "存活探针"},
    ("POST", "/api/ip/projects"): {"intent": "建个人 IP 项目（内容助手入口）"},
    ("GET", "/api/ip/projects/{project_id}/artifacts"): {"intent": "查看项目产出物与复核状态"},
    (
        "POST",
        "/api/ip/projects/{project_id}/pipeline/push-review",
    ): {"intent": "流水线 push_review：4 类产出各建 1 条 L1 复核条目"},
    ("POST", "/api/ip/review-callbacks"): {
        "intent": "入站复核结果回调（HMAC 校验，只接收不发送）",
        "allow_forbidden": True,
    },
    ("GET", "/api/ip/adoption-rates"): {"intent": "按产出类型统计采纳率（approved/总数）"},
    ("POST", "/api/ip/artifacts/{artifact_id}/guest-confirm"): {"intent": "登记嘉宾确认（导出前置条件之一）"},
    ("POST", "/api/ip/artifacts/{artifact_id}/export"): {
        "intent": "导出发布稿（强制 approved + 嘉宾已确认）",
        "gated": True,
    },
    ("POST", "/api/ip/artifacts/{artifact_id}/regenerate"): {"intent": "被驳回的产出重新生成新版本"},
}


def get_settings() -> Settings:
    return load_settings()


def get_session(settings: Annotated[Settings, Depends(get_settings)]):
    session = get_sessionmaker(settings.database_url)()
    try:
        yield session
    finally:
        session.close()


class TenantCtx(BaseModel):
    org_id: uuid.UUID
    site_id: uuid.UUID


def get_tenant(
    x_org_id: Annotated[str | None, Header(alias="X-Org-Id")] = None,
    x_site_id: Annotated[str | None, Header(alias="X-Site-Id")] = None,
) -> TenantCtx:
    if not x_org_id or not x_site_id:
        raise HTTPException(status_code=400, detail="缺少 X-Org-Id / X-Site-Id")
    try:
        return TenantCtx(org_id=uuid.UUID(x_org_id), site_id=uuid.UUID(x_site_id))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="X-Org-Id / X-Site-Id 必须是 UUID") from exc


class ProjectCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    guest_name: str = Field(min_length=1, max_length=120)
    prompt_version: str = Field(default="ip-v1", max_length=40)


class CallbackAck(BaseModel):
    status: str
    decision: str
    artifact_id: str | None
    review_status: str | None
    review_item_status: str
    delivery_id: str


def create_app(settings: Settings | None = None) -> FastAPI:
    app = FastAPI(
        title="个人 IP 内容助手 · 复核队列对接",
        version="1.0.0",
        description=(
            "把 AI 产出物推进平台统一复核队列，接收 HMAC 签名的复核结果回调并回写状态。"
            "模块不提供任何直接对外发布/发送产出的接口。"
        ),
    )

    def _settings() -> Settings:
        return settings or load_settings()

    @app.get("/api/ip/healthz")
    def healthz() -> dict:
        cfg = _settings()
        return {"status": "ok", "queue_mode": cfg.queue_mode, "review_level": cfg.review_level}

    @app.post("/api/ip/projects", status_code=201)
    def create_project(payload: ProjectCreate, tenant: Annotated[TenantCtx, Depends(get_tenant)],
                       session: Annotated[Session, Depends(get_session)]) -> dict:
        project = IpProject(
            org_id=tenant.org_id,
            site_id=tenant.site_id,
            title=payload.title,
            guest_name=payload.guest_name,
            prompt_version=payload.prompt_version,
            created_by="workspace",
        )
        session.add(project)
        session.commit()
        return {"project_id": str(project.id), "title": project.title, "prompt_version": project.prompt_version}

    def _project(session: Session, org_id: uuid.UUID, project_id: uuid.UUID) -> IpProject | None:
        return session.execute(
            select(IpProject).where(
                IpProject.id == project_id, IpProject.org_id == org_id, IpProject.deleted_at.is_(None)
            )
        ).scalar_one_or_none()

    def _artifact(session: Session, org_id: uuid.UUID, artifact_id: uuid.UUID) -> IpArtifact | None:
        return session.execute(
            select(IpArtifact).where(
                IpArtifact.id == artifact_id,
                IpArtifact.org_id == org_id,
                IpArtifact.deleted_at.is_(None),
            )
        ).scalar_one_or_none()

    @app.get("/api/ip/projects/{project_id}/artifacts")
    def list_artifacts(project_id: uuid.UUID, tenant: Annotated[TenantCtx, Depends(get_tenant)],
                       session: Annotated[Session, Depends(get_session)]) -> dict:
        project = _project(session, tenant.org_id, project_id)
        if project is None:
            return JSONResponse({"code": "project_not_found"}, status_code=404)
        rows = session.execute(
            select(IpArtifact)
            .where(
                IpArtifact.org_id == tenant.org_id,
                IpArtifact.project_id == project_id,
                IpArtifact.deleted_at.is_(None),
            )
            .order_by(IpArtifact.kind, IpArtifact.version)
        ).scalars()
        return {
            "project_id": str(project.id),
            "items": [
                {
                    "artifact_id": str(a.id),
                    "kind": a.kind,
                    "kind_label": ARTIFACT_KIND_LABELS.get(a.kind, a.kind),
                    "version": a.version,
                    "review_status": a.review_status,
                    "review_item_id": str(a.review_item_id) if a.review_item_id else None,
                    "review_comment": a.review_comment,
                    "sensitive_flag_count": a.sensitive_flag_count,
                    "prompt_version": a.prompt_version,
                    "guest_confirmed_at": a.guest_confirmed_at.isoformat() if a.guest_confirmed_at else None,
                }
                for a in rows
            ],
        }

    @app.post("/api/ip/projects/{project_id}/pipeline/push-review")
    def push_review_route(project_id: uuid.UUID, tenant: Annotated[TenantCtx, Depends(get_tenant)],
                          session: Annotated[Session, Depends(get_session)]) -> dict:
        project = _project(session, tenant.org_id, project_id)
        if project is None:
            return JSONResponse({"code": "project_not_found"}, status_code=404)
        queue = build_queue(_settings())
        try:
            result = push_review(session, project, queue, level=_settings().review_level)
        except QueueUnavailable as exc:
            session.rollback()
            return JSONResponse({"code": "queue_unavailable", "detail": str(exc)}, status_code=503)
        except PipelineError as exc:
            session.rollback()
            return JSONResponse({"code": "pipeline_error", "detail": str(exc)}, status_code=409)
        session.commit()
        return {
            "project_id": str(result.project_id),
            "level": result.level,
            "created": result.created,
            "reused": result.reused,
            "skipped": result.skipped,
            "items": [
                {
                    "artifact_id": str(i.artifact_id),
                    "kind": i.kind,
                    "kind_label": i.kind_label,
                    "review_item_id": str(i.review_item_id),
                    "level": i.level,
                    "created": i.created,
                }
                for i in result.items
            ],
        }

    @app.post("/api/ip/review-callbacks")
    async def review_callback(
        request: Request,
        session: Annotated[Session, Depends(get_session)],
        x_ip_signature: Annotated[str | None, Header(alias="X-IP-Signature")] = None,
        x_ip_delivery: Annotated[str | None, Header(alias="X-IP-Delivery")] = None,
    ):
        raw_body = await request.body()
        try:
            result = handle_callback(
                session,
                raw_body=raw_body,
                signature_header=x_ip_signature,
                settings=_settings(),
                delivery_id_header=x_ip_delivery,
            )
        except CallbackError as exc:
            session.rollback()
            return JSONResponse({"code": exc.code, "detail": exc.detail}, status_code=exc.status_code)
        session.commit()
        return CallbackAck(
            status=result.status,
            decision=result.decision,
            artifact_id=str(result.artifact_id) if result.artifact_id else None,
            review_status=result.review_status,
            review_item_status=result.review_item_status,
            delivery_id=result.delivery_id,
        ).model_dump()

    @app.get("/api/ip/adoption-rates")
    def adoption(tenant: Annotated[TenantCtx, Depends(get_tenant)],
                 session: Annotated[Session, Depends(get_session)],
                 site_id: Annotated[str | None, Query()] = None) -> dict:
        site_uuid = uuid.UUID(site_id) if site_id else None
        rows = adoption_rates(session, tenant.org_id, site_id=site_uuid)
        return {
            "org_id": str(tenant.org_id),
            "kinds": [
                {
                    "kind": r.kind,
                    "label": r.label,
                    "total": r.total,
                    "approved": r.approved,
                    "rejected": r.rejected,
                    "in_review": r.in_review,
                    "draft": r.draft,
                    "adoption_rate": r.adoption_rate,
                }
                for r in rows
            ],
            "overall": totals(rows),
        }

    @app.post("/api/ip/artifacts/{artifact_id}/guest-confirm")
    def guest_confirm(artifact_id: uuid.UUID, tenant: Annotated[TenantCtx, Depends(get_tenant)],
                      session: Annotated[Session, Depends(get_session)]) -> dict:
        artifact = _artifact(session, tenant.org_id, artifact_id)
        if artifact is None:
            return JSONResponse({"code": "artifact_not_found"}, status_code=404)
        if artifact.guest_confirmed_at is None:
            artifact.guest_confirmed_at = dt.datetime.now(tz=dt.timezone.utc)
            session.commit()
        return {
            "artifact_id": str(artifact.id),
            "guest_confirmed_at": artifact.guest_confirmed_at.isoformat(),
        }

    @app.post("/api/ip/artifacts/{artifact_id}/export")
    def export_route(artifact_id: uuid.UUID, tenant: Annotated[TenantCtx, Depends(get_tenant)],
                     session: Annotated[Session, Depends(get_session)]) -> dict:
        artifact = _artifact(session, tenant.org_id, artifact_id)
        if artifact is None:
            return JSONResponse({"code": "artifact_not_found"}, status_code=404)
        project = session.get(IpProject, artifact.project_id)
        try:
            result = export_publish_draft(session, artifact, project)
        except ExportDenied as exc:
            session.rollback()
            return JSONResponse({"code": exc.code, "detail": exc.detail}, status_code=403)
        session.commit()
        return {
            "artifact_id": result.artifact_id,
            "kind": result.kind,
            "version": result.version,
            "filename": result.filename,
            "sha256": result.sha256,
            "already_exported": result.already_exported,
            "text": result.text,
        }

    @app.post("/api/ip/artifacts/{artifact_id}/regenerate")
    def regenerate_route(artifact_id: uuid.UUID, tenant: Annotated[TenantCtx, Depends(get_tenant)],
                         session: Annotated[Session, Depends(get_session)],
                         prompt_version: Annotated[str | None, Query()] = None) -> dict:
        artifact = _artifact(session, tenant.org_id, artifact_id)
        if artifact is None:
            return JSONResponse({"code": "artifact_not_found"}, status_code=404)
        try:
            new_artifact = regenerate_artifact(session, artifact, prompt_version=prompt_version)
        except PipelineError as exc:
            session.rollback()
            return JSONResponse({"code": "not_rejected", "detail": str(exc)}, status_code=409)
        session.commit()
        return {
            "artifact_id": str(new_artifact.id),
            "kind": new_artifact.kind,
            "version": new_artifact.version,
            "review_status": new_artifact.review_status,
            "prompt_version": new_artifact.prompt_version,
            "previous_comment": artifact.review_comment,
        }

    # 导出接口的强制校验标记：route_audit 依此确认导出被 approved+嘉宾确认双重门禁。
    for route in app.router.routes:
        if getattr(route, "path", "").endswith("/export") and getattr(route, "endpoint", None):
            setattr(route.endpoint, "__publish_gated__", True)

    return app


app = create_app()
