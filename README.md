# 个人 IP 内容助手 · AI 产出物复核队列接入

会员空间平台 Stage v（AI 辅助工具 / 个人 IP 内容助手）工单交付：把 4 类 AI 产出物
（章节、节目介绍、金句候选集、切片脚本）接入平台统一复核队列，接收复核结果回调并
回写状态，统计采纳率。**模块不提供任何把 AI 产出直接对外发布或发送的接口。**

- 技术栈：Python 3.11+ / FastAPI / SQLAlchemy 2 / Alembic / PostgreSQL 16（psycopg3）
- 交付物：复核队列对接代码与桩、`POST /api/ip/review-callbacks`、采纳率查询、
  路由清单检查脚本、集成测试（真实 PostgreSQL 16.9 实跑）、本 README
- 测试结果：`evidence/tests.txt`（21 passed）；路由清单：`evidence/routes.txt`

## 1. 目录结构

```
app/
  api.py             FastAPI 路由与 ROUTE_REGISTRY（每条路由的用途登记）
  callbacks.py       回调处理：HMAC 校验 → 幂等 → 状态回写
  config.py          只从环境变量读取配置，缺项拒绝启动
  db.py              SQLAlchemy 2 引擎/会话（psycopg3）
  export.py          发布稿导出（approved + 嘉宾已确认 双重门禁）
  models.py          ip_projects / ip_artifacts / review_tasks / review_callback_events
  pipeline.py        push_review 步骤、产出物生成、驳回后重新生成
  route_audit.py     AC3 路由清单审计（禁用发布/发送类路由）
  signature.py       HMAC-SHA256 签名头解析与校验
  stats.py           按产出类型的采纳率统计
  reviewqueue/       复核队列对接点：base 协议 / db_stub / http_stub
migrations/          Alembic 迁移（0001 由 autogenerate 生成后人工复核）
scripts/
  route_inventory.py 路由清单检查 CLI（AC3）
  run_pipeline.py    本地演示：建项目 → push_review → 打印条目与采纳率
tests/               集成测试（21 个用例，真实 PG）
evidence/            tests.txt / routes.txt / demo.txt
```

## 2. 快速开始

```bash
python -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt

# 1) 准备 PostgreSQL 16（本机可用任意实例，库名自定）
createdb -h 127.0.0.1 -p 5441 -U postgres ip_review

# 2) 迁移建表
export IP_DATABASE_URL="postgresql+psycopg://postgres@127.0.0.1:5441/ip_review"
alembic upgrade head

# 3) 起服务
export IP_REVIEW_HMAC_SECRET="请替换为至少 32 字符的随机串-0123456789abcdef"
uvicorn app.api:app --port 8080

# 4) 跑测试（需要真实 PostgreSQL）
export TEST_PG_DSN="$IP_DATABASE_URL"
python -m pytest
```

测试会在 `public` schema 上重建表并逐用例清空业务表，**请勿指向生产库**。

## 3. 环境变量

| 变量 | 必填 | 说明 |
| --- | --- | --- |
| `IP_DATABASE_URL`（或 `DATABASE_URL`） | 是 | PostgreSQL 连接串，如 `postgresql+psycopg://user@host:5432/db` |
| `IP_REVIEW_HMAC_SECRET` | 是 | 回调签名密钥，≥32 字符；由客户平台下发，只从环境变量读 |
| `IP_REVIEW_HMAC_KEY_ID` | 否 | 密钥编号（默认 `v1`），轮换时新老密钥并行一段时间 |
| `IP_REVIEW_CALLBACK_SKEW_SECONDS` | 否 | 回调签名时间窗，默认 300 秒 |
| `IP_REVIEW_LEVEL` | 否 | 复核级别，默认 `L1` |
| `IP_REVIEW_QUEUE_MODE` | 否 | `db_stub`（默认，本地桩）/ `http_stub`（调平台接口） |
| `IP_REVIEW_QUEUE_BASE_URL` | `http_stub` 时必填 | 平台复核队列基地址 |
| `IP_REVIEW_QUEUE_TOKEN` | 否 | 调平台复核队列的 `X-Api-Key` |
| `IP_REVIEW_QUEUE_TIMEOUT_SECONDS` | 否 | 调平台队列的 HTTP 超时，默认 5 秒 |

