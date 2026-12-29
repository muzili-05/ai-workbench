<script setup lang="ts">
import type { McpTransport } from "@workbench/api-contracts";
import { onMounted, ref } from "vue";

import { useMcpStore } from "@/stores/mcp";
import { useToastStore } from "@/stores/toast";

const mcp = useMcpStore();
const toast = useToastStore();

const name = ref("");
const transport = ref<McpTransport>("sse");
const url = ref("");
const headerKey = ref("");
const headerValue = ref("");
const timeoutSeconds = ref(15);
const retries = ref(1);

onMounted(() => {
  void mcp.loadConnections();
});

async function handleCreate(): Promise<void> {
  if (!name.value.trim() || !url.value.trim()) {
    return;
  }
  const headers: Record<string, string> = {};
  if (headerKey.value.trim() && headerValue.value.trim()) {
    headers[headerKey.value.trim()] = headerValue.value.trim();
  }
  const ok = await mcp.createConnection({
    name: name.value.trim(),
    transport: transport.value,
    url: url.value.trim(),
    headers,
    enabled: true,
    timeoutSeconds: timeoutSeconds.value,
    retries: retries.value
  });
  if (ok) {
    name.value = "";
    url.value = "";
    headerKey.value = "";
    headerValue.value = "";
    toast.push("已新增受治理 MCP 连接", "success");
  }
}

async function handleCheck(connectionId: string): Promise<void> {
  const ok = await mcp.checkConnection(connectionId);
  toast.push(ok ? "MCP 连通性检测通过并刷新工具目录" : "MCP 检测失败，请查看错误详情", ok ? "success" : "error");
}
</script>

<template>
  <div class="wb-grid-2">
    <section class="wb-card wb-stack">
      <h2 style="margin: 0; font-size: 1rem">新增 MCP 服务连接</h2>
      <p class="wb-muted" style="margin: 0">
        所有 MCP URL 均受后端 SSRF 防护、超时/重试治理与同名工具自动命名空间隔离保护。
      </p>

      <div v-if="mcp.error" class="wb-error-banner" role="alert">{{ mcp.error }}</div>

      <form class="wb-stack" @submit.prevent="handleCreate">
        <div>
          <label class="wb-label">服务名称</label>
          <input v-model="name" class="wb-input" placeholder="例如：ResumeAI CLS 日志服务" required />
        </div>

        <div>
          <label class="wb-label">传输协议</label>
          <select v-model="transport" class="wb-select">
            <option value="sse">SSE</option>
            <option value="streamable_http">Streamable HTTP</option>
          </select>
        </div>

        <div>
          <label class="wb-label">端点 URL</label>
          <input v-model="url" class="wb-input" placeholder="https://mcp.example.com/sse" required />
        </div>

        <div class="wb-grid-equal">
          <div>
            <label class="wb-label">自定义 Header 名（可选）</label>
            <input v-model="headerKey" class="wb-input" placeholder="Authorization" />
          </div>
          <div>
            <label class="wb-label">Header 值（仅服务端存储）</label>
            <input v-model="headerValue" class="wb-input" type="password" placeholder="Bearer ***" />
          </div>
        </div>

        <div class="wb-grid-equal">
          <div>
            <label class="wb-label">超时（秒）</label>
            <input v-model.number="timeoutSeconds" class="wb-input" type="number" min="1" max="300" />
          </div>
          <div>
            <label class="wb-label">重试次数</label>
            <input v-model.number="retries" class="wb-input" type="number" min="0" max="5" />
          </div>
        </div>

        <button type="submit" class="wb-btn primary">保存连接</button>
      </form>
    </section>

    <section class="wb-card wb-stack">
      <div class="wb-row" style="justify-content: space-between">
        <h2 style="margin: 0; font-size: 1rem">已配置的 MCP 连接</h2>
        <button type="button" class="wb-btn sm" @click="mcp.loadConnections()">刷新</button>
      </div>

      <div v-if="mcp.connections.length === 0" class="wb-muted">
        暂无 MCP 连接。注意：AIOps 诊断与知识库问答在零 MCP 情况下也可独立工作。
      </div>

      <article v-for="conn in mcp.connections" :key="conn.id" class="wb-card wb-stack" style="background: #131c2e">
        <div class="wb-row" style="justify-content: space-between">
          <div>
            <strong>{{ conn.name }}</strong>
            <div class="wb-muted">{{ conn.transport }} · {{ conn.url }}</div>
          </div>
          <div class="wb-row">
            <span
              class="wb-pill"
              :class="conn.lastCheckOk === true ? 'ok' : conn.lastCheckOk === false ? 'danger' : ''"
            >
              {{ conn.lastCheckOk === true ? "在线" : conn.lastCheckOk === false ? "异常" : "未检测" }}
            </span>
            <button
              type="button"
              class="wb-btn sm"
              :disabled="mcp.checkingId === conn.id"
              @click="handleCheck(conn.id)"
            >
              {{ mcp.checkingId === conn.id ? "检测中..." : "连通性检测" }}
            </button>
            <button type="button" class="wb-btn sm danger" @click="mcp.deleteConnection(conn.id)">删除</button>
          </div>
        </div>

        <div v-if="conn.headerKeys.length > 0" class="wb-row">
          <span class="wb-muted">已配置密钥头（脱敏）:</span>
          <span v-for="k in conn.headerKeys" :key="k" class="wb-pill">{{ k }}</span>
        </div>

        <div v-if="conn.lastCheckError" class="wb-error-banner">{{ conn.lastCheckError }}</div>

        <div v-if="conn.discoveredTools.length > 0" class="wb-row">
          <span v-for="tool in conn.discoveredTools" :key="tool.name" class="wb-pill ok">
            {{ tool.name }}
          </span>
        </div>
      </article>
    </section>
  </div>
</template>
