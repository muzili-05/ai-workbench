import type { ApiResponse, ErrorCode } from "@workbench/api-contracts";

import { getPublicRuntimeConfig } from "@/config/runtime";

export class ApiClientError extends Error {
  readonly status: number;
  readonly code: ErrorCode | string;
  readonly details: readonly string[];
  readonly requestId: string | null;

  constructor(options: {
    message: string;
    status: number;
    code: ErrorCode | string;
    details?: readonly string[] | undefined;
    requestId?: string | null | undefined;
  }) {
    super(options.message);
    this.name = "ApiClientError";
    this.status = options.status;
    this.code = options.code;
    this.details = options.details ?? [];
    this.requestId = options.requestId ?? null;
  }
}

export interface ApiClientOptions {
  baseUrl?: string;
  getToken?: () => string | null;
  onUnauthorized?: () => void;
  fetchImpl?: typeof fetch;
}

export interface ApiRequestOptions {
  method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  body?: unknown;
  formData?: FormData;
  query?: Readonly<Record<string, string | number | boolean | null | undefined>>;
  headers?: Readonly<Record<string, string>>;
  signal?: AbortSignal;
  skipAuth?: boolean;
}

export class ApiClient {
  private readonly baseUrl: string;
  private getTokenFn: () => string | null;
  private onUnauthorizedFn: (() => void) | undefined;
  private readonly fetchImpl: typeof fetch;
  private sessionEpoch = 1;
  private sessionAbortController = new AbortController();

  constructor(options: ApiClientOptions = {}) {
    const runtime = getPublicRuntimeConfig();
    this.baseUrl = (options.baseUrl ?? runtime.apiBaseUrl).replace(/\/+$/, "");
    this.getTokenFn = options.getToken ?? (() => null);
    this.onUnauthorizedFn = options.onUnauthorized;
    this.fetchImpl = options.fetchImpl ?? ((input, init) => globalThis.fetch(input, init));
  }

  configureAuth(handlers: {
    getToken: () => string | null;
    onUnauthorized: () => void;
  }): void {
    this.getTokenFn = handlers.getToken;
    this.onUnauthorizedFn = handlers.onUnauthorized;
  }

  getBaseUrl(): string {
    return this.baseUrl;
  }

  getAccessToken(): string | null {
    return this.getTokenFn();
  }

  getSessionEpoch(): number {
    return this.sessionEpoch;
  }

  getSessionSignal(): AbortSignal {
    return this.sessionAbortController.signal;
  }

  /**
   * Advances the auth session epoch and aborts all in-flight authenticated requests from
   * previous sessions so late responses or stale 401s can never pollute a new user session.
   */
  advanceSessionEpoch(): number {
    this.sessionEpoch += 1;
    this.sessionAbortController.abort(new DOMException("Session epoch changed", "AbortError"));
    this.sessionAbortController = new AbortController();
    return this.sessionEpoch;
  }

  notifyUnauthorized(expectedEpoch?: number): void {
    if (expectedEpoch !== undefined && expectedEpoch !== this.sessionEpoch) {
      return;
    }
    this.onUnauthorizedFn?.();
  }

  buildUrl(
    path: string,
    query?: Readonly<Record<string, string | number | boolean | null | undefined>>
  ): string {
    const normalizedPath = path.startsWith("/") ? path : `/${path}`;
    const url = new URL(`${this.baseUrl}${normalizedPath}`);
    if (query) {
      for (const [key, value] of Object.entries(query)) {
        if (value !== undefined && value !== null && value !== "") {
          url.searchParams.set(key, String(value));
        }
      }
    }
    return url.toString();
  }

