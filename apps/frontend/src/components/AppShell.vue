<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from "vue";
import { RouterLink, useRouter } from "vue-router";

import { useAuthStore } from "@/stores/auth";
import { useSystemStore } from "@/stores/system";
import { useToastStore } from "@/stores/toast";

const router = useRouter();
const auth = useAuthStore();
const system = useSystemStore();
const toast = useToastStore();

const drawerOpen = ref(false);
const isNarrowViewport = ref(false);
const toggleButtonRef = ref<HTMLButtonElement | null>(null);

let mediaQuery: MediaQueryList | null = null;

function handleViewportChange(event: MediaQueryListEvent): void {
  isNarrowViewport.value = event.matches;
  if (!event.matches) {
    drawerOpen.value = false;
  }
}

function handleKeydown(event: KeyboardEvent): void {
  if (event.key === "Escape" && drawerOpen.value) {
    drawerOpen.value = false;
    toggleButtonRef.value?.focus();
  }
}

function closeDrawer(restoreFocus = false): void {
  drawerOpen.value = false;
  if (restoreFocus) {
    toggleButtonRef.value?.focus();
  }
}

onMounted(() => {
  if (typeof globalThis.matchMedia === "function") {
    mediaQuery = globalThis.matchMedia("(max-width: 960px)");
    isNarrowViewport.value = mediaQuery.matches;
    mediaQuery.addEventListener?.("change", handleViewportChange);
  }
  globalThis.addEventListener?.("keydown", handleKeydown);
});

onUnmounted(() => {
  mediaQuery?.removeEventListener?.("change", handleViewportChange);
  globalThis.removeEventListener?.("keydown", handleKeydown);
});

interface NavEntry {
  readonly path: string;
  readonly name: string;
  readonly label: string;
  readonly badge: string | undefined;
  readonly order: number;
}

const navItems = computed<NavEntry[]>(() => {
  const entries: NavEntry[] = [];
  for (const record of router.getRoutes()) {
    const nav = record.meta.nav;
    if (!nav) {
      continue;
    }
    if (!system.isDomainEnabled(nav.requiredDomain)) {
      continue;
    }
    entries.push({
      path: record.path,
      name: String(record.name ?? record.path),
      label: nav.label,
      badge: nav.badge,
      order: nav.order
    });
  }
  return entries.sort((a, b) => a.order - b.order);
});

async function handleLogout(): Promise<void> {
  await auth.logout(false);
  toast.push("已退出登录并清理本地工作区状态", "info");
  await router.replace({ name: "login" });
}
</script>

<template>
  <div class="wb-shell">
    <div v-if="drawerOpen" class="wb-backdrop" @click="closeDrawer(true)" />

    <aside
      id="wb-main-sidebar"
      class="wb-sidebar"
      :class="{ open: drawerOpen }"
      :inert="isNarrowViewport && !drawerOpen"
      :aria-hidden="isNarrowViewport && !drawerOpen ? 'true' : undefined"
      aria-label="主导航"
    >
      <div class="wb-brand">
        <span class="wb-brand-title">{{ system.title }}</span>
        <span class="wb-pill" :class="system.ready ? 'ok' : 'warn'">
          {{ system.ready ? "就绪" : "降级" }}
        </span>
      </div>

      <nav class="wb-nav">
        <RouterLink
          v-for="item in navItems"
          :key="item.name"
          :to="item.path"
          class="wb-nav-link"
          @click="closeDrawer(false)"
        >
          <span>{{ item.label }}</span>
          <span v-if="item.badge" class="wb-pill">{{ item.badge }}</span>
        </RouterLink>
      </nav>

      <div class="wb-sidebar-footer">
        <div class="wb-muted">
          {{ auth.user?.displayName ?? "未登录" }}
          <div style="font-size: 0.78rem">{{ auth.user?.email ?? "" }}</div>
        </div>
        <button type="button" class="wb-btn sm" @click="handleLogout">退出登录</button>
      </div>
    </aside>

    <div class="wb-main-wrap">
      <header class="wb-topbar">
        <div class="wb-row">
          <button
            ref="toggleButtonRef"
            type="button"
            class="wb-btn sm wb-mobile-toggle"
            aria-label="切换导航菜单"
            aria-controls="wb-main-sidebar"
            :aria-expanded="drawerOpen"
            @click="drawerOpen = !drawerOpen"
          >
            菜单
          </button>
          <strong>{{ system.title }}</strong>
          <span class="wb-muted">v{{ system.version }}</span>
        </div>

        <div class="wb-row">
          <span v-for="domain in system.enabledDomains" :key="domain" class="wb-pill">
            {{ domain }}
          </span>
        </div>
      </header>

      <main class="wb-main">
        <slot />
      </main>
    </div>
  </div>
</template>
