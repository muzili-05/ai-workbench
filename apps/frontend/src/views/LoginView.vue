<script setup lang="ts">
import { ref } from "vue";
import { useRoute, useRouter } from "vue-router";

import { useAuthStore } from "@/stores/auth";
import { useSystemStore } from "@/stores/system";
import { useToastStore } from "@/stores/toast";

const route = useRoute();
const router = useRouter();
const auth = useAuthStore();
const system = useSystemStore();
const toast = useToastStore();

const mode = ref<"login" | "register">("login");
const email = ref("");
const password = ref("");
const displayName = ref("");

async function handleSubmit(): Promise<void> {
  const ok =
    mode.value === "login"
      ? await auth.login(email.value, password.value)
      : await auth.register(email.value, password.value, displayName.value || email.value);

  if (!ok) {
    return;
  }
  toast.push(mode.value === "login" ? "欢迎回来" : "账号注册成功", "success");
  const redirect = typeof route.query["redirect"] === "string" ? route.query["redirect"] : "/chat";
  await router.replace(redirect.startsWith("/") ? redirect : "/chat");
}
</script>

<template>
  <div
    style="
      min-height: 100vh;
      display: grid;
      place-items: center;
      padding: 20px;
      background: radial-gradient(circle at top, #172554, #0f172a 60%);
    "
  >
    <section class="wb-card wb-stack" style="width: 100%; max-width: 420px; padding: 24px">
      <div class="wb-row" style="justify-content: space-between">
        <h1 style="margin: 0; font-size: 1.35rem">{{ system.title }}</h1>
        <span class="wb-pill">Local-First</span>
      </div>
      <p class="wb-muted" style="margin: 0">
        登录或创建账号以访问智能对话、混合 RAG 知识库、MCP 工具治理与 AIOps 诊断能力。
      </p>

      <div class="wb-row">
        <button
          type="button"
          class="wb-btn sm"
          :class="{ primary: mode === 'login' }"
          @click="mode = 'login'"
        >
          登录
        </button>
        <button
          type="button"
          class="wb-btn sm"
          :class="{ primary: mode === 'register' }"
          @click="mode = 'register'"
        >
          注册账号
        </button>
      </div>

      <div v-if="auth.errorMessage" class="wb-error-banner" role="alert">
        {{ auth.errorMessage }}
      </div>

      <form class="wb-stack" @submit.prevent="handleSubmit">
        <div v-if="mode === 'register'">
          <label class="wb-label" for="wb-display-name">显示名称</label>
          <input
            id="wb-display-name"
            v-model="displayName"
            class="wb-input"
            type="text"
            placeholder="例如：运维工程师"
            required
          />
        </div>

        <div>
          <label class="wb-label" for="wb-email">邮箱</label>
          <input
            id="wb-email"
            v-model="email"
            class="wb-input"
            type="email"
            autocomplete="email"
            placeholder="dev@example.com"
            required
          />
        </div>

        <div>
          <label class="wb-label" for="wb-password">密码</label>
          <input
            id="wb-password"
            v-model="password"
            class="wb-input"
            type="password"
            autocomplete="current-password"
            placeholder="至少 8 位包含大小写与数字"
            required
          />
        </div>

        <button type="submit" class="wb-btn primary" :disabled="auth.loading">
          {{ auth.loading ? "处理中..." : mode === "login" ? "登录工作台" : "注册并登录" }}
        </button>
      </form>
    </section>
  </div>
</template>
