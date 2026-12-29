import { createPinia, setActivePinia } from "pinia";
import { beforeEach, describe, expect, it } from "vitest";

import { useAiopsStore } from "../src/stores/aiops";
import { useAuthStore } from "../src/stores/auth";
import { useChatStore } from "../src/stores/chat";
import { useKnowledgeStore } from "../src/stores/knowledge";
import { useMcpStore } from "../src/stores/mcp";
import { clearRegisteredStoreResets } from "../src/stores/registry";
import { createRafDeltaBuffer } from "../src/utils/rafBuffer";

describe("Global store logout reset & rAF streaming buffer", () => {
  beforeEach(() => {
    clearRegisteredStoreResets();
    setActivePinia(createPinia());
  });

  it("clears all domain stores when auth session is cleared on logout", () => {
    const auth = useAuthStore();
    const chat = useChatStore();
    const kb = useKnowledgeStore();
    const mcp = useMcpStore();
    const aiops = useAiopsStore();

    auth.token = "tok_user_a";
    chat.sessions = [
      {
        id: "chat_a",
        title: "User A Private Chat",
        domainId: "core",
        memoryMode: "auto_70",
        contextWindowTokens: 64000,
        estimatedContextTokens: 100,
        summarizedUntilSeq: 0,
        systemPromptId: null,
        skillIds: [],
        createdAt: "2026-01-05T00:00:00Z",
        updatedAt: "2026-01-05T00:00:00Z"
      }
    ];
    kb.activeKbId = "kb_user_a";
    mcp.connections = [
      {
        id: "mcp_a",
        name: "Private MCP",
        transport: "sse",
        url: "https://mcp.example.com/sse",
        headerKeys: ["Authorization"],
        enabled: true,
        timeoutSeconds: 15,
        retries: 1,
        lastCheckOk: true,
        lastCheckError: null,
        lastCheckAt: null,
        discoveredTools: [],
        createdAt: "2026-01-05T00:00:00Z",
        updatedAt: "2026-01-05T00:00:00Z"
      }
    ];
    aiops.alerts = [
      {
        fingerprint: "fp_1",
        sourceId: "prom",
        sourceType: "prometheus-v1",
        name: "HighLatency",
        severity: "critical",
        status: "firing",
        service: "career-service",
        summary: "p99 > 2s",
        labels: {},
        annotations: {},
        startsAt: null,
        generatorUrl: null
      }
    ];

    auth.clearSessionState();

    expect(auth.token).toBeNull();
    expect(chat.sessions).toHaveLength(0);
    expect(kb.activeKbId).toBeNull();
    expect(mcp.connections).toHaveLength(0);
    expect(aiops.alerts).toHaveLength(0);
  });

  it("coalesces rapid deltas and flushes full text cleanly", () => {
    const flushed: string[] = [];
    const buf = createRafDeltaBuffer((combined) => flushed.push(combined));
    buf.push("Hello");
    buf.push(" ");
    buf.push("世界");
    buf.flush();
    expect(flushed).toEqual(["Hello 世界"]);
  });
});
