"""Real live multi-process HTTP end-to-end integration verifier: ResumeAI Alerts -> AI Workbench."""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "apps" / "backend"
INTEGRATION_DIR = Path(__file__).resolve().parent
SOPS_DIR = INTEGRATION_DIR / "sops"

SAMPLE_RESUMEAI_ALERTS: dict[str, Any] = {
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
                    "description": (
                        "简历异步解析重试耗尽进入死信队列或 Outbox 投递异常，请排查 PDFBox、"
                        "AI 解析超时与幂等状态机。"
                    ),
                    "runbook": "02-rabbitmq-outbox-dlq-sop.md",
                },
                "state": "firing",
                "activeAt": "2026-01-05T02:00:00Z",
                "generatorURL": "http://prometheus:9090/graph?g0.expr=resumeai_rabbit_dlq_operations_total",
            },
            {
                "labels": {
                    "alertname": "ResumeAiClientBulkheadBusy",
                    "severity": "critical",
                    "service": "career-service",
                    "project": "resumeai",
                    "endpoint": "/internal/v1/resume/parse",
                    "result": "busy",
                },
                "annotations": {
                    "summary": (
                        "career-service 调用 career-ai-service 出现并发满载或超时 (busy)"
                    ),
                    "runbook": "01-ai-fallback-and-bulkhead-sop.md",
                },
                "state": "firing",
                "activeAt": "2026-01-05T02:01:00Z",
            },
        ]
    },
}


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _start_prometheus_v1_server(port: int) -> ThreadingHTTPServer:
    class _PromHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.startswith("/api/v1/alerts"):
                body = json.dumps(SAMPLE_RESUMEAI_ALERTS, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            _ = (format, args)

    server = ThreadingHTTPServer(("127.0.0.1", port), _PromHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def _wait_for_http_ready(base_url: str, *, timeout_seconds: float = 20.0) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            resp = httpx.get(f"{base_url}/ready", timeout=2.0)
            if resp.status_code == 200 and resp.json()["data"]["ready"] is True:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.25)
    raise RuntimeError(f"AI Workbench backend at {base_url} did not become ready in time.")


def _wait_for_job(client: httpx.Client, headers: dict[str, str], job_id: str) -> None:
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        resp = client.get(f"/jobs/{job_id}", headers=headers)
        resp.raise_for_status()
        status = resp.json()["data"]["status"]
        if status == "succeeded":
            return
        if status in {"failed", "cancelled"}:
            raise RuntimeError(f"Background job {job_id} ended with status '{status}'.")
        time.sleep(0.1)
    raise RuntimeError(f"Background job {job_id} timed out.")


def run_live_integration() -> dict[str, Any]:
    prom_port = _find_free_port()
    api_port = _find_free_port()
    prom_server = _start_prometheus_v1_server(prom_port)
    proc: subprocess.Popen[str] | None = None

    with tempfile.TemporaryDirectory(prefix="wb_resumeai_e2e_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        db_file = tmp_path / "workbench_live.sqlite3"
        checkpoint_file = tmp_path / "checkpoints_live.sqlite3"
        blob_dir = tmp_path / "blobs"
        cfg_file = tmp_path / "project.live.json"

        template = json.loads(
            (REPO_ROOT / "config" / "project.template.json").read_text(encoding="utf-8")
        )
        template["backend"]["port"] = api_port
        template["backend"]["databaseUrl"] = f"sqlite+aiosqlite:///{db_file.as_posix()}"
        template["documents"]["blobDir"] = str(blob_dir)
        template["workflows"]["checkpointDbPath"] = str(checkpoint_file)
        template["jobs"]["idlePollSeconds"] = 0.1
        template["domains"]["aiops"] = {
            "enabled": True,
            "clsMcpSseUrl": "",
            "alertTimeoutSeconds": 5.0,
            "alertSources": [
                {
                    "id": "resumeai-live-prometheus",
                    "type": "prometheus-v1",
                    "alertsApi": f"http://127.0.0.1:{prom_port}/api/v1/alerts",
                }
            ],
            "maxReplanRounds": 2,
            "maxPlanSteps": 4,
        }
        cfg_file.write_text(json.dumps(template, ensure_ascii=False, indent=2), encoding="utf-8")

        # Run Alembic migrations on the isolated temp SQLite database.
        migrate_cmd = [
            sys.executable,
            "-c",
            (
                "from alembic import command; from alembic.config import Config; "
                "c = Config('alembic.ini'); "
                f"c.set_main_option('sqlalchemy.url', 'sqlite:///{db_file.as_posix()}'); "
                "command.upgrade(c, 'head')"
            ),
        ]
        subprocess.run(migrate_cmd, cwd=BACKEND_DIR, check=True)

        # Boot a real uvicorn server bound to the isolated config file (log to file to avoid
        # Windows 4KB PIPE buffer deadlocks on structured JSON request logs).
        log_file_path = tmp_path / "uvicorn_live.log"
        boot_code = (
            "import uvicorn; from workbench.api.app import create_app; "
            f"app = create_app(config_path=r'{cfg_file}'); "
            f"uvicorn.run(app, host='127.0.0.1', port={api_port}, log_level='warning')"
        )
        log_fh = log_file_path.open("w", encoding="utf-8")
        proc = subprocess.Popen(
            [sys.executable, "-c", boot_code],
            cwd=BACKEND_DIR,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            text=True,
        )

        base_url = f"http://127.0.0.1:{api_port}"
        try:
            _wait_for_http_ready(base_url)
            with httpx.Client(base_url=base_url, timeout=15.0) as client:
                health = client.get("/health").json()["data"]
                assert "aiops" in health["enabledDomains"], health

                reg = client.post(
                    "/auth/register",
                    json={
                        "email": "sre_live@resumeai.local",
                        "password": "StrongPassword123!",
                        "displayName": "ResumeAI SRE",
                    },
                )
                reg.raise_for_status()
                headers = {"Authorization": f"Bearer {reg.json()['data']['accessToken']}"}

                kb_resp = client.post(
                    "/knowledge-bases",
                    headers=headers,
                    json={
                        "name": "ResumeAI 线上 SOP 与案例库",
                        "domain": "aiops",
                        "description": "面向 ResumeAI 生产告警的排障 SOP 与沉淀案例",
                    },
                )
                kb_resp.raise_for_status()
                kb_id = kb_resp.json()["data"]["id"]

                # Upload & auto-index all 4 ResumeAI SOP runbooks over real multipart HTTP.
                sop_files = sorted(SOPS_DIR.glob("*.md"))
                assert len(sop_files) == 4, f"Expected 4 SOP files, found {len(sop_files)}"
                for sop_file in sop_files:
                    up = client.post(
                        f"/knowledge-bases/{kb_id}/documents",
                        headers=headers,
                        data={"knowledgeType": "sop", "autoIndex": "true"},
                        files={"file": (sop_file.name, sop_file.read_bytes(), "text/markdown")},
                    )
                    up.raise_for_status()
                    _wait_for_job(client, headers, up.json()["data"]["job"]["id"])

                # Pull live ResumeAI alerts via real Prometheus v1 HTTP endpoint.
                alerts_resp = client.get("/aiops/alerts/active", headers=headers)
                alerts_resp.raise_for_status()
                alerts = alerts_resp.json()["data"]["alerts"]
                assert len(alerts) == 2, alerts
                dlq_alert = next(
                    a for a in alerts if a["name"] == "ResumeAiRabbitDlqOperationsDetected"
                )

                # Launch Plan-Execute-Replan diagnosis for the live DLQ alert.
                diag = client.post(
                    "/aiops/diagnostics",
                    headers=headers,
                    json={"alert": dlq_alert},
                )
                diag.raise_for_status()
                run_id = diag.json()["data"]["run"]["id"]

                # Stream live SSE until terminal event and assert clean job.complete.
                sse_events: list[str] = []
                with client.stream(
                    "GET", f"/aiops/diagnostics/{run_id}:stream", headers=headers
                ) as stream_resp:
                    stream_resp.raise_for_status()
                    for line in stream_resp.iter_lines():
                        if line.startswith("event: "):
                            evt = line[len("event: ") :].strip()
                            sse_events.append(evt)
                            if evt in {"job.complete", "job.error"}:
                                break
                assert sse_events and sse_events[-1] == "job.complete", sse_events

                detail = client.get(f"/aiops/diagnostics/{run_id}", headers=headers).json()["data"]
                assert detail["run"]["status"] == "succeeded", detail
                assert any(
                    ev["sourceType"] == "knowledge"
                    and "02-rabbitmq-outbox-dlq-sop.md" in ev["title"]
                    for ev in detail["evidence"]
                ), detail["evidence"]
                assert detail["report"]["structured"]["rootCause"]
                assert len(detail["report"]["structured"]["remediation"]) >= 1

                # Promote diagnosis report to knowledge base as diagnostic-case and verify retrieval.
                saved = client.post(
                    f"/aiops/diagnostics/{run_id}:save-to-knowledge",
                    headers=headers,
                    json={"knowledgeBaseId": kb_id},
                )
                saved.raise_for_status()
                saved_doc_id = saved.json()["data"]["document"]["id"]
                _wait_for_job(client, headers, saved.json()["data"]["job"]["id"])

                search = client.post(
                    "/retrieval/search",
                    headers=headers,
                    json={
                        "query": "ResumeAiRabbitDlqOperationsDetected 死信队列 Outbox",
                        "knowledgeBaseIds": [kb_id],
                        "knowledgeTypes": ["diagnostic-case"],
                        "mode": "lexical",
                        "topK": 3,
                    },
                )
                search.raise_for_status()
                hits = search.json()["data"]["hits"]
                assert any(h["documentId"] == saved_doc_id for h in hits), hits

                return {
                    "ok": True,
                    "sopCount": len(sop_files),
                    "activeAlertCount": len(alerts),
                    "diagnosedAlert": dlq_alert["name"],
                    "runId": run_id,
                    "sseEventTypes": sorted(set(sse_events)),
                    "evidenceCount": len(detail["evidence"]),
                    "savedDocumentId": saved_doc_id,
                }
        finally:
            if proc is not None:
                proc.terminate()
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
            log_fh.close()
            prom_server.shutdown()
            prom_server.server_close()


def main() -> None:
    summary = run_live_integration()
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
