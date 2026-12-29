"""Deterministic document chunking shared identically by chunk-preview and indexing."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, cast

from workbench.documents.parser import ParsedDocument, ParsedSection
from workbench.errors import AppError

ChunkingStrategy = Literal["heading-aware", "fixed-character", "paragraph"]
VALID_CHUNKING_STRATEGIES: frozenset[str] = frozenset(
    {"heading-aware", "fixed-character", "paragraph"}
)

MIN_CHUNK_CHARS = 100
MAX_CHUNK_CHARS = 5000


@dataclass(frozen=True, slots=True)
class ChunkingConfig:
    strategy: ChunkingStrategy = "heading-aware"
    max_characters: int = 1000
    overlap_characters: int = 150

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy,
            "maxCharacters": self.max_characters,
            "overlapCharacters": self.overlap_characters,
        }

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, Any] | None,
        *,
        default_max_characters: int = 1000,
        default_overlap_characters: int = 150,
    ) -> ChunkingConfig:
        if not raw:
            return cls(
                strategy="heading-aware",
                max_characters=default_max_characters,
                overlap_characters=default_overlap_characters,
            )
        strategy_raw = raw.get("strategy", "heading-aware")
        if not isinstance(strategy_raw, str) or strategy_raw not in VALID_CHUNKING_STRATEGIES:
            raise AppError(
                "VALIDATION_INVALID_ARGUMENT",
                "chunking.strategy must be one of: heading-aware, fixed-character, paragraph.",
            )
        max_chars = _parse_int_field(
            raw.get("maxCharacters", default_max_characters),
            field_name="chunking.maxCharacters",
            min_value=MIN_CHUNK_CHARS,
            max_value=MAX_CHUNK_CHARS,
        )
        overlap_chars = _parse_int_field(
            raw.get("overlapCharacters", min(default_overlap_characters, max_chars - 1)),
            field_name="chunking.overlapCharacters",
            min_value=0,
            max_value=max_chars - 1,
        )
        return cls(
            strategy=cast(ChunkingStrategy, strategy_raw),
            max_characters=max_chars,
            overlap_characters=overlap_chars,
        )


def parse_chunking_json(
    raw_json: str | None,
    *,
    default_max_characters: int = 1000,
    default_overlap_characters: int = 150,
) -> ChunkingConfig:
    """Parse optional JSON chunking configuration from multipart form field."""
    if raw_json is None or not raw_json.strip():
        return ChunkingConfig(
            strategy="heading-aware",
            max_characters=default_max_characters,
            overlap_characters=default_overlap_characters,
        )
    try:
        parsed: Any = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            "chunking must be a valid JSON object.",
        ) from exc
    if not isinstance(parsed, Mapping):
        raise AppError("VALIDATION_INVALID_ARGUMENT", "chunking must be a JSON object.")
    return ChunkingConfig.from_mapping(
        cast(Mapping[str, Any], parsed),
        default_max_characters=default_max_characters,
        default_overlap_characters=default_overlap_characters,
    )


@dataclass(frozen=True, slots=True)
class DocumentChunkDraft:
    chunk_index: int
    content: str
    heading_path: tuple[str, ...]
    page_number: int | None
    char_start: int
    char_end: int
    metadata: dict[str, Any]

    @property
    def heading_path_str(self) -> str | None:
        return " / ".join(self.heading_path) if self.heading_path else None


def chunk_parsed_document(
    parsed: ParsedDocument,
    config: ChunkingConfig,
) -> list[DocumentChunkDraft]:
    """Chunk a ParsedDocument deterministically with accurate structural provenance."""
    if config.strategy == "heading-aware":
        raw_chunks = _chunk_heading_aware(parsed, config)
    elif config.strategy == "paragraph":
        raw_chunks = _chunk_by_paragraph(parsed, config)
    else:
        raw_chunks = _chunk_fixed_character(parsed, config)

    # Compute exact offsets against parsed.text with monotonic cursor tracking.
    full_text = parsed.text
    cursor = 0
    drafts: list[DocumentChunkDraft] = []
    for idx, (content, heading_path, page_number) in enumerate(raw_chunks):
        cleaned = content.strip()
        if not cleaned:
            continue
        start = _locate_span(full_text, cleaned, cursor)
        end = min(start + len(cleaned), len(full_text))
        step_end = start + max(len(cleaned) - config.overlap_characters, 1)
        cursor = max(cursor, min(step_end, len(full_text)))
        drafts.append(
            DocumentChunkDraft(
                chunk_index=idx,
                content=cleaned,
                heading_path=heading_path,
                page_number=page_number,
                char_start=start,
                char_end=end,
                metadata={
                    "chunkIndex": idx,
                    "charStart": start,
                    "charEnd": end,
                    "headingPath": " / ".join(heading_path) if heading_path else None,
                    "pageNumber": page_number,
                    "chunkingStrategy": config.strategy,
                },
            )
        )
    return drafts


def _chunk_heading_aware(
    parsed: ParsedDocument,
    config: ChunkingConfig,
) -> list[tuple[str, tuple[str, ...], int | None]]:
    sections: tuple[ParsedSection, ...] = parsed.sections or (
        ParsedSection(heading_path=(), text=parsed.text, page_number=None, section_index=0),
    )
    results: list[tuple[str, tuple[str, ...], int | None]] = []
    for section in sections:
        text = section.text.strip()
        if not text:
            continue
        if len(text) <= config.max_characters:
            results.append((text, section.heading_path, section.page_number))
            continue
        for piece in _split_text_recursive(
            text,
            max_chars=config.max_characters,
            overlap_chars=config.overlap_characters,
        ):
            results.append((piece, section.heading_path, section.page_number))
    return results


def _chunk_by_paragraph(
    parsed: ParsedDocument,
    config: ChunkingConfig,
) -> list[tuple[str, tuple[str, ...], int | None]]:
    sections: tuple[ParsedSection, ...] = parsed.sections or (
        ParsedSection(heading_path=(), text=parsed.text, page_number=None, section_index=0),
    )
    results: list[tuple[str, tuple[str, ...], int | None]] = []
    buffer: list[str] = []
    buffer_len = 0
    buffer_heading: tuple[str, ...] = ()
    buffer_page: int | None = None

    def flush() -> None:
        nonlocal buffer, buffer_len
        if buffer:
            results.append(("\n\n".join(buffer), buffer_heading, buffer_page))
            buffer = []
            buffer_len = 0

    for section in sections:
        paragraphs = [p.strip() for p in re.split(r"\n{2,}", section.text) if p.strip()]
        for para in paragraphs:
            if len(para) > config.max_characters:
                flush()
                for piece in _split_text_recursive(
                    para,
                    max_chars=config.max_characters,
                    overlap_chars=config.overlap_characters,
                ):
                    results.append((piece, section.heading_path, section.page_number))
                continue

            if not buffer:
                buffer = [para]
                buffer_len = len(para)
                buffer_heading = section.heading_path
                buffer_page = section.page_number
                continue

            projected = buffer_len + 2 + len(para)
            same_page = section.page_number == buffer_page
            if projected <= config.max_characters and same_page:
                buffer.append(para)
                buffer_len = projected
            else:
                prev_tail = buffer[-1]
                flush()
                if (
                    config.overlap_characters > 0
                    and same_page
                    and len(prev_tail) <= config.overlap_characters
                    and len(prev_tail) + 2 + len(para) <= config.max_characters
                ):
                    buffer = [prev_tail, para]
                    buffer_len = len(prev_tail) + 2 + len(para)
                else:
                    buffer = [para]
                    buffer_len = len(para)
                buffer_heading = section.heading_path
                buffer_page = section.page_number

    flush()
    return results


def _chunk_fixed_character(
    parsed: ParsedDocument,
    config: ChunkingConfig,
) -> list[tuple[str, tuple[str, ...], int | None]]:
    sections: tuple[ParsedSection, ...] = parsed.sections or (
        ParsedSection(heading_path=(), text=parsed.text, page_number=None, section_index=0),
    )
    # Track section offsets to attach provenance to fixed windows.
    section_spans: list[tuple[int, int, tuple[str, ...], int | None]] = []
    pos = 0
    for sec in sections:
        found = _locate_span(parsed.text, sec.text.strip(), pos)
        end = found + len(sec.text.strip())
        section_spans.append((found, end, sec.heading_path, sec.page_number))
        pos = max(pos, end)

    pieces = _split_text_recursive(
        parsed.text,
        max_chars=config.max_characters,
        overlap_chars=config.overlap_characters,
    )
    results: list[tuple[str, tuple[str, ...], int | None]] = []
    search_cursor = 0
    for piece in pieces:
        start = _locate_span(parsed.text, piece, search_cursor)
        search_cursor = max(
            search_cursor,
            start + max(len(piece) - config.overlap_characters, 1),
        )
        heading: tuple[str, ...] = ()
        page: int | None = None
        for span_start, span_end, span_heading, span_page in section_spans:
            if span_start <= start < max(span_end, span_start + 1):
                heading = span_heading
                page = span_page
                break
        results.append((piece, heading, page))
    return results


def _split_text_recursive(
    text: str,
    *,
    max_chars: int,
    overlap_chars: int,
) -> list[str]:
    """Split text on semantic boundaries while honoring max_chars and overlap_chars."""
    cleaned = text.strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]

    chunks: list[str] = []
    start = 0
    length = len(cleaned)
    while start < length:
        target_end = min(start + max_chars, length)
        if target_end >= length:
            piece = cleaned[start:length].strip()
            if piece:
                chunks.append(piece)
            break

        split_at = _find_best_split_point(cleaned, start, target_end)
        piece = cleaned[start:split_at].strip()
        if piece:
            chunks.append(piece)

        if split_at >= length:
            break
        next_start = max(split_at - overlap_chars, start + 1)
        # Avoid starting mid-word when backing up for overlap.
        if next_start > start and next_start < split_at:
            ws_pos = cleaned.find(" ", next_start, split_at)
            nl_pos = cleaned.find("\n", next_start, split_at)
            candidates = [p + 1 for p in (ws_pos, nl_pos) if p != -1]
            if candidates:
                next_start = min(candidates)
        start = next_start
    return chunks


def _find_best_split_point(text: str, start: int, target_end: int) -> int:
    min_split = start + max((target_end - start) // 2, 1)
    for delimiter in ("\n\n", "\n", "。", ". ", "；", "; ", " "):
        idx = text.rfind(delimiter, min_split, target_end)
        if idx != -1:
            return idx + len(delimiter)
    return target_end


def _locate_span(full_text: str, needle: str, cursor: int) -> int:
    if not needle:
        return cursor
    found = full_text.find(needle, cursor)
    if found != -1:
        return found
    prefix = needle[: min(len(needle), 64)]
    found_prefix = full_text.find(prefix, cursor)
    if found_prefix != -1:
        return found_prefix
    found_global = full_text.find(prefix)
    return found_global if found_global != -1 else min(cursor, len(full_text))


def _parse_int_field(
    value: Any,
    *,
    field_name: str,
    min_value: int,
    max_value: int,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise AppError("VALIDATION_INVALID_ARGUMENT", f"{field_name} must be an integer.")
    if value < min_value or value > max_value:
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            f"{field_name} must be between {min_value} and {max_value}.",
        )
    return value
