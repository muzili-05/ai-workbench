"""Tests for config loading, caching, strict typing, public allowlisting, and repo hygiene."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import REPO_ROOT
from workbench.config import (
    ConfigError,
    clear_config_cache,
    extract_public_frontend_config,
    load_workbench_config,
    require_float,
    require_int,
)


def test_gitignore_blocks_local_configs_and_secrets() -> None:
    raw_lines = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    lines = [line.strip() for line in raw_lines]
    assert "config/project.json" in lines
    assert "config/user.project.json" in lines
    assert ".env" in lines
    assert "apps/backend/var/" in lines


def test_templates_contain_no_populated_secrets() -> None:
    base: dict[str, Any] = json.loads(
        (REPO_ROOT / "config" / "project.template.json").read_text(encoding="utf-8")
    )
    user: dict[str, Any] = json.loads(
        (REPO_ROOT / "config" / "user.project.template.json").read_text(encoding="utf-8")
    )
    assert base["llm"]["apiKey"] == ""
    assert base["llm"]["retrievalApiKey"] == ""
    assert user["llm"]["apiKey"] == ""
    assert base["domains"]["aiops"]["enabled"] is False
    assert base["domains"]["aiops"]["clsMcpSseUrl"] == ""
    assert user["domains"]["aiops"]["enabled"] is False


def test_require_int_and_float_reject_booleans() -> None:
    with pytest.raises(ConfigError):
        require_int({"port": True}, "port")
    with pytest.raises(ConfigError):
        require_float({"idlePollSeconds": False}, "idlePollSeconds")


def test_config_merge_caching_and_public_frontend_allowlist(tmp_path: Path) -> None:
    clear_config_cache()
    template = json.loads(
        (REPO_ROOT / "config" / "project.template.json").read_text(encoding="utf-8")
    )
    template["llm"]["apiKey"] = "sk-super-secret-backend-key-123456"
    base_file = tmp_path / "project.json"
    user_file = tmp_path / "user.project.json"
    base_file.write_text(json.dumps(template), encoding="utf-8")
    user_file.write_text(
        json.dumps(
            {
                "frontend": {"title": "My Custom Workbench"},
                "llm": {"apiKey": "sk-user-override-secret-999999"},
            }
        ),
        encoding="utf-8",
    )

    first = load_workbench_config(base_file)
    second = load_workbench_config(base_file)
    assert first is second
    assert first.frontend.title == "My Custom Workbench"

    # Public frontend payload MUST only expose allowlisted keys, never backend secrets.
    public_payload = extract_public_frontend_config(base_file)
    assert public_payload == {
        "title": "My Custom Workbench",
        "apiBaseUrl": "http://127.0.0.1:8000",
    }
    serialized = json.dumps(public_payload)
    assert "sk-super-secret" not in serialized
    assert "sk-user-override" not in serialized

    # Updating override file invalidates mtime cache.
    user_file.write_text(json.dumps({"frontend": {"title": "Updated Title"}}), encoding="utf-8")
    stat = user_file.stat()
    os.utime(user_file, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
    refreshed = load_workbench_config(base_file)
    assert refreshed is not first
    assert refreshed.frontend.title == "Updated Title"


def test_config_rejects_vector_dimension_mismatch_and_invalid_chunk_overlap(
    tmp_path: Path,
) -> None:
    clear_config_cache()
    template = json.loads(
        (REPO_ROOT / "config" / "project.template.json").read_text(encoding="utf-8")
    )
    template["llm"]["embeddingDimensions"] = 512
    template["vectorStore"]["vectorDimension"] = 1024
    mismatch_file = tmp_path / "mismatch.json"
    mismatch_file.write_text(json.dumps(template), encoding="utf-8")
    with pytest.raises(ConfigError, match="embeddingDimensions"):
        load_workbench_config(mismatch_file)

    template["llm"]["embeddingDimensions"] = 1024
    template["documents"]["defaultChunkSize"] = 500
    template["documents"]["defaultChunkOverlap"] = 500
    bad_chunk_file = tmp_path / "bad_chunk.json"
    bad_chunk_file.write_text(json.dumps(template), encoding="utf-8")
    with pytest.raises(ConfigError, match="defaultChunkOverlap"):
        load_workbench_config(bad_chunk_file)
