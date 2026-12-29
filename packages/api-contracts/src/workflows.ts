import type { BackgroundJobSummary } from "./jobs";

export const WORKFLOW_RUN_STATUSES = [
  "queued",
  "running",
  "waiting_input",
  "succeeded",
  "failed",
  "cancelled"
] as const;

export type WorkflowRunStatus = (typeof WORKFLOW_RUN_STATUSES)[number];

export interface WorkflowPlanStep {
  readonly stepId: string;
  readonly title: string;
  readonly toolName: string;
  readonly arguments: Readonly<Record<string, unknown>>;
  readonly rationale?: string;
  readonly status: string;
}

export interface WorkflowRunSummary {
  readonly id: string;
  readonly ownerUserId: string;
  readonly domainId: string;
  readonly workflowType: string;
  readonly threadId: string;
  readonly jobId: string | null;
  readonly status: WorkflowRunStatus;
  readonly title: string;
  readonly input: Readonly<Record<string, unknown>>;
  readonly plan: readonly Readonly<Record<string, unknown>>[];
  readonly interruptPayload: Readonly<Record<string, unknown>> | null;
  readonly output: Readonly<Record<string, unknown>> | null;
  readonly errorMessage: string | null;
  readonly createdAt: string;
  readonly updatedAt: string;
  readonly startedAt: string | null;
  readonly finishedAt: string | null;
}

export interface WorkflowStepItem {
  readonly id: string;
  readonly runId: string;
  readonly stepIndex: number;
  readonly nodeName: string;
  readonly title: string;
  readonly status: string;
  readonly toolName: string | null;
  readonly input: Readonly<Record<string, unknown>>;
  readonly output: Readonly<Record<string, unknown>>;
  readonly latencyMs: number | null;
  readonly createdAt: string;
  readonly finishedAt: string | null;
}

export interface WorkflowEvidenceItem {
  readonly id: string;
  readonly runId: string;
  readonly stepId: string | null;
  readonly sourceType: string;
  readonly title: string;
  readonly summary: string;
  readonly payload: Readonly<Record<string, unknown>>;
  readonly createdAt: string;
}

export interface WorkflowReportItem {
  readonly id: string;
  readonly runId: string;
  readonly title: string;
  readonly markdownContent: string;
  readonly structured: Readonly<Record<string, unknown>>;
  readonly savedDocumentId: string | null;
  readonly createdAt: string;
  readonly updatedAt: string;
}

export interface WorkflowRunDetail {
  readonly run: WorkflowRunSummary;
  readonly steps: readonly WorkflowStepItem[];
  readonly evidence: readonly WorkflowEvidenceItem[];
  readonly report: WorkflowReportItem | null;
}

export interface ResumeWorkflowRequest {
  readonly resumeValue: unknown;
}

export interface WorkflowRunDispatchResponse {
  readonly run: WorkflowRunSummary;
  readonly job: BackgroundJobSummary;
}
