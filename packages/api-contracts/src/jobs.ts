export const BACKGROUND_JOB_STATUSES = [
  "queued",
  "running",
  "succeeded",
  "failed",
  "cancelled"
] as const;

export type BackgroundJobStatus = (typeof BACKGROUND_JOB_STATUSES)[number];

export interface BackgroundJobSummary {
  readonly id: string;
  readonly jobType: string;
  readonly resourceId: string;
  readonly status: BackgroundJobStatus;
  readonly attempt: number;
  readonly maxAttempts: number;
  readonly createdAt: string;
  readonly updatedAt: string;
  readonly startedAt: string | null;
  readonly finishedAt: string | null;
  readonly nextRunAt: string | null;
  readonly errorMessage: string | null;
}

export interface BackgroundJobEvent {
  readonly id: string;
  readonly jobId: string;
  readonly sequence: number;
  readonly eventType: string;
  readonly payload: Readonly<Record<string, unknown>>;
  readonly createdAt: string;
}
