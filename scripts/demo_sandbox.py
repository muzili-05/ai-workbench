"""One-click local demo sandbox for AI Workbench + AIOps (zero Docker / zero API key required).

Starts:
  1. Real local Simulated Prometheus v1 alerts server (default :9099/api/v1/alerts)
  2. Real FastAPI backend with isolated demo SQLite DB & AIOps enabled (default :8000)
  3. Idempotent auto-seeding: demo account, 4 ResumeAI SOP runbooks indexed, 1 sample diagnosis
  4. Real Vue 3 + Vite workbench UI (default :5173) unless --backend-only / --seed-only is passed
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "apps" / "backend"
FRONTEND_DIR = REPO_ROOT / "apps" / "frontend"
SOPS_DIR = REPO_ROOT / "integrations" / "resumeai" / "sops"

DEMO_EMAIL = "demo@ai-workbench.local"
DEMO_PASSWORD = "DemoPass123!"
DEMO_DISPLAY_NAME = "Demo SRE"
DEMO_KB_NAME = "ResumeAI 线上 SOP 与案例库"

SANDBOX_MARKER = ".ai-workbench-demo-sandbox"
MANAGED_SANDBOX_FILES: tuple[str, ...] = (
    "workbench_demo.sqlite3",
    "workbench_demo.sqlite3-wal",
    "workbench_demo.sqlite3-shm",
    "checkpoints_demo.sqlite3",
    "checkpoints_demo.sqlite3-wal",
    "checkpoints_demo.sqlite3-shm",
    "project.demo.json",
    "backend.log",
    "frontend.log",
    SANDBOX_MARKER,
)
MANAGED_SANDBOX_DIRS: tuple[str, ...] = ("blobs",)

DEMO_ACTIVE_ALERTS: dict[str, Any] = {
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
                "generatorURL": "http://127.0.0.1:9099/graph?g0.expr=resumeai_rabbit_dlq_operations_total",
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
                        "career-service 调用 career-ai-service 并发满载 (503 AI_SERVICE_BUSY)"
                    ),
                    "description": (
                        "5 分钟内 AI 客户端调用出现 busy/timeout/failed >= 5 次，"
                        "在途并发逼近舱壁上限 16。"
                    ),
                    "runbook": "01-ai-fallback-and-bulkhead-sop.md",
                },
                "state": "firing",
                "activeAt": "2026-01-05T02:01:00Z",
                "generatorURL": "http://127.0.0.1:9099/graph?g0.expr=resumeai_ai_client_calls_total",
            },
            {
                "labels": {
                    "alertname": "ResumeAiRagLatencyOrErrorHigh",
                    "severity": "high",
                    "service": "career-ai-service",
                    "project": "resumeai",
                },
                "annotations": {
                    "summary": "岗位知识库 RAG 检索 P95 延迟达到 4.2s（超过 3.5s 阈值）",
                    "description": "Ollama bge-m3 批量向量化或 Qdrant 查询耗时异常升高。",
                    "runbook": "03-rag-qdrant-ollama-sop.md",
                },
                "state": "firing",
                "activeAt": "2026-01-05T02:03:00Z",
                "generatorURL": "http://127.0.0.1:9099/graph?g0.expr=resumeai_rag_latency_seconds",
            },
        ]
    },
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = dict(base)
    for key, val in override.items():
        if isinstance(merged.get(key), dict) and isinstance(val, dict):
            merged[key] = _deep_merge(
                cast(dict[str, Any], merged[key]),
                cast(dict[str, Any], val),
            )
        else:
            merged[key] = val
    return merged


def _start_demo_prometheus(port: int) -> ThreadingHTTPServer:
    class _PromHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.startswith("/api/v1/alerts"):
                body = json.dumps(DEMO_ACTIVE_ALERTS, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.startswith("/healthz"):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            _ = (format, args)

    server = ThreadingHTTPServer(("127.0.0.1", port), _PromHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def _validate_ports(
    *,
    prom_port: int,
    api_port: int,
    frontend_port: int,
    check_frontend: bool,
) -> None:
    ports: list[tuple[str, int]] = [
        ("simulated Prometheus", prom_port),
        ("FastAPI backend", api_port),
    ]
    if check_frontend:
        ports.append(("Vue 3 Vite frontend", frontend_port))

    seen: dict[int, str] = {}
    for label, port in ports:
        if not (1 <= port <= 65535):
            raise ValueError(f"Invalid port for {label}: {port} (must be between 1 and 65535).")
        if port in seen:
            raise ValueError(
                f"Port conflict: {label} and {seen[port]} cannot share port {port}."
            )
        seen[port] = label


def _check_port_free(port: int, name: str) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        if sock.connect_ex(("127.0.0.1", port)) == 0:
            raise RuntimeError(
                f"Port {port} ({name}) is already in use. "
                f"Stop the existing process or pass a different port flag."
            )


def _write_private_text(path: Path, content: str) -> None:
    """Atomically replace a file via a private 0o600 temp file (never mutates hardlinks)."""
    if path.is_symlink():
        raise RuntimeError(f"Refusing to write through symlink: {path}")
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{uuid4().hex[:8]}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | int(getattr(os, "O_NOFOLLOW", 0))
    fd = os.open(str(tmp_path), flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            tmp_path.chmod(0o600)
        os.replace(tmp_path, path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def _validate_demo_dir(raw_demo_dir: Path, *, action: str) -> Path:
    """Validate that a demo directory is safe and never claims an unmarked non-empty directory."""
    if raw_demo_dir.is_symlink():
        raise RuntimeError(f"Refusing to {action} symlink path: {raw_demo_dir}")
    demo_dir = raw_demo_dir.resolve()
    if demo_dir in {REPO_ROOT.resolve(), BACKEND_DIR.resolve()} or demo_dir.parent == demo_dir:
        raise RuntimeError(f"Refusing to {action} unsafe directory: {demo_dir}")
    if not demo_dir.exists():
        return demo_dir
    if not demo_dir.is_dir():
        raise RuntimeError(f"Refusing to {action} non-directory path: {demo_dir}")

    marker = demo_dir / SANDBOX_MARKER
    existing_entries = list(demo_dir.iterdir())
    if existing_entries and (not marker.exists() or marker.is_symlink()):
        raise RuntimeError(
            f"Refusing to {action} '{demo_dir}': directory is non-empty and lacks "
            f"sandbox marker '{SANDBOX_MARKER}'."
        )
    return demo_dir


def _safe_reset_demo_dir(raw_demo_dir: Path) -> Path:
    """Reset only managed demo artifacts inside a verified sandbox directory."""
    demo_dir = _validate_demo_dir(raw_demo_dir, action="--reset")
    if not demo_dir.exists():
        return demo_dir

    for filename in MANAGED_SANDBOX_FILES:
        target = demo_dir / filename
        if target.is_symlink():
            raise RuntimeError(f"Refusing to remove symlink inside sandbox: {target}")
        if target.exists():
            target.unlink()

    for dirname in MANAGED_SANDBOX_DIRS:
        target_dir = demo_dir / dirname
        if target_dir.is_symlink():
            raise RuntimeError(f"Refusing to remove symlink directory inside sandbox: {target_dir}")
        if target_dir.exists():
            shutil.rmtree(target_dir)

    return demo_dir


def _prepare_demo_config(
    *,
    demo_dir: Path,
    api_port: int,
    frontend_port: int,
    prom_port: int,
    inherit_user_llm: bool = False,
) -> tuple[Path, Path]:
    demo_dir = _validate_demo_dir(demo_dir, action="use")
    demo_dir.mkdir(parents=True, exist_ok=True)
    _write_private_text(demo_dir / SANDBOX_MARKER, "ai-workbench-demo-sandbox\n")

    db_file = demo_dir / "workbench_demo.sqlite3"
    checkpoint_file = demo_dir / "checkpoints_demo.sqlite3"
    blob_dir = demo_dir / "blobs"
    cfg_file = demo_dir / "project.demo.json"

    cfg: dict[str, Any] = json.loads(
        (REPO_ROOT / "config" / "project.template.json").read_text(encoding="utf-8")
    )
    if inherit_user_llm:
        user_override = REPO_ROOT / "config" / "user.project.json"
        if user_override.exists():
            try:
                loaded_override: Any = json.loads(user_override.read_text(encoding="utf-8"))
                if isinstance(loaded_override, dict):
                    override_map = cast(dict[str, Any], loaded_override)
                    llm_override = override_map.get("llm")
                    if isinstance(llm_override, dict):
                        # Opt-in LLM settings only; keep sandbox DB/alerts/UI isolated.
                        cfg["llm"] = _deep_merge(
                            cast(dict[str, Any], cfg["llm"]),
                            cast(dict[str, Any], llm_override),
                        )
            except Exception:
                pass

    cfg["backend"]["host"] = "127.0.0.1"
    cfg["backend"]["port"] = api_port
    cfg["backend"]["databaseUrl"] = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    cfg["backend"]["corsAllowedOrigins"] = [
        f"http://127.0.0.1:{frontend_port}",
        f"http://localhost:{frontend_port}",
    ]
    cfg["frontend"]["apiBaseUrl"] = f"http://127.0.0.1:{api_port}"
    cfg["vectorStore"]["timeoutSeconds"] = 1.5
    cfg["documents"]["blobDir"] = str(blob_dir)
    cfg["workflows"]["checkpointDbPath"] = str(checkpoint_file)
    cfg["jobs"]["idlePollSeconds"] = 0.2
    cfg["domains"]["aiops"] = {
        "enabled": True,
        "clsMcpSseUrl": "",
        "alertTimeoutSeconds": 5.0,
        "alertSources": [
            {
                "id": "resumeai-demo-prometheus",
                "type": "prometheus-v1",
                "alertsApi": f"http://127.0.0.1:{prom_port}/api/v1/alerts",
            }
        ],
        "maxReplanRounds": 2,
        "maxPlanSteps": 4,
    }
    _write_private_text(cfg_file, json.dumps(cfg, ensure_ascii=False, indent=2))
    return cfg_file, db_file


def _run_migrations(db_file: Path) -> None:
    script = (
        "import sys; "
        "from alembic import command; "
        "from alembic.config import Config; "
        "c = Config('alembic.ini'); "
        "c.set_main_option('sqlalchemy.url', f'sqlite:///{sys.argv[1]}'); "
        "command.upgrade(c, 'head')"
    )
    subprocess.run([sys.executable, "-c", script, db_file.as_posix()], cwd=BACKEND_DIR, check=True)


def _wait_ready(
    base_url: str,
    *,
    backend_proc: subprocess.Popen[str] | None = None,
    timeout_seconds: float = 25.0,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if backend_proc is not None and backend_proc.poll() is not None:
            raise RuntimeError(
                "Demo backend process exited before becoming ready; check backend.log"
            )
        try:
            resp = httpx.get(f"{base_url}/ready", timeout=2.0)
            if resp.status_code == 200 and resp.json()["data"]["ready"] is True:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.25)
    raise RuntimeError(f"Backend at {base_url} failed to become ready within {timeout_seconds}s.")


def _wait_job(client: httpx.Client, headers: dict[str, str], job_id: str) -> None:
    deadline = time.monotonic() + 25.0
    while time.monotonic() < deadline:
        resp = client.get(f"/jobs/{job_id}", headers=headers)
        resp.raise_for_status()
        status = resp.json()["data"]["status"]
        if status == "succeeded":
            return
        if status in {"failed", "cancelled"}:
            raise RuntimeError(f"Demo seed job {job_id} ended with status '{status}'.")
        time.sleep(0.1)
    raise RuntimeError(f"Demo seed job {job_id} timed out.")


def _seed_demo_workspace(base_url: str) -> dict[str, Any]:
    with httpx.Client(base_url=base_url, timeout=20.0) as client:
        # 1. Register or sign in with the idempotent demo account.
        reg = client.post(
            "/auth/register",
            json={
                "email": DEMO_EMAIL,
                "password": DEMO_PASSWORD,
                "displayName": DEMO_DISPLAY_NAME,
            },
        )
        if reg.status_code == 201:
            token = reg.json()["data"]["accessToken"]
        else:
            login = client.post(
                "/auth/login",
                json={"email": DEMO_EMAIL, "password": DEMO_PASSWORD},
            )
            login.raise_for_status()
            token = login.json()["data"]["accessToken"]
        headers = {"Authorization": f"Bearer {token}"}

        # 2. Ensure the ResumeAI AIOps SOP knowledge base exists.
        kbs = client.get("/knowledge-bases", headers=headers).json()["data"]["items"]
        existing_kb = next((kb for kb in kbs if kb["name"] == DEMO_KB_NAME), None)
        if existing_kb is None:
            kb_resp = client.post(
                "/knowledge-bases",
                headers=headers,
                json={
                    "name": DEMO_KB_NAME,
                    "domain": "aiops",
                    "description": "面向 ResumeAI 线上告警的 4 份排障 SOP 手册与历史诊断案例",
                },
            )
            kb_resp.raise_for_status()
            kb_id = kb_resp.json()["data"]["id"]
        else:
            kb_id = existing_kb["id"]

        # 3. Upload & auto-index all 4 ResumeAI SOP Markdown files idempotently.
        existing_docs = client.get(
            f"/knowledge-bases/{kb_id}/documents",
            headers=headers,
        ).json()["data"]["items"]
        existing_names = {doc["filename"] for doc in existing_docs}
        uploaded_count = 0
        for sop_path in sorted(SOPS_DIR.glob("*.md")):
            if sop_path.name in existing_names:
                continue
            up = client.post(
                f"/knowledge-bases/{kb_id}/documents",
                headers=headers,
                data={"knowledgeType": "sop", "autoIndex": "true"},
                files={"file": (sop_path.name, sop_path.read_bytes(), "text/markdown")},
            )
            up.raise_for_status()
            job = up.json()["data"]["job"]
            if job is not None:
                _wait_job(client, headers, job["id"])
            uploaded_count += 1

        # 4. Ensure at least 1 starter chat session exists.
        sessions = client.get("/chat/sessions", headers=headers).json()["data"]["items"]
        if not sessions:
            client.post(
                "/chat/sessions",
                headers=headers,
                json={"title": "ResumeAI 排障助手", "domainId": "aiops", "memoryMode": "auto_70"},
            ).raise_for_status()

        # 5. Seed 1 completed diagnosis (Bulkhead Busy) while leaving DLQ alert ready to click.
        runs = client.get("/aiops/diagnostics", headers=headers).json()["data"]["items"]
        sample_run_id: str | None = None
        sample_status: str | None = None
        has_report = False

        for existing in runs:
            if existing.get("status") != "succeeded":
                continue
            detail_resp = client.get(f"/aiops/diagnostics/{existing['id']}", headers=headers)
            detail_resp.raise_for_status()
            existing_detail = detail_resp.json()["data"]
            if existing_detail.get("report") is not None:
                sample_run_id = existing["id"]
                sample_status = "succeeded"
                has_report = True
                break

        if sample_run_id is None:
            alerts = client.get("/aiops/alerts/active", headers=headers).json()["data"]["alerts"]
            bulkhead = next(
                (a for a in alerts if a["name"] == "ResumeAiClientBulkheadBusy"),
                alerts[0] if alerts else None,
            )
            if bulkhead is None:
                raise RuntimeError("No simulated Prometheus alerts returned during demo seeding.")
            diag = client.post(
                "/aiops/diagnostics",
                headers=headers,
                json={"alert": bulkhead},
            )
            diag.raise_for_status()
            sample_run_id = diag.json()["data"]["run"]["id"]
            deadline = time.monotonic() + 25.0
            final_detail: dict[str, Any] | None = None
            while time.monotonic() < deadline:
                detail_resp = client.get(f"/aiops/diagnostics/{sample_run_id}", headers=headers)
                detail_resp.raise_for_status()
                detail = detail_resp.json()["data"]
                status = str(detail["run"]["status"])
                if status in {"succeeded", "failed", "cancelled"}:
                    final_detail = detail
                    sample_status = status
                    break
                time.sleep(0.1)
            if final_detail is None:
                raise RuntimeError(f"Sample diagnosis {sample_run_id} timed out during seeding.")
            if sample_status != "succeeded":
                raise RuntimeError(
                    f"Sample diagnosis {sample_run_id} ended with status '{sample_status}'."
                )
            has_report = final_detail.get("report") is not None
            if not has_report:
                raise RuntimeError(
                    f"Sample diagnosis {sample_run_id} succeeded without a generated report."
                )

        return {
            "ok": True,
            "kbId": kb_id,
            "uploadedSops": uploaded_count,
            "sampleRunId": sample_run_id,
            "sampleRunStatus": sample_status,
            "hasSampleReport": has_report,
        }


def _resolve_npm_executable() -> str:
    if os.name == "nt":
        return shutil.which("npm.cmd") or "npm.cmd"
    return shutil.which("npm") or "npm"


def _terminate_process_tree(
    proc: subprocess.Popen[str] | None,
    *,
    grace_seconds: float = 5.0,
) -> None:
    """Terminate a child process and its entire descendant process group on Windows and POSIX."""
    if proc is None:
        return
    if os.name == "nt":
        if proc.poll() is not None:
            return
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        try:
            proc.wait(timeout=grace_seconds)
        except subprocess.TimeoutExpired:
            proc.kill()
        return

    killpg = getattr(os, "killpg", None)
    sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
    if callable(killpg):
        pgid = proc.pid
        try:
            killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            proc.poll()
            return
        except PermissionError:
            proc.poll()
            return

        deadline = time.monotonic() + grace_seconds
        group_alive = True
        while time.monotonic() < deadline:
            proc.poll()
            try:
                killpg(pgid, 0)
            except (ProcessLookupError, PermissionError):
                group_alive = False
                break
            time.sleep(0.05)

        if group_alive:
            try:
                killpg(pgid, sigkill)
            except (ProcessLookupError, PermissionError):
                pass
            kill_deadline = time.monotonic() + 2.0
            while time.monotonic() < kill_deadline:
                proc.poll()
                try:
                    killpg(pgid, 0)
                except (ProcessLookupError, PermissionError):
                    break
                time.sleep(0.05)
        proc.poll()
        return

    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=2.0)


def _wait_frontend_ready(
    frontend_port: int,
    *,
    frontend_proc: subprocess.Popen[str],
    frontend_log_path: Path,
    timeout_seconds: float = 25.0,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    url = f"http://127.0.0.1:{frontend_port}/"
    while time.monotonic() < deadline:
        if frontend_proc.poll() is not None:
            raise RuntimeError(f"Demo frontend exited early; see {frontend_log_path}")
        try:
            resp = httpx.get(url, timeout=2.0)
            if resp.status_code == 200 and '<div id="app">' in resp.text:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.25)
    raise RuntimeError(
        f"Demo frontend at {url} did not serve the AI Workbench SPA within {timeout_seconds}s; "
        f"see {frontend_log_path}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="One-click AI Workbench + AIOps Demo Sandbox")
    parser.add_argument("--api-port", type=int, default=8000)
    parser.add_argument("--frontend-port", type=int, default=5173)
    parser.add_argument("--prom-port", type=int, default=9099)
    parser.add_argument("--demo-dir", type=Path, default=BACKEND_DIR / "var" / "demo")
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Reset managed demo DB, blobs, and logs inside a verified demo directory",
    )
    parser.add_argument(
        "--inherit-user-llm",
        action="store_true",
        help="Opt in to inherit the llm section from config/user.project.json",
    )
    parser.add_argument("--backend-only", action="store_true", help="Skip Vite dev server")
    parser.add_argument(
        "--seed-only",
        action="store_true",
        help="Run migrations + seed demo workspace, then exit cleanly",
    )
    args = parser.parse_args()

    check_frontend = not args.backend_only and not args.seed_only
    _validate_ports(
        prom_port=args.prom_port,
        api_port=args.api_port,
        frontend_port=args.frontend_port,
        check_frontend=check_frontend,
    )

    demo_dir = (
        _safe_reset_demo_dir(args.demo_dir)
        if args.reset
        else _validate_demo_dir(args.demo_dir, action="use")
    )

    _check_port_free(args.prom_port, "simulated Prometheus")
    _check_port_free(args.api_port, "FastAPI backend")
    if check_frontend:
        _check_port_free(args.frontend_port, "Vue 3 Vite frontend")

    prom_server = _start_demo_prometheus(args.prom_port)
    cfg_file, db_file = _prepare_demo_config(
        demo_dir=demo_dir,
        api_port=args.api_port,
        frontend_port=args.frontend_port,
        prom_port=args.prom_port,
        inherit_user_llm=args.inherit_user_llm,
    )
    _run_migrations(db_file)

    backend_log = (demo_dir / "backend.log").open("w", encoding="utf-8")
    frontend_log = (demo_dir / "frontend.log").open("w", encoding="utf-8")
    backend_proc: subprocess.Popen[str] | None = None
    frontend_proc: subprocess.Popen[str] | None = None
    posix_group_kwargs: dict[str, Any] = {"start_new_session": True} if os.name != "nt" else {}

    boot_code = (
        "import sys, uvicorn; "
        "from workbench.api.app import create_app; "
        "from workbench.config import load_workbench_config; "
        "cfg = load_workbench_config(config_path=sys.argv[1], user_override_path=sys.argv[1]); "
        "app = create_app(config=cfg); "
        "uvicorn.run(app, host='127.0.0.1', port=int(sys.argv[2]), log_level='info')"
    )
    try:
        backend_proc = subprocess.Popen(
            [sys.executable, "-c", boot_code, str(cfg_file), str(args.api_port)],
            cwd=BACKEND_DIR,
            stdout=backend_log,
            stderr=subprocess.STDOUT,
            text=True,
            **posix_group_kwargs,
        )
        base_url = f"http://127.0.0.1:{args.api_port}"
        _wait_ready(base_url, backend_proc=backend_proc)
        seed_summary = _seed_demo_workspace(base_url)

        if args.seed_only:
            print(json.dumps(seed_summary, ensure_ascii=False, indent=2))
            return

        if not args.backend_only:
            npm_cmd = _resolve_npm_executable()
            frontend_env = dict(os.environ)
            frontend_env["WORKBENCH_CONFIG_FILE"] = str(cfg_file)
            frontend_proc = subprocess.Popen(
                [
                    npm_cmd,
                    "--workspace",
                    "apps/frontend",
                    "run",
                    "dev",
                    "--",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(args.frontend_port),
                    "--strictPort",
                ],
                cwd=REPO_ROOT,
                env=frontend_env,
                stdout=frontend_log,
                stderr=subprocess.STDOUT,
                text=True,
                **posix_group_kwargs,
            )
            _wait_frontend_ready(
                args.frontend_port,
                frontend_proc=frontend_proc,
                frontend_log_path=demo_dir / "frontend.log",
            )

        print("\n============================================================")
        print("  AI Workbench + AIOps Demo Sandbox is READY!")
        print("============================================================")
        if not args.backend_only:
            print(f"  Workbench UI       : http://127.0.0.1:{args.frontend_port}")
        print(f"  FastAPI Swagger    : http://127.0.0.1:{args.api_port}/docs")
        print(f"  Simulated Alerts   : http://127.0.0.1:{args.prom_port}/api/v1/alerts")
        print(f"  Demo Account       : {DEMO_EMAIL} / {DEMO_PASSWORD}")
        print("  Pre-seeded Data    : 4 ResumeAI SOP runbooks + 3 live alerts + 1 sample diagnosis")
        print(
            "  Try in 30 seconds  : Login -> AIOps 智能诊断 "
            "-> Click '一键诊断' -> '沉淀为知识库案例'"
        )
        print("  Press Ctrl+C to stop all demo services cleanly.")
        print("============================================================\n", flush=True)

        stop_event = threading.Event()

        def _handle_sig(_signum: int, _frame: object) -> None:
            stop_event.set()

        signal.signal(signal.SIGINT, _handle_sig)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _handle_sig)

        while not stop_event.is_set():
            if backend_proc.poll() is not None:
                raise RuntimeError(
                    f"Demo backend process exited unexpectedly; see {demo_dir / 'backend.log'}"
                )
            if frontend_proc is not None and frontend_proc.poll() is not None:
                raise RuntimeError(
                    f"Demo frontend process exited unexpectedly; see {demo_dir / 'frontend.log'}"
                )
            stop_event.wait(0.5)
    finally:
        for proc in (frontend_proc, backend_proc):
            _terminate_process_tree(proc)
        backend_log.close()
        frontend_log.close()
        prom_server.shutdown()
        prom_server.server_close()


if __name__ == "__main__":
    main()
