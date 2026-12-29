"""Async OpenAI-compatible embedding client with batching, dimension checks, and retries."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any, Protocol, cast

import httpx

from workbench.config import LlmSettings
from workbench.observability import redact_text


class EmbeddingError(RuntimeError):
    """Raised when embedding generation fails."""


class EmbeddingNotConfiguredError(EmbeddingError):
    """Raised when embedding model or credentials are not configured."""


class EmbeddingProvider(Protocol):
    @property
    def is_configured(self) -> bool: ...

    @property
    def dimensions(self) -> int: ...

    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]: ...

    async def embed_query(self, query: str) -> list[float]: ...

    async def close(self) -> None: ...


class OpenAICompatibleEmbeddingClient:
    """Async HTTP client for OpenAI/DashScope-compatible /embeddings endpoints."""

    def __init__(
        self,
        settings: LlmSettings,
        *,
        batch_size: int = 10,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._batch_size = max(1, batch_size)
        self._external_client = http_client is not None
        self._client = http_client

    @property
    def is_configured(self) -> bool:
        return bool(
            self._settings.embedding_model
            and self._settings.effective_retrieval_base_url
            and self._settings.effective_retrieval_api_key
        )

    @property
    def dimensions(self) -> int:
        return self._settings.embedding_dimensions

    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        if not self.is_configured:
            raise EmbeddingNotConfiguredError(
                "Embedding model, baseUrl, and API key must be configured for vector indexing."
            )
        results: list[list[float]] = []
        for start in range(0, len(texts), self._batch_size):
            batch = list(texts[start : start + self._batch_size])
            batch_vectors = await self._embed_batch(batch)
            results.extend(batch_vectors)
        return results

    async def embed_query(self, query: str) -> list[float]:
        vectors = await self.embed_texts([query])
        return vectors[0]

    async def close(self) -> None:
        if self._client is not None and not self._external_client:
            await self._client.aclose()
            self._client = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._settings.timeout_seconds)
        return self._client

    async def _embed_batch(self, batch: list[str]) -> list[list[float]]:
        url = f"{self._settings.effective_retrieval_base_url}/embeddings"
        headers = {
            "Authorization": f"Bearer {self._settings.effective_retrieval_api_key}",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "model": self._settings.embedding_model,
            "input": batch,
            "dimensions": self._settings.embedding_dimensions,
        }
        attempts = self._settings.max_retries + 1
        last_error: Exception | None = None

        for attempt in range(attempts):
            try:
                response = await self._get_client().post(url, json=payload, headers=headers)
                if response.status_code in {429, 500, 502, 503, 504} and attempt + 1 < attempts:
                    await asyncio.sleep(0.3 * (2**attempt))
                    continue
                if response.status_code >= 400:
                    raise EmbeddingError(
                        f"Embedding API returned HTTP {response.status_code}: "
                        f"{redact_text(response.text[:300])}"
                    )
                body: Any = response.json()
                return _parse_embeddings_response(
                    body,
                    expected_count=len(batch),
                    expected_dimensions=self._settings.embedding_dimensions,
                )
            except EmbeddingError:
                raise
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc
                if attempt + 1 < attempts:
                    await asyncio.sleep(0.3 * (2**attempt))
                    continue
                break
            except Exception as exc:
                raise EmbeddingError(
                    f"Unexpected embedding error: {redact_text(str(exc))}"
                ) from exc

        raise EmbeddingError(
            f"Embedding request failed after {attempts} attempts: "
            f"{redact_text(str(last_error) if last_error else 'unknown')}"
        )


def _parse_embeddings_response(
    body: Any,
    *,
    expected_count: int,
    expected_dimensions: int,
) -> list[list[float]]:
    if not isinstance(body, dict):
        raise EmbeddingError("Embedding response must be a JSON object.")
    body_dict = cast(dict[str, Any], body)
    raw_data = body_dict.get("data")
    if not isinstance(raw_data, list):
        raise EmbeddingError(
            f"Embedding response count mismatch (expected {expected_count})."
        )
    data_list = cast(list[Any], raw_data)
    if len(data_list) != expected_count:
        raise EmbeddingError(
            f"Embedding response count mismatch (expected {expected_count})."
        )
    indexed: list[tuple[int, list[float]]] = []
    for pos, raw_item in enumerate(data_list):
        if not isinstance(raw_item, dict):
            raise EmbeddingError("Embedding response item must be an object.")
        item_dict = cast(dict[str, Any], raw_item)
        idx = item_dict.get("index", pos)
        embedding = item_dict.get("embedding")
        if not isinstance(idx, int) or not isinstance(embedding, list):
            raise EmbeddingError("Embedding response item missing valid index/vector.")
        vec = [float(x) for x in cast(list[Any], embedding)]
        if len(vec) != expected_dimensions:
            raise EmbeddingError(
                f"Embedding vector dimension mismatch: got {len(vec)}, "
                f"expected {expected_dimensions}."
            )
        indexed.append((idx, vec))
    indexed.sort(key=lambda pair: pair[0])
    return [vec for _, vec in indexed]
