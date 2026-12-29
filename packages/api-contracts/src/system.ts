export interface HealthPayload {
  readonly service: string;
  readonly status: "ok";
  readonly version: string;
  readonly enabledDomains: readonly string[];
}

export interface ReadinessCheckItem {
  readonly ok: boolean;
  readonly detail: string;
}

export interface ReadinessPayload {
  readonly ready: boolean;
  readonly checks: Readonly<Record<string, ReadinessCheckItem>>;
}

export interface RouteMetricSummary {
  readonly count: number;
  readonly errorCount: number;
  readonly avgLatencyMs: number;
}

export interface MetricsPayload {
  readonly requestCount: number;
  readonly failureCount: number;
  readonly averageLatencyMs: number;
  readonly byRoute: Readonly<Record<string, RouteMetricSummary>>;
}
