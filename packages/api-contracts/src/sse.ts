export const SSE_EVENT_TYPES = [
  "job.status",
  "job.progress",
  "job.complete",
  "job.error",
  "content.delta",
  "reasoning.delta",
  "tool.call",
  "reference.source",
  "chat.warning",
  "chat.complete",
  "chat.error",
  "workflow.plan",
  "workflow.step",
  "workflow.evidence",
  "workflow.interrupt",
  "workflow.report",
  "heartbeat"
] as const;

export type SseEventType = (typeof SSE_EVENT_TYPES)[number];

export interface SseEnvelope<TData = Readonly<Record<string, unknown>>> {
  readonly id: string;
  readonly sequence: number;
  readonly type: SseEventType;
  readonly timestamp: string;
  readonly data: TData;
}

const SSE_EVENT_TYPE_SET: ReadonlySet<string> = new Set(SSE_EVENT_TYPES);

export function isSseEventType(value: unknown): value is SseEventType {
  return typeof value === "string" && SSE_EVENT_TYPE_SET.has(value);
}

export function isSseEnvelope(value: unknown): value is SseEnvelope {
  if (typeof value !== "object" || value === null) {
    return false;
  }
  const candidate = value as Record<string, unknown>;
  return (
    typeof candidate["id"] === "string" &&
    typeof candidate["sequence"] === "number" &&
    Number.isInteger(candidate["sequence"]) &&
    isSseEventType(candidate["type"]) &&
    typeof candidate["timestamp"] === "string" &&
    typeof candidate["data"] === "object" &&
    candidate["data"] !== null
  );
}
