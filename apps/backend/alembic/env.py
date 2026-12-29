"""Alembic environment supporting SQLite batch mode and project config resolution."""

from __future__ import annotations

from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import engine_from_config, pool

from workbench.config import ConfigError, load_workbench_config
from workbench.storage.models import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _resolve_sync_url() -> str:
    configured = config.get_main_option("sqlalchemy.url")
    if configured and configured != "sqlite:///./var/workbench.sqlite3":
        return _to_sync_url(configured)
    try:
        wb_config = load_workbench_config()
        return _to_sync_url(wb_config.backend.database_url)
    except ConfigError:
        return _to_sync_url(configured or "sqlite:///./var/workbench.sqlite3")


def _to_sync_url(url: str) -> str:
    if url.startswith("sqlite+aiosqlite://"):
        sync_url = url.replace("sqlite+aiosqlite://", "sqlite://", 1)
        _ensure_sqlite_parent(sync_url)
        return sync_url
    if url.startswith("sqlite://"):
        _ensure_sqlite_parent(url)
    return url


def _ensure_sqlite_parent(sync_url: str) -> None:
    if ":memory:" in sync_url:
        return
    if sync_url.startswith("sqlite:///"):
        raw_path = sync_url.removeprefix("sqlite:///")
        path = Path(raw_path)
        if not path.is_absolute():
            path = Path.cwd() / path
        path.parent.mkdir(parents=True, exist_ok=True)


def _include_object(
    _obj: object,
    name: str | None,
    type_: str,
    _reflected: bool,
    _compare_to: object,
) -> bool:
    if type_ == "table" and name is not None and name.startswith("document_chunks_fts"):
        return False
    return True


def run_migrations_offline() -> None:
    url = _resolve_sync_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        render_as_batch=url.startswith("sqlite"),
        include_object=_include_object,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    url = _resolve_sync_url()
    section = config.get_section(config.config_ini_section, {})
    section["sqlalchemy.url"] = url
    connectable = engine_from_config(
        section,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=url.startswith("sqlite"),
            include_object=_include_object,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
