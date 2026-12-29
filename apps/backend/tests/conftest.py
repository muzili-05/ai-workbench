"""Shared pytest fixtures using real SQLite + Alembic migrations and injectable Stage 2 doubles."""

from __future__ import annotations

import hashlib
import math
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from workbench.api.app import create_app
from workbench.api.container import AppContainer, build_app_container
from workbench.chat.llm import LlmChatError, LlmStreamChunk, LlmToolSpec
from workbench.config import (
    AiopsDomainSettings,
    AppSettings,
    AuthSettings,
    BackendSettings,
    ChatSettings,
    DocumentsSettings,
    FrontendPublicSettings,
    JobsSettings,
    LlmSettings,
    McpSettings,
    VectorStoreSettings,
    WorkbenchConfig,
    WorkflowSettings,
)
from workbench.documents.blob_store import LocalFileBlobStore
from workbench.documents.tokenizer import extract_bm25_tokens
from workbench.domains.aiops.alerts import ActiveAlert, AlertFetchResult
from workbench.mcp.client import McpServerConfig, McpToolDefinition
from workbench.retrieval.rerank import RerankError, RerankResultItem
from workbench.retrieval.vector_store import InMemoryVectorStore

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parents[1]


class MutableClock:
    """Controllable UTC clock for deterministic TTL, throttling, and lease testing."""

    def __init__(self, initial: datetime | None = None) -> None:
        self.current = initial or datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs: float) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


class DeterministicEmbeddingProvider:
    """Hashing-based bag-of-tokens embedder producing unit-length deterministic vectors."""

    def __init__(self, *, dimensions: int = 64, configured: bool = True) -> None:
        self._dimensions = dimensions
        self._configured = configured
        self.fail_on_embed = False
        self.calls: int = 0

    @property
    def is_configured(self) -> bool:
        return self._configured

    @property
    def dimensions(self) -> int:
        return self._dimensions

    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        self.calls += 1
        if self.fail_on_embed:
            from workbench.retrieval.embeddings import EmbeddingError

            raise EmbeddingError("Simulated embedding provider failure.")
        return [self._embed_one(text) for text in texts]

    async def embed_query(self, query: str) -> list[float]:
        return (await self.embed_texts([query]))[0]

    async def close(self) -> None:
        return None

    def _embed_one(self, text: str) -> list[float]:
        vec = [0.0] * self._dimensions
        tokens = extract_bm25_tokens(text)
        if not tokens:
            vec[0] = 1.0
            return vec
        for tok in tokens:
            digest = hashlib.sha256(tok.encode("utf-8")).digest()
            idx = int.from_bytes(digest[:4], "big") % self._dimensions
            sign = 1.0 if digest[4] % 2 == 0 else -1.0
            vec[idx] += sign
        norm = math.sqrt(sum(v * v for v in vec))
        if norm == 0.0:
            vec[0] = 1.0
            return vec
        return [v / norm for v in vec]


class StubRerankProvider:
    """Controllable reranker that can either boost specific keywords or simulate runtime failure."""

    def __init__(
        self,
        *,
        configured: bool = False,
        boost_keyword: str | None = None,
        fail_with_error: bool = False,
    ) -> None:
        self.configured = configured
        self.boost_keyword = boost_keyword
        self.fail_with_error = fail_with_error
        self.calls: int = 0

    @property
    def is_configured(self) -> bool:
        return self.configured

    async def rerank(
        self,
        *,
        query: str,
        documents: Sequence[str],
        top_n: int,
    ) -> list[RerankResultItem]:
        self.calls += 1
        if self.fail_with_error:
            raise RerankError("Simulated rerank provider timeout.")
        query_tokens = set(extract_bm25_tokens(query))
        scored: list[tuple[float, int]] = []
        for idx, doc in enumerate(documents):
            doc_tokens = set(extract_bm25_tokens(doc))
            overlap = len(query_tokens & doc_tokens)
            score = 0.2 + 0.05 * overlap
            if self.boost_keyword and self.boost_keyword.lower() in doc.lower():
                score += 10.0
            scored.append((score, idx))
        scored.sort(key=lambda pair: (-pair[0], pair[1]))
        return [RerankResultItem(index=idx, score=score) for score, idx in scored[:top_n]]

    async def close(self) -> None:
        return None