配置缺失时进程直接启动失败（`ConfigError`），不存在内置默认密钥。

## 4. 对接点（平台统一复核队列尚未发布，先用接口桩）

### 4.1 建复核条目

| 本地实现 | 平台接口（约定，可平替） |
| --- | --- |
| `reviewqueue.DbStubQueue.create_review_item`（写 `review_tasks`） | `POST {IP_REVIEW_QUEUE_BASE_URL}/api/v1/review-items`，`Idempotency-Key: <org>:<artifact>:<version>`，返回 `{"id": "<uuid>", "external_ref": "..."}` |
| `reviewqueue.HttpStubQueue` | 同上，字段映射见 `ReviewItemDraft.payload()` |

推给平台的条目正文（`payload`）：

```json
{
  "project_id": "…", "artifact_id": "…", "artifact_kind": "chapter",
  "artifact_kind_label": "章节", "version": 1,
  "sensitive_flag_count": 2, "prompt_version": "ip-v1"
}
```

请求/响应样例（`http_stub` 与平台约定的最小契约）：

```json
// → POST /api/v1/review-items
{
  "org_id": "…", "site_id": "…", "level": "L1",
  "title": "个人IP产出 · 章节 · v1", "source": "ip-content-assistant",
  "payload": {"project_id": "…", "artifact_id": "…", "artifact_kind": "chapter",
              "artifact_kind_label": "章节", "version": 1,
              "sensitive_flag_count": 2, "prompt_version": "ip-v1"}
}
// ← 201
{"id": "6f1c…", "external_ref": "RV-2026-000123", "level": "L1", "status": "pending"}
```

平台返回的 `id` 即本地 `ip_artifacts.review_item_id` 与 `review_tasks.id`（两者一致），
`external_ref` 只用于展示与对账；回调里的 `review_item_id` 就用这个 `id`。

级别固定 `L1`（`IP_REVIEW_LEVEL` 可改），`source` 固定 `ip-content-assistant`，
`org_id` / `site_id` 随条目上送，平台侧无需反查。

### 4.2 复核结果回调（平台 → 本模块）

`POST /api/ip/review-callbacks`

```http
X-IP-Signature: t=1764999999,kid=v1,v1=<hex hmac_sha256(secret, "{t}." + raw_body)>
X-IP-Delivery: <平台侧投递 id，重投保持不变>
Content-Type: application/json

{"review_item_id": "…", "org_id": "…", "decision": "approved|rejected", "comment": "…"}
```

- 签名错误、缺失、超出 ±300 秒时间窗、未知 `kid` → **401**，状态不变；
- `decision` 非枚举、驳回不带意见、`org_id`/`review_item_id` 非 UUID → 422；
- 条目不存在或不属于该 `org_id` → 404（不泄漏存在性）；
- 已结算条目再收到回调（同 `delivery_id` 或不同 `delivery_id`）→ 200 `duplicate`，
  不再改状态、不刷新 `reviewed_at`。

**密钥轮换**：`IP_REVIEW_HMAC_SECRET` 是当前密钥，`IP_REVIEW_HMAC_KEY_ID` 是它的编号（如 `v2`）。
轮换期把上一把放进 `IP_REVIEW_HMAC_SECRET_PREVIOUS` + `IP_REVIEW_HMAC_KEY_ID_PREVIOUS`
（编号必须与当前不同，长度同样 ≥32），服务同时接受两个 kid；平台侧切完后移除旧密钥，
此后旧 kid 一律 401。`kid` 与密钥成对匹配——拿新密钥冒充旧 kid 会被拒（401），
不会出现「随便哪个密钥都能验通」。配置只给编号不给密钥、或新旧编号相同，启动即失败。

### 4.3 网关上下文

