import {
  createMemoryHistory,
  createRouter,
  createWebHistory,
  type RouteRecordRaw,
  type Router
} from "vue-router";

import { useAuthStore } from "@/stores/auth";
import { useSystemStore } from "@/stores/system";

export interface RouteNavMeta {
  readonly label: string;
  readonly badge?: string;
  readonly order: number;
  readonly requiredDomain?: string;
}

declare module "vue-router" {
  interface RouteMeta {
    requiresAuth?: boolean;
    guestOnly?: boolean;
    nav?: RouteNavMeta;
  }
}

export const appRoutes: RouteRecordRaw[] = [
  {
    path: "/login",
    name: "login",
    component: () => import("@/views/LoginView.vue"),
    meta: { guestOnly: true }
  },
  {
    path: "/",
    redirect: "/chat"
  },
  {
    path: "/chat",
    name: "chat",
    component: () => import("@/views/ChatView.vue"),
    meta: {
      requiresAuth: true,
      nav: { label: "智能对话", badge: "Agent", order: 1 }
    }
  },
  {
    path: "/knowledge",
    name: "knowledge",
    component: () => import("@/views/KnowledgeView.vue"),
    meta: {
      requiresAuth: true,
      nav: { label: "知识库与检索", badge: "RAG", order: 2 }
    }
  },
  {
    path: "/mcp",
    name: "mcp",
    component: () => import("@/views/McpView.vue"),
    meta: {
      requiresAuth: true,
      nav: { label: "MCP 工具治理", badge: "Tools", order: 3 }
    }
  },
  {
    path: "/aiops",
    name: "aiops",
    component: () => import("@/views/AiopsView.vue"),
    meta: {
      requiresAuth: true,
      nav: {
        label: "AIOps 智能诊断",
        badge: "SRE",
        order: 4,
        requiredDomain: "aiops"
      }
    }
  },
  {
    path: "/:pathMatch(.*)*",
    redirect: "/chat"
  }
];

export function createAppRouter(useMemory = false): Router {
  const router = createRouter({
    history: useMemory ? createMemoryHistory() : createWebHistory(),
    routes: appRoutes
  });

  router.beforeEach(async (to) => {
    const auth = useAuthStore();
    const system = useSystemStore();

    if (!system.loaded) {
      await system.refreshStatus();
    }
    if (!auth.initialized) {
      await auth.restoreSession();
    }

    if (to.meta.requiresAuth && !auth.isAuthenticated) {
      return { name: "login", query: { redirect: to.fullPath } };
    }
    if (to.meta.guestOnly && auth.isAuthenticated) {
      return { name: "chat" };
    }

    const requiredDomain = to.meta.nav?.requiredDomain;
    if (requiredDomain && !system.isDomainEnabled(requiredDomain)) {
      return { name: "chat" };
    }
    return true;
  });

  return router;
}
