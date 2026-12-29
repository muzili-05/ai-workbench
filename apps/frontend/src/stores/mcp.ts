import type { McpConnectionSummary } from "@workbench/api-contracts";
import { defineStore } from "pinia";
import { ref } from "vue";

import { apiClient, ApiClientError } from "@/api/client";
import { endpoints, type McpConnectionInput } from "@/api/endpoints";
import { registerStoreReset } from "@/stores/registry";

export const useMcpStore = defineStore("mcp", () => {
  const connections = ref<McpConnectionSummary[]>([]);
  const loading = ref<boolean>(false);
  const checkingId = ref<string | null>(null);
  const error = ref<string | null>(null);

  function reset(): void {
    connections.value = [];
    loading.value = false;
    checkingId.value = null;
    error.value = null;
  }

  registerStoreReset(reset);

  async function loadConnections(): Promise<void> {
    const startEpoch = apiClient.getSessionEpoch();
    loading.value = true;
    error.value = null;
    try {
      const res = await endpoints.mcp.list();
      if (apiClient.getSessionEpoch() !== startEpoch) {
        return;
      }
      connections.value = [...res.items];
    } catch (err: unknown) {
      if (
        apiClient.getSessionEpoch() === startEpoch &&
        !(err instanceof DOMException && err.name === "AbortError")
      ) {
        error.value = err instanceof ApiClientError ? err.message : "加载 MCP 连接失败";
      }
    } finally {
      if (apiClient.getSessionEpoch() === startEpoch) {
        loading.value = false;
      }
    }
  }

  async function createConnection(input: McpConnectionInput): Promise<boolean> {
    const startEpoch = apiClient.getSessionEpoch();
    error.value = null;
    try {
      const created = await endpoints.mcp.create(input);
      if (apiClient.getSessionEpoch() !== startEpoch) {
        return false;
      }
      connections.value = [created, ...connections.value];
      return true;
    } catch (err: unknown) {
      if (
        apiClient.getSessionEpoch() === startEpoch &&
        !(err instanceof DOMException && err.name === "AbortError")
      ) {
        error.value = err instanceof ApiClientError ? err.message : "创建 MCP 连接失败";
      }
      return false;
    }
  }

  async function checkConnection(connectionId: string): Promise<boolean> {
    const startEpoch = apiClient.getSessionEpoch();
    checkingId.value = connectionId;
    error.value = null;
    try {
      const res = await endpoints.mcp.check(connectionId);
      if (apiClient.getSessionEpoch() !== startEpoch) {
        return false;
      }
      connections.value = connections.value.map((item) =>
        item.id === connectionId ? res.connection : item
      );
      return res.ok;
    } catch (err: unknown) {
      if (
        apiClient.getSessionEpoch() === startEpoch &&
        !(err instanceof DOMException && err.name === "AbortError")
      ) {
        error.value = err instanceof ApiClientError ? err.message : "检测 MCP 连接失败";
      }
      return false;
    } finally {
      if (apiClient.getSessionEpoch() === startEpoch && checkingId.value === connectionId) {
        checkingId.value = null;
      }
    }
  }

  async function deleteConnection(connectionId: string): Promise<void> {
    await endpoints.mcp.delete(connectionId);
    connections.value = connections.value.filter((item) => item.id !== connectionId);
  }

  return {
    connections,
    loading,
    checkingId,
    error,
    reset,
    loadConnections,
    createConnection,
    checkConnection,
    deleteConnection
  };
});
