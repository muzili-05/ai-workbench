import type {
  ActiveAlertItem,
  CreateAiopsDiagnosisRequest,
  SseEnvelope,
  WorkflowRunDetail,
  WorkflowRunSummary
} from "@workbench/api-contracts";
import { defineStore } from "pinia";
import { ref } from "vue";

import { apiClient, ApiClientError } from "@/api/client";
import { endpoints } from "@/api/endpoints";
import { streamSse } from "@/api/sse";
import { registerStoreReset } from "@/stores/registry";

export const useAiopsStore = defineStore("aiops", () => {
  const alerts = ref<ActiveAlertItem[]>([]);
  const alertWarnings = ref<string[]>([]);
  const runs = ref<WorkflowRunSummary[]>([]);
  const activeDetail = ref<WorkflowRunDetail | null>(null);
  const liveEvents = ref<SseEnvelope[]>([]);
  const loadingAlerts = ref<boolean>(false);
  const loadingRuns = ref<boolean>(false);
  const streamingRunId = ref<string | null>(null);
  const savingToKb = ref<boolean>(false);
  const error = ref<string | null>(null);

  let streamAbort: AbortController | null = null;
  let selectRunSeq = 0;

  function stopStream(): void {
    if (streamAbort) {
      streamAbort.abort();
      streamAbort = null;
    }
    streamingRunId.value = null;
  }

  function reset(): void {
    selectRunSeq += 1;
    stopStream();
    alerts.value = [];
    alertWarnings.value = [];
    runs.value = [];
    activeDetail.value = null;
    liveEvents.value = [];
    loadingAlerts.value = false;
    loadingRuns.value = false;
    savingToKb.value = false;
    error.value = null;
  }

  registerStoreReset(reset);

  async function loadAlerts(): Promise<void> {
    const startEpoch = apiClient.getSessionEpoch();
    loadingAlerts.value = true;
    error.value = null;
    try {
      const res = await endpoints.aiops.activeAlerts();
      if (apiClient.getSessionEpoch() !== startEpoch) {
        return;
      }
      alerts.value = [...res.alerts];
      alertWarnings.value = [...res.warnings];
    } catch (err: unknown) {
      if (
        apiClient.getSessionEpoch() === startEpoch &&
        !(err instanceof DOMException && err.name === "AbortError")
      ) {
        error.value = err instanceof ApiClientError ? err.message : "加载活跃告警失败";
      }
    } finally {
      if (apiClient.getSessionEpoch() === startEpoch) {
        loadingAlerts.value = false;
      }
    }
  }

  async function loadRuns(): Promise<void> {
    const startEpoch = apiClient.getSessionEpoch();
    loadingRuns.value = true;
    error.value = null;
    try {
      const page = await endpoints.aiops.listDiagnostics(30, 0);
      if (apiClient.getSessionEpoch() !== startEpoch) {
        return;
      }
      runs.value = [...page.items];
      const first = runs.value[0];
      if (!activeDetail.value && first) {
        await selectRun(first.id);
      }
    } catch (err: unknown) {
      if (
        apiClient.getSessionEpoch() === startEpoch &&
        !(err instanceof DOMException && err.name === "AbortError")
      ) {
        error.value = err instanceof ApiClientError ? err.message : "加载诊断列表失败";
      }
    } finally {
      if (apiClient.getSessionEpoch() === startEpoch) {
        loadingRuns.value = false;
      }
    }
  }

  async function selectRun(runId: string): Promise<void> {
    const startEpoch = apiClient.getSessionEpoch();
    selectRunSeq += 1;
    const reqSeq = selectRunSeq;
    stopStream();
    error.value = null;
    try {
      const detail = await endpoints.aiops.getDiagnosis(runId);
      if (apiClient.getSessionEpoch() !== startEpoch || reqSeq !== selectRunSeq) {
        return;
      }
      activeDetail.value = detail;
      if (detail.run.status === "queued" || detail.run.status === "running") {
        void watchRunStream(runId, startEpoch, reqSeq);
      }
    } catch (err: unknown) {
      if (
        apiClient.getSessionEpoch() === startEpoch &&
        reqSeq === selectRunSeq &&
        !(err instanceof DOMException && err.name === "AbortError")
      ) {
        error.value = err instanceof ApiClientError ? err.message : "加载诊断详情失败";
      }
    }
  }

  async function startDiagnosis(payload: CreateAiopsDiagnosisRequest): Promise<WorkflowRunSummary | null> {
    const startEpoch = apiClient.getSessionEpoch();
    error.value = null;
    try {
      const dispatched = await endpoints.aiops.createDiagnosis(payload);
      if (apiClient.getSessionEpoch() !== startEpoch) {
        return null;
      }
      runs.value = [dispatched.run, ...runs.value];
      await selectRun(dispatched.run.id);
      return dispatched.run;
    } catch (err: unknown) {
      if (
        apiClient.getSessionEpoch() === startEpoch &&
        !(err instanceof DOMException && err.name === "AbortError")
      ) {
        error.value = err instanceof ApiClientError ? err.message : "发起诊断失败";
      }
      return null;
    }
  }

  async function watchRunStream(
    runId: string,
    expectedEpoch = apiClient.getSessionEpoch(),
    expectedSeq = selectRunSeq
  ): Promise<void> {
    stopStream();
    streamingRunId.value = runId;
    liveEvents.value = [];
    const controller = new AbortController();
    streamAbort = controller;

    try {
      await streamSse(apiClient, `/aiops/diagnostics/${runId}:stream`, {
        method: "GET",
        signal: controller.signal,
        onEvent: (envelope) => {
          if (streamAbort !== controller || apiClient.getSessionEpoch() !== expectedEpoch) {
            return;
          }
          liveEvents.value = [...liveEvents.value.slice(-80), envelope];
          if (
            envelope.type === "workflow.step" ||
            envelope.type === "workflow.evidence" ||
            envelope.type === "workflow.report" ||
            envelope.type === "job.complete" ||
            envelope.type === "job.error"
          ) {
            void refreshDetailQuietly(runId, expectedEpoch, expectedSeq);
          }
        }
      });
    } catch (err: unknown) {
      if (
        streamAbort === controller &&
        apiClient.getSessionEpoch() === expectedEpoch &&
        !(err instanceof DOMException && err.name === "AbortError")
      ) {
        error.value = err instanceof ApiClientError ? err.message : "诊断流连接中断";
      }
    } finally {
      if (streamAbort === controller) {
        streamingRunId.value = null;
        streamAbort = null;
      }
      if (apiClient.getSessionEpoch() === expectedEpoch && expectedSeq === selectRunSeq) {
        await refreshDetailQuietly(runId, expectedEpoch, expectedSeq);
      }
    }
  }

  async function refreshDetailQuietly(
    runId: string,
    expectedEpoch = apiClient.getSessionEpoch(),
    expectedSeq = selectRunSeq
  ): Promise<void> {
    try {
      const detail = await endpoints.aiops.getDiagnosis(runId);
      if (apiClient.getSessionEpoch() !== expectedEpoch) {
        return;
      }
      runs.value = runs.value.map((item) => (item.id === runId ? detail.run : item));
      if (expectedSeq === selectRunSeq && activeDetail.value?.run.id === runId) {
        activeDetail.value = detail;
      }
    } catch {
      // Non-blocking refresh
    }
  }

  async function cancelRun(runId: string): Promise<void> {
    const updated = await endpoints.aiops.cancelDiagnosis(runId);
    runs.value = runs.value.map((item) => (item.id === runId ? updated : item));
    await refreshDetailQuietly(runId);
  }

  async function saveToKnowledge(runId: string, knowledgeBaseId?: string): Promise<string | null> {
    const startEpoch = apiClient.getSessionEpoch();
    savingToKb.value = true;
    error.value = null;
    try {
      const res = await endpoints.aiops.saveToKnowledge(runId, knowledgeBaseId);
      if (apiClient.getSessionEpoch() !== startEpoch) {
        return null;
      }
      if (activeDetail.value && activeDetail.value.run.id === runId) {
        activeDetail.value = { ...activeDetail.value, report: res.report };
      }
      return res.document.id;
    } catch (err: unknown) {
      if (
        apiClient.getSessionEpoch() === startEpoch &&
        !(err instanceof DOMException && err.name === "AbortError")
      ) {
        error.value = err instanceof ApiClientError ? err.message : "转存知识库失败";
      }
      return null;
    } finally {
      if (apiClient.getSessionEpoch() === startEpoch) {
        savingToKb.value = false;
      }
    }
  }

  return {
    alerts,
    alertWarnings,
    runs,
    activeDetail,
    liveEvents,
    loadingAlerts,
    loadingRuns,
    streamingRunId,
    savingToKb,
    error,
    reset,
    stopStream,
    loadAlerts,
    loadRuns,
    selectRun,
    startDiagnosis,
    watchRunStream,
    cancelRun,
    saveToKnowledge
  };
});
