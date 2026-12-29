<script setup lang="ts">
import type { ActiveAlertItem } from "@workbench/api-contracts";
import { computed, onMounted, onUnmounted, ref } from "vue";

import { useAiopsStore } from "@/stores/aiops";
import { useToastStore } from "@/stores/toast";

const aiops = useAiopsStore();
const toast = useToastStore();

const serviceName = ref("");
const symptoms = ref("");

const structuredReport = computed(() => {
  const report = aiops.activeDetail?.report;
  if (!report) {
    return null;
  }
  const s = report.structured;
  const remediationRaw = s["remediation"];
  const remediation = Array.isArray(remediationRaw)
    ? remediationRaw.map((item) => String(item))
    : [];
  return {
    rootCause: typeof s["rootCause"] === "string" ? s["rootCause"] : "",
    remediation,
    severity: typeof s["severity"] === "string" ? s["severity"] : "medium",
    confidence: typeof s["confidence"] === "number" ? s["confidence"] : 0
  };
});

onMounted(() => {
  void Promise.all([aiops.loadAlerts(), aiops.loadRuns()]);
});

onUnmounted(() => {
  aiops.stopStream();
});

async function diagnoseFromAlert(alert: ActiveAlertItem): Promise<void> {
  const run = await aiops.startDiagnosis({
    alert: alert as unknown as Readonly<Record<string, unknown>>,
    ...(alert.service ? { serviceName: alert.service } : {}),
    symptoms: alert.summary
  });
  if (run) {
    toast.push(`已针对告警「${alert.name}」发起 Plan-Execute-Replan 诊断`, "success");
  }
}

async function diagnoseManual(): Promise<void> {
  if (!serviceName.value.trim() && !symptoms.value.trim()) {
    return;
  }
  const run = await aiops.startDiagnosis({
    ...(serviceName.value.trim() ? { serviceName: serviceName.value.trim() } : {}),
    ...(symptoms.value.trim() ? { symptoms: symptoms.value.trim() } : {})
  });
  if (run) {
    symptoms.value = "";
    toast.push("已创建 AIOps 诊断任务", "success");
  }
}

async function handleSaveToKnowledge(): Promise<void> {
  const runId = aiops.activeDetail?.run.id;
  if (!runId) {
    return;
  }
  const docId = await aiops.saveToKnowledge(runId);
  if (docId) {
    toast.push("已沉淀为 diagnostic-case 知识库文档并自动触发索引", "success");
  }
}
</script>

