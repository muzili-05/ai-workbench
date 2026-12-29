import { isSseEnvelope, type SseEnvelope } from "@workbench/api-contracts";

import { ApiClient, ApiClientError, combineAbortSignals } from "@/api/client";

export interface StreamSseOptions {
  method?: "GET" | "POST";
  body?: unknown;
  query?: Readonly<Record<string, string | number | boolean | null | undefined>>;
  lastEventId?: string | number | null;
  signal?: AbortSignal;
  fetchImpl?: typeof fetch;
  onEvent: (envelope: SseEnvelope) => void;
}

/**
 * Shared typed SSE consumer supporting GET/POST, AbortSignal, Last-Event-ID,
 * split UTF-8 chunk framing, session-epoch 401 isolation, and strict contract checks.
 */
export async function streamSse(
  client: ApiClient,
  path: string,
  options: StreamSseOptions
): Promise<string | null> {
  const method = options.method ?? "GET";
  const requestEpoch = client.getSessionEpoch();
  const headers: Record<string, string> = {
    Accept: "text/event-stream"
  };

  const token = client.getAccessToken();
  if (token) {
    headers["Authorization"] = `Bearer ${token}`;
  }
  if (options.lastEventId !== undefined && options.lastEventId !== null) {
    headers["Last-Event-ID"] = String(options.lastEventId);
  }

  let bodyPayload: string | undefined;
  if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
    bodyPayload = JSON.stringify(options.body);
  }

  const combined = combineAbortSignals(options.signal, client.getSessionSignal());
  const fetchFn = options.fetchImpl ?? ((input, init) => globalThis.fetch(input, init));
  const init: RequestInit = { method, headers };
  if (bodyPayload !== undefined) {
    init.body = bodyPayload;
  }
  if (combined.signal !== undefined) {
    init.signal = combined.signal;
  }

  let response: Response;
  try {
    response = await fetchFn(client.buildUrl(path, options.query), init);
  } catch (error: unknown) {
    combined.cleanup();
    throw error;
  }

  if (requestEpoch !== client.getSessionEpoch()) {
    combined.cleanup();
    throw new DOMException("Stale SSE stream discarded after session change", "AbortError");
  }

  if (response.status === 401) {
    client.notifyUnauthorized(requestEpoch);
  }
  if (!response.ok) {
    combined.cleanup();
    let message = `流式连接失败 (HTTP ${response.status})`;
    let code = "SYSTEM_INTERNAL_ERROR";
    try {
      const payload = (await response.json()) as {
        error?: { message?: string; code?: string };
      };
      if (payload?.error?.message) {
        message = payload.error.message;
      }
      if (payload?.error?.code) {
        code = payload.error.code;
      }
    } catch {
      // Ignore malformed error response body
    }
    throw new ApiClientError({ message, status: response.status, code });
  }

  if (!response.body) {
    combined.cleanup();
    return null;
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";
  let latestEventId: string | null =
    options.lastEventId !== undefined && options.lastEventId !== null
      ? String(options.lastEventId)
      : null;

  const dispatchBlock = (rawBlock: string): void => {
    if (requestEpoch !== client.getSessionEpoch()) {
      return;
    }
    const lines = rawBlock.split(/\r?\n/);
    const dataLines: string[] = [];
    let explicitFrameId: string | null = null;
    for (const line of lines) {
      if (!line || line.startsWith(":")) {
        continue;
      }
      if (line.startsWith("id:")) {
        const parsedId = line.slice(3).trim();
        if (parsedId) {
          explicitFrameId = parsedId;
          latestEventId = parsedId;
        }
      } else if (line.startsWith("data:")) {
        dataLines.push(line.slice(5).trimStart());
      }
    }
    if (dataLines.length === 0) {
      return;
    }
    const joined = dataLines.join("\n");
    let parsed: unknown;
    try {
      parsed = JSON.parse(joined);
    } catch {
      // Ignore non-JSON keepalive comments or malformed JSON frames
      return;
    }
    if (!isSseEnvelope(parsed)) {
      return;
    }
    // Prefer explicit SSE protocol id: header; fall back to sequence only when id: is absent.
    if (explicitFrameId === null && parsed.sequence > 0) {
      latestEventId = String(parsed.sequence);
    }
    // Do NOT swallow errors thrown by options.onEvent caller logic.
    options.onEvent(parsed);
  };

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) {
        break;
      }
      if (requestEpoch !== client.getSessionEpoch()) {
        break;
      }
      buffer += decoder.decode(value, { stream: true });
      const blocks = buffer.split(/\r?\n\r?\n/);
      buffer = blocks.pop() ?? "";
      for (const block of blocks) {
        if (block.trim().length > 0) {
          dispatchBlock(block);
        }
      }
    }
    buffer += decoder.decode();
    if (buffer.trim().length > 0 && requestEpoch === client.getSessionEpoch()) {
      dispatchBlock(buffer);
    }
  } finally {
    reader.releaseLock();
    combined.cleanup();
  }

  return latestEventId;
}