class StubChatModelProvider:
    """Scriptable offline streaming chat model double for deterministic Agent tests."""

    def __init__(self, *, configured: bool = True) -> None:
        self.configured = configured
        self.scripted_rounds: list[list[LlmStreamChunk]] = []
        self.complete_text_responses: list[str] = []
        self.captured_calls: list[dict[str, Any]] = []
        self.fail_complete_text = False
        self.complete_text_response = "滚动摘要：用户讨论了核心架构与检索需求。"

    @property
    def is_configured(self) -> bool:
        return self.configured

    def queue_round(self, chunks: list[LlmStreamChunk]) -> None:
        self.scripted_rounds.append(chunks)

    def queue_complete_text(self, *responses: str) -> None:
        self.complete_text_responses.extend(responses)

    async def stream_chat(
        self,
        *,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[LlmToolSpec] = (),
        use_fast_model: bool = False,
    ) -> AsyncIterator[LlmStreamChunk]:
        self.captured_calls.append(
            {
                "messages": [dict(m) for m in messages],
                "tools": [t.name for t in tools],
                "use_fast_model": use_fast_model,
            }
        )
        if not self.configured:
            raise LlmChatError("Stub chat model disabled.")
        if self.scripted_rounds:
            chunks = self.scripted_rounds.pop(0)
            for chunk in chunks:
                yield chunk
            return
        yield LlmStreamChunk(content_delta="默认测试回答。", finish_reason="stop")

    async def complete_text(
        self,
        *,
        messages: Sequence[Mapping[str, Any]],
        use_fast_model: bool = True,
    ) -> str:
        self.captured_calls.append(
            {"messages": [dict(m) for m in messages], "tools": [], "use_fast_model": use_fast_model}
        )
        if self.fail_complete_text:
            raise LlmChatError("Simulated compaction LLM failure.")
        if self.complete_text_responses:
            return self.complete_text_responses.pop(0)
        return self.complete_text_response

    async def close(self) -> None:
        return None


