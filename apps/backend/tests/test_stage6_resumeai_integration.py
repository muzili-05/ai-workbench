"""Stage 6 tests: ResumeAI Prometheus alert rules, SOP pack, and live HTTP AIOps integration."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

import yaml
from httpx import ASGITransport, AsyncClient

from tests.conftest import (
    DeterministicEmbeddingProvider,
    MutableClock,
    StubChatModelProvider,
    StubMcpTransport,
    StubRerankProvider,
    make_test_config,
    run_alembic_upgrade,
    stub_public_dns_resolver,
)
from workbench.api.app import create_app
from workbench.api.container import build_app_container
from workbench.config import AiopsDomainSettings, AlertSourceSettings
from workbench.documents.blob_store import LocalFileBlobStore
from workbench.domains.aiops.alerts import HttpAlertProvider
from workbench.retrieval.vector_store import InMemoryVectorStore

REPO_ROOT = Path(__file__).resolve().parents[3]
RESUMEAI_INTEGRATION_DIR = REPO_ROOT / "integrations" / "resumeai"
PROM_ALERTS_FILE = RESUMEAI_INTEGRATION_DIR / "prometheus-alerts.yml"
SOPS_DIR = RESUMEAI_INTEGRATION_DIR / "sops"

EXPECTED_RESUMEAI_METRICS: tuple[str, ...] = (
    "resumeai_ai_client_calls_total",
    "resumeai_ai_client_inflight",
    "resumeai_ai_fallbacks_total",
    "resumeai_rabbit_dlq_operations_total",
    "resumeai_rag_searches_total",
    "resumeai_ai_output_unsupported_claims_total",
    "resumeai_sse_requests_total",
)


def test_resumeai_prometheus_alert_rules_and_sops_are_consistent() -> None:
    assert PROM_ALERTS_FILE.exists(), "Missing integrations/resumeai/prometheus-alerts.yml"
    raw_text = PROM_ALERTS_FILE.read_text(encoding="utf-8")
    parsed: Any = yaml.safe_load(raw_text)
    assert isinstance(parsed, dict)
    parsed_map = cast(dict[str, Any], parsed)
    groups = cast(list[dict[str, Any]], parsed_map["groups"])
    assert len(groups) == 1
    rules = cast(list[dict[str, Any]], groups[0]["rules"])
    assert len(rules) >= 7

    for metric in EXPECTED_RESUMEAI_METRICS:
        assert metric in raw_text, f"Alert rules missing ResumeAI metric: {metric}"

    sop_names = {p.name for p in SOPS_DIR.glob("*.md")}
    assert len(sop_names) == 4
    for rule in rules:
        labels = cast(dict[str, Any], rule["labels"])
        annotations = cast(dict[str, Any], rule["annotations"])
        assert labels["project"] == "resumeai"
        assert labels["severity"] in {"critical", "high", "warning", "info"}
        assert labels["service"]
        runbook = str(annotations["runbook"])
        assert runbook in sop_names, f"Alert '{rule['alert']}' references missing SOP '{runbook}'"


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def test_resumeai_live_prometheus_http_to_aiops_diagnosis_and_case_loop(
    tmp_path: Path,
) -> None:
    """Real TCP HTTP Prometheus v1 alert server -> AI Workbench AIOps diagnosis -> KB case loop."""
    prom_payload = {
        "status": "success",
        "data": {
            "alerts": [
                {
                    "labels": {
                        "alertname": "ResumeAiRabbitDlqOperationsDetected",
                        "severity": "critical",
                        "service": "resume-worker",
                        "project": "resumeai",
                        "queue": "resume.parse.dlq",
                    },
                    "annotations": {
                        "summary": (
                            "RabbitMQ 简历解析死信队列产生异常操作 (resume.parse.dlq / dead_letter)"
                        ),
                        "runbook": "02-rabbitmq-outbox-dlq-sop.md",
                    },
                    "state": "firing",
                    "activeAt": "2026-01-05T02:00:00Z",
                }
            ]
        },
    }

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps(prom_payload, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            _ = (format, args)

    port = _find_free_port()
    prom_server = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    thread = threading.Thread(target=prom_server.serve_forever, daemon=True)
    thread.start()

    db_file = tmp_path / "resumeai_integration.sqlite3"
    run_alembic_upgrade(db_file)
    checkpoint_db = tmp_path / "checkpoints.sqlite3"
    blob_root = tmp_path / "blobs"
    cfg = make_test_config(
        f"sqlite+aiosqlite:///{db_file.as_posix()}",
        blob_dir=str(blob_root),
        checkpoint_db_path=str(checkpoint_db),
        aiops_enabled=True,
    )
    alert_source = AlertSourceSettings(
        id="resumeai-live-prom",
        type="prometheus-v1",
        alerts_api=f"http://127.0.0.1:{port}/api/v1/alerts",
    )
    cfg = cfg.__class__(
        app=cfg.app,
        backend=cfg.backend,
        auth=cfg.auth,
        jobs=cfg.jobs,
        frontend=cfg.frontend,
        llm=cfg.llm,
        vector_store=cfg.vector_store,
        documents=cfg.documents,
        mcp=cfg.mcp,
        chat=cfg.chat,
        workflows=cfg.workflows,
        aiops=AiopsDomainSettings(enabled=True, alert_sources=(alert_source,)),
        raw=cfg.raw,
    )

    container = build_app_container(
        config=cfg,
        blob_store=LocalFileBlobStore(blob_root),
        vector_store=InMemoryVectorStore(),
        embedding_provider=DeterministicEmbeddingProvider(dimensions=64, configured=True),
        rerank_provider=StubRerankProvider(configured=False),
        chat_model=StubChatModelProvider(configured=False),
        mcp_transport=StubMcpTransport(),
        mcp_resolver=stub_public_dns_resolver,
        alert_provider=HttpAlertProvider((alert_source,), timeout_seconds=5.0),
        checkpointer_db_path=checkpoint_db,
        clock=MutableClock(),
    )
    await container.startup()
    app = create_app(container=container)

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://testserver",
        ) as client:
            reg = await client.post(
                "/auth/register",
                json={
                    "email": "resumeai_sre@example.com",
                    "password": "Password123!",
                    "displayName": "ResumeAI SRE",
                },
            )
            assert reg.status_code == 201
            headers = {"Authorization": f"Bearer {reg.json()['data']['accessToken']}"}

            kb = await client.post(
                "/knowledge-bases",
                headers=headers,
                json={"name": "ResumeAI SOP", "domain": "aiops", "description": "SOPs"},
            )
            assert kb.status_code == 201
            kb_id = kb.json()["data"]["id"]

            for sop_path in sorted(SOPS_DIR.glob("*.md")):
                up = await client.post(
                    f"/knowledge-bases/{kb_id}/documents",
                    headers=headers,
                    data={"knowledgeType": "sop", "autoIndex": "true"},
                    files={"file": (sop_path.name, sop_path.read_bytes(), "text/markdown")},
                )
                assert up.status_code == 201, up.text
                job_id = up.json()["data"]["job"]["id"]
                for _ in range(100):
                    j = (await client.get(f"/jobs/{job_id}", headers=headers)).json()["data"]
                    if j["status"] == "succeeded":
                        break
                    await asyncio.sleep(0.05)

            alerts_resp = await client.get("/aiops/alerts/active", headers=headers)
            assert alerts_resp.status_code == 200
            alerts = alerts_resp.json()["data"]["alerts"]
            assert len(alerts) == 1
            alert = alerts[0]
            assert alert["name"] == "ResumeAiRabbitDlqOperationsDetected"
            assert alert["service"] == "resume-worker"

            created = await client.post(
                "/aiops/diagnostics",
                headers=headers,
                json={"alert": alert},
            )
            assert created.status_code == 202
            run_id = created.json()["data"]["run"]["id"]

            detail: dict[str, Any] = {}
            for _ in range(120):
                resp = await client.get(f"/aiops/diagnostics/{run_id}", headers=headers)
                detail = resp.json()["data"]
                if detail["run"]["status"] == "succeeded":
                    break
                await asyncio.sleep(0.05)
            assert detail["run"]["status"] == "succeeded"
            assert any(
                ev["sourceType"] == "knowledge"
                and "02-rabbitmq-outbox-dlq-sop.md" in ev["title"]
                for ev in detail["evidence"]
            )
            assert detail["report"]["structured"]["rootCause"]
            assert len(detail["report"]["structured"]["remediation"]) >= 1

            save_resp = await client.post(
                f"/aiops/diagnostics/{run_id}:save-to-knowledge",
                headers=headers,
                json={"knowledgeBaseId": kb_id},
            )
            assert save_resp.status_code == 201
            saved_doc_id = save_resp.json()["data"]["document"]["id"]
            save_job_id = save_resp.json()["data"]["job"]["id"]
            for _ in range(100):
                j = (await client.get(f"/jobs/{save_job_id}", headers=headers)).json()["data"]
                if j["status"] == "succeeded":
                    break
                await asyncio.sleep(0.05)

            search = await client.post(
                "/retrieval/search",
                headers=headers,
                json={
                    "query": "ResumeAiRabbitDlqOperationsDetected Outbox 死信队列",
                    "knowledgeBaseIds": [kb_id],
                    "knowledgeTypes": ["diagnostic-case"],
                    "topK": 3,
                },
            )
            assert search.status_code == 200
            assert any(
                hit["documentId"] == saved_doc_id for hit in search.json()["data"]["hits"]
            )
    finally:
        await container.shutdown()
        prom_server.shutdown()
        prom_server.server_close()


def test_one_click_demo_sandbox_seed_only_runs_cleanly(tmp_path: Path) -> None:
    """Ensure the demo sandbox seeds offline with zero API keys, succeeds with report, and exits."""
    demo_dir = tmp_path / "demo_sandbox_test"
    api_port = _find_free_port()
    prom_port = _find_free_port()
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "demo_sandbox.py"),
            "--seed-only",
            "--reset",
            "--demo-dir",
            str(demo_dir),
            "--api-port",
            str(api_port),
            "--prom-port",
            str(prom_port),
        ],
        cwd=REPO_ROOT / "apps" / "backend",
        capture_output=True,
        text=True,
        timeout=45,
        check=True,
    )
    output_json = json.loads(proc.stdout.strip())
    assert output_json["ok"] is True
    assert output_json["uploadedSops"] == 4
    assert output_json["sampleRunId"]
    assert output_json["sampleRunStatus"] == "succeeded"
    assert output_json["hasSampleReport"] is True
    assert (demo_dir / ".ai-workbench-demo-sandbox").is_file()
    demo_cfg = json.loads((demo_dir / "project.demo.json").read_text(encoding="utf-8"))
    assert demo_cfg["llm"]["apiKey"] == ""


def test_demo_sandbox_reset_refuses_unmarked_dir_and_port_conflicts(tmp_path: Path) -> None:
    """Ensure normal/--reset runs refuse unmarked dirs, preserve hardlinks, and reject bad ports."""
    foreign_dir = tmp_path / "unrelated_user_data"
    (foreign_dir / "blobs").mkdir(parents=True)
    precious = foreign_dir / "blobs" / "personal.txt"
    precious.write_text("important-user-data", encoding="utf-8")

    # Normal run (WITHOUT --reset) must refuse to claim an unmarked non-empty directory.
    normal_proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "demo_sandbox.py"),
            "--seed-only",
            "--demo-dir",
            str(foreign_dir),
            "--api-port",
            str(_find_free_port()),
            "--prom-port",
            str(_find_free_port()),
        ],
        cwd=REPO_ROOT / "apps" / "backend",
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert normal_proc.returncode != 0
    assert not (foreign_dir / ".ai-workbench-demo-sandbox").exists()
    assert precious.exists() and precious.read_text(encoding="utf-8") == "important-user-data"

    # --reset must also refuse an unmarked directory.
    reset_proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "demo_sandbox.py"),
            "--seed-only",
            "--reset",
            "--demo-dir",
            str(foreign_dir),
            "--api-port",
            str(_find_free_port()),
            "--prom-port",
            str(_find_free_port()),
        ],
        cwd=REPO_ROOT / "apps" / "backend",
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert reset_proc.returncode != 0
    assert precious.exists() and precious.read_text(encoding="utf-8") == "important-user-data"

    # Sibling user.project.json in sandbox dir must NEVER be merged into demo backend config,
    # and hardlinked project.demo.json must be atomically replaced without mutating the target.
    iso_dir = tmp_path / "isolated_sandbox"
    iso_dir.mkdir()
    (iso_dir / ".ai-workbench-demo-sandbox").write_text(
        "ai-workbench-demo-sandbox\n", encoding="utf-8"
    )
    (iso_dir / "user.project.json").write_text(
        json.dumps(
            {
                "domains": {"aiops": {"enabled": False}},
                "llm": {
                    "apiKey": "sk-sibling-poison",
                    "baseUrl": "http://127.0.0.1:1/poison",
                    "chatModel": "broken-model",
                },
            }
        ),
        encoding="utf-8",
    )
    hardlink_origin = tmp_path / "hardlink_origin.txt"
    hardlink_origin.write_text("do-not-overwrite", encoding="utf-8")
    os.link(hardlink_origin, iso_dir / "project.demo.json")

    iso_proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "demo_sandbox.py"),
            "--seed-only",
            "--demo-dir",
            str(iso_dir),
            "--api-port",
            str(_find_free_port()),
            "--prom-port",
            str(_find_free_port()),
        ],
        cwd=REPO_ROOT / "apps" / "backend",
        capture_output=True,
        text=True,
        timeout=45,
        check=True,
    )
    iso_json = json.loads(iso_proc.stdout.strip())
    assert iso_json["ok"] is True
    assert iso_json["sampleRunStatus"] == "succeeded"
    assert hardlink_origin.read_text(encoding="utf-8") == "do-not-overwrite"

    dup_port = _find_free_port()
    conflict_proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "demo_sandbox.py"),
            "--seed-only",
            "--demo-dir",
            str(tmp_path / "conflict_demo"),
            "--api-port",
            str(dup_port),
            "--prom-port",
            str(dup_port),
        ],
        cwd=REPO_ROOT / "apps" / "backend",
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert conflict_proc.returncode != 0

