import { createPinia, setActivePinia } from "pinia";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { extractAllowlistedFrontendConfig } from "../config/loadPublicConfig";
import { ApiClient, apiClient } from "../src/api/client";
import { streamSse } from "../src/api/sse";
import { useAuthStore } from "../src/stores/auth";
import { useChatStore } from "../src/stores/chat";
import { clearRegisteredStoreResets } from "../src/stores/registry";

describe("Codex Stage 5 frontend P0/P1/P2 regressions", () => {
  beforeEach(() => {
    clearRegisteredStoreResets();
    setActivePinia(createPinia());
  });

  it("P0-3: discards stale in-flight response and late 401 after session epoch advances", async () => {
    const onUnauthorized = vi.fn();
    let resolveSlow!: (resp: Response) => void;
    const slowFetch = vi.fn<typeof fetch>(
      () =>
        new Promise<Response>((resolve) => {
          resolveSlow = resolve;
        })
    );

    const client = new ApiClient({
      baseUrl: "http://127.0.0.1:8000",
      getToken: () => "tok_old_user",
      onUnauthorized,
      fetchImpl: slowFetch
    });

    const pending = client.request("/chat/sessions");
    // User logs out and another user logs in -> advances epoch.
    client.advanceSessionEpoch();

    // Old user's request resolves late with HTTP 401.
    resolveSlow(
      new Response(
        JSON.stringify({
          ok: false,
          error: { code: "AUTH_UNAUTHORIZED", message: "expired", details: [] },
          meta: { requestId: "req_old", timestamp: "2026-01-05T00:00:00Z" }
        }),
        { status: 401 }
      )
    );

    await expect(pending).rejects.toMatchObject({ name: "AbortError" });
    expect(onUnauthorized).not.toHaveBeenCalled();
  });

  it("P2-1: streamSse prefers explicit protocol id: and propagates onEvent errors", async () => {
    const encoder = new TextEncoder();
    const payload =
      "id: custom_evt_99\nevent: content.delta\ndata: " +
      JSON.stringify({
        id: "evt_1",
        sequence: 1,
        type: "content.delta",
        timestamp: "2026-01-05T00:00:00Z",
        data: { delta: "hi" }
      }) +
      "\n\n";

    const makeFetch = (): typeof fetch =>
      vi.fn<typeof fetch>(async () => {
        const stream = new ReadableStream<Uint8Array>({
          start(controller) {
            controller.enqueue(encoder.encode(payload));
            controller.close();
          }
        });
        return new Response(stream, {
          status: 200,
          headers: { "Content-Type": "text/event-stream" }
        });
      });

    const client = new ApiClient({ baseUrl: "http://127.0.0.1:8000" });
    const lastId = await streamSse(client, "/jobs/j1:stream", {
      fetchImpl: makeFetch(),
      onEvent: () => {}
    });
    expect(lastId).toBe("custom_evt_99");

    await expect(
      streamSse(client, "/jobs/j1:stream", {
        fetchImpl: makeFetch(),
        onEvent: () => {
          throw new Error("caller_callback_failure");
        }
      })
    ).rejects.toThrow("caller_callback_failure");
  });

  it("P2-3: loadPublicConfig rejects apiBaseUrl with embedded credentials or query strings", () => {
    expect(() =>
      extractAllowlistedFrontendConfig({
        frontend: { title: "App", apiBaseUrl: "https://user:secret@api.example.com" }
      })
    ).toThrow(/credentials/i);

    expect(() =>
      extractAllowlistedFrontendConfig({
        frontend: { title: "App", apiBaseUrl: "https://api.example.com/?token=abc" }
      })
    ).toThrow(/query/i);
  });

  it("P1-8: ChatStore unwraps nested reference.source payload and chunks feedback queries <= 200", async () => {
    const chat = useChatStore();
    chat.activeSession = {
      id: "sess_1",
      title: "Test",
      domainId: "core",
      memoryMode: "auto_70",
      contextWindowTokens: 64000,
      estimatedContextTokens: 0,
      summarizedUntilSeq: 0,
      systemPromptId: null,
      skillIds: [],
      createdAt: "2026-01-05T00:00:00Z",
      updatedAt: "2026-01-05T00:00:00Z"
    };

    const encoder = new TextEncoder();
    const refEvent = JSON.stringify({
      id: "cev_ref",
      sequence: 1,
      type: "reference.source",
      timestamp: "2026-01-05T00:00:00Z",
      data: {
        reference: {
          citationId: "[1]",
          chunkId: "doc_1_v1_c0000",
          documentId: "doc_1",
          knowledgeBaseId: "kb_1",
          filename: "sop.md",
          knowledgeType: "sop",
          headingPath: "Redis",
          pageNumber: null,
          excerpt: "Redis pool tuning",
          score: 0.91,
          vectorRank: 1,
          vectorScore: 0.9,
          lexicalRank: 1,
          lexicalScore: 2.0,
          rrfScore: 0.03,
          rerankRank: null,
          rerankScore: null
        }
      }
    });

    let seenDraftCitations = 0;
    const sseFetch = vi.fn<typeof fetch>(async () => {
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(encoder.encode(`id: 1\nevent: reference.source\ndata: ${refEvent}\n\n`));
          controller.close();
        }
      });
      return new Response(stream, { status: 200, headers: { "Content-Type": "text/event-stream" } });
    });

    // Spy on apiClient.request to return 205 assistant messages and verify feedback chunking <= 200.
    const batchLengths: number[] = [];
    const reqSpy = vi
      .spyOn(apiClient, "request")
      .mockImplementation(async (path: string, opts) => {
        if (path.startsWith("/chat/sessions/")) {
          seenDraftCitations = chat.draft?.citations.length ?? seenDraftCitations;
          const msgs = Array.from({ length: 205 }, (_, i) => ({
            id: `msg_${i}`,
            sessionId: "sess_1",
            sequence: i + 1,
            role: "assistant" as const,
            content: "ok",
            reasoning: null,
            toolCalls: [],
            citations: [],
            tokenEstimate: 2,
            createdAt: "2026-01-05T00:00:00Z"
          }));
          return {
            session: chat.activeSession,
            messages: msgs,
            memory: {
              mode: "auto_70",
              contextWindowTokens: 64000,
              estimatedTokens: 410,
              occupancyRatio: 0.01,
              summaryText: "",
              summarizedUntilSeq: 0,
              uncompactedMessageCount: 205,
              canCompact: true
            }
          } as never;
        }
        if (path === "/feedback:batch-query") {
          const body = opts?.body as { targetIds: string[] };
          batchLengths.push(body.targetIds.length);
          return { items: [] } as never;
        }
        return {} as never;
      });

    try {
      await chat.sendMessage("check sop", sseFetch);
      expect(batchLengths).toEqual([200, 5]);
    } finally {
      reqSpy.mockRestore();
    }
  });

  it("Gate1 P0-4: slow logout/restore finishing after a fresh login never wipes the new user", async () => {
    const auth = useAuthStore();
    auth.token = "tok_old";
    let resolveLogout!: () => void;
    const reqSpy = vi
      .spyOn(apiClient, "request")
      .mockImplementation(async (path: string) => {
        if (path === "/auth/logout") {
          await new Promise<void>((resolve) => {
            resolveLogout = resolve;
          });
          return { revoked: true, revokedCount: 1 } as never;
        }
        if (path === "/auth/login") {
          return {
            accessToken: "tok_new_user",
            tokenType: "Bearer",
            expiresAt: "2026-01-10T00:00:00Z",
            user: {
              id: "usr_new",
              email: "new@example.com",
              displayName: "New User",
              createdAt: "2026-01-05T00:00:00Z"
            }
          } as never;
        }
        return {} as never;
      });

    try {
      const logoutPromise = auth.logout(false);
      const loginOk = await auth.login("new@example.com", "Password123!");
      expect(loginOk).toBe(true);
      expect(auth.token).toBe("tok_new_user");

      // Previous logout settles late -> MUST NOT clear newly logged-in session!
      resolveLogout();
      await logoutPromise;

      expect(auth.token).toBe("tok_new_user");
      expect(auth.user?.id).toBe("usr_new");
    } finally {
      reqSpy.mockRestore();
    }
  });

  it("Gate2 P1-1: restoreSession hitting 401 resets loading=false and initialized=true", async () => {
    const auth = useAuthStore();
    auth.bindApiClient();
    auth.token = "tok_expired";

    const reqSpy = vi.spyOn(apiClient, "request").mockImplementation(async () => {
      apiClient.notifyUnauthorized(apiClient.getSessionEpoch());
      throw new Error("AUTH_UNAUTHORIZED");
    });

    try {
      const ok1 = await auth.restoreSession();
      expect(ok1).toBe(false);
      expect(auth.loading).toBe(false);
      expect(auth.initialized).toBe(true);
      expect(auth.token).toBeNull();

      // Repeating restore after another expired token still leaves login form unblocked.
      auth.token = "tok_expired_2";
      const ok2 = await auth.restoreSession();
      expect(ok2).toBe(false);
      expect(auth.loading).toBe(false);
      expect(auth.initialized).toBe(true);
    } finally {
      reqSpy.mockRestore();
    }
  });
});
