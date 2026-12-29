import type { BackgroundJobSummary } from "./jobs";
import type { DocumentSummary } from "./knowledge";
import type { WorkflowReportItem, WorkflowRunDispatchResponse } from "./workflows";

export const ALERT_SOURCE_TYPES = ["prometheus-v1", "alertmanager-v2"] as const;

export type AlertSourceType = (typeof ALERT_SOURCE_TYPES)[number];

export const AIOPS_SEVERITY_LEVELS = ["critical", "high", "medium", "low", "info"] as const;

export type AiopsSeverity = (typeof AIOPS_SEVERITY_LEVELS)[number];

export interface ActiveAlertItem {
  readonly fingerprint: string;
  readonly sourceId: string;
  readonly sourceType: AlertSourceType | string;
  readonly name: string;
  readonly severity: string;
  readonly status: string;
  readonly service: string | null;
  readonly summary: string;
  readonly labels: Readonly<Record<string, string>>;
  readonly annotations: Readonly<Record<string, string>>;
  readonly startsAt: string | null;
  readonly generatorUrl: string | null;
}

export interface ActiveAlertsResponse {
  readonly alerts: readonly ActiveAlertItem[];
  readonly warnings: readonly string[];
}

export interface CreateAiopsDiagnosisRequest {
  readonly title?: string;
  readonly serviceName?: string;
  readonly symptoms?: string;
  readonly alert?: Readonly<Record<string, unknown>>;
}

export type CreateAiopsDiagnosisResponse = WorkflowRunDispatchResponse;

export interface AiopsStructuredReport {
  readonly rootCause: string;
  readonly remediation: readonly string[];
  readonly severity: AiopsSeverity;
  readonly confidence: number;
  readonly summary: string;
  readonly evidenceIds: readonly string[];
}

export interface SaveDiagnosisToKnowledgeRequest {
  readonly knowledgeBaseId?: string;
}

export interface SaveDiagnosisToKnowledgeResponse {
  readonly report: WorkflowReportItem;
  readonly document: DocumentSummary;
  readonly job: BackgroundJobSummary | null;
}
