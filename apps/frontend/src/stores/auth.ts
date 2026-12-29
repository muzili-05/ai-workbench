import type { AuthSessionSummary, UserProfile } from "@workbench/api-contracts";
import { defineStore } from "pinia";
import { computed, ref } from "vue";

import { apiClient, ApiClientError } from "@/api/client";
import { endpoints } from "@/api/endpoints";
import { resetAllStores } from "@/stores/registry";

const TOKEN_STORAGE_KEY = "workbench.access_token";

function readStoredToken(): string | null {
  try {
    return globalThis.localStorage?.getItem(TOKEN_STORAGE_KEY) ?? null;
  } catch {
    return null;
  }
}

function writeStoredToken(token: string | null): void {
  try {
    if (!globalThis.localStorage) {
      return;
    }
    if (token) {
      globalThis.localStorage.setItem(TOKEN_STORAGE_KEY, token);
    } else {
      globalThis.localStorage.removeItem(TOKEN_STORAGE_KEY);
    }
  } catch {
    // Ignore storage errors in restricted environments
  }
}

export const useAuthStore = defineStore("auth", () => {
  const token = ref<string | null>(readStoredToken());
  const user = ref<UserProfile | null>(null);
  const session = ref<AuthSessionSummary | null>(null);
  const initialized = ref<boolean>(false);
  const loading = ref<boolean>(false);
  const errorMessage = ref<string | null>(null);

  let unauthorizedHook: (() => void) | null = null;
  let authOpSeq = 0;

  const isAuthenticated = computed(() => Boolean(token.value && user.value));

  function clearSessionState(): void {
    apiClient.advanceSessionEpoch();
    token.value = null;
    user.value = null;
    session.value = null;
    loading.value = false;
    initialized.value = true;
    errorMessage.value = null;
    writeStoredToken(null);
    resetAllStores();
  }

  function bindApiClient(onForceLogout?: () => void): void {
    unauthorizedHook = onForceLogout ?? null;
    apiClient.configureAuth({
      getToken: () => token.value,
      onUnauthorized: () => {
        const hadToken = Boolean(token.value);
        authOpSeq += 1;
        clearSessionState();
        if (hadToken) {
          unauthorizedHook?.();
        }
      }
    });
  }

  async function restoreSession(): Promise<boolean> {
    const opSeq = ++authOpSeq;
    const startEpoch = apiClient.getSessionEpoch();
    if (!token.value) {
      if (opSeq === authOpSeq) {
        initialized.value = true;
      }
      return false;
    }
    loading.value = true;
    try {
      const me = await endpoints.auth.me();
      if (opSeq !== authOpSeq || apiClient.getSessionEpoch() !== startEpoch) {
        return false;
      }
      user.value = me.user;
      session.value = me.session;
      initialized.value = true;
      return true;
    } catch {
      if (opSeq === authOpSeq && apiClient.getSessionEpoch() === startEpoch) {
        clearSessionState();
        initialized.value = true;
      }
      return false;
    } finally {
      if (opSeq === authOpSeq) {
        loading.value = false;
      }
    }
  }

  async function login(email: string, password: string): Promise<boolean> {
    const opSeq = ++authOpSeq;
    loading.value = true;
    errorMessage.value = null;
    try {
      const resp = await endpoints.auth.login({ email: email.trim(), password });
      if (opSeq !== authOpSeq) {
        return false;
      }
      apiClient.advanceSessionEpoch();
      resetAllStores();
      token.value = resp.accessToken;
      user.value = resp.user;
      writeStoredToken(resp.accessToken);
      initialized.value = true;
      return true;
    } catch (err: unknown) {
      if (opSeq === authOpSeq) {
        errorMessage.value = err instanceof ApiClientError ? err.message : "登录失败，请检查凭证";
      }
      return false;
    } finally {
      if (opSeq === authOpSeq) {
        loading.value = false;
      }
    }
  }

  async function register(
    email: string,
    password: string,
    displayName: string
  ): Promise<boolean> {
    const opSeq = ++authOpSeq;
    loading.value = true;
    errorMessage.value = null;
    try {
      const resp = await endpoints.auth.register({
        email: email.trim(),
        password,
        displayName: displayName.trim()
      });
      if (opSeq !== authOpSeq) {
        return false;
      }
      apiClient.advanceSessionEpoch();
      resetAllStores();
      token.value = resp.accessToken;
      user.value = resp.user;
      writeStoredToken(resp.accessToken);
      initialized.value = true;
      return true;
    } catch (err: unknown) {
      if (opSeq === authOpSeq) {
        errorMessage.value = err instanceof ApiClientError ? err.message : "注册失败，请检查输入";
      }
      return false;
    } finally {
      if (opSeq === authOpSeq) {
        loading.value = false;
      }
    }
  }

  async function logout(allDevices = false): Promise<void> {
    const opSeq = ++authOpSeq;
    const hadToken = Boolean(token.value);
    try {
      if (hadToken) {
        if (allDevices) {
          await endpoints.auth.logoutAll();
        } else {
          await endpoints.auth.logout();
        }
      }
    } catch {
      // Always clear local session state for this logout op even if server revoke fails
    } finally {
      if (opSeq === authOpSeq) {
        clearSessionState();
      }
    }
  }

  return {
    token,
    user,
    session,
    initialized,
    loading,
    errorMessage,
    isAuthenticated,
    bindApiClient,
    restoreSession,
    login,
    register,
    logout,
    clearSessionState
  };
});
