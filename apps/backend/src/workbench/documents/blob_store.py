"""Path-safe local blob store for raw uploaded documents with atomic writes."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from workbench.errors import AppError


class BlobStore(Protocol):
    async def put_bytes(self, relative_path: str, data: bytes) -> str: ...

    async def get_bytes(self, relative_path: str) -> bytes | None: ...

    async def delete(self, relative_path: str) -> None: ...

    async def exists(self, relative_path: str) -> bool: ...


class LocalFileBlobStore:
    """Filesystem blob storage with strict root-jail path validation and atomic replacement."""

    def __init__(self, root_dir: Path | str) -> None:
        self._root = Path(root_dir).resolve()

    @property
    def root_dir(self) -> Path:
        return self._root

    def _resolve_safe(self, relative_path: str) -> Path:
        cleaned = relative_path.strip().replace("\\", "/")
        if not cleaned or "\x00" in cleaned or cleaned.startswith("/"):
            raise AppError("VALIDATION_INVALID_ARGUMENT", "Invalid blob storage path.")
        candidate = (self._root / cleaned).resolve()
        try:
            candidate.relative_to(self._root)
        except ValueError as exc:
            raise AppError(
                "VALIDATION_INVALID_ARGUMENT",
                "Blob path escapes storage root.",
            ) from exc
        if candidate == self._root:
            raise AppError("VALIDATION_INVALID_ARGUMENT", "Blob path must point to a file.")
        return candidate

    async def put_bytes(self, relative_path: str, data: bytes) -> str:
        target = self._resolve_safe(relative_path)

        def _write() -> None:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
            try:
                tmp_path.write_bytes(data)
                os.replace(tmp_path, target)
            except Exception:
                if tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)
                raise

        await asyncio.to_thread(_write)
        return relative_path.strip().replace("\\", "/")

    async def get_bytes(self, relative_path: str) -> bytes | None:
        target = self._resolve_safe(relative_path)

        def _read() -> bytes | None:
            if not target.is_file():
                return None
            return target.read_bytes()

        return await asyncio.to_thread(_read)

    async def delete(self, relative_path: str) -> None:
        target = self._resolve_safe(relative_path)

        def _remove() -> None:
            target.unlink(missing_ok=True)
            parent = target.parent
            while parent != self._root and parent.is_dir():
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent

        await asyncio.to_thread(_remove)

    async def exists(self, relative_path: str) -> bool:
        target = self._resolve_safe(relative_path)
        return await asyncio.to_thread(target.is_file)
