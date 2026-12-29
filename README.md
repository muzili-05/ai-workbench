# AI Workbench（通用 Agent 工作台 + 可插拔 AIOps 智能诊断平台）

一个本地优先、面向真实生产观测联动的 AI Agent 工作台：内置受治理 MCP 客户端、双轨 Hybrid RAG 知识库、渐进式 `SKILL.md` 与 CJK 上下文压缩、基于 LangGraph `AsyncSqliteSaver` 的持久状态机，以及可插拔 **AIOps 智能诊断领域**（可直接对接现有线上服务的 Prometheus / Alertmanager 告警与 SOP 知识库）。

## 架构与已实现阶段

| 阶段 | 核心能力 |
| :--- | :--- |
| **Stage 1：平台底座与安全内核** | 纯本地 JSON 配置与前后端白名单隔离、SQLite（WAL/FK/UnitOfWork）+ Alembic 零漂移迁移、异步 Argon2 认证与 Session TTL、统一错误/脱敏观测、原子抢占 Durable Job Runtime + 可断点续传 SSE |
| **Stage 2：双轨解析与 Hybrid RAG** | Markdown / 版面 PDF（PyMuPDF）/ DOCX 双轨解析、正文与 Blob 分离存储、版本化分块、Milvus 过滤下推 + SQLite FTS5 BM25 + RRF + 可降级 Rerank + 三层防僵尸向量清理 |
| **Stage 3：Agent 编排与 MCP 治理** | 可插拔 `DomainRegistry`、官方 MCP SDK（SSE / Streamable HTTP）+ SSRF 拦截 + TTL 缓存 + 同名冲突自动命名空间 + 工具审计、渐进式 `SKILL.md`、CJK 感知滑窗上下文压缩、批量用户反馈 |
| **Stage 4：LangGraph 工作流与 AIOps 领域** | 真实 `AsyncSqliteSaver` 断点恢复与 `interrupt()` / `Command(resume=...)` 人工交互引擎；可插拔 `domains/aiops`：并发连接池 Prometheus v1 / Alertmanager v2 告警聚合与脱敏降级、动态 LLM Plan-Execute-Replan、结构化根因/处置报告、一键沉淀 `diagnostic-case` 知识库闭环 |
| **Stage 5：Vue 3 工作台与契约同步** | Vue 3 + Pinia + 严格 TypeScript 前端、Vite 构建期白名单配置（零后端密钥暴露）、统一 `ApiClient`/`streamSse`（`AbortSignal` + 401 全局登出清理）、rAF 流式渲染、基于 `meta.nav` + `/health` `enabledDomains` 的声明式动态导航、OpenAPI 契约快照防漂移校验 |

## 快速开始

### 1. 初始化本地 JSON 配置

配置仅从本地 JSON 读取（`config/project.json` 与 `config/user.project.json` 已被 `.gitignore` 忽略，禁止提交）：

```bash
cp config/project.template.json config/project.json
cp config/user.project.template.json config/user.project.json
```

### 2. 启动后端与前端

```bash
# 1) 启动可选本地向量库基础设施（Milvus / MinIO / etcd）
docker compose -f infra/compose.yaml up -d

# 2) 初始化并启动 FastAPI 后端（apps/backend）
cd apps/backend
uv sync
uv run alembic upgrade head
uv run uvicorn workbench.api.app:create_app --factory --host 127.0.0.1 --port 8000

# 3) 安装依赖并启动 Vue 3 前端（仓库根目录）
npm install
npm run frontend:dev
```

## 与线上业务系统联动（ResumeAI Prometheus + SOP 案例库实测）

仓库内置了面向 **ResumeAI**（[`muzili-05/ResumeAI`](https://github.com/muzili-05/ResumeAI)）真实 Micrometer 指标的开箱即用联动资产，详见 [integrations/resumeai/README.md](./integrations/resumeai/README.md)：

- **Prometheus 告警规则**：[integrations/resumeai/prometheus-alerts.yml](./integrations/resumeai/prometheus-alerts.yml)（覆盖 `resumeai_ai_client_calls_total`、`resumeai_ai_client_inflight`、`resumeai_ai_fallbacks_total`、`resumeai_rabbit_dlq_operations_total`、`resumeai_rag_searches_total`、`resumeai_ai_output_unsupported_claims_total`、`resumeai_sse_requests_total` 与 `up`）。
- **4 份生产排障 SOP 手册**：`integrations/resumeai/sops/*.md`（熔断/舱壁满载、Transactional Outbox & RabbitMQ DLQ、Qdrant+Ollama RAG、幻觉忠实度与 SSE 故障）。
- **本地真实多进程 HTTP 端到端联调验收脚本**：
  ```bash
  cd apps/backend
  uv run --frozen python ../../integrations/resumeai/verify_live_integration.py
  ```

在 `config/user.project.json` 中启用 AIOps 并指向 ResumeAI 的 Prometheus 端点：

```json
{
  "domains": {
    "aiops": {
      "enabled": true,
      "alertTimeoutSeconds": 5.0,
      "alertSources": [
        {
          "id": "prod-prometheus",
          "type": "prometheus-v1",
          "alertsApi": "http://<your-prometheus-host>:9090/api/v1/alerts"
        }
      ]
    }
  }
}
```

典型闭环路径：
1. 在前端 **知识库与检索** 上传业务排障手册（`knowledgeType = sop`）并自动索引。
2. （可选）在 **MCP 工具治理** 接入真实日志/观测 MCP 服务（零 MCP 亦可基于告警与 SOP 独立运行）。
3. 在 **AIOps 智能诊断** 拉取线上活跃告警，一键触发 Plan-Execute-Replan 诊断并实时查看执行轨迹、证据链与结构化根因报告。
4. 诊断完成后一键 **沉淀为知识库案例**（`diagnostic-case`），后续类似告警自动命中历史案例。

## 质量校验命令

```bash
# 后端：迁移、规范、严格类型、全量测试（含 Alembic 零漂移与 OpenAPI 契约一致性）
cd apps/backend
uv run alembic upgrade head
uv run ruff check .
uv run pyright
uv run pytest -v

# 导出最新 OpenAPI 契约快照（当后端路由/模型变化时）
uv run python scripts/export_openapi.py

# 共享契约 & 前端（仓库根目录；Windows PowerShell 5.1 请使用 npm.cmd）
npm run contracts:typecheck
npm run contracts:test
npm run frontend:typecheck
npm run frontend:test
npm run frontend:build
```