<template>
  <div class="wb-stack">
    <div v-if="aiops.error" class="wb-error-banner" role="alert">{{ aiops.error }}</div>

    <div class="wb-grid-equal">
      <section class="wb-card wb-stack">
        <div class="wb-row" style="justify-content: space-between">
          <h2 style="margin: 0; font-size: 1rem">活跃告警（Prometheus / Alertmanager）</h2>
          <button type="button" class="wb-btn sm" :disabled="aiops.loadingAlerts" @click="aiops.loadAlerts()">
            {{ aiops.loadingAlerts ? "拉取中..." : "刷新告警" }}
          </button>
        </div>

        <div v-if="aiops.alertWarnings.length > 0" class="wb-error-banner">
          {{ aiops.alertWarnings.join("；") }}
        </div>

        <div v-if="aiops.alerts.length === 0" class="wb-muted">
          当前无活跃告警（可在 config/project.json 配置 ResumeAI 或业务系统的 Prometheus 告警源）。
        </div>

        <article v-for="alert in aiops.alerts" :key="`${alert.sourceId}:${alert.fingerprint}`" class="wb-card" style="background: #131c2e">
          <div class="wb-row" style="justify-content: space-between">
            <div>
              <strong>{{ alert.name }}</strong>
              <span class="wb-pill" :class="alert.severity === 'critical' ? 'danger' : 'warn'" style="margin-left: 8px">
                {{ alert.severity }}
              </span>
              <div class="wb-muted">{{ alert.service ?? alert.sourceId }} · {{ alert.summary }}</div>
            </div>
            <button type="button" class="wb-btn sm primary" @click="diagnoseFromAlert(alert)">
              一键诊断
            </button>
          </div>
        </article>
      </section>

      <section class="wb-card wb-stack">
        <h2 style="margin: 0; font-size: 1rem">手动发起故障诊断</h2>
        <form class="wb-stack" @submit.prevent="diagnoseManual">
          <div>
            <label class="wb-label">目标服务名</label>
            <input v-model="serviceName" class="wb-input" placeholder="例如：career-service / resume-worker" />
          </div>
          <div>
            <label class="wb-label">故障现象 / 报错摘要</label>
            <textarea
              v-model="symptoms"
              class="wb-textarea"
              rows="3"
              placeholder="例如：RabbitMQ 简历解析队列持续积压，AI 降级率升高..."
            />
          </div>
          <button type="submit" class="wb-btn primary">启动 Plan-Execute-Replan 诊断</button>
        </form>
      </section>
    </div>

    <div class="wb-grid-2">
      <section class="wb-card wb-stack">
        <h2 style="margin: 0; font-size: 1rem">诊断任务记录</h2>
        <div v-if="aiops.runs.length === 0" class="wb-muted">暂无诊断记录。</div>
        <button
          v-for="run in aiops.runs"
          :key="run.id"
          type="button"
          class="wb-btn sm"
          style="justify-content: space-between; width: 100%; overflow: hidden"
          :class="{ primary: aiops.activeDetail?.run.id === run.id }"
          @click="aiops.selectRun(run.id)"
        >
          <span class="wb-truncate" style="overflow-wrap: anywhere">{{ run.title }}</span>
          <span
            class="wb-pill"
            :class="run.status === 'succeeded' ? 'ok' : run.status === 'failed' ? 'danger' : 'warn'"
          >
            {{ run.status }}
          </span>
        </button>
      </section>

      <section v-if="aiops.activeDetail" class="wb-card wb-stack">
        <div class="wb-row" style="justify-content: space-between">
          <div style="min-width: 0">
            <h2 style="margin: 0; font-size: 1.05rem; overflow-wrap: anywhere">
              {{ aiops.activeDetail.run.title }}
            </h2>
            <div class="wb-muted">
              Run: {{ aiops.activeDetail.run.id }} · 状态: {{ aiops.activeDetail.run.status }}
              <span v-if="aiops.streamingRunId === aiops.activeDetail.run.id"> · SSE 实时追踪中</span>
            </div>
          </div>
          <div class="wb-row">
            <button
              v-if="aiops.activeDetail.run.status === 'queued' || aiops.activeDetail.run.status === 'running'"
              type="button"
              class="wb-btn sm danger"
              @click="aiops.cancelRun(aiops.activeDetail.run.id)"
            >
              取消任务
            </button>
            <button
              v-if="aiops.activeDetail.run.status === 'succeeded' && aiops.activeDetail.report"
              type="button"
              class="wb-btn sm primary"
              :disabled="aiops.savingToKb"
              @click="handleSaveToKnowledge"
            >
              {{
                aiops.activeDetail.report.savedDocumentId
                  ? "重新沉淀为知识库案例"
                  : "沉淀为知识库案例"
              }}
            </button>
          </div>
        </div>

        <div v-if="structuredReport" class="wb-card wb-stack" style="background: #131c2e">
          <div class="wb-row">
            <strong>结构化根因报告</strong>
            <span class="wb-pill" :class="structuredReport.severity === 'critical' ? 'danger' : 'warn'">
              严重度: {{ structuredReport.severity }}
            </span>
            <span class="wb-pill ok">置信度: {{ Math.round(structuredReport.confidence * 100) }}%</span>
            <span v-if="aiops.activeDetail.report?.savedDocumentId" class="wb-pill ok">
              已入库: {{ aiops.activeDetail.report.savedDocumentId }}
            </span>
          </div>
          <div>
            <div class="wb-muted">根因结论</div>
            <p style="margin: 4px 0 0">{{ structuredReport.rootCause }}</p>
          </div>
          <div>
            <div class="wb-muted">处置与恢复建议</div>
            <ol style="margin: 4px 0 0; padding-left: 20px">
              <li v-for="(item, idx) in structuredReport.remediation" :key="idx">{{ item }}</li>
            </ol>
          </div>
        </div>

        <div class="wb-stack">
          <strong>执行步骤与动态重规划轨迹（{{ aiops.activeDetail.steps.length }}）</strong>
          <div v-for="step in aiops.activeDetail.steps" :key="step.id" class="wb-pre">
            [{{ step.nodeName }}] {{ step.title }} · {{ step.status }}
            <template v-if="step.toolName"> · tool={{ step.toolName }}</template>
            <template v-if="step.latencyMs !== null"> · {{ step.latencyMs }}ms</template>
          </div>
        </div>

        <div class="wb-stack">
          <strong>证据链（{{ aiops.activeDetail.evidence.length }}）</strong>
          <div v-for="ev in aiops.activeDetail.evidence" :key="ev.id" class="wb-pre">
            [{{ ev.sourceType }}] {{ ev.title }} — {{ ev.summary }}
          </div>
        </div>
      </section>
    </div>
  </div>
</template>
