"""Explicit application dependency container with clean startup/shutdown lifecycle."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from workbench.api.rate_limit import SlidingWindowRateLimiter
from workbench.auth.repository import AuthRepository, SqlAlchemyAuthRepository
from workbench.auth.service import AuthService
from workbench.chat.llm import ChatModelProvider, OpenAICompatibleChatClient
from workbench.chat.repository import ChatRepository, SqlAlchemyChatRepository
from workbench.chat.service import ChatService
from workbench.config import WorkbenchConfig, load_workbench_config
from workbench.documents.blob_store import BlobStore, LocalFileBlobStore
from workbench.documents.repository import KnowledgeRepository, SqlAlchemyKnowledgeRepository
from workbench.documents.service import DocumentIngestionService
from workbench.domains.aiops import (
    AIOPS_DOMAIN_PROFILE,
    AiopsDiagnosisWorkflow,
    AiopsService,
    AlertProvider,
    HttpAlertProvider,
)
from workbench.domains.registry import DomainRegistry
from workbench.feedback.repository import SqlAlchemyUserFeedbackRepository, UserFeedbackRepository
from workbench.feedback.service import UserFeedbackService
from workbench.jobs.repository import BackgroundJobRepository, SqlAlchemyBackgroundJobRepository
from workbench.jobs.runtime import BackgroundJobRuntime
from workbench.mcp.client import GovernedMcpClient, McpTransport
from workbench.mcp.repository import McpConnectionRepository, SqlAlchemyMcpConnectionRepository
from workbench.mcp.service import McpConnectionService
from workbench.mcp.ssrf import HostnameResolver, default_hostname_resolver
from workbench.observability import RequestMetrics
from workbench.retrieval.embeddings import EmbeddingProvider, OpenAICompatibleEmbeddingClient
from workbench.retrieval.rerank import HttpRerankClient, RerankProvider
from workbench.retrieval.service import HybridRetrievalService
from workbench.retrieval.vector_store import MilvusVectorStore, VectorStore
from workbench.storage.database import (
    UnitOfWork,
    create_async_db_engine,
    create_session_factory,
)
from workbench.storage.models import utc_now
from workbench.workflows.checkpointer import AsyncSqliteCheckpointerManager
from workbench.workflows.engine import WorkflowEngine
from workbench.workflows.repository import SqlAlchemyWorkflowRepository, WorkflowRepository


@dataclass
class AppContainer:
    """Centralized, typed runtime container attached to app.state."""

    config: WorkbenchConfig
    engine: AsyncEngine | None
    session_factory: async_sessionmaker[AsyncSession]
    uow: UnitOfWork
    domain_registry: DomainRegistry
    auth_repository: AuthRepository
    auth_service: AuthService
    job_repository: BackgroundJobRepository
    job_runtime: BackgroundJobRuntime
    knowledge_repository: KnowledgeRepository
    blob_store: BlobStore
    vector_store: VectorStore
    embedding_provider: EmbeddingProvider
    rerank_provider: RerankProvider
    document_service: DocumentIngestionService
    retrieval_service: HybridRetrievalService
    chat_model: ChatModelProvider
    mcp_client: GovernedMcpClient
    mcp_repository: McpConnectionRepository
    mcp_service: McpConnectionService
    chat_repository: ChatRepository
    chat_service: ChatService
    feedback_repository: UserFeedbackRepository
    feedback_service: UserFeedbackService
    workflow_repository: WorkflowRepository
    checkpointer_manager: AsyncSqliteCheckpointerManager
    workflow_engine: WorkflowEngine
    alert_provider: AlertProvider
    aiops_service: AiopsService
    metrics: RequestMetrics
    rate_limiter: SlidingWindowRateLimiter

    async def startup(self) -> None:
        await self.job_runtime.start()

    async def shutdown(self) -> None:
        await self.job_runtime.stop()
        with suppress(Exception):
            await self.checkpointer_manager.close()
        with suppress(Exception):
            await self.alert_provider.close()
        with suppress(Exception):
            await self.chat_model.close()
        with suppress(Exception):
            await self.embedding_provider.close()
        with suppress(Exception):
            await self.rerank_provider.close()
        with suppress(Exception):
            await self.vector_store.close()
        if self.engine is not None:
            await self.engine.dispose()


def build_app_container(
    *,
    config: WorkbenchConfig | None = None,
    config_path: Path | str | None = None,
    database_url: str | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    blob_store: BlobStore | None = None,
    vector_store: VectorStore | None = None,
    embedding_provider: EmbeddingProvider | None = None,
    rerank_provider: RerankProvider | None = None,
    chat_model: ChatModelProvider | None = None,
    mcp_transport: McpTransport | None = None,
    mcp_resolver: HostnameResolver = default_hostname_resolver,
    domain_registry: DomainRegistry | None = None,
    alert_provider: AlertProvider | None = None,
    checkpointer_db_path: Path | str | None = None,
    clock: Callable[[], datetime] = utc_now,
) -> AppContainer:
    """Assemble the application container without import-time I/O."""
    resolved_config = (
        config
        if config is not None
        else load_workbench_config(config_path=config_path, fallback_to_template=True)
    )
    engine: AsyncEngine | None = None
    if session_factory is None:
        effective_url = database_url or resolved_config.backend.database_url
        engine = create_async_db_engine(effective_url)
        session_factory = create_session_factory(engine)

    uow = UnitOfWork(session_factory)
    resolved_domains = domain_registry or DomainRegistry(
        enabled_domains=resolved_config.app.enabled_domains
    )
    auth_repository: AuthRepository = SqlAlchemyAuthRepository(session_factory)
    auth_service = AuthService(
        auth_repository,
        settings=resolved_config.auth,
        clock=clock,
    )
    job_repository: BackgroundJobRepository = SqlAlchemyBackgroundJobRepository(session_factory)
    job_runtime = BackgroundJobRuntime(
        job_repository,
        settings=resolved_config.jobs,
        clock=clock,
    )
    knowledge_repository: KnowledgeRepository = SqlAlchemyKnowledgeRepository(session_factory)
    resolved_blob_store: BlobStore = (
        blob_store
        if blob_store is not None
        else LocalFileBlobStore(resolved_config.documents.blob_dir)
    )
    resolved_vector_store: VectorStore = (
        vector_store
        if vector_store is not None
        else MilvusVectorStore(resolved_config.vector_store)
    )
    resolved_embedding: EmbeddingProvider = (
        embedding_provider
        if embedding_provider is not None
        else OpenAICompatibleEmbeddingClient(resolved_config.llm)
    )
    resolved_rerank: RerankProvider = (
        rerank_provider
        if rerank_provider is not None
        else HttpRerankClient(
            resolved_config.llm,
            timeout_seconds=resolved_config.documents.rerank_timeout_seconds,
        )
    )
    document_service = DocumentIngestionService(
        repository=knowledge_repository,
        uow=uow,
        blob_store=resolved_blob_store,
        vector_store=resolved_vector_store,
        embedding_provider=resolved_embedding,
        job_runtime=job_runtime,
        settings=resolved_config.documents,
        clock=clock,
    )
    document_service.register_job_handlers()
    retrieval_service = HybridRetrievalService(
        repository=knowledge_repository,
        vector_store=resolved_vector_store,
        embedding_provider=resolved_embedding,
        rerank_provider=resolved_rerank,
        job_runtime=job_runtime,
        settings=resolved_config.documents,
    )
    resolved_chat_model: ChatModelProvider = (
        chat_model if chat_model is not None else OpenAICompatibleChatClient(resolved_config.llm)
    )
    mcp_client = GovernedMcpClient(
        transport=mcp_transport,
        allow_local_allowlist=resolved_config.mcp.allow_local_allowlist,
        discovery_cache_ttl_seconds=resolved_config.mcp.discovery_cache_ttl_seconds,
        resolver=mcp_resolver,
    )
    mcp_repository: McpConnectionRepository = SqlAlchemyMcpConnectionRepository(session_factory)
    mcp_service = McpConnectionService(
        repository=mcp_repository,
        client=mcp_client,
        settings=resolved_config.mcp,
        resolver=mcp_resolver,
        clock=clock,
    )
    chat_repository: ChatRepository = SqlAlchemyChatRepository(session_factory)
    chat_service = ChatService(
        repository=chat_repository,
        chat_model=resolved_chat_model,
        retrieval_service=retrieval_service,
        mcp_service=mcp_service,
        mcp_client=mcp_client,
        domain_registry=resolved_domains,
        settings=resolved_config.chat,
        clock=clock,
    )
    feedback_repository: UserFeedbackRepository = SqlAlchemyUserFeedbackRepository(session_factory)
    feedback_service = UserFeedbackService(feedback_repository, clock=clock)

    workflow_repository: WorkflowRepository = SqlAlchemyWorkflowRepository(session_factory)
    effective_checkpoint_db = (
        checkpointer_db_path
        if checkpointer_db_path is not None
        else resolved_config.workflows.checkpoint_db_path
    )
    checkpointer_manager = AsyncSqliteCheckpointerManager(effective_checkpoint_db)
    workflow_engine = WorkflowEngine(
        repository=workflow_repository,
        uow=uow,
        job_runtime=job_runtime,
        checkpointer_manager=checkpointer_manager,
        clock=clock,
    )
    workflow_engine.register_job_handlers()

    resolved_alert_provider: AlertProvider = (
        alert_provider
        if alert_provider is not None
        else HttpAlertProvider(
            resolved_config.aiops.alert_sources,
            timeout_seconds=resolved_config.aiops.alert_timeout_seconds,
        )
    )
    # Respect explicit domains.aiops.enabled=false even if "aiops" appears in app.enabledDomains.
    aiops_enabled = _resolve_aiops_enabled(resolved_config)
    if aiops_enabled:
        resolved_domains.register(AIOPS_DOMAIN_PROFILE, enable=True)
        aiops_workflow = AiopsDiagnosisWorkflow(
            chat_model=resolved_chat_model,
            retrieval_service=retrieval_service,
            mcp_service=mcp_service,
            mcp_client=mcp_client,
            chat_repository=chat_repository,
            settings=resolved_config.aiops,
            clock=clock,
        )
        workflow_engine.register(aiops_workflow)

    aiops_service = AiopsService(
        workflow_engine=workflow_engine,
        workflow_repository=workflow_repository,
        alert_provider=resolved_alert_provider,
        document_service=document_service,
        domain_registry=resolved_domains,
        settings=resolved_config.aiops,
        clock=clock,
    )
    rate_limiter = SlidingWindowRateLimiter(
        window_seconds=resolved_config.auth.rate_limit_window_seconds,
        max_requests=resolved_config.auth.rate_limit_max_requests,
    )
    return AppContainer(
        config=resolved_config,
        engine=engine,
        session_factory=session_factory,
        uow=uow,
        domain_registry=resolved_domains,
        auth_repository=auth_repository,
        auth_service=auth_service,
        job_repository=job_repository,
        job_runtime=job_runtime,
        knowledge_repository=knowledge_repository,
        blob_store=resolved_blob_store,
        vector_store=resolved_vector_store,
        embedding_provider=resolved_embedding,
        rerank_provider=resolved_rerank,
        document_service=document_service,
        retrieval_service=retrieval_service,
        chat_model=resolved_chat_model,
        mcp_client=mcp_client,
        mcp_repository=mcp_repository,
        mcp_service=mcp_service,
        chat_repository=chat_repository,
        chat_service=chat_service,
        feedback_repository=feedback_repository,
        feedback_service=feedback_service,
        workflow_repository=workflow_repository,
        checkpointer_manager=checkpointer_manager,
        workflow_engine=workflow_engine,
        alert_provider=resolved_alert_provider,
        aiops_service=aiops_service,
        metrics=RequestMetrics(),
        rate_limiter=rate_limiter,
    )


def _resolve_aiops_enabled(config: WorkbenchConfig) -> bool:
    """Use domains.aiops.enabled as the explicit authoritative switch for the AIOps domain."""
    return bool(config.aiops.enabled)
