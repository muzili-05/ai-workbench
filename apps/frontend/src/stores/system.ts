import type { HealthPayload, ReadinessPayload } from "@workbench/api-contracts";
import { defineStore } from "pinia";
import { computed, ref } from "vue";

import { endpoints } from "@/api/endpoints";
import { getPublicRuntimeConfig } from "@/config/runtime";

export const useSystemStore = defineStore("system", () => {
  const publicConfig = getPublicRuntimeConfig();
  const title = ref<string>(publicConfig.title);
  const version = ref<string>("0.1.0");
  const enabledDomains = ref<string[]>(["core"]);
  const ready = ref<boolean>(true);
  const loaded = ref<boolean>(false);
  const healthError = ref<string | null>(null);

  const isAiopsEnabled = computed(() => enabledDomains.value.includes("aiops"));

  function isDomainEnabled(domainId?: string): boolean {
    if (!domainId || domainId === "core") {
      return true;
    }
    return enabledDomains.value.includes(domainId);
  }

  async function refreshStatus(): Promise<void> {
    healthError.value = null;
    try {
      const health: HealthPayload = await endpoints.system.health();
      version.value = health.version;
      enabledDomains.value = [...health.enabledDomains];
      loaded.value = true;
    } catch (err: unknown) {
      healthError.value = err instanceof Error ? err.message : "无法获取服务健康状态";
      loaded.value = true;
    }

    try {
      const readiness: ReadinessPayload = await endpoints.system.ready();
      ready.value = readiness.ready;
    } catch {
      ready.value = false;
    }
  }

  function setEnabledDomainsForTest(domains: readonly string[]): void {
    enabledDomains.value = [...domains];
    loaded.value = true;
  }

  return {
    title,
    version,
    enabledDomains,
    ready,
    loaded,
    healthError,
    isAiopsEnabled,
    isDomainEnabled,
    refreshStatus,
    setEnabledDomainsForTest
  };
});