业务接口（除回调）从请求头取租户上下文：`X-Org-Id`、`X-Site-Id`（UUID，平台网关注入），
查询一律带 `org_id` 过滤，跨组织 id 返回 404。

### 4.4 其它依赖（本单不含，先用桩）

| 依赖 | 处理方式 |
| --- | --- |
| 平台统一复核队列（审核工作台） | `db_stub` / `http_stub`，见 4.1 |
| 平台 IAM（登录态、角色） | 网关注入 `X-Org-Id` / `X-Site-Id`；本单不实现鉴权，按工单约定由网关负责 |
| 内容风控（敏感标记数） | 产出物字段 `sensitive_flag_count` 由内容侧写入，本单只透传，模板值见 `pipeline.SENSITIVE_FLAG_SEED` |
| 小程序端「我的产出」列表 | 本单只提供 JSON 接口，页面由小程序工单实现 |

## 5. 状态机与幂等

```
draft --push_review--> in_review --approved--> approved --(嘉宾确认)--> 可导出发布稿
                                 \--rejected--> rejected --regenerate--> 新版本 draft
```

- `push_review` 对 4 类产出物整体原子：任一条建条目失败即整体回滚，产出物留在 `draft`，
  下一轮重试；已 `in_review` 的复用原 `review_item_id`，不重复建条目；
  已裁决（`approved`/`rejected`）的跳过，需重新生成新版本才会再进队列。
- 重复回调以 `(org_id, review_item_id, delivery_id)` 唯一约束 + `SELECT … FOR UPDATE`
  行锁双重保护；`X-IP-Delivery` 缺失时退化为报文 sha256，平台重投同一报文同样只生效一次。
  该退化的边界：sha256 碰撞概率可忽略，但报文正文任何改动都会换一个幂等键——此时条目已结算，
  仍按 `duplicate` 返回、不二次结算（`tests/test_review_callback.py::test_callback_without_delivery_header_uses_body_digest_idempotency`
  与 `…::test_duplicate_callback_does_not_change_state_twice` 覆盖）。平台侧只要带稳定 `X-IP-Delivery` 就不依赖这条退化。
- 驳回必须带意见，意见写入 `ip_artifacts.review_comment` 并在工作台展示；
  `regenerate` 生成 `version+1` 的 `draft`（旧版本与其意见保留为历史）。

## 6. 采纳率

`GET /api/ip/adoption-rates`（可选 `?site_id=`）：按 4 类产出返回
`total / approved / rejected / in_review / draft / adoption_rate`，另附 `overall`。

口径固定如下，避免各端各算一套：

- 维度：`产出类型（artifact_kind）`，不按项目/版本切分；同一产出的 v1、v2 各算 1 条记录；
- 重新生成的历史版本：被驳回的 v1 与新生成的 v2 是两条独立记录（v1 计 rejected、v2 计其当前状态），
  不做版本折叠，便于评测区分「改稿后是否通过」；
- 分母：该 `org_id`（可选再限 `site_id`）下 `deleted_at IS NULL` 的全部产出物，
  **含 draft / in_review / approved / rejected 四种状态**；软删除的产出物不计入分子分母；
- 分子：`review_status = 'approved'` 的条数；`adoption_rate = approved / total`，无数据时为 0.0；
- 时间窗：不做时间过滤，统计的是当前全量状态；需要「近 N 天」时由看板侧在查询上加 `created_at` 条件，
  接口本身保持全量口径；
- 响应形状：

```json
{"org_id": "…",
 "kinds": [{"kind": "chapter", "label": "章节", "total": 3, "approved": 2,
            "rejected": 1, "in_review": 0, "draft": 0, "adoption_rate": 0.6667}, "…"],
 "overall": {"total": 12, "approved": 8, "adoption_rate": 0.6667}}
```

4 类产出即使一条数据都没有也返回 0 行数值，前端不必补空。

## 7. 交付物验收对照

