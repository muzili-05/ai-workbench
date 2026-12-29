<div align="center">

# AI Workbench

**Local-First AI Agent Workbench & Pluggable AIOps Diagnosis Platform**

Turn live Prometheus alerts and internal SOP runbooks into evidence-backed root cause analysis — with governed MCP tools, Hybrid RAG, and crash-resumable LangGraph workflows.

**English** | **[简体中文](./README.zh-CN.md)**

[![CI](https://github.com/muzili-05/ai-workbench/actions/workflows/ci.yml/badge.svg)](https://github.com/muzili-05/ai-workbench/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](./apps/backend/pyproject.toml)
[![Vue 3 + TypeScript](https://img.shields.io/badge/Frontend-Vue%203%20%2B%20TS-42b883.svg)](./apps/frontend/package.json)

</div>

---

## Live Demo: Simulated Incident -> Alert -> SOP Evidence -> Root Cause -> Knowledge Loop

Watch the full end-to-end flow running live on the zero-config demo sandbox (Simulated Prometheus v1 alerts -> FastAPI + LangGraph `Plan-Execute-Replan` -> Hybrid RAG SOP retrieval -> Structured Root Cause & Remediation -> Promote to `diagnostic-case` -> Retrieve in Knowledge Base):

![AI Workbench AIOps Live Demo](docs/media/aiops-live-demo.gif)

> Recorded H.264 walkthrough video (`1120×736`): [`docs/media/aiops-live-demo.mp4`](docs/media/aiops-live-demo.mp4)

---

## Try It Locally in 60 Seconds (Zero Docker · Zero API Keys Required)

No Milvus, no Prometheus setup, and no LLM API key required to try the full workbench. One command boots a simulated Prometheus v1 alert server, FastAPI backend, pre-indexed SOP knowledge base, and the Vue 3 UI:

```bash
git clone https://github.com/muzili-05/ai-workbench.git
cd ai-workbench

# macOS / Linux
./scripts/demo.sh

# Windows PowerShell
.\scripts\demo.ps1
# (If Windows ExecutionPolicy blocks .ps1: powershell -ExecutionPolicy Bypass -File .\scripts\demo.ps1)
```

Once the terminal prints `AI Workbench + AIOps Demo Sandbox is READY!`:

1. Open **`http://127.0.0.1:5173`** and sign in with **`demo@ai-workbench.local`** / **`DemoPass123!`**.
2. Click **`AIOps 智能诊断`** in the left sidebar — 3 simulated live Prometheus alerts are already firing.
3. Click **`一键诊断`** on `ResumeAiRabbitDlqOperationsDetected` to watch live SSE step execution, SOP evidence matching, and structured root-cause reporting.
4. Click **`沉淀为知识库案例`** and jump to **`知识库与检索`** to search `"RabbitMQ 死信队列 Outbox"` and see both the SOP and your newly promoted case ranked with explainable scores.

> Want to plug in your own OpenAI-compatible LLM (Qwen / DeepSeek / OpenAI) or Milvus? See **[docs/INSTALLATION.md](./docs/INSTALLATION.md)**.

---

## What It Actually Looks Like

### 1. Live Prometheus / Alertmanager Aggregation & One-Click Diagnosis
Concurrently polls `prometheus-v1` and `alertmanager-v2` sources over a pooled HTTP client with response size caps and credential-safe error degradation.

![Active Alerts Dashboard](docs/media/screenshot-alerts.png)

### 2. Evidence-Backed Structured Root Cause & Remediation
Every diagnosis runs on a real LangGraph `StateGraph` (`planner -> executor -> replanner -> reporter`) backed by `AsyncSqliteSaver`, recording execution steps, evidence IDs, and structured root cause + actionable remediation without fabricating logs.

![Structured AIOps Diagnosis Report](docs/media/screenshot-aiops.png)

### 3. Dual-Track Document Ingestion & Explainable Hybrid RAG
Parses Markdown/text (`structured_text`) and layout-aware PDF/DOCX (`rich_layout`), fuses Milvus vector recall + SQLite FTS5 BM25 via RRF + degradable Rerank, and protects against zombie vectors with versioned chunk commits.

![Hybrid RAG Knowledge Playground](docs/media/screenshot-knowledge.png)

### 4. Governed MCP Tool Connections (SSRF Guard + Namespacing + Audits)
Supports official MCP SDK (`sse` and `streamable_http`) with strict SSRF private/loopback/path-traversal blocking, TTL discovery cache, automatic `mcp__<slug>__<tool>` collision namespacing, secret header redaction, and full `tool_call_audits`.

![MCP Governance Console](docs/media/screenshot-mcp.png)

---

## Core Engineering Highlights

- **Crash-Resumable Durable Engine**: SQLite (WAL + FK + `UnitOfWork`) + atomic `UPDATE ... RETURNING` job leases + LangGraph `AsyncSqliteSaver` with lease-owner fencing (prevents split-brain writes on lease expiry) and `interrupt()` / `Command(resume=...)` human-in-the-loop pause & resume.
- **Zero-Leakage Configuration & Auth**: Pure local JSON config (`config/project.json` + `config/user.project.json`, gitignored), build-time Vite allowlist exposing only `{ title, apiBaseUrl }`, async Argon2 password hashing, SHA-256 session tokens with TTL, and frontend `sessionEpoch` + `authOpSeq` isolation across logouts and 401s.
- **Real Production Service Integration Ready**: Ships with [`integrations/resumeai/`](./integrations/resumeai/README.md) — Prometheus alerting rules, 4 SOP runbooks, and a multi-process live HTTP integration verifier (`verify_live_integration.py`) aligned with [`muzili-05/ResumeAI`](https://github.com/muzili-05/ResumeAI).
- **Contract-Tested End-to-End**: Shared `@workbench/api-contracts` TypeScript package + committed [`openapi.json`](./packages/api-contracts/openapi.json) drift guard + GitHub Actions CI verifying backend (`ruff`, strict `pyright`, 78 `pytest` cases, live multi-process verifier), contracts (6 tests), and Vue 3 frontend (`vue-tsc`, 16 `vitest` cases, production Vite build).

---

## Architecture Overview

```text
apps/
  backend/                FastAPI, SQLAlchemy 2 + Alembic, LangGraph, MCP SDK, Hybrid RAG
  frontend/               Vue 3, Pinia, strict TypeScript, rAF SSE streaming, declarative nav
packages/
  api-contracts/          Shared HTTP/Error/SSE TypeScript contracts + OpenAPI snapshot
integrations/
  resumeai/               Real Prometheus alert rules, 4 SOP runbooks, live HTTP E2E verifier
scripts/
  demo_sandbox.py         Zero-config one-click demo runner (Simulated Prom + API + Seed + UI)
  demo.sh / demo.ps1      Cross-platform one-click demo launchers
infra/
  compose.yaml            Optional local Milvus / MinIO / etcd stack
```

---

## Verification & Documentation

- **Full Installation & Production Config**: [docs/INSTALLATION.md](./docs/INSTALLATION.md)
- **Real Service Integration Guide (ResumeAI + Prometheus)**: [integrations/resumeai/README.md](./integrations/resumeai/README.md)
- **Run All Checks Locally**:
  ```bash
  # Backend (Ruff, strict Pyright, Alembic + 78 pytest tests, live multi-process E2E)
  cd apps/backend
  uv sync --locked
  uv run --frozen ruff check .
  uv run --frozen pyright
  uv run --frozen pytest -v
  uv run --frozen python ../../integrations/resumeai/verify_live_integration.py

  # Shared contracts & Vue 3 frontend (repo root)
  npm ci
  npm run contracts:typecheck && npm run contracts:test
  npm run frontend:typecheck && npm run frontend:test && npm run frontend:build
  ```

## License

Released under the [MIT License](./LICENSE).
