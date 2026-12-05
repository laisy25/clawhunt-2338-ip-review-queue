"""路由清单检查（AC3）：跑 `python -m scripts.route_inventory` 或 `python scripts/route_inventory.py`。"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.api import ROUTE_REGISTRY, app  # noqa: E402
from app.route_audit import audit_routes  # noqa: E402


def main() -> int:
    report = audit_routes(app, ROUTE_REGISTRY)
    print("路由清单（模块：个人 IP 内容助手 /api/ip）")
    print(f"{'方法':<6}{'路径':<52}{'用途':<44}{'门禁'}")
    print("-" * 120)
    for info in report.routes:
        entry = ROUTE_REGISTRY.get((info.method, info.path), {})
        intent = entry.get("intent", "（未登记）")
        gate = "导出需 approved+嘉宾确认" if info.gated else "-"
        print(f"{info.method:<6}{info.path:<52}{intent:<44}{gate}")
    print("-" * 120)
    print(f"共 {len(report.routes)} 条路由")
    if report.violations:
        print("\n发现违规：")
        for item in report.violations:
            print(f"  ! {item}")
        return 1
    print("\n结论：模块内不存在不经复核即可对外发布/发送产出的接口；导出接口强制 approved + 嘉宾已确认。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
