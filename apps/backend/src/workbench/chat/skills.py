"""Strict SKILL.md parser/validator and progressive disclosure system prompt builder."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePath
from typing import Any, cast

import yaml

from workbench.domains.registry import DomainProfile
from workbench.errors import AppError

MAX_SKILL_NAME_LENGTH = 64
MAX_SKILL_DESCRIPTION_LENGTH = 1024
DEFAULT_MAX_SKILL_BYTES = 65_536

_FRONTMATTER_RE = re.compile(r"^---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n|$)", re.DOTALL)
_KEBAB_CASE_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


@dataclass(frozen=True, slots=True)
class ValidatedSkill:
    filename: str
    name: str
    description: str
    content: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class ProgressiveSkillMeta:
    id: str
    name: str
    description: str
    content: str


def validate_skill_upload(
    filename: str | None,
    raw_bytes: bytes,
    *,
    max_bytes: int = DEFAULT_MAX_SKILL_BYTES,
) -> ValidatedSkill:
    """Validate an uploaded SKILL.md file using yaml.safe_load and strict frontmatter rules."""
    clean_filename = PurePath(filename or "").name.strip()
    if not clean_filename or not clean_filename.lower().endswith(".md"):
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            "Skill file must be a Markdown file (e.g. SKILL.md).",
        )
    if not raw_bytes:
        raise AppError("VALIDATION_INVALID_ARGUMENT", "Skill file is empty.")
    if len(raw_bytes) > max_bytes:
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            f"Skill file exceeds maximum allowed size of {max_bytes} bytes.",
        )

    try:
        decoded = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            "Skill file must be valid UTF-8 text.",
        ) from exc

    normalized = decoded.lstrip("\ufeff")
    match = _FRONTMATTER_RE.match(normalized)
    if match is None:
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            "Skill Markdown must start with YAML frontmatter delimited by '---'.",
        )

    frontmatter_raw = match.group(1)
    body = normalized[match.end() :].strip()
    if not body:
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            "Skill Markdown body cannot be empty.",
        )

    try:
        parsed_yaml: Any = yaml.safe_load(frontmatter_raw)
    except yaml.YAMLError as exc:
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            f"Skill frontmatter YAML is invalid: {exc}",
        ) from exc

    if not isinstance(parsed_yaml, Mapping):
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            "Skill YAML frontmatter must be a mapping with 'name' and 'description'.",
        )
    meta = cast(Mapping[str, Any], parsed_yaml)

    raw_name = meta.get("name")
    raw_description = meta.get("description")
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise AppError("VALIDATION_INVALID_ARGUMENT", "Skill frontmatter requires 'name'.")
    if not isinstance(raw_description, str) or not raw_description.strip():
        raise AppError("VALIDATION_INVALID_ARGUMENT", "Skill frontmatter requires 'description'.")

    name = raw_name.strip()
    description = " ".join(raw_description.strip().split())
    if len(name) > MAX_SKILL_NAME_LENGTH or not _KEBAB_CASE_RE.fullmatch(name):
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            "Skill 'name' must be kebab-case (a-z, 0-9, '-') and at most 64 characters.",
        )
    if len(description) > MAX_SKILL_DESCRIPTION_LENGTH:
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            f"Skill 'description' must be at most {MAX_SKILL_DESCRIPTION_LENGTH} characters.",
        )

    return ValidatedSkill(
        filename=clean_filename,
        name=name,
        description=description,
        content=body,
        size_bytes=len(raw_bytes),
    )


def build_system_prompt(
    *,
    domain: DomainProfile,
    user_prompt: str | None = None,
    skills: Sequence[ProgressiveSkillMeta] = (),
    memory_summary: str = "",
) -> str:
    """Assemble system prompt from DomainProfile + user prompt + metadata-only Skill catalog."""
    sections: list[str] = [domain.system_policy.strip()]

    if user_prompt and user_prompt.strip():
        sections.append(f"用户系统提示词：\n{user_prompt.strip()}")

    if skills:
        catalog_lines = [
            "可用技能（渐进式按需加载 — 仅当任务匹配某技能描述时调用 `load_skill` 读取完整正文）："
        ]
        for skill in skills:
            catalog_lines.append(f"- `{skill.name}`: {skill.description}")
        sections.append("\n".join(catalog_lines))

    if memory_summary.strip():
        sections.append(f"历史对话压缩摘要（仅供参考，最近对话仍以原文呈现）：\n{memory_summary.strip()}")

    return "\n\n".join(sections)
