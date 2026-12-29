"""Pooled OpenAI-compatible streaming chat model client supporting reasoning & tool calls."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

import httpx

from workbench.config import LlmSettings
from workbench.observability import redact_text


class LlmChatError(RuntimeError):
    """Raised when an upstream streaming chat model call fails."""


@dataclass(frozen=True, slots=True)
class LlmToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True, slots=True)
class LlmStreamChunk:
    content_delta: str = ""
    reasoning_delta: str = ""
    tool_calls: tuple[LlmToolCall, ...] = ()
    usage_total_tokens: int | None = None
    finish_reason: str | None = None


@dataclass(frozen=True, slots=True)
class LlmToolSpec:
    name: str
    description: str
    parameters: dict[str, Any] = field(
        default_factory=lambda: {"type": "object", "properties": {}}
    )

    def to_openai_dict(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class ChatModelProvider(Protocol):
    @property
    def is_configured(self) -> bool: ...

    def stream_chat(
        self,
        *,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[LlmToolSpec] = (),
        use_fast_model: bool = False,
    ) -> AsyncIterator[LlmStreamChunk]: ...

    async def complete_text(
        self,
        *,
        messages: Sequence[Mapping[str, Any]],
        use_fast_model: bool = True,
    ) -> str: ...

    async def close(self) -> None: ...


class OpenAICompatibleChatClient:
    """Pooled httpx client for OpenAI-compatible chat completions (Qwen, DeepSeek, OpenAI)."""

    def __init__(
        self,
        settings: LlmSettings,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._owns_client = http_client is None
        self._client: httpx.AsyncClient | None = http_client

    @property
    def is_configured(self) -> bool:
        return bool(
            self._settings.api_key
            and self._settings.base_url
            and (self._settings.chat_model or self._settings.fast_model)
        )

    def _resolve_model(self, *, use_fast_model: bool) -> str:
        if use_fast_model and self._settings.fast_model:
            return self._settings.fast_model
        return self._settings.chat_model or self._settings.fast_model

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self._settings.timeout_seconds, connect=15.0),
                limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
            )
        return self._client

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def stream_chat(
        self,
        *,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[LlmToolSpec] = (),
        use_fast_model: bool = False,
    ) -> AsyncIterator[LlmStreamChunk]:
        if not self.is_configured:
            raise LlmChatError(
                "Chat model is not configured. Set llm.apiKey, llm.baseUrl, and llm.chatModel."
            )

        url = f"{self._settings.base_url.rstrip('/')}/chat/completions"
        payload: dict[str, Any] = {
            "model": self._resolve_model(use_fast_model=use_fast_model),
            "messages": [dict(msg) for msg in messages],
            "temperature": self._settings.temperature,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if tools:
            payload["tools"] = [tool.to_openai_dict() for tool in tools]
            payload["tool_choice"] = "auto"
        for extra_key, extra_val in self._settings.chat_extra_body.items():
            if extra_key not in {"model", "messages", "stream"}:
                payload[extra_key] = extra_val

        headers = {
            "Authorization": f"Bearer {self._settings.api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        client = await self._get_client()

        attempts = max(1, self._settings.max_retries + 1)
        for attempt in range(attempts):
            emitted_any = False
            try:
                async with client.stream("POST", url, json=payload, headers=headers) as response:
                    if response.status_code in {429, 500, 502, 503, 504} and attempt + 1 < attempts:
                        delay = _retry_delay(response, attempt)
                        await response.aread()
                        await asyncio.sleep(delay)
                        continue
                    if response.status_code >= 400:
                        body = (await response.aread()).decode("utf-8", errors="replace")
                        raise LlmChatError(
                            f"Chat provider returned HTTP {response.status_code}: "
                            f"{redact_text(body[:400])}"
                        )
                    async for chunk in _parse_openai_sse_stream(response):
                        emitted_any = True
                        yield chunk
                    return
            except LlmChatError:
                raise
            except (httpx.HTTPError, asyncio.TimeoutError) as exc:
                # Never replay a turn after partial tokens were already emitted to the caller.
                if not emitted_any and attempt + 1 < attempts:
                    await asyncio.sleep(min(0.4 * (2**attempt), 4.0))
                    continue
                raise LlmChatError(
                    f"Chat provider request failed: {redact_text(str(exc))}"
                ) from exc

    async def complete_text(
        self,
        *,
        messages: Sequence[Mapping[str, Any]],
        use_fast_model: bool = True,
    ) -> str:
        parts: list[str] = []
        async for chunk in self.stream_chat(
            messages=messages,
            tools=(),
            use_fast_model=use_fast_model,
        ):
            if chunk.content_delta:
                parts.append(chunk.content_delta)
        return "".join(parts).strip()


async def _parse_openai_sse_stream(
    response: httpx.Response,
) -> AsyncIterator[LlmStreamChunk]:
    pending_tool_calls: dict[int, dict[str, str]] = {}
    last_finish_reason: str | None = None
    last_usage_total: int | None = None
    saw_done_marker = False

    async for raw_line in response.aiter_lines():
        line = raw_line.strip()
        if not line or not line.startswith("data:"):
            continue
        data_str = line.removeprefix("data:").strip()
        if data_str == "[DONE]":
            saw_done_marker = True
            break
        try:
            event_obj: Any = json.loads(data_str)
        except json.JSONDecodeError:
            continue
        if not isinstance(event_obj, Mapping):
            continue
        event = cast(Mapping[str, Any], event_obj)

        usage = event.get("usage")
        if isinstance(usage, Mapping):
            total_tokens = cast(Mapping[str, Any], usage).get("total_tokens")
            if isinstance(total_tokens, int) and not isinstance(total_tokens, bool):
                last_usage_total = total_tokens

        choices = event.get("choices")
        if not isinstance(choices, list) or not choices:
            continue
        first_choice = cast(Mapping[str, Any], choices[0])
        finish_reason = first_choice.get("finish_reason")
        if isinstance(finish_reason, str) and finish_reason:
            last_finish_reason = finish_reason

        delta_obj = first_choice.get("delta")
        if not isinstance(delta_obj, Mapping):
            continue
        delta = cast(Mapping[str, Any], delta_obj)

        content_delta, block_reasoning = _extract_content_and_thinking(delta.get("content"))
        reasoning_delta = _extract_reasoning_field(delta) + block_reasoning

        raw_tool_calls = delta.get("tool_calls")
        if isinstance(raw_tool_calls, list):
            for tc_item in cast(list[Any], raw_tool_calls):
                if not isinstance(tc_item, Mapping):
                    continue
                tc = cast(Mapping[str, Any], tc_item)
                idx = int(tc.get("index", 0))
                slot = pending_tool_calls.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                tc_id = tc.get("id")
                if isinstance(tc_id, str) and tc_id:
                    slot["id"] = tc_id
                fn = tc.get("function")
                if isinstance(fn, Mapping):
                    fn_map = cast(Mapping[str, Any], fn)
                    fn_name = fn_map.get("name")
                    fn_args = fn_map.get("arguments")
                    if isinstance(fn_name, str) and fn_name:
                        slot["name"] += fn_name
                    if isinstance(fn_args, str) and fn_args:
                        slot["arguments"] += fn_args

        if content_delta or reasoning_delta:
            yield LlmStreamChunk(
                content_delta=content_delta,
                reasoning_delta=reasoning_delta,
            )

    # Reject tool calls on abnormal termination (e.g. length truncation + [DONE]) or malformed JSON.
    abnormal_finish = last_finish_reason in {"length", "content_filter", "error"}
    stream_completed = not abnormal_finish and (
        last_finish_reason in {"tool_calls", "stop", "function_call"} or saw_done_marker
    )
    finalized_calls: list[LlmToolCall] = []
    if stream_completed:
        for idx in sorted(pending_tool_calls):
            slot = pending_tool_calls[idx]
            if not slot["name"]:
                continue
            parsed_args = _parse_strict_tool_arguments(slot["arguments"])
            if parsed_args is None:
                continue
            finalized_calls.append(
                LlmToolCall(
                    id=slot["id"] or f"call_{idx}",
                    name=slot["name"],
                    arguments=parsed_args,
                )
            )

    if finalized_calls or last_usage_total is not None or last_finish_reason is not None:
        yield LlmStreamChunk(
            tool_calls=tuple(finalized_calls),
            usage_total_tokens=last_usage_total,
            finish_reason=last_finish_reason,
        )


def _extract_reasoning_field(delta: Mapping[str, Any]) -> str:
    for key in ("reasoning_content", "reasoning"):
        val = delta.get(key)
        if isinstance(val, str) and val:
            return val
    return ""


def _extract_content_and_thinking(content: Any) -> tuple[str, str]:
    if isinstance(content, str):
        return content, ""
    if isinstance(content, list):
        text_parts: list[str] = []
        think_parts: list[str] = []
        for item in cast(list[Any], content):
            if not isinstance(item, Mapping):
                continue
            block = cast(Mapping[str, Any], item)
            block_type = str(block.get("type", "")).lower()
            if block_type in {"thinking", "reasoning"}:
                val = block.get("thinking") or block.get("reasoning") or block.get("text")
                if isinstance(val, str) and val:
                    think_parts.append(val)
            elif block_type in {"text", "output_text"}:
                val = block.get("text")
                if isinstance(val, str) and val:
                    text_parts.append(val)
        return "".join(text_parts), "".join(think_parts)
    return "", ""


def _parse_strict_tool_arguments(raw: str) -> dict[str, Any] | None:
    """Parse tool arguments strictly as a complete JSON object; reject truncated/malformed JSON."""
    cleaned = raw.strip()
    if not cleaned:
        return {}
    try:
        parsed: Any = json.loads(cleaned)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    return cast(dict[str, Any], parsed)


def _retry_delay(response: httpx.Response, attempt: int) -> float:
    retry_after = response.headers.get("retry-after")
    if retry_after is not None:
        try:
            parsed = float(retry_after)
            if 0.0 < parsed <= 30.0:
                return parsed
        except ValueError:
            pass
    return min(0.4 * (2**attempt), 4.0)
