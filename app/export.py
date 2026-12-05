"""发布稿导出：本模块唯一的「对外」出口，且必须同时满足 approved + 嘉宾已确认。

这里只生成文本、写回导出台账，不做任何网络发送：
模块内不存在把 AI 产出直接对外发布或发送的接口（由 scripts/route_inventory.py 守门）。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from .models import ARTIFACT_KIND_LABELS, IpArtifact, IpProject

DEFAULT_DISCLAIMER = "本稿由 AI 辅助生成，经平台 L1 复核通过；对外使用前请核对事实与授权。"


class ExportDenied(Exception):
    """导出被拒；code 供前端区分提示。"""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class ExportResult:
    artifact_id: str
    kind: str
    version: int
    filename: str
    sha256: str
    text: str
    already_exported: bool


def _body(artifact: IpArtifact) -> str:
    content = artifact.content or {}
    lines: list[str] = []
    if artifact.kind == "chapter":
        lines.append(f"## {content.get('title', '章节')}")
        lines.extend(str(block) for block in content.get("blocks", []))
    elif artifact.kind == "episode_intro":
        lines.append(f"## {content.get('title', '节目介绍')}")
        lines.append(str(content.get("summary", "")))
    elif artifact.kind == "golden_quotes":
        lines.append("## 金句候选（终稿）")
        for item in content.get("candidates", []):
            lines.append(f"- {item.get('text', '')}")
    elif artifact.kind == "cut_script":
        lines.append("## 切片脚本")
        for seg in content.get("segments", []):
            start = int(seg.get("start_ms", 0)) // 1000
            end = int(seg.get("end_ms", 0)) // 1000
            lines.append(f"- 00:{start:02d}–00:{end:02d}　{seg.get('caption', '')}")
    else:  # pragma: no cover - 模型层 CHECK 已限定 4 类
        lines.append(f"## {artifact.kind}")
    return "\n".join(line for line in lines if line != "")


def require_publishable(artifact: IpArtifact, project: IpProject | None) -> None:
    if artifact.review_status != "approved":
        raise ExportDenied("not_approved", f"产出未通过复核（当前 {artifact.review_status}），不能导出")
    if artifact.guest_confirmed_at is None:
        raise ExportDenied("guest_not_confirmed", "嘉宾尚未确认该产出，不能导出")


def build_publish_text(artifact: IpArtifact, project: IpProject | None) -> str:
    project_title = project.title if project is not None else "（未命名项目）"
    label = ARTIFACT_KIND_LABELS.get(artifact.kind, artifact.kind)
    header = [
        f"# {project_title} · {label} v{artifact.version}",
        "",
        f"> {DEFAULT_DISCLAIMER}",
        f"> 复核意见：{artifact.review_comment or '无'}",
        "",
    ]
    return "\n".join(header) + _body(artifact) + "\n"


def export_publish_draft(
    session: Session, artifact: IpArtifact, project: IpProject | None
) -> ExportResult:
    require_publishable(artifact, project)
    text = build_publish_text(artifact, project)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    already = artifact.export_sha256 == digest
    if not already:
        artifact.export_sha256 = digest
        artifact.exported_at = datetime.now(tz=timezone.utc)
        artifact.updated_at = artifact.exported_at
        session.flush()
    filename = f"{artifact.kind}-v{artifact.version}-{digest[:8]}.md"
    return ExportResult(
        artifact_id=str(artifact.id),
        kind=artifact.kind,
        version=artifact.version,
        filename=filename,
        sha256=digest,
        text=text,
        already_exported=already,
    )
