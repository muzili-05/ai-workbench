"""Cached, strictly-typed JSON configuration loader with public frontend allowlisting."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[4]
DEFAULT_PROJECT_CONFIG_PATH = DEFAULT_REPO_ROOT / "config" / "project.json"
DEFAULT_TEMPLATE_CONFIG_PATH = DEFAULT_REPO_ROOT / "config" / "project.template.json"


class ConfigError(RuntimeError):
    """Raised when project JSON configuration is missing or malformed."""


def _empty_dict() -> dict[str, Any]:
    return {}


@dataclass(frozen=True, slots=True)
class AppSettings:
    env: str
    project_name: str
    enabled_domains: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class BackendSettings:
    host: str
    port: int
    database_url: str
    cors_allowed_origins: tuple[str, ...]
    log_level: str


@dataclass(frozen=True, slots=True)
class AuthSettings:
    session_ttl_seconds: int
    session_idle_timeout_seconds: int
    touch_throttle_seconds: int
    rate_limit_window_seconds: int
    rate_limit_max_requests: int


@dataclass(frozen=True, slots=True)
class JobsSettings:
    concurrency: int
    lease_seconds: int
    idle_poll_seconds: float
    default_max_attempts: int
    shutdown_grace_seconds: float


@dataclass(frozen=True, slots=True)
class FrontendPublicSettings:
    title: str
    api_base_url: str


@dataclass(frozen=True, slots=True)
class LlmSettings:
    provider: str = "openai-compatible"
    api_key: str = ""
    base_url: str = ""
    chat_model: str = ""
    fast_model: str = ""
    embedding_model: str = ""
    embedding_dimensions: int = 1024
    rerank_model: str = ""
    rerank_url: str = ""
    retrieval_api_key: str = ""
    retrieval_base_url: str = ""
    temperature: float = 0.2
    timeout_seconds: float = 120.0
    max_retries: int = 2
    chat_extra_body: Mapping[str, Any] = field(default_factory=_empty_dict)

    @property
    def effective_retrieval_api_key(self) -> str:
        return self.retrieval_api_key or self.api_key

    @property
    def effective_retrieval_base_url(self) -> str:
        return (self.retrieval_base_url or self.base_url).rstrip("/")


@dataclass(frozen=True, slots=True)
class VectorStoreSettings:
    uri: str = "http://127.0.0.1:19530"
    collection_name: str = "workbench_chunks"
    vector_dimension: int = 1024
    index_type: str = "HNSW"
    metric_type: str = "COSINE"
    timeout_seconds: float = 10.0
    index_params: Mapping[str, Any] = field(
        default_factory=lambda: {"M": 16, "efConstruction": 200}
    )
    search_params: Mapping[str, Any] = field(default_factory=lambda: {"ef": 64})


@dataclass(frozen=True, slots=True)
class DocumentsSettings:
    blob_dir: str = "./var/blobs"
    max_upload_bytes: int = 10 * 1024 * 1024
    default_chunk_size: int = 1000
    default_chunk_overlap: int = 150
    default_rrf_k: int = 60
    default_top_k: int = 8
    max_top_k: int = 30
    vector_candidate_limit: int = 30
    lexical_candidate_limit: int = 30
    rerank_candidate_limit: int = 20
    rerank_timeout_seconds: float = 15.0


@dataclass(frozen=True, slots=True)
class McpSettings:
    allow_local_allowlist: tuple[str, ...] = ()
    default_timeout_seconds: int = 15
    default_retries: int = 1
    discovery_cache_ttl_seconds: float = 30.0


@dataclass(frozen=True, slots=True)
class ChatSettings:
    default_context_window_tokens: int = 64_000
    sliding_window_messages: int = 6
    auto_compact_threshold_ratio: float = 0.70
    every_n_turns_compact: int = 30
    max_tool_rounds: int = 8
    stream_timeout_seconds: float = 180.0
    max_skill_bytes: int = 65_536


@dataclass(frozen=True, slots=True)
class WorkflowSettings:
    checkpoint_db_path: str = "./var/workflow_checkpoints.sqlite3"
    max_steps_per_run: int = 12


@dataclass(frozen=True, slots=True)
class AlertSourceSettings:
    id: str
    type: str
    alerts_api: str
    username: str = ""
    password: str = ""


@dataclass(frozen=True, slots=True)
class AiopsDomainSettings:
    enabled: bool = False
    cls_mcp_sse_url: str = ""
    alert_timeout_seconds: float = 5.0
    alert_sources: tuple[AlertSourceSettings, ...] = ()
    max_replan_rounds: int = 3
    max_plan_steps: int = 6


@dataclass(frozen=True, slots=True)
class WorkbenchConfig:
    app: AppSettings
    backend: BackendSettings
    auth: AuthSettings
    jobs: JobsSettings
    frontend: FrontendPublicSettings
    llm: LlmSettings = LlmSettings()
    vector_store: VectorStoreSettings = VectorStoreSettings()
    documents: DocumentsSettings = DocumentsSettings()
    mcp: McpSettings = McpSettings()
    chat: ChatSettings = ChatSettings()
    workflows: WorkflowSettings = WorkflowSettings()
    aiops: AiopsDomainSettings = AiopsDomainSettings()
    raw: Mapping[str, Any] = field(default_factory=_empty_dict)

    def public_frontend_payload(self) -> dict[str, str]:
        """Return strictly allowlisted frontend settings with zero backend secrets."""
        return {
            "title": self.frontend.title,
            "apiBaseUrl": self.frontend.api_base_url,
        }


_CONFIG_CACHE: dict[tuple[Path, Path], tuple[tuple[int | None, int | None], WorkbenchConfig]] = {}


def clear_config_cache() -> None:
    """Clear the mtime-indexed config cache (primarily for tests)."""
    _CONFIG_CACHE.clear()


def load_workbench_config(
    config_path: Path | str | None = None,
    *,
    user_override_path: Path | str | None = None,
    fallback_to_template: bool = False,
) -> WorkbenchConfig:
    """Load and merge project JSON config with mtime caching."""
    base_path = (
        Path(config_path).resolve() if config_path is not None else DEFAULT_PROJECT_CONFIG_PATH
    )
    if not base_path.exists():
        if fallback_to_template and config_path is None and DEFAULT_TEMPLATE_CONFIG_PATH.exists():
            base_path = DEFAULT_TEMPLATE_CONFIG_PATH
        else:
            raise ConfigError(f"Project configuration file not found: {base_path}")

    override_path = (
        Path(user_override_path).resolve()
        if user_override_path is not None
        else base_path.with_name("user.project.json")
    )

    cache_key = (base_path, override_path)
    signature = (_mtime_ns(base_path), _mtime_ns(override_path))
    cached = _CONFIG_CACHE.get(cache_key)
    if cached is not None and cached[0] == signature:
        return cached[1]

    base_data = _read_json_object(base_path)
    merged: dict[str, Any] = dict(base_data)
    if override_path.exists() and override_path != base_path:
        override_data = _read_json_object(override_path)
        merged = _deep_merge(merged, override_data)

    parsed = _parse_workbench_config(merged)
    _CONFIG_CACHE[cache_key] = (signature, parsed)
    return parsed


def extract_public_frontend_config(
    config_path: Path | str | None = None,
    *,
    user_override_path: Path | str | None = None,
    fallback_to_template: bool = False,
) -> dict[str, str]:
    """Extract only safe public frontend keys from project configuration."""
    return load_workbench_config(
        config_path=config_path,
        user_override_path=user_override_path,
        fallback_to_template=fallback_to_template,
    ).public_frontend_payload()


def _parse_workbench_config(data: Mapping[str, Any]) -> WorkbenchConfig:
    app_section = require_section(data, "app")
    backend_section = require_section(data, "backend")
    auth_section = require_section(data, "auth")
    jobs_section = require_section(data, "jobs")
    frontend_section = require_section(data, "frontend")

    app_settings = AppSettings(
        env=require_str(app_section, "env"),
        project_name=require_str(app_section, "projectName"),
        enabled_domains=require_str_tuple(app_section, "enabledDomains"),
    )
    backend_settings = BackendSettings(
        host=require_str(backend_section, "host"),
        port=require_int(backend_section, "port", min_value=1, max_value=65535),
        database_url=require_str(backend_section, "databaseUrl"),
        cors_allowed_origins=require_str_tuple(backend_section, "corsAllowedOrigins"),
        log_level=require_str(backend_section, "logLevel").upper(),
    )
    auth_settings = AuthSettings(
        session_ttl_seconds=require_int(auth_section, "sessionTtlSeconds", min_value=60),
        session_idle_timeout_seconds=require_int(
            auth_section, "sessionIdleTimeoutSeconds", min_value=30
        ),
        touch_throttle_seconds=require_int(auth_section, "touchThrottleSeconds", min_value=0),
        rate_limit_window_seconds=require_int(auth_section, "rateLimitWindowSeconds", min_value=1),
        rate_limit_max_requests=require_int(auth_section, "rateLimitMaxRequests", min_value=1),
    )
    jobs_settings = JobsSettings(
        concurrency=require_int(jobs_section, "concurrency", min_value=1, max_value=64),
        lease_seconds=require_int(jobs_section, "leaseSeconds", min_value=2, max_value=3600),
        idle_poll_seconds=require_float(jobs_section, "idlePollSeconds", min_value=0.05),
        default_max_attempts=require_int(
            jobs_section, "defaultMaxAttempts", min_value=1, max_value=20
        ),
        shutdown_grace_seconds=require_float(jobs_section, "shutdownGraceSeconds", min_value=0.1),
    )
    frontend_settings = FrontendPublicSettings(
        title=require_str(frontend_section, "title"),
        api_base_url=require_str(frontend_section, "apiBaseUrl").rstrip("/"),
    )
    llm_settings = _parse_llm_settings(optional_section(data, "llm"))
    vector_store_settings = _parse_vector_store_settings(optional_section(data, "vectorStore"))
    if llm_settings.embedding_dimensions != vector_store_settings.vector_dimension:
        raise ConfigError(
            "Configuration mismatch: 'llm.embeddingDimensions' "
            f"({llm_settings.embedding_dimensions}) must match "
            f"'vectorStore.vectorDimension' ({vector_store_settings.vector_dimension})."
        )
    documents_settings = _parse_documents_settings(optional_section(data, "documents"))
    mcp_settings = _parse_mcp_settings(optional_section(data, "mcp"))
    chat_settings = _parse_chat_settings(optional_section(data, "chat"))
    workflow_settings = _parse_workflow_settings(optional_section(data, "workflows"))
    domains_section = optional_section(data, "domains")
    aiops_settings = _parse_aiops_settings(
        optional_section(domains_section, "aiops") if domains_section is not None else None
    )
    return WorkbenchConfig(
        app=app_settings,
        backend=backend_settings,
        auth=auth_settings,
        jobs=jobs_settings,
        frontend=frontend_settings,
        llm=llm_settings,
        vector_store=vector_store_settings,
        documents=documents_settings,
        mcp=mcp_settings,
        chat=chat_settings,
        workflows=workflow_settings,
        aiops=aiops_settings,
        raw=data,
    )


def _parse_llm_settings(section: Mapping[str, Any] | None) -> LlmSettings:
    if section is None:
        return LlmSettings(chat_extra_body={})
    extra_body = optional_section(section, "chatExtraBody")
    return LlmSettings(
        provider=optional_str(section, "provider", default="openai-compatible"),
        api_key=optional_str(section, "apiKey", default=""),
        base_url=optional_str(section, "baseUrl", default="").rstrip("/"),
        chat_model=optional_str(section, "chatModel", default=""),
        fast_model=optional_str(section, "fastModel", default=""),
        embedding_model=optional_str(section, "embeddingModel", default=""),
        embedding_dimensions=optional_int(
            section, "embeddingDimensions", default=1024, min_value=1, max_value=16384
        ),
        rerank_model=optional_str(section, "rerankModel", default=""),
        rerank_url=optional_str(section, "rerankUrl", default=""),
        retrieval_api_key=optional_str(section, "retrievalApiKey", default=""),
        retrieval_base_url=optional_str(section, "retrievalBaseUrl", default="").rstrip("/"),
        temperature=optional_float(
            section, "temperature", default=0.2, min_value=0.0, max_value=2.0
        ),
        timeout_seconds=optional_float(
            section, "timeoutSeconds", default=120.0, min_value=1.0, max_value=600.0
        ),
        max_retries=optional_int(section, "maxRetries", default=2, min_value=0, max_value=10),
        chat_extra_body=dict(extra_body) if extra_body is not None else {},
    )


def _parse_vector_store_settings(section: Mapping[str, Any] | None) -> VectorStoreSettings:
    default_index_params: dict[str, Any] = {"M": 16, "efConstruction": 200}
    default_search_params: dict[str, Any] = {"ef": 64}
    if section is None:
        return VectorStoreSettings(
            index_params=default_index_params,
            search_params=default_search_params,
        )
    index_params = optional_section(section, "indexParams")
    search_params = optional_section(section, "searchParams")
    return VectorStoreSettings(
        uri=optional_str(section, "uri", default="http://127.0.0.1:19530"),
        collection_name=optional_str(section, "collectionName", default="workbench_chunks"),
        vector_dimension=optional_int(
            section, "vectorDimension", default=1024, min_value=1, max_value=16384
        ),
        index_type=optional_str(section, "indexType", default="HNSW"),
        metric_type=optional_str(section, "metricType", default="COSINE"),
        timeout_seconds=optional_float(
            section, "timeoutSeconds", default=10.0, min_value=0.5, max_value=120.0
        ),
        index_params=dict(index_params) if index_params is not None else default_index_params,
        search_params=dict(search_params) if search_params is not None else default_search_params,
    )


def _parse_documents_settings(section: Mapping[str, Any] | None) -> DocumentsSettings:
    if section is None:
        return DocumentsSettings()
    default_chunk_size = optional_int(
        section, "defaultChunkSize", default=1000, min_value=100, max_value=5000
    )
    default_chunk_overlap = optional_int(
        section, "defaultChunkOverlap", default=150, min_value=0, max_value=4999
    )
    if default_chunk_overlap >= default_chunk_size:
        raise ConfigError(
            "Configuration field 'defaultChunkOverlap' must be smaller than 'defaultChunkSize'."
        )
    default_top_k = optional_int(section, "defaultTopK", default=8, min_value=1, max_value=100)
    max_top_k = optional_int(section, "maxTopK", default=30, min_value=1, max_value=200)
    if default_top_k > max_top_k:
        raise ConfigError("Configuration field 'defaultTopK' must be <= 'maxTopK'.")
    return DocumentsSettings(
        blob_dir=optional_str(section, "blobDir", default="./var/blobs") or "./var/blobs",
        max_upload_bytes=optional_int(
            section,
            "maxUploadBytes",
            default=10 * 1024 * 1024,
            min_value=1024,
            max_value=100 * 1024 * 1024,
        ),
        default_chunk_size=default_chunk_size,
        default_chunk_overlap=default_chunk_overlap,
        default_rrf_k=optional_int(section, "defaultRrfK", default=60, min_value=1, max_value=1000),
        default_top_k=default_top_k,
        max_top_k=max_top_k,
        vector_candidate_limit=optional_int(
            section, "vectorCandidateLimit", default=30, min_value=1, max_value=200
        ),
        lexical_candidate_limit=optional_int(
            section, "lexicalCandidateLimit", default=30, min_value=1, max_value=200
        ),
        rerank_candidate_limit=optional_int(
            section, "rerankCandidateLimit", default=20, min_value=1, max_value=100
        ),
        rerank_timeout_seconds=optional_float(
            section, "rerankTimeoutSeconds", default=15.0, min_value=0.5, max_value=120.0
        ),
    )


def _parse_mcp_settings(section: Mapping[str, Any] | None) -> McpSettings:
    if section is None:
        return McpSettings()
    allowlist_raw = section.get("allowLocalAllowlist")
    allowlist: tuple[str, ...] = ()
    if allowlist_raw is not None:
        allowlist = require_str_tuple(section, "allowLocalAllowlist")
    return McpSettings(
        allow_local_allowlist=allowlist,
        default_timeout_seconds=optional_int(
            section, "defaultTimeoutSeconds", default=15, min_value=1, max_value=300
        ),
        default_retries=optional_int(
            section, "defaultRetries", default=1, min_value=0, max_value=5
        ),
        discovery_cache_ttl_seconds=optional_float(
            section, "discoveryCacheTtlSeconds", default=30.0, min_value=0.0, max_value=3600.0
        ),
    )


def _parse_chat_settings(section: Mapping[str, Any] | None) -> ChatSettings:
    if section is None:
        return ChatSettings()
    return ChatSettings(
        default_context_window_tokens=optional_int(
            section,
            "defaultContextWindowTokens",
            default=64_000,
            min_value=1024,
            max_value=2_000_000,
        ),
        sliding_window_messages=optional_int(
            section, "slidingWindowMessages", default=6, min_value=2, max_value=100
        ),
        auto_compact_threshold_ratio=optional_float(
            section, "autoCompactThresholdRatio", default=0.70, min_value=0.2, max_value=0.95
        ),
        every_n_turns_compact=optional_int(
            section, "everyNTurnsCompact", default=30, min_value=2, max_value=500
        ),
        max_tool_rounds=optional_int(
            section, "maxToolRounds", default=8, min_value=1, max_value=32
        ),
        stream_timeout_seconds=optional_float(
            section, "streamTimeoutSeconds", default=180.0, min_value=5.0, max_value=900.0
        ),
        max_skill_bytes=optional_int(
            section, "maxSkillBytes", default=65_536, min_value=1024, max_value=512_000
        ),
    )


def _parse_workflow_settings(section: Mapping[str, Any] | None) -> WorkflowSettings:
    if section is None:
        return WorkflowSettings()
    return WorkflowSettings(
        checkpoint_db_path=(
            optional_str(
                section,
                "checkpointDbPath",
                default="./var/workflow_checkpoints.sqlite3",
            )
            or "./var/workflow_checkpoints.sqlite3"
        ),
        max_steps_per_run=optional_int(
            section, "maxStepsPerRun", default=12, min_value=1, max_value=100
        ),
    )


def _parse_aiops_settings(section: Mapping[str, Any] | None) -> AiopsDomainSettings:
    if section is None:
        return AiopsDomainSettings()
    enabled_raw = section.get("enabled", False)
    if not isinstance(enabled_raw, bool):
        raise ConfigError("Configuration field 'domains.aiops.enabled' must be a boolean.")
    raw_sources = section.get("alertSources", [])
    if not isinstance(raw_sources, list):
        raise ConfigError("Configuration field 'domains.aiops.alertSources' must be a list.")
    sources: list[AlertSourceSettings] = []
    for item in cast(list[Any], raw_sources):
        if not isinstance(item, Mapping):
            raise ConfigError("Each item in 'domains.aiops.alertSources' must be an object.")
        src = cast(Mapping[str, Any], item)
        src_type = require_str(src, "type")
        if src_type not in {"prometheus-v1", "alertmanager-v2"}:
            raise ConfigError(
                f"Unsupported alert source type '{src_type}'. "
                "Expected prometheus-v1 or alertmanager-v2."
            )
        sources.append(
            AlertSourceSettings(
                id=require_str(src, "id"),
                type=src_type,
                alerts_api=optional_str(src, "alertsApi", default=""),
                username=optional_str(src, "username", default=""),
                password=optional_str(src, "password", default=""),
            )
        )
    return AiopsDomainSettings(
        enabled=enabled_raw,
        cls_mcp_sse_url=optional_str(section, "clsMcpSseUrl", default=""),
        alert_timeout_seconds=optional_float(
            section, "alertTimeoutSeconds", default=5.0, min_value=0.5, max_value=60.0
        ),
        alert_sources=tuple(sources),
        max_replan_rounds=optional_int(
            section, "maxReplanRounds", default=3, min_value=0, max_value=10
        ),
        max_plan_steps=optional_int(
            section, "maxPlanSteps", default=6, min_value=1, max_value=20
        ),
    )


def require_section(data: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = data.get(key)
    if not isinstance(value, Mapping):
        raise ConfigError(f"Configuration section '{key}' must be an object.")
    return cast(Mapping[str, Any], value)


def optional_section(data: Mapping[str, Any], key: str) -> Mapping[str, Any] | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ConfigError(f"Configuration section '{key}' must be an object.")
    return cast(Mapping[str, Any], value)


def require_str(section: Mapping[str, Any], key: str) -> str:
    value = section.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"Configuration field '{key}' must be a non-empty string.")
    return value.strip()


def optional_str(section: Mapping[str, Any], key: str, *, default: str = "") -> str:
    if key not in section or section[key] is None:
        return default
    value = section[key]
    if not isinstance(value, str):
        raise ConfigError(f"Configuration field '{key}' must be a string.")
    return value.strip()


def optional_int(
    section: Mapping[str, Any],
    key: str,
    *,
    default: int,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    if key not in section or section[key] is None:
        return default
    return require_int(section, key, min_value=min_value, max_value=max_value)


def optional_float(
    section: Mapping[str, Any],
    key: str,
    *,
    default: float,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float:
    if key not in section or section[key] is None:
        return default
    return require_float(section, key, min_value=min_value, max_value=max_value)


def require_int(
    section: Mapping[str, Any],
    key: str,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    value = section.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"Configuration field '{key}' must be an integer.")
    if min_value is not None and value < min_value:
        raise ConfigError(f"Configuration field '{key}' must be >= {min_value}.")
    if max_value is not None and value > max_value:
        raise ConfigError(f"Configuration field '{key}' must be <= {max_value}.")
    return value


def require_float(
    section: Mapping[str, Any],
    key: str,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float:
    value = section.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"Configuration field '{key}' must be a number.")
    parsed = float(value)
    if min_value is not None and parsed < min_value:
        raise ConfigError(f"Configuration field '{key}' must be >= {min_value}.")
    if max_value is not None and parsed > max_value:
        raise ConfigError(f"Configuration field '{key}' must be <= {max_value}.")
    return parsed


def require_str_tuple(section: Mapping[str, Any], key: str) -> tuple[str, ...]:
    value = section.get(key)
    if not isinstance(value, list):
        raise ConfigError(f"Configuration field '{key}' must be a list of strings.")
    result: list[str] = []
    for item in cast(list[Any], value):
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(f"Configuration field '{key}' contains an invalid string item.")
        result.append(item.strip())
    return tuple(result)


def _read_json_object(path: Path) -> dict[str, Any]:
    try:
        loaded: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"Failed to read configuration JSON at {path}: {exc}") from exc
    if not isinstance(loaded, dict):
        raise ConfigError(f"Configuration root in {path} must be a JSON object.")
    return cast(dict[str, Any], loaded)


def _deep_merge(base: dict[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = dict(base)
    for key, value in override.items():
        existing = merged.get(key)
        if isinstance(existing, dict) and isinstance(value, Mapping):
            merged[key] = _deep_merge(
                cast(dict[str, Any], existing),
                cast(Mapping[str, Any], value),
            )
        else:
            merged[key] = value
    return merged


def _mtime_ns(path: Path) -> int | None:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None
