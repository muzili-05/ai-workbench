import { mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { beforeEach, describe, expect, it } from "vitest";

import AppShell from "../src/components/AppShell.vue";
import { createAppRouter } from "../src/router";
import { useAuthStore } from "../src/stores/auth";
import { clearRegisteredStoreResets } from "../src/stores/registry";
import { useSystemStore } from "../src/stores/system";

describe("AppShell declarative meta.nav and responsive drawer", () => {
  beforeEach(() => {
    clearRegisteredStoreResets();
    setActivePinia(createPinia());
  });

  it("hides AIOps route when aiops domain is disabled and reveals it when enabled", async () => {
    const pinia = createPinia();
    setActivePinia(pinia);
    const router = createAppRouter(true);
    const auth = useAuthStore(pinia);
    const system = useSystemStore(pinia);

    auth.token = "tok_test";
    auth.user = {
      id: "usr_1",
      email: "ops@example.com",
      displayName: "SRE",
      createdAt: "2026-01-05T00:00:00Z"
    };
    auth.initialized = true;
    system.setEnabledDomainsForTest(["core"]);

    await router.push("/chat");
    await router.isReady();

    const wrapper = mount(AppShell, {
      global: { plugins: [pinia, router] }
    });

    expect(wrapper.text()).toContain("智能对话");
    expect(wrapper.text()).toContain("知识库与检索");
    expect(wrapper.text()).toContain("MCP 工具治理");
    expect(wrapper.text()).not.toContain("AIOps 智能诊断");

    // Enabling aiops dynamically updates declarative navigation without reload.
    system.setEnabledDomainsForTest(["core", "aiops"]);
    await wrapper.vm.$nextTick();
    expect(wrapper.text()).toContain("AIOps 智能诊断");

    // Mobile drawer toggle opens and closes sidebar class cleanly.
    const sidebar = wrapper.find(".wb-sidebar");
    expect(sidebar.classes()).not.toContain("open");
    await wrapper.find(".wb-mobile-toggle").trigger("click");
    expect(sidebar.classes()).toContain("open");
  });
});
