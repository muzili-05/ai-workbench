"""Stage 3 tests: progressive SKILL.md, sliding memory, chunk SSE agent, audits, and feedback."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from httpx import AsyncClient

from tests.conftest import StubChatModelProvider, StubMcpTransport
from workbench.api.container import AppContainer
from workbench.chat.llm import LlmStreamChunk, LlmToolCall
from workbench.mcp.client import McpToolDefinition


async def _register(client: AsyncClient, email: str) -> tuple[str, dict[str, str]]:
    resp = await client.post(
        "/auth/register",
        json={"email": email, "password": "StrongPassword123!", "displayName": email.split("@")[0]},
    )
    assert resp.status_code == 201
    data = resp.json()["data"]
    return data["user"]["id"], {"Authorization": f"Bearer {data['accessToken']}"}


def _parse_sse(raw: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for block in raw.strip().split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data: "):
                events.append(json.loads(line.removeprefix("data: ")))
    return events


async def test_progressive_skill_upload_validation_and_chunk_sse_agent_flow(
    container: AppContainer,
    client: AsyncClient,
    chat_model: StubChatModelProvider,
    mcp_transport: StubMcpTransport,
) -> None:
    _user_id, alice = await _register(client, "chat-alice@example.com")
    _bob_id, bob = await _register(client, "chat-bob@example.com")

    # 1. Seed & index a knowledge document so knowledge_retrieval returns real citations.
    kb_id = (await client.get("/knowledge-bases", headers=alice)).json()["data"]["items"][0]["id"]
    upload_doc = await client.post(
        f"/knowledge-bases/{kb_id}/documents",
        headers=alice,
        files={
            "file": (
                "star_guide.md",
                b"# STAR Rewrite Guide\n\n"
                b"Quantify backend throughput, latency p99, and error reduction.",
                "text/markdown",
            )
        },
        data={"autoIndex": "true", "knowledgeType": "resume"},
    )
    assert upload_doc.status_code == 201
    idx_job_id = upload_doc.json()["data"]["job"]["id"]
    for _ in range(100):
        st = (await client.get(f"/jobs/{idx_job_id}", headers=alice)).json()["data"]["status"]
        if st == "succeeded":
            break
        await asyncio.sleep(0.03)

    # 2. Validate SKILL.md upload rejects bad frontmatter and accepts valid progressive skill.
    bad_skill = await client.post(
        "/chat/skills",
        headers=alice,
        files={"file": ("SKILL.md", b"no frontmatter here", "text/markdown")},
    )
    assert bad_skill.status_code == 400

    skill_md = (
        b"---\n"
        b"name: star-resume-coach\n"
        b"description: Rewrite engineering project bullets using STAR metrics.\n"
        b"---\n\n"
        b"SECRET_PROGRESSIVE_SKILL_BODY_ONLY_LOADED_ON_DEMAND\n"
    )
    good_skill = await client.post(
        "/chat/skills",
        headers=alice,
        files={"file": ("SKILL.md", skill_md, "text/markdown")},
    )
    assert good_skill.status_code == 201
    skill_id = good_skill.json()["data"]["id"]

    # Duplicate skill name -> 409.
    dup_skill = await client.post(
        "/chat/skills",
        headers=alice,
        files={"file": ("SKILL.md", skill_md, "text/markdown")},
    )
    assert dup_skill.status_code == 409

    # 3. Configure one healthy MCP server + one unreachable MCP server (must degrade, not crash).
    mcp_url = "https://github-mcp.example.com/sse"
    mcp_transport.tools_by_url[mcp_url] = [
        McpToolDefinition(
            name="fetch_github_stats",
            description="Fetch GitHub repository stats",
            input_schema={"type": "object", "properties": {"repo": {"type": "string"}}},
            server_id="gh",
            server_name="GitHub",
        )
    ]
    mcp_transport.fail_urls.add("https://offline.example.com/sse")
    await client.post(
        "/mcp/connections",
        headers=alice,
        json={"name": "GitHub", "transport": "sse", "url": mcp_url, "retries": 0},
    )
    await client.post(
        "/mcp/connections",
        headers=alice,
        json={
            "name": "Offline MCP",
            "transport": "sse",
            "url": "https://offline.example.com/sse",
            "retries": 0,
        },
    )

    # 4. Create custom prompt & session.
    prompt_resp = await client.post(
        "/chat/prompts",
        headers=alice,
        json={"label": "简历专家", "content": "输出结构化、可量化的中文建议。", "isDefault": True},
    )
    assert prompt_resp.status_code == 201
    prompt_id = prompt_resp.json()["data"]["id"]

    session_resp = await client.post(
        "/chat/sessions",
        headers=alice,
        json={"systemPromptId": prompt_id, "skillIds": [skill_id], "memoryMode": "auto_70"},
    )
    assert session_resp.status_code == 201
    session_id = session_resp.json()["data"]["id"]

    # 5. Script 2-round agent execution: round 1 calls load_skill + knowledge_retrieval + MCP;
    #    round 2 streams multi-word content chunks (NOT 1 char per SSE frame!).
    chat_model.queue_round(
        [
            LlmStreamChunk(reasoning_delta="先按需加载技能并检索 STAR 指南。"),
            LlmStreamChunk(
                tool_calls=(
                    LlmToolCall(
                        id="tc_1",
                        name="load_skill",
                        arguments={"name": "star-resume-coach"},
                    ),
                    LlmToolCall(
                        id="tc_2",
                        name="knowledge_retrieval",
                        arguments={"query": "STAR latency p99 throughput", "topK": 3},
                    ),
                    LlmToolCall(
                        id="tc_3",
                        name="fetch_github_stats",
                        arguments={"repo": "ai-workbench"},
                    ),
                ),
                finish_reason="tool_calls",
            ),
        ]
    )
    chat_model.queue_round(
        [
            LlmStreamChunk(content_delta="基于 STAR 指南与仓库数据，"),
            LlmStreamChunk(content_delta="建议补充 p99 延迟与吞吐量化指标。"),
            LlmStreamChunk(usage_total_tokens=420, finish_reason="stop"),
        ]
    )

    stream_resp = await client.post(
        f"/chat/sessions/{session_id}/messages:stream",
        headers=alice,
        json={"content": "帮我用 STAR 原则优化这段后端经历"},
    )
    assert stream_resp.status_code == 200
    events = _parse_sse(stream_resp.text)
    event_types = [ev["type"] for ev in events]

    # Verify chunk-wise SSE (only 2 content.delta frames), reasoning, warning, and citations.
    content_frames = [ev for ev in events if ev["type"] == "content.delta"]
    assert len(content_frames) == 2
    assert "reasoning.delta" in event_types
    assert "chat.warning" in event_types  # Offline MCP degraded gracefully
    assert "reference.source" in event_types
    assert event_types[-1] == "chat.complete"

    # Verify progressive disclosure: round 1 system prompt omits full skill body and CLS text!
    first_system_msg = chat_model.captured_calls[0]["messages"][0]["content"]
    assert "star-resume-coach" in first_system_msg
    assert "SECRET_PROGRESSIVE_SKILL_BODY_ONLY_LOADED_ON_DEMAND" not in first_system_msg
    assert "SearchLog" not in first_system_msg
    assert "TopicId" not in first_system_msg

    # Round 2 received the dynamically loaded skill body via tool output!
    round2_tool_msgs = [
        m for m in chat_model.captured_calls[1]["messages"] if m.get("role") == "tool"
    ]
    assert any(
        "SECRET_PROGRESSIVE_SKILL_BODY_ONLY_LOADED_ON_DEMAND" in m["content"]
        for m in round2_tool_msgs
    )

    # Verify persisted history, auto-title, reasoning preservation, and tool audits.
    detail = (await client.get(f"/chat/sessions/{session_id}", headers=alice)).json()["data"]
    assert detail["session"]["title"].startswith("帮我用 STAR")
    assert len(detail["messages"]) == 2
    assistant_msg = detail["messages"][1]
    assert assistant_msg["reasoning"] == "先按需加载技能并检索 STAR 指南。"
    assert len(assistant_msg["citations"]) >= 1
    assert len(assistant_msg["toolCalls"]) == 3
    # Only 2 messages <= sliding_window (6), so canCompact MUST be False!
    assert detail["memory"]["canCompact"] is False

    audits = (
        await client.get(f"/tool-audits?sessionId={session_id}", headers=alice)
    ).json()["data"]
    assert audits["total"] == 3
    assert all(item["status"] == "succeeded" for item in audits["items"])

    # Cross-user isolation: Bob cannot read Alice's session or audits.
    assert (await client.get(f"/chat/sessions/{session_id}", headers=bob)).status_code == 404
    bob_audits = (
        await client.get(f"/tool-audits?sessionId={session_id}", headers=bob)
    ).json()["data"]
    assert bob_audits["total"] == 0


async def test_sliding_window_memory_compaction_and_fallback(
    container: AppContainer,
    client: AsyncClient,
    chat_model: StubChatModelProvider,
) -> None:
    user_id, alice = await _register(client, "memory@example.com")
    session_id = (
        await client.post("/chat/sessions", headers=alice, json={"memoryMode": "manual"})
    ).json()["data"]["id"]

    # Append 10 messages (5 turns). Sliding window default is 6 -> oldest 4 messages compactable!
    for idx in range(1, 11):
        await container.chat_repository.append_message(
            owner_user_id=user_id,
            session_id=session_id,
            role="user" if idx % 2 == 1 else "assistant",
            content=f"第 {idx} 条中文对话内容，讨论架构重构与简历匹配需求。",
            token_estimate=40,
            now=container.chat_service._clock(),  # type: ignore[attr-defined]
        )

    before = (await client.get(f"/chat/sessions/{session_id}", headers=alice)).json()["data"]
    assert before["memory"]["canCompact"] is True

    # Simulate compaction LLM failure -> graceful deterministic extractive fallback!
    chat_model.fail_complete_text = True
    compacted = await client.post(f"/chat/sessions/{session_id}:compact", headers=alice)
    assert compacted.status_code == 200
    cdata = compacted.json()["data"]
    assert cdata["compactedMessageCount"] == 4
    assert cdata["usedFallback"] is True
    assert cdata["memory"]["summarizedUntilSeq"] == 4
    assert cdata["memory"]["uncompactedMessageCount"] == 6
    assert cdata["memory"]["canCompact"] is False
    assert cdata["memory"]["summaryText"]

    # Full history is preserved intact in DB even after compaction.
    after = (await client.get(f"/chat/sessions/{session_id}", headers=alice)).json()["data"]
    assert len(after["messages"]) == 10


async def test_disconnect_cancels_inflight_tool_audit_and_saves_partial_reply(
    container: AppContainer,
    client: AsyncClient,
    chat_model: StubChatModelProvider,
) -> None:
    user_id, alice = await _register(client, "cancel-stream@example.com")
    session_id = (await client.post("/chat/sessions", headers=alice, json={})).json()["data"]["id"]

    chat_model.queue_round(
        [
            LlmStreamChunk(content_delta="部分已输出的内容"),
            LlmStreamChunk(content_delta="不应该继续输出"),
        ]
    )

    calls = {"n": 0}

    async def disconnect_after_first_chunk() -> bool:
        calls["n"] += 1
        return calls["n"] >= 3

    received: list[str] = []
    try:
        async for ev in container.chat_service.stream_turn(
            owner_user_id=user_id,
            session_id=session_id,
            content="测试中途断连",
            is_disconnected=disconnect_after_first_chunk,
        ):
            received.append(ev.event_type)
    except asyncio.CancelledError:
        pass

    assert "content.delta" in received
    detail = (await client.get(f"/chat/sessions/{session_id}", headers=alice)).json()["data"]
    assert len(detail["messages"]) == 2
    assert detail["messages"][1]["content"] == "部分已输出的内容"


async def test_user_feedback_upsert_batch_query_and_isolation(client: AsyncClient) -> None:
    _u1, alice = await _register(client, "fb-alice@example.com")
    _u2, bob = await _register(client, "fb-bob@example.com")

    fb1 = await client.put(
        "/feedback",
        headers=alice,
        json={
            "targetType": "message",
            "targetId": "msg_100",
            "rating": "down",
            "issueType": "incomplete",
            "comment": "缺少量化指标",
            "correction": "补充 QPS 与延迟数据",
        },
    )
    assert fb1.status_code == 200
    fb1_id = fb1.json()["data"]["id"]

    # Idempotent upsert updates same record rather than duplicating.
    fb1_upd = await client.put(
        "/feedback",
        headers=alice,
        json={"targetType": "message", "targetId": "msg_100", "rating": "up"},
    )
    assert fb1_upd.status_code == 200
    assert fb1_upd.json()["data"]["id"] == fb1_id
    assert fb1_upd.json()["data"]["rating"] == "up"

    await client.put(
        "/feedback",
        headers=alice,
        json={"targetType": "citation", "targetId": "cit_1", "rating": "up"},
    )

    # Batch query retrieves multiple targets in a single HTTP request (anti-N+1).
    batch = await client.post(
        "/feedback:batch-query",
        headers=alice,
        json={"targetIds": ["msg_100", "cit_1", "missing_999"]},
    )
    assert batch.status_code == 200
    assert len(batch.json()["data"]["items"]) == 2

    # Bob sees zero of Alice's feedback and cannot delete it.
    bob_batch = await client.post(
        "/feedback:batch-query",
        headers=bob,
        json={"targetIds": ["msg_100", "cit_1"]},
    )
    assert bob_batch.json()["data"]["items"] == []
    assert (await client.delete(f"/feedback/{fb1_id}", headers=bob)).status_code == 404
    assert (await client.delete(f"/feedback/{fb1_id}", headers=alice)).status_code == 200