  async request<TData>(path: string, options: ApiRequestOptions = {}): Promise<TData> {
    const method = options.method ?? "GET";
    const requestEpoch = this.sessionEpoch;
    const headers: Record<string, string> = {
      Accept: "application/json",
      ...(options.headers ?? {})
    };

    if (!options.skipAuth) {
      const token = this.getTokenFn();
      if (token) {
        headers["Authorization"] = `Bearer ${token}`;
      }
    }

    let requestBody: BodyInit | undefined;
    if (options.formData !== undefined) {
      requestBody = options.formData;
    } else if (options.body !== undefined) {
      headers["Content-Type"] = "application/json";
      requestBody = JSON.stringify(options.body);
    }

    const combined = combineAbortSignals(
      options.signal,
      options.skipAuth ? undefined : this.sessionAbortController.signal
    );

    const init: RequestInit = {
      method,
      headers
    };
    if (requestBody !== undefined) {
      init.body = requestBody;
    }
    if (combined.signal !== undefined) {
      init.signal = combined.signal;
    }

    let response: Response;
    try {
      response = await this.fetchImpl(this.buildUrl(path, options.query), init);
    } catch (error: unknown) {
      if (error instanceof DOMException && error.name === "AbortError") {
        throw error;
      }
      throw new ApiClientError({
        message: "无法连接到后端服务，请确认后端已启动。",
        status: 0,
        code: "NETWORK_ERROR"
      });
    } finally {
      combined.cleanup();
    }

    if (!options.skipAuth && requestEpoch !== this.sessionEpoch) {
      throw new DOMException("Stale request discarded after session change", "AbortError");
    }

    if (response.status === 401 && !options.skipAuth) {
      this.notifyUnauthorized(requestEpoch);
    }

    const parsed = await safeParseJson(response);
    if (!options.skipAuth && requestEpoch !== this.sessionEpoch) {
      throw new DOMException("Stale request discarded after session change", "AbortError");
    }

    if (isApiEnvelope<TData>(parsed)) {
      if (parsed.ok) {
        return parsed.data;
      }
      throw new ApiClientError({
        message: parsed.error.message,
        status: response.status,
        code: parsed.error.code,
        details: parsed.error.details,
        requestId: parsed.meta.requestId
      });
    }

    if (!response.ok) {
      throw new ApiClientError({
        message: `请求失败 (HTTP ${response.status})`,
        status: response.status,
        code: "SYSTEM_INTERNAL_ERROR"
      });
    }

    return parsed as TData;
  }
}

export function combineAbortSignals(
  callerSignal?: AbortSignal,
  sessionSignal?: AbortSignal
): { signal: AbortSignal | undefined; cleanup: () => void } {
  if (!callerSignal && !sessionSignal) {
    return { signal: undefined, cleanup: () => {} };
  }
  if (callerSignal && !sessionSignal) {
    return { signal: callerSignal, cleanup: () => {} };
  }
  if (!callerSignal && sessionSignal) {
    return { signal: sessionSignal, cleanup: () => {} };
  }
  const merged = new AbortController();
  const onAbort = (): void => {
    merged.abort(new DOMException("Aborted", "AbortError"));
  };
  if (callerSignal?.aborted || sessionSignal?.aborted) {
    onAbort();
    return { signal: merged.signal, cleanup: () => {} };
  }
  callerSignal?.addEventListener("abort", onAbort, { once: true });
  sessionSignal?.addEventListener("abort", onAbort, { once: true });
  return {
    signal: merged.signal,
    cleanup: () => {
      callerSignal?.removeEventListener("abort", onAbort);
      sessionSignal?.removeEventListener("abort", onAbort);
    }
  };
}

async function safeParseJson(response: Response): Promise<unknown> {
  const text = await response.text();
  if (!text.trim()) {
    return null;
  }
  try {
    return JSON.parse(text) as unknown;
  } catch {
    return null;
  }
}

function isApiEnvelope<T>(value: unknown): value is ApiResponse<T> {
  if (typeof value !== "object" || value === null) {
    return false;
  }
  const obj = value as Record<string, unknown>;
  return typeof obj["ok"] === "boolean" && typeof obj["meta"] === "object" && obj["meta"] !== null;
}

export const apiClient = new ApiClient();
