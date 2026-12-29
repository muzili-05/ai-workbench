"""Stage 5 contract test: OpenAPI schema snapshot parity & public frontend config hygiene."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI

REPO_ROOT = Path(__file__).resolve().parents[3]
OPENAPI_SNAPSHOT_PATH = REPO_ROOT / "packages" / "api-contracts" / "openapi.json"

REQUIRED_API_ROUTES: tuple[tuple[str, str], ...] = (
    ("/health", "get"),
    ("/ready", "get"),
    ("/metrics", "get"),
    ("/auth/register", "post"),
    ("/auth/login", "post"),
    ("/auth/me", "get"),
    ("/auth/logout", "post"),
    ("/auth/logout-all", "post"),
    ("/jobs", "get"),
    ("/jobs/{job_id}:stream", "get"),
    ("/jobs/{job_id}:cancel", "post"),
    ("/knowledge-bases", "get"),
    ("/knowledge-bases", "post"),
    ("/knowledge-bases/{kb_id}/documents", "post"),
    ("/knowledge-bases/{kb_id}/documents/{doc_id}:index", "post"),
    ("/retrieval/search", "post"),
    ("/chat/sessions", "get"),
    ("/chat/sessions", "post"),
    ("/chat/sessions/{session_id}/messages:stream", "post"),
    ("/chat/sessions/{session_id}:compact", "post"),
    ("/chat/prompts", "get"),
    ("/chat/skills", "get"),
    ("/mcp/connections", "get"),
    ("/mcp/connections/{connection_id}:check", "post"),
    ("/feedback", "put"),
    ("/feedback:batch-query", "post"),
    ("/workflows/runs", "get"),
    ("/workflows/runs/{run_id}:stream", "get"),
    ("/workflows/runs/{run_id}:resume", "post"),
    ("/workflows/runs/{run_id}:cancel", "post"),
    ("/aiops/alerts/active", "get"),
    ("/aiops/diagnostics", "get"),
    ("/aiops/diagnostics", "post"),
    ("/aiops/diagnostics/{run_id}:stream", "get"),
    ("/aiops/diagnostics/{run_id}:save-to-knowledge", "post"),
)


def test_openapi_schema_matches_committed_contract_snapshot(app: FastAPI) -> None:
    live_schema: dict[str, Any] = app.openapi()
    live_paths = live_schema.get("paths", {})
    for path, method in REQUIRED_API_ROUTES:
        assert path in live_paths, f"Missing OpenAPI path: {path}"
        assert method in live_paths[path], f"Missing method {method.upper()} on {path}"

    assert OPENAPI_SNAPSHOT_PATH.exists(), (
        "packages/api-contracts/openapi.json missing; run apps/backend/scripts/export_openapi.py"
    )
    committed = json.loads(OPENAPI_SNAPSHOT_PATH.read_text(encoding="utf-8"))
    assert live_schema == committed, (
        "OpenAPI schema drifted from packages/api-contracts/openapi.json. "
        "Re-run apps/backend/scripts/export_openapi.py and sync frontend contracts."
    )
