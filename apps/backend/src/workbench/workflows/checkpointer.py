"""Lifecycle-managed real LangGraph AsyncSqliteSaver checkpointer."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any


class AsyncSqliteCheckpointerManager:
    """Lazily initializes and cleanly closes a real LangGraph AsyncSqliteSaver."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(db_path)
        self._stack: AsyncExitStack | None = None
        self._saver: Any | None = None
        self._lock = asyncio.Lock()

    async def get_checkpointer(self) -> Any:
        if self._saver is not None:
            return self._saver
        async with self._lock:
            if self._saver is not None:
                return self._saver
            if self._db_path != ":memory:":
                path = Path(self._db_path)
                if not path.is_absolute():
                    path = Path.cwd() / path
                path.parent.mkdir(parents=True, exist_ok=True)
                conn_str = str(path)
            else:
                conn_str = ":memory:"

            from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

            stack = AsyncExitStack()
            try:
                saver: Any = await stack.enter_async_context(
                    AsyncSqliteSaver.from_conn_string(conn_str)
                )
                if hasattr(saver, "setup"):
                    await saver.setup()
            except BaseException:
                await stack.aclose()
                raise
            self._stack = stack
            self._saver = saver
            return saver

    async def close(self) -> None:
        async with self._lock:
            stack = self._stack
            self._stack = None
            self._saver = None
        if stack is not None:
            await stack.aclose()
