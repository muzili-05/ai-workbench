import type { SseEnvelope } from "@workbench/api-contracts";
import { describe, expect, it, vi } from "vitest";

import { ApiClient, ApiClientError } from "../src/api/client";
import { streamSse } from "../src/api/sse";

describe("ApiClient and streamSse", () => {
  it("unwraps ApiSuccessResponse and injects Bearer token", async () => {
    const fetchMock = vi.fn<typeof fetch>(async (input, init) => {
      expect(String(input)).toBe("http://127.0.0.1:8000/auth/me");
      const headers = init?.headers as Record<string, string>;
      expect(headers["Authorization"]).toBe("Bearer tok_abc");
      return new Response(
        JSON.stringify({
          ok: true,
          data: { okValue: 42 },
          meta: { requestId: "req_1", timestamp: "2026-01-05T00:00:00Z" }
        }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );
    });

    const client = new ApiClient({
      baseUrl: "http://127.0.0.1:8000",
      getToken: () => "tok_abc",
      fetchImpl: fetchMock
    });

    const data = await client.request<{ okValue: number }>("/auth/me");
    expect(data.okValue).toBe(42);
  });

  it("triggers onUnauthorized hook and throws ApiClientError on 401 envelope", async () => {
    const onUnauthorized = vi.fn();
    const fetchMock = vi.fn<typeof fetch>(async () => {
      return new Response(
        JSON.stringify({
          ok: false,
          error: {
            code: "AUTH_UNAUTHORIZED",
            message: "Session expired",
            details: []
          },
          meta: { requestId: "req_401", timestamp: "2026-01-05T00:00:00Z" }
        }),
        { status: 401, headers: { "Content-Type": "application/json" } }
      );
    });

    const client = new ApiClient({
      baseUrl: "http://127.0.0.1:8000",
      getToken: () => "tok_expired",
      onUnauthorized,
      fetchImpl: fetchMock
    });

    await expect(client.request("/chat/sessions")).rejects.toMatchObject({
      name: "ApiClientError",
      status: 401,
      code: "AUTH_UNAUTHORIZED",
      requestId: "req_401"
    } satisfies Partial<ApiClientError>);
    expect(onUnauthorized).toHaveBeenCalledTimes(1);
  });

  it("parses split SSE chunks, validates envelopes, and returns latest sequence id", async () => {
    const encoder = new TextEncoder();
    const ev1 = JSON.stringify({
      id: "evt_1",
      sequence: 1,
      type: "content.delta",
      timestamp: "2026-01-05T00:00:00Z",
      data: { delta: "你好" }
    });
    const ev2 = JSON.stringify({
      id: "evt_2",
      sequence: 2,
      type: "workflow.report",
      timestamp: "2026-01-05T00:00:01Z",
      data: { runId: "wfr_1" }
    });
    const fullPayload = `id: 1\nevent: content.delta\ndata: ${ev1}\n\nid: 2\nevent: workflow.report\ndata: ${ev2}\n\n`;
    const bytes = encoder.encode(fullPayload);
    const midpoint = Math.floor(bytes.length / 2);

    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(bytes.slice(0, midpoint));
        controller.enqueue(bytes.slice(midpoint));
        controller.close();
      }
    });

    const fetchMock = vi.fn<typeof fetch>(async (_url, init) => {
      const headers = init?.headers as Record<string, string>;
      expect(headers["Last-Event-ID"]).toBe("0");
      return new Response(stream, {
        status: 200,
        headers: { "Content-Type": "text/event-stream" }
      });
    });

    const client = new ApiClient({
      baseUrl: "http://127.0.0.1:8000",
      getToken: () => "tok_stream"
    });
    const received: SseEnvelope[] = [];

    const lastId = await streamSse(client, "/aiops/diagnostics/wfr_1:stream", {
      lastEventId: 0,
      fetchImpl: fetchMock,
      onEvent: (envelope) => received.push(envelope)
    });

    expect(lastId).toBe("2");
    expect(received).toHaveLength(2);
    expect(received[0]?.type).toBe("content.delta");
    expect(received[0]?.data["delta"]).toBe("你好");
    expect(received[1]?.type).toBe("workflow.report");
  });
});
