# Installation & Deployment Guide / 安装与配置指南

## Prerequisites / 环境要求

- **Python 3.10+** with [`uv`](https://docs.astral.sh/uv/) (`>= 0.6`)
- **Node.js 20+** (22 LTS recommended) with `npm`
- *(Optional)* **Docker Desktop / Docker Engine** — only required if you want local Milvus vector search in addition to built-in SQLite FTS5 BM25.

---

## Option A: One-Click Local Demo Sandbox (Recommended First Try)

Starts a self-contained sandbox (Simulated Prometheus v1 alerts + FastAPI backend + 4 pre-indexed SOP runbooks + Vue 3 UI) with **zero configuration**:

```bash
# macOS / Linux
./scripts/demo.sh

# Windows PowerShell
.\scripts\demo.ps1

# If Windows ExecutionPolicy blocks local .ps1 scripts:
powershell -ExecutionPolicy Bypass -File .\scripts\demo.ps1
```

Useful demo flags:
- `--reset` — wipe managed demo DB/blobs/logs inside the verified sandbox directory and re-seed fresh demo data
- `--api-port 8000 --frontend-port 5173 --prom-port 9099` — override default local ports
- `--backend-only` — run simulated Prometheus + FastAPI backend without Vite
- `--inherit-user-llm` — explicitly opt in to inherit the `llm` section from `config/user.project.json`

> Note: By default, the demo sandbox runs **100% offline with zero secrets** using FTS5 BM25 and deterministic SOP-grounded diagnosis. Pass `--inherit-user-llm` only if you want the sandbox to use your local LLM key from `config/user.project.json`.

---

## Option B: Standard Local Setup (With Your Own LLM / Milvus / Prometheus)

### 1. Create Local Configuration Files

Configuration is loaded strictly from local JSON files (`config/project.json` and `config/user.project.json`), both gitignored so secrets are never committed:

```bash
cp config/project.template.json config/project.json
cp config/user.project.template.json config/user.project.json
```

Edit `config/user.project.json` to enable your LLM provider and (optionally) AIOps Prometheus sources:

```json
{
  "llm": {
    "apiKey": "your-openai-compatible-api-key",
    "baseUrl": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "chatModel": "qwen-plus",
    "fastModel": "qwen-turbo",
    "embeddingModel": "text-embedding-v3"
  },
  "domains": {
    "aiops": {
      "enabled": true,
      "alertTimeoutSeconds": 5.0,
      "alertSources": [
        {
          "id": "prod-prometheus",
          "type": "prometheus-v1",
          "alertsApi": "http://127.0.0.1:9090/api/v1/alerts"
        }
      ]
    }
  }
}
```

### 2. *(Optional)* Start Local Milvus Infrastructure

```bash
docker compose -f infra/compose.yaml up -d
```

> Without Milvus, Hybrid RAG automatically degrades cleanly to SQLite FTS5 BM25 lexical search with transparent `degraded: true` and warning metadata.

### 3. Install & Start Backend

```bash
cd apps/backend
uv sync --locked
uv run --frozen alembic upgrade head
uv run --frozen uvicorn workbench.api.app:create_app --factory --host 127.0.0.1 --port 8000
```

### 4. Install & Start Vue 3 Frontend

From repository root:

```bash
npm install
npm run frontend:dev
```

Open `http://127.0.0.1:5173`.

---

## Troubleshooting

- **Windows PowerShell ExecutionPolicy blocks `npm` (`npm.ps1`)**: Use `npm.cmd` (for example `npm.cmd run frontend:dev`), or run `.\scripts\demo.ps1` which invokes `npm.cmd` automatically.
- **Port already in use (`8000`, `5173`, `9099`)**: Stop the existing process or pass `--api-port`, `--frontend-port`, `--prom-port` to `scripts/demo_sandbox.py`.
- **OpenAPI schema changed after editing backend routers**: Regenerate the contract snapshot before running tests:
  ```bash
  cd apps/backend
  uv run --frozen python scripts/export_openapi.py
  ```
