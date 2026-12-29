"""Async Rerank client supporting OpenAI/Jina/Cohere and DashScope formats."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol, cast

import httpx

from workbench.config import LlmSettings
from workbench.observability import redact_text


class RerankError(RuntimeError):
    """Raised when a rerank provider call fails or returns invalid data."""


@dataclass(frozen=True, slots=True)
class RerankResultItem:
    index: int
    score: float


class RerankProvider(Protocol):
    @property
    def is_configured(self) -> bool: ...

    async def rerank(
        self,
        *,
        query: str,
        documents: Sequence[str],
        top_n: int,
    ) -> list[RerankResultItem]: ...

    async def close(self) -> None: ...


class HttpRerankClient:
    """Async HTTP reranker supporting standard /rerank and DashScope text/vl rerank schemas."""

    def __init__(
        self,
        settings: LlmSettings,
        *,
        timeout_seconds: float = 15.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._timeout_seconds = timeout_seconds
        self._external_client = http_client is not None
        self._client = http_client

    @property
    def is_configured(self) -> bool:
        return bool(
            self._settings.rerank_model
            and self._settings.rerank_url
            and self._settings.effective_retrieval_api_key
        )

    async def rerank(
        self,
        *,
        query: str,
        documents: Sequence[str],
        top_n: int,
    ) -> list[RerankResultItem]:
        if not documents:
            return []
        if not self.is_configured:
            raise RerankError("Rerank model, URL, or API key is not configured.")

        capped_top_n = max(1, min(top_n, len(documents)))
        payload = self._build_payload(query=query, documents=documents, top_n=capped_top_n)
        headers = {
            "Authorization": f"Bearer {self._settings.effective_retrieval_api_key}",
            "Content-Type": "application/json",
        }
        attempts = min(self._settings.max_retries + 1, 3)
        last_error: Exception | None = None

        for attempt in range(attempts):
            try:
                response = await self._get_client().post(
                    self._settings.rerank_url,
                    json=payload,
                    headers=headers,
                )
                if response.status_code in {429, 500, 502, 503, 504} and attempt + 1 < attempts:
                    await asyncio.sleep(0.25 * (2**attempt))
                    continue
                if response.status_code >= 400:
                    raise RerankError(
                        f"Rerank API returned HTTP {response.status_code}: "
                        f"{redact_text(response.text[:300])}"
                    )
                return _parse_rerank_response(
                    response.json(),
                    doc_count=len(documents),
                    top_n=capped_top_n,
                )
            except RerankError:
                raise
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc
                if attempt + 1 < attempts:
                    await asyncio.sleep(0.25 * (2**attempt))
                    continue
                break
            except Exception as exc:
                raise RerankError(
                    f"Unexpected rerank error: {redact_text(str(exc))}"
                ) from exc

        raise RerankError(
            f"Rerank request failed after {attempts} attempts: "
            f"{redact_text(str(last_error) if last_error else 'unknown')}"
        )

    async def close(self) -> None:
        if self._client is not None and not self._external_client:
            await self._client.aclose()
            self._client = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout_seconds)
        return self._client

    def _build_payload(
        self,
        *,
        query: str,
        documents: Sequence[str],
        top_n: int,
    ) -> dict[str, Any]:
        is_dashscope = "dashscope.aliyuncs.com" in self._settings.rerank_url.lower()
        if not is_dashscope:
            return {
                "model": self._settings.rerank_model,
                "query": query,
                "documents": list(documents),
                "top_n": top_n,
            }
        is_vl = "vl" in self._settings.rerank_model.lower()
        if is_vl:
            return {
                "model": self._settings.rerank_model,
                "input": {
                    "query": {"text": query},
                    "documents": [{"text": doc} for doc in documents],
                },
                "parameters": {"top_n": top_n, "return_documents": False},
            }
        return {
            "model": self._settings.rerank_model,
            "input": {"query": query, "documents": list(documents)},
            "parameters": {"top_n": top_n, "return_documents": False},
        }


def _parse_rerank_response(
    body: Any,
    *,
    doc_count: int,
    top_n: int,
) -> list[RerankResultItem]:
    if not isinstance(body, dict):
        raise RerankError("Rerank response must be a JSON object.")
    body_dict = cast(dict[str, Any], body)
    raw_results: Any = body_dict.get("results")
    if raw_results is None:
        output_obj = body_dict.get("output")
        if isinstance(output_obj, dict):
            raw_results = cast(dict[str, Any], output_obj).get("results")
    if not isinstance(raw_results, list):
        raise RerankError("Rerank response missing 'results' list.")

    seen: set[int] = set()
    parsed: list[RerankResultItem] = []
    for item in cast(list[Any], raw_results):
        if not isinstance(item, dict):
            raise RerankError("Rerank result item must be an object.")
        item_dict = cast(dict[str, Any], item)
        idx = item_dict.get("index")
        raw_score = item_dict.get("relevance_score", item_dict.get("score"))
        if isinstance(idx, bool) or not isinstance(idx, int) or not (0 <= idx < doc_count):
            raise RerankError(f"Rerank result contains out-of-range index: {idx!r}.")
        if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
            raise RerankError("Rerank result missing numeric relevance score.")
        score = float(raw_score)
        if not math.isfinite(score):
            raise RerankError("Rerank result contains non-finite relevance score.")
        if idx in seen:
            continue
        seen.add(idx)
        parsed.append(RerankResultItem(index=idx, score=score))

    parsed.sort(key=lambda r: (-r.score, r.index))
    return parsed[:top_n]
