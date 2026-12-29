"""Deterministic bilingual (ASCII/technical + CJK) tokenizer and safe SQLite FTS5 query builder."""

from __future__ import annotations

import re

_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:[._:/-][A-Za-z0-9]+)*")
_ASCII_SUBTOKEN_SPLIT_RE = re.compile(r"[._:/-]+")
_CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+")
_COMBINED_RE = re.compile(
    r"[A-Za-z0-9]+(?:[._:/-][A-Za-z0-9]+)*|[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+"
)

MAX_FTS_QUERY_TERMS = 48


def extract_bm25_tokens(text: str) -> list[str]:
    """Tokenize mixed ASCII/operational identifiers and CJK runs into BM25-friendly terms."""
    tokens: list[str] = []
    for match in _COMBINED_RE.finditer(text):
        raw = match.group(0)
        if _ASCII_TOKEN_RE.fullmatch(raw):
            lowered = raw.lower()
            tokens.append(lowered)
            subtokens = [part for part in _ASCII_SUBTOKEN_SPLIT_RE.split(lowered) if part]
            if len(subtokens) > 1:
                tokens.extend(subtokens)
        else:
            # CJK run: emit unigrams and overlapping bigrams for 1-char and multi-char recall.
            chars = list(raw)
            tokens.extend(chars)
            if len(chars) >= 2:
                tokens.extend(raw[idx : idx + 2] for idx in range(len(chars) - 1))
    return tokens


def tokenize_for_bm25(text: str, *, heading_path: str | None = None) -> str:
    """Produce a space-delimited FTS5 token stream with light heading boost."""
    tokens: list[str] = []
    if heading_path:
        heading_tokens = extract_bm25_tokens(heading_path)
        tokens.extend(heading_tokens)
        tokens.extend(heading_tokens)
    tokens.extend(extract_bm25_tokens(text))
    return " ".join(tokens)


def build_fts5_match_query(query: str) -> str:
    """Build an injection-safe SQLite FTS5 MATCH query string from arbitrary user input."""
    prioritized: list[str] = []
    fallback_cjk_unigrams: list[str] = []
    seen: set[str] = set()

    for match in _COMBINED_RE.finditer(query):
        raw = match.group(0)
        if _ASCII_TOKEN_RE.fullmatch(raw):
            lowered = raw.lower()
            candidates = [lowered]
            subtokens = [part for part in _ASCII_SUBTOKEN_SPLIT_RE.split(lowered) if part]
            if len(subtokens) > 1:
                candidates.extend(subtokens)
            for term in candidates:
                if term not in seen:
                    seen.add(term)
                    prioritized.append(term)
        elif _CJK_RUN_RE.fullmatch(raw):
            if len(raw) == 1:
                if raw not in seen:
                    seen.add(raw)
                    prioritized.append(raw)
            else:
                # Prefer bigrams for precision; include unigrams as secondary recall terms.
                for idx in range(len(raw) - 1):
                    bigram = raw[idx : idx + 2]
                    if bigram not in seen:
                        seen.add(bigram)
                        prioritized.append(bigram)
                for char in raw:
                    if char not in seen:
                        seen.add(char)
                        fallback_cjk_unigrams.append(char)

    ordered = (prioritized + fallback_cjk_unigrams)[:MAX_FTS_QUERY_TERMS]
    if not ordered:
        return ""
    # Double-quote each term so FTS5 operators (AND/OR/NOT/NEAR/*/:) are treated as literals.
    quoted = [f'"{term.replace(chr(34), chr(34) * 2)}"' for term in ordered]
    return " OR ".join(quoted)