class StubMcpTransport:
    """In-memory controllable MCP transport for testing governance, retries, and collisions."""

    def __init__(self) -> None:
        self.tools_by_url: dict[str, list[McpToolDefinition]] = {}
        self.fail_urls: set[str] = set()
        self.fail_once_urls: set[str] = set()
        self.call_handler: Callable[[McpServerConfig, str, Mapping[str, Any]], str] | None = None
        self.list_calls: dict[str, int] = {}
        self.tool_calls: list[tuple[str, str, dict[str, Any]]] = []

    async def list_tools(self, server: McpServerConfig) -> list[McpToolDefinition]:
        self.list_calls[server.url] = self.list_calls.get(server.url, 0) + 1
        if server.url in self.fail_once_urls:
            self.fail_once_urls.remove(server.url)
            raise RuntimeError("Transient MCP failure")
        if server.url in self.fail_urls:
            raise RuntimeError(f"Server {server.name} unreachable")
        return list(self.tools_by_url.get(server.url, []))

    async def call_tool(
        self,
        server: McpServerConfig,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> str:
        self.tool_calls.append((server.url, tool_name, dict(arguments)))
        if server.url in self.fail_urls:
            raise RuntimeError(f"Server {server.name} call failed")
        if self.call_handler is not None:
            return self.call_handler(server, tool_name, arguments)
        return f"mcp_result:{server.name}:{tool_name}"


class StubAlertProvider:
    """In-memory controllable alert provider for AIOps tests."""

    def __init__(
        self,
        *,
        alerts: Sequence[ActiveAlert] = (),
        warnings: Sequence[str] = (),
    ) -> None:
        self.alerts = list(alerts)
        self.warnings = list(warnings)
        self.calls: int = 0

    async def fetch_active_alerts(self) -> AlertFetchResult:
        self.calls += 1
        return AlertFetchResult(alerts=tuple(self.alerts), warnings=tuple(self.warnings))

    async def close(self) -> None:
        return None


async def stub_public_dns_resolver(hostname: str, _port: int) -> list[str]:
    if hostname.endswith(".internal") or hostname == "private.test":
        return ["10.0.0.5"]
    if hostname == "metadata.test":
        return ["169.254.169.254"]
    return ["93.184.216.34"]


def run_alembic_upgrade(sqlite_file: Path, revision: str = "head") -> None:
    alembic_cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    alembic_cfg.set_main_option("sqlalchemy.url", f"sqlite:///{sqlite_file.as_posix()}")
    command.upgrade(alembic_cfg, revision)


def run_alembic_downgrade(sqlite_file: Path, revision: str = "base") -> None:
    alembic_cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    alembic_cfg.set_main_option("sqlalchemy.url", f"sqlite:///{sqlite_file.as_posix()}")
    command.downgrade(alembic_cfg, revision)


def make_test_config(
    database_url: str,
    *,
    blob_dir: str = "./var/test_blobs",
    checkpoint_db_path: str = "./var/test_checkpoints.sqlite3",
    max_upload_bytes: int = 10 * 1024 * 1024,
    rate_limit_max_requests: int = 100,
    touch_throttle_seconds: int = 60,
    session_ttl_seconds: int = 3600,
    session_idle_timeout_seconds: int = 600,
    lease_seconds: int = 10,
    idle_poll_seconds: float = 0.1,
    vector_dimension: int = 64,
    mcp_allowlist: tuple[str, ...] = (),
    sliding_window_messages: int = 6,
    enabled_domains: tuple[str, ...] = ("core",),
    aiops_enabled: bool = False,
) -> WorkbenchConfig:
    return WorkbenchConfig(
        app=AppSettings(env="test", project_name="ai-workbench", enabled_domains=enabled_domains),
        backend=BackendSettings(
            host="127.0.0.1",
            port=8000,
            database_url=database_url,
            cors_allowed_origins=("http://127.0.0.1:5173",),
            log_level="INFO",
        ),
        auth=AuthSettings(
            session_ttl_seconds=session_ttl_seconds,
            session_idle_timeout_seconds=session_idle_timeout_seconds,
            touch_throttle_seconds=touch_throttle_seconds,
            rate_limit_window_seconds=60,
            rate_limit_max_requests=rate_limit_max_requests,
        ),
        jobs=JobsSettings(
            concurrency=2,
            lease_seconds=lease_seconds,
            idle_poll_seconds=idle_poll_seconds,
            default_max_attempts=3,
            shutdown_grace_seconds=2.0,
        ),
        frontend=FrontendPublicSettings(
            title="AI Workbench",
            api_base_url="http://127.0.0.1:8000",
        ),
        llm=LlmSettings(embedding_dimensions=vector_dimension),
        vector_store=VectorStoreSettings(vector_dimension=vector_dimension),
        documents=DocumentsSettings(
            blob_dir=blob_dir,
            max_upload_bytes=max_upload_bytes,
        ),
        mcp=McpSettings(allow_local_allowlist=mcp_allowlist),
        chat=ChatSettings(sliding_window_messages=sliding_window_messages),
        workflows=WorkflowSettings(checkpoint_db_path=checkpoint_db_path),
        aiops=AiopsDomainSettings(enabled=aiops_enabled),
        raw={},
    )


@pytest.fixture()
def clock() -> MutableClock:
    return MutableClock()


@pytest.fixture()
def migrated_db_path(tmp_path: Path) -> Path:
    db_file = tmp_path / "workbench_test.sqlite3"
    run_alembic_upgrade(db_file)
    return db_file


@pytest.fixture()
def vector_store() -> InMemoryVectorStore:
    return InMemoryVectorStore()


@pytest.fixture()
def embedding_provider() -> DeterministicEmbeddingProvider:
    return DeterministicEmbeddingProvider(dimensions=64, configured=True)


@pytest.fixture()
def rerank_provider() -> StubRerankProvider:
    return StubRerankProvider(configured=False)


@pytest.fixture()
def chat_model() -> StubChatModelProvider:
    return StubChatModelProvider(configured=True)


@pytest.fixture()
def mcp_transport() -> StubMcpTransport:
    return StubMcpTransport()


@pytest.fixture()
def alert_provider() -> StubAlertProvider:
    return StubAlertProvider()


@pytest.fixture()
async def container(
    migrated_db_path: Path,
    tmp_path: Path,
    clock: MutableClock,
    vector_store: InMemoryVectorStore,
    embedding_provider: DeterministicEmbeddingProvider,
    rerank_provider: StubRerankProvider,
    chat_model: StubChatModelProvider,
    mcp_transport: StubMcpTransport,
    alert_provider: StubAlertProvider,
) -> AsyncIterator[AppContainer]:
    db_url = f"sqlite+aiosqlite:///{migrated_db_path.as_posix()}"
    blob_root = tmp_path / "blobs"
    checkpoint_db = tmp_path / "checkpoints.sqlite3"
    cfg = make_test_config(
        db_url,
        blob_dir=str(blob_root),
        checkpoint_db_path=str(checkpoint_db),
    )
    built = build_app_container(
        config=cfg,
        blob_store=LocalFileBlobStore(blob_root),
        vector_store=vector_store,
        embedding_provider=embedding_provider,
        rerank_provider=rerank_provider,
        chat_model=chat_model,
        mcp_transport=mcp_transport,
        mcp_resolver=stub_public_dns_resolver,
        alert_provider=alert_provider,
        checkpointer_db_path=checkpoint_db,
        clock=clock,
    )
    await built.startup()
    try:
        yield built
    finally:
        await built.shutdown()


@pytest.fixture()
def app(container: AppContainer) -> FastAPI:
    return create_app(container=container)


@pytest.fixture()
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        yield async_client
