<div align="center">

# AI Workbench

**本地优先的 AI Agent 工作台与可插拔 AIOps 智能诊断平台**

将实时 Prometheus 告警与团队排障 SOP 手册转化为**有证据链支撑的根因分析与处置建议**——内置受治理 MCP 工具网关、可解释 Hybrid RAG 与支持断点恢复的 LangGraph 持久工作流。

**[English](./README.md)** | **简体中文**

[![CI](https://github.com/muzili-05/ai-workbench/actions/workflows/ci.yml/badge.svg)](https://github.com/muzili-05/ai-workbench/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](./apps/backend/pyproject.toml)
[![Vue 3 + TypeScript](https://img.shields.io/badge/Frontend-Vue%203%20%2B%20TS-42b883.svg)](./apps/frontend/package.json)

</div>

---

## 30 秒看懂效果：故障告警 → 证据检索 → 根因诊断 → 案例回流

下面是一键演示沙箱的**真实运行录制**（模拟 Prometheus v1 告警 → FastAPI + LangGraph `Plan-Execute-Replan` → Hybrid RAG 检索排障 SOP → 输出结构化根因与恢复建议 → 一键沉淀 `diagnostic-case` 案例并在知识库中重新召回）：

![AI Workbench AIOps 真实演示](docs/media/aiops-live-demo.gif)

> 完整 H.264 演示视频（`1120×736`）：[`docs/media/aiops-live-demo.mp4`](docs/media/aiops-live-demo.mp4)

---

## 60 秒零门槛体验（无需 Docker · 无需云服务 · 无需 API Key）

无需预先部署 Milvus、Prometheus 或配置大模型密钥。一条命令自动拉起模拟 Prometheus 告警源、FastAPI 后端、4 份预索引 SOP 手册、示例诊断记录和 Vue 3 工作台前端：

```bash
git clone https://github.com/muzili-05/ai-workbench.git
cd ai-workbench

# macOS / Linux
./scripts/demo.sh

# Windows PowerShell
.\scripts\demo.ps1
# （若 Windows 策略禁止本地 .ps1：powershell -ExecutionPolicy Bypass -File .\scripts\demo.ps1）
```

终端提示 `AI Workbench + AIOps Demo Sandbox is READY!` 后：

1. 浏览器打开 **`http://127.0.0.1:5173`**，使用预置账号 **`demo@ai-workbench.local`** / **`DemoPass123!`** 登录。
2. 点击左侧 **`AIOps 智能诊断`**，即可看到 3 条模拟线上 Prometheus 实时告警。
3. 点击 `ResumeAiRabbitDlqOperationsDetected` 卡片上的 **`一键诊断`**，实时观察 SSE 推送执行轨迹、命中的 SOP 证据链与结构化根因建议。
4. 点击 **`沉淀为知识库案例`**，切换到 **`知识库与检索`** 搜索 `"RabbitMQ 死信队列 Outbox"`，即可验证原 SOP 与刚沉淀的故障案例同时被可解释评分命中。

> 需要接入真实大模型（Qwen / DeepSeek / OpenAI）、Milvus 或生产 Prometheus？详见 **[安装与生产配置指南 (docs/INSTALLATION.md)](./docs/INSTALLATION.md)**。

---

## 真实工作台截图

### 1. Prometheus / Alertmanager 活跃告警聚合与一键诊断
单连接池并发拉取 `prometheus-v1` 与 `alertmanager-v2` 告警源，支持体积/超时上限与单源故障脱敏降级（不泄露查询凭据）。

![活跃告警看板](docs/media/screenshot-alerts.png)

### 2. 结构化根因报告、动态执行轨迹与证据链
基于真实 LangGraph `StateGraph` + `AsyncSqliteSaver` 执行 `planner → executor → replanner → reporter`，所有步骤、证据 ID 与根因/处置建议均持久化可回溯，零伪造日志。

![结构化 AIOps 诊断报告](docs/media/screenshot-aiops.png)

### 3. 双轨文档入库与可解释 Hybrid RAG 检索台
支持 Markdown / 文本（`structured_text`）与版面 PDF / DOCX（`rich_layout`）双轨解析，融合 Milvus 过滤下推 + SQLite FTS5 BM25 + RRF + 可降级 Rerank，带版本化索引三层防僵尸向量。

![Hybrid RAG 知识库检索台](docs/media/screenshot-knowledge.png)

### 4. 受治理 MCP 工具管理（SSRF 防护 + 自动命名空间 + 审计）
支持官方 MCP SDK（`sse` / `streamable_http`），内置私网/回环/路径穿越 SSRF 拦截、TTL 发现缓存、同名工具自动 `mcp__<slug>__<tool>` 隔离、跨源修改自动清密与全量工具审计。

![MCP 工具治理台](docs/media/screenshot-mcp.png)

---

## 核心工程能力一览

- **抗崩溃持久化编排**：SQLite（WAL / FK / `UnitOfWork`）+ 原子租约抢占任务引擎 + LangGraph `AsyncSqliteSaver` 断点恢复、`expected_lease_owner` 租约围栏防脑裂，以及 `interrupt()` / `Command(resume=...)` 人工交互暂停恢复。
- **端到端安全隔离**：纯本地 JSON 配置隔离（不读 `.env`）、Vite 构建期白名单防后端密钥泄露、异步 Argon2 密码哈希、SHA-256 Session Token、前端 `sessionEpoch` + `authOpSeq` 防止登出/401 跨账号状态污染。
- **面向真实生产系统联动**：内置 [`integrations/resumeai/`](./integrations/resumeai/README.md) 联调包，直接对接生产级 Java 服务 [`muzili-05/ResumeAI`](https://github.com/muzili-05/ResumeAI) 的 Prometheus 指标告警规则、4 份排障 SOP 手册与多进程 HTTP 实测脚本。
- **严格契约与持续集成**：前后端共享 `@workbench/api-contracts` + [`openapi.json`](./packages/api-contracts/openapi.json) 零漂移校验，GitHub Actions CI 全自动验证后端（Ruff / Strict Pyright / 78 项 pytest / 多进程实测）、契约（6 项）与前端（`vue-tsc` / 16 项 Vitest / Vite 生产构建）。

---

## 仓库目录结构

```text
apps/
  backend/                FastAPI、SQLAlchemy 2 + Alembic、LangGraph、MCP SDK、Hybrid RAG
  frontend/               Vue 3、Pinia、严格 TypeScript、rAF 流式渲染、声明式动态导航
packages/
  api-contracts/          前后端共享 HTTP / 错误码 / SSE TypeScript 契约与 OpenAPI 快照
integrations/
  resumeai/               面向 ResumeAI 的 Prometheus 告警规则、4 份 SOP 与多进程联调脚本
scripts/
  demo_sandbox.py         一键零配置演示沙箱（模拟 Prometheus + 后端 + 自动播种 + 前端）
  demo.sh / demo.ps1      macOS / Linux / Windows 一键启动脚本
infra/
  compose.yaml            可选本地 Milvus / MinIO / etcd 基础设施编排
```

---

## 文档与本地验证命令

- **详细安装与生产接入文档**：[docs/INSTALLATION.md](./docs/INSTALLATION.md)
- **真实业务联动指南（ResumeAI + Prometheus）**：[integrations/resumeai/README.md](./integrations/resumeai/README.md)
- **本地全量验证**：
  ```bash
  # 后端检查与测试
  cd apps/backend
  uv sync --locked
  uv run --frozen ruff check .
  uv run --frozen pyright
  uv run --frozen pytest -v
  uv run --frozen python ../../integrations/resumeai/verify_live_integration.py

  # 共享契约与前端检查（仓库根目录；Windows PowerShell 5.1 请使用 npm.cmd）
  npm ci
  npm run contracts:typecheck && npm run contracts:test
  npm run frontend:typecheck && npm run frontend:test && npm run frontend:build
  ```

## 开源许可证

本项目基于 [MIT License](./LICENSE) 开源。
