"""CJK-aware token accounting and sliding-window rolling memory compaction."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from workbench.config import ChatSettings

MemoryMode = Literal["auto_70", "every_30_turns", "manual"]
SUPPORTED_MEMORY_MODES = frozenset({"auto_70", "every_30_turns", "manual"})


@dataclass(frozen=True, slots=True)
class CompactableMessage:
    sequence: int
    role: str
    content: str
    token_estimate: int


@dataclass(frozen=True, slots=True)
class MemoryStateSnapshot:
    mode: MemoryMode
    context_window_tokens: int
    estimated_tokens: int
    occupancy_ratio: float
    summary_text: str
    summarized_until_seq: int
    uncompacted_message_count: int
    can_compact: bool


def estimate_tokens(text: str) -> int:
    """CJK-aware token heuristic avoiding 3x undercounting of Chinese text."""
    if not text:
        return 0
    cjk_chars = 0
    other_chars = 0
    for ch in text:
        code = ord(ch)
        if (
            0x4E00 <= code <= 0x9FFF
            or 0x3400 <= code <= 0x4DBF
            or 0x3000 <= code <= 0x303F
            or 0xFF00 <= code <= 0xFFEF
        ):
            cjk_chars += 1
        else:
            other_chars += 1
    # Chinese characters typically tokenize around 1.2–1.6 tokens/char; ASCII ~4 chars/token.
    estimated = math.ceil(cjk_chars * 1.45 + other_chars / 3.8)
    return max(1, estimated)


def estimate_context_tokens(
    *,
    system_prompt: str,
    messages: Sequence[CompactableMessage],
    tool_schemas: Sequence[Mapping[str, Any]] = (),
    loaded_skill_texts: Sequence[str] = (),
) -> int:
    """Estimate total prompt context including system prompt, tools, loaded skills, and history."""
    total = estimate_tokens(system_prompt) + 12
    for msg in messages:
        msg_tokens = msg.token_estimate if msg.token_estimate > 0 else estimate_tokens(msg.content)
        total += msg_tokens + 6
    if tool_schemas:
        serialized_tools = json.dumps(list(tool_schemas), ensure_ascii=False)
        total += estimate_tokens(serialized_tools)
    for skill_text in loaded_skill_texts:
        total += estimate_tokens(skill_text) + 8
    return total


def select_messages_for_compaction(
    uncompacted_messages: Sequence[CompactableMessage],
    *,
    sliding_window_messages: int,
) -> tuple[list[CompactableMessage], int]:
    """Select older messages for compaction while preserving the most recent window verbatim."""
    preserve = max(2, sliding_window_messages)
    if len(uncompacted_messages) <= preserve:
        return [], 0
    to_compact = list(uncompacted_messages[:-preserve])
    return to_compact, to_compact[-1].sequence


def can_compact_messages(
    uncompacted_messages: Sequence[CompactableMessage],
    *,
    sliding_window_messages: int,
) -> bool:
    """Return True only when messages exist strictly outside the verbatim sliding window."""
    return len(uncompacted_messages) > max(2, sliding_window_messages)


def should_auto_compact(
    *,
    mode: MemoryMode,
    uncompacted_messages: Sequence[CompactableMessage],
    estimated_tokens: int,
    context_window_tokens: int,
    settings: ChatSettings,
) -> bool:
    """Evaluate whether a session should trigger automatic sliding-window compaction."""
    if not can_compact_messages(
        uncompacted_messages,
        sliding_window_messages=settings.sliding_window_messages,
    ):
        return False
    if mode == "manual":
        return False
    if mode == "auto_70":
        window = max(1, context_window_tokens)
        return (estimated_tokens / window) >= settings.auto_compact_threshold_ratio
    # every_30_turns: count user messages outside compacted history.
    user_turns = sum(1 for msg in uncompacted_messages if msg.role == "user")
    return user_turns >= settings.every_n_turns_compact


def build_compaction_prompt_with_boundary(
    *,
    existing_summary: str,
    messages_to_compact: Sequence[CompactableMessage],
    max_input_chars: int = 24_000,
) -> tuple[str, int, int]:
    """Build bounded rolling-summary prompt and return (prompt, last_included_seq, included_count).

    Ensures callers never advance summarized_until_seq past messages that were truncated out.
    """
    parts: list[str] = [
        "请将以下较早的对话记录合并压缩为简洁、准确的中文结构化摘要，保留关键事实、决策、用户偏好、"
        "实体 ID 与未决待办，严禁编造对话中未出现的信息。"
    ]
    if existing_summary.strip():
        parts.append(f"【已有历史摘要】\n{existing_summary.strip()[:6000]}")

    transcript_lines: list[str] = []
    used_chars = 0
    last_included_seq = 0
    included_count = 0
    for msg in messages_to_compact:
        line = f"[{msg.role}#{msg.sequence}] {msg.content.strip()}"
        if included_count > 0 and used_chars + len(line) > max_input_chars:
            break
        truncated_first = False
        if included_count == 0 and len(line) > max_input_chars:
            line = line[:max_input_chars]
            truncated_first = True
        transcript_lines.append(line)
        used_chars += len(line)
        last_included_seq = msg.sequence
        included_count += 1
        if truncated_first:
            break
    parts.append("【待合并的较早对话】\n" + "\n".join(transcript_lines))
    return "\n\n".join(parts), last_included_seq, included_count


def build_compaction_prompt(
    *,
    existing_summary: str,
    messages_to_compact: Sequence[CompactableMessage],
    max_input_chars: int = 24_000,
) -> str:
    """Construct a bounded rolling-summary prompt for the fast compaction LLM."""
    prompt, _last_seq, _count = build_compaction_prompt_with_boundary(
        existing_summary=existing_summary,
        messages_to_compact=messages_to_compact,
        max_input_chars=max_input_chars,
    )
    return prompt


def fallback_extractive_summary_with_boundary(
    *,
    existing_summary: str,
    messages_to_compact: Sequence[CompactableMessage],
    max_chars: int = 2400,
) -> tuple[str, int, int]:
    """Deterministic prefix summary returning (summary, last_included_seq, included_count)."""
    lines: list[str] = []
    used = 0
    if existing_summary.strip():
        prefix = existing_summary.strip()[:1000]
        lines.append(prefix)
        used += len(prefix)

    last_included_seq = 0
    included_count = 0
    for msg in messages_to_compact:
        snippet = " ".join(msg.content.strip().split())[:160]
        entry = f"- {msg.role}: {snippet}" if snippet else ""
        if included_count > 0 and used + len(entry) + 1 > max_chars:
            break
        if entry:
            lines.append(entry)
            used += len(entry) + 1
        last_included_seq = msg.sequence
        included_count += 1
    return "\n".join(lines)[:max_chars], last_included_seq, included_count


def fallback_extractive_summary(
    *,
    existing_summary: str,
    messages_to_compact: Sequence[CompactableMessage],
    max_chars: int = 2400,
) -> str:
    """Deterministic fallback summary when compaction LLM is unconfigured or errors out."""
    summary, _last_seq, _count = fallback_extractive_summary_with_boundary(
        existing_summary=existing_summary,
        messages_to_compact=messages_to_compact,
        max_chars=max_chars,
    )
    return summary


def build_memory_state(
    *,
    mode: MemoryMode,
    context_window_tokens: int,
    estimated_tokens: int,
    summary_text: str,
    summarized_until_seq: int,
    uncompacted_messages: Sequence[CompactableMessage],
    sliding_window_messages: int,
) -> MemoryStateSnapshot:
    window = max(1, context_window_tokens)
    occupancy = round(min(estimated_tokens / window, 1.0), 4)
    return MemoryStateSnapshot(
        mode=mode,
        context_window_tokens=window,
        estimated_tokens=estimated_tokens,
        occupancy_ratio=occupancy,
        summary_text=summary_text,
        summarized_until_seq=summarized_until_seq,
        uncompacted_message_count=len(uncompacted_messages),
        can_compact=can_compact_messages(
            uncompacted_messages,
            sliding_window_messages=sliding_window_messages,
        ),
    )