| 验收原文 | 实现 / 证据 |
| --- | --- |
| 一次完整流水线为 4 类产出各创建 1 条 L1 复核条目（集成测试，复核队列用桩） | `tests/test_pipeline_push.py::test_push_review_creates_four_l1_items`（db_stub + 真实 PG） |
| 签名错误回调返回 401，重复回调不重复修改状态（有测试） | `tests/test_review_callback.py::test_bad_signature_returns_401_and_changes_nothing`、`tests/test_review_callback.py::test_duplicate_callback_does_not_change_state_twice` |
| 路由清单检查脚本确认模块内没有不经复核即可对外发送产出的接口 | `scripts/route_inventory.py`（`evidence/routes.txt`）+ `tests/test_route_inventory.py::test_real_app_has_no_publish_or_send_route`、`tests/test_route_inventory.py::test_injected_publish_route_is_reported` |

## 8. 路由清单检查

```bash
python -m scripts.route_inventory   # 退出码 0 = 无违规
```

审计规则：每条 `/api/ip` 路由必须在 `app/api.py::ROUTE_REGISTRY` 登记用途；
路径不得命中 `publish|send|broadcast|dispatch|notify|forward|outbound|share-external`
（入站回调与导出接口为显式例外）；导出接口必须带 `publish_gated` 标记，即内部调用
`app.export.require_publishable` 强制 `approved + 嘉宾已确认`。测试里注入
`POST /api/ip/artifacts/{id}/publish` 等三条假路由，脚本必须报违规。

9 条已登记路由（`evidence/routes.txt` 为脚本原始输出）：

| 方法 | 路径 | 用途 | 门禁 |
| --- | --- | --- | --- |
| GET | `/api/ip/healthz` | 存活探针 | - |
| POST | `/api/ip/projects` | 建个人 IP 项目 | - |
| GET | `/api/ip/projects/{project_id}/artifacts` | 查看产出物与复核状态 | - |
| POST | `/api/ip/projects/{project_id}/pipeline/push-review` | push_review：4 类产出各 1 条 L1 | - |
| POST | `/api/ip/review-callbacks` | 入站复核结果回调（只接收不发送） | HMAC 签名 |
| GET | `/api/ip/adoption-rates` | 采纳率统计 | - |
| POST | `/api/ip/artifacts/{artifact_id}/guest-confirm` | 登记嘉宾确认 | - |
| POST | `/api/ip/artifacts/{artifact_id}/export` | 导出发布稿（唯一对外出口） | approved + 嘉宾已确认 |
| POST | `/api/ip/artifacts/{artifact_id}/regenerate` | 驳回后重新生成新版本 | 仅 rejected |

禁用动词（大小写不敏感）：`publish`、`send`、`broadcast`、`dispatch`、`notify`、`forward`、
`outbound`、`share-external`、`share_external`、`webhook-out`、`webhook_out`。唯一允许出现的是
入站回调（`review-callbacks`，平台→本模块）与显式登记为 `allow_forbidden` 的项。

## 9. 数据与保密

- 全部测试数据为虚构（`虚构项目`、`虚构嘉宾 A`、模板文案），不含真实个人信息/企业信息；
- 交付物不出现客户名称；
- 无任何向境外发送数据的第三方 SDK；依赖仅 SQLAlchemy/psycopg/Alembic/FastAPI/httpx；
- 配置与密钥只从环境变量读取。

## 10. 证据清单（复跑对照）

| 证据 | 内容 | 关键行 |
| --- | --- | --- |
| `evidence/tests.txt` | `python -m pytest` 全量输出（真实 PostgreSQL 16.9） | 末行 `21 passed`；用例清单见输出 |
| `evidence/routes.txt` | `scripts/route_inventory.py` 输出 | 9 条路由表 + `违规 0 条` + 结论行 |
| `evidence/demo.txt` | 独立演示库上跑 `alembic upgrade head` + `scripts/run_pipeline` | 4 条 L1 条目与采纳率输出 |
| `evidence/ci.txt` | GitHub Actions ci 运行记录 | run URL、`test` 作业 passed（39s） |
| 仓库 | 公开只读代码与提交历史 | https://github.com/laisy25/clawhunt-2338-ip-review-queue |
