import type {
  ChatCitationReference,
  ChatMemoryMode,
  ChatMemoryState,
  ChatMessageItem,
  ChatPromptItem,
  ChatSessionSummary,
  ChatSkillItem,
  ChatToolCallSummary,
  FeedbackRating,
  SseEnvelope,
  UserFeedbackItem
} from "@workbench/api-contracts";
import { defineStore } from "pinia";
import { ref } from "vue";

import { apiClient, ApiClientError } from "@/api/client";
import { endpoints } from "@/api/endpoints";
import { streamSse } from "@/api/sse";
import { registerStoreReset } from "@/stores/registry";
import { createRafDeltaBuffer } from "@/utils/rafBuffer";

export interface StreamingDraftMessage {
  content: string;
  reasoning: string;
  toolCalls: ChatToolCallSummary[];
  citations: ChatCitationReference[];
  warnings: string[];
}

export const useChatStore = defineStore("chat", () => {
  const sessions = ref<ChatSessionSummary[]>([]);
  const activeSession = ref<ChatSessionSummary | null>(null);
  const messages = ref<ChatMessageItem[]>([]);
  const memory = ref<ChatMemoryState | null>(null);
  const prompts = ref<ChatPromptItem[]>([]);
  const skills = ref<ChatSkillItem[]>([]);
  const feedbackByTarget = ref<Record<string, UserFeedbackItem>>({});
  const loading = ref<boolean>(false);
  const streaming = ref<boolean>(false);
  const draft = ref<StreamingDraftMessage | null>(null);
  const error = ref<string | null>(null);

  let activeAbort: AbortController | null = null;
  let selectSeq = 0;

  function abortStream(): void {
    if (activeAbort) {
      activeAbort.abort();
      activeAbort = null;
    }
    streaming.value = false;
    draft.value = null;
  }

  function reset(): void {
    selectSeq += 1;
    abortStream();
    sessions.value = [];
    activeSession.value = null;
    messages.value = [];
    memory.value = null;
    prompts.value = [];
    skills.value = [];
    feedbackByTarget.value = {};
    loading.value = false;
    draft.value = null;
    error.value = null;
  }

  registerStoreReset(reset);

  async function loadWorkspaceData(): Promise<void> {
    const startEpoch = apiClient.getSessionEpoch();
    loading.value = true;
    error.value = null;
    try {
      const [sessionPage, promptRes, skillRes] = await Promise.all([
        endpoints.chat.listSessions(50, 0),
        endpoints.chat.listPrompts(),
        endpoints.chat.listSkills()
      ]);
      if (apiClient.getSessionEpoch() !== startEpoch) {
        return;
      }
      sessions.value = [...sessionPage.items];
      prompts.value = [...promptRes.items];
      skills.value = [...skillRes.items];
      const first = sessions.value[0];
      if (!activeSession.value && first) {
        await selectSession(first.id);
      }
    } catch (err: unknown) {
      if (apiClient.getSessionEpoch() !== startEpoch) {
        return;
      }
      if (!(err instanceof DOMException && err.name === "AbortError")) {
        error.value = err instanceof ApiClientError ? err.message : "加载对话数据失败";
      }
    } finally {
      if (apiClient.getSessionEpoch() === startEpoch) {
        loading.value = false;
      }
    }
  }

  async function selectSession(sessionId: string): Promise<void> {
    const startEpoch = apiClient.getSessionEpoch();
    selectSeq += 1;
    const reqSeq = selectSeq;
    abortStream();
    loading.value = true;
    error.value = null;
    try {
      const detail = await endpoints.chat.getSession(sessionId);
      if (apiClient.getSessionEpoch() !== startEpoch || reqSeq !== selectSeq) {
        return;
      }
      activeSession.value = detail.session;
      messages.value = [...detail.messages];
      memory.value = detail.memory;
      await refreshMessageFeedback(startEpoch, reqSeq);
    } catch (err: unknown) {
      if (apiClient.getSessionEpoch() !== startEpoch || reqSeq !== selectSeq) {
        return;
      }
      if (!(err instanceof DOMException && err.name === "AbortError")) {
        error.value = err instanceof ApiClientError ? err.message : "加载会话详情失败";
      }
    } finally {
      if (apiClient.getSessionEpoch() === startEpoch && reqSeq === selectSeq) {
        loading.value = false;
      }
    }
  }

  async function refreshMessageFeedback(
    expectedEpoch = apiClient.getSessionEpoch(),
    expectedSeq = selectSeq
  ): Promise<void> {
    const assistantIds = messages.value
      .filter((msg) => msg.role === "assistant")
      .map((msg) => msg.id);
    if (assistantIds.length === 0) {
      return;
    }
    const BATCH_LIMIT = 200;
    try {
      const nextMap: Record<string, UserFeedbackItem> = { ...feedbackByTarget.value };
      for (let i = 0; i < assistantIds.length; i += BATCH_LIMIT) {
        const chunk = assistantIds.slice(i, i + BATCH_LIMIT);
        const res = await endpoints.feedback.batchQuery(chunk, "message");
        if (apiClient.getSessionEpoch() !== expectedEpoch || expectedSeq !== selectSeq) {
          return;
        }
        for (const item of res.items) {
          nextMap[item.targetId] = item;
        }
      }
      feedbackByTarget.value = nextMap;
    } catch {
      // Feedback hydration is non-blocking
    }
  }

  async function createSession(options?: {
    title?: string;
    domainId?: string;
    memoryMode?: ChatMemoryMode;
    systemPromptId?: string | null;
    skillIds?: readonly string[];
  }): Promise<ChatSessionSummary | null> {
    error.value = null;
    try {
      const created = await endpoints.chat.createSession(options ?? {});
      sessions.value = [created, ...sessions.value];
      await selectSession(created.id);
      return created;
    } catch (err: unknown) {
      error.value = err instanceof ApiClientError ? err.message : "创建会话失败";
      return null;
    }
  }

  async function deleteSession(sessionId: string): Promise<void> {
    await endpoints.chat.deleteSession(sessionId);
    sessions.value = sessions.value.filter((item) => item.id !== sessionId);
    if (activeSession.value?.id === sessionId) {
      activeSession.value = null;
      messages.value = [];
      memory.value = null;
      const next = sessions.value[0];
      if (next) {
        await selectSession(next.id);
      }
    }
  }

  async function compactActiveSession(): Promise<void> {
    const targetId = activeSession.value?.id;
    if (!targetId) {
      return;
    }
    const startEpoch = apiClient.getSessionEpoch();
    const startSeq = selectSeq;
    const res = await endpoints.chat.compactSession(targetId);
    if (
      apiClient.getSessionEpoch() !== startEpoch ||
      selectSeq !== startSeq ||
      activeSession.value?.id !== targetId
    ) {
      return;
    }
    activeSession.value = res.session;
    memory.value = res.memory;
  }

  async function clearActiveSession(): Promise<void> {
    const targetId = activeSession.value?.id;
    if (!targetId) {
      return;
    }
    const startEpoch = apiClient.getSessionEpoch();
    const startSeq = selectSeq;
    const res = await endpoints.chat.clearSession(targetId);
    if (
      apiClient.getSessionEpoch() !== startEpoch ||
      selectSeq !== startSeq ||
      activeSession.value?.id !== targetId
    ) {
      return;
    }
    activeSession.value = res.session;
    messages.value = [];
  }

  async function sendMessage(content: string, fetchImpl?: typeof fetch): Promise<void> {
    const trimmed = content.trim();
    if (!trimmed || streaming.value) {
      return;
    }
    if (!activeSession.value) {
      const created = await createSession({ title: trimmed.slice(0, 32) });
      if (!created) {
        return;
      }
    }
    const session = activeSession.value;
    if (!session) {
      return;
    }

    const startEpoch = apiClient.getSessionEpoch();
    const startSeq = selectSeq;
    error.value = null;
    streaming.value = true;
    const optimisticId = `local_user_${Date.now()}`;
    const optimisticUserMsg: ChatMessageItem = {
      id: optimisticId,
      sessionId: session.id,
      sequence: (messages.value[messages.value.length - 1]?.sequence ?? 0) + 1,
      role: "user",
      content: trimmed,
      reasoning: null,
      toolCalls: [],
      citations: [],
      tokenEstimate: Math.ceil(trimmed.length / 2),
      createdAt: new Date().toISOString()
    };
    messages.value = [...messages.value, optimisticUserMsg];
    draft.value = {
      content: "",
      reasoning: "",
      toolCalls: [],
      citations: [],
      warnings: []
    };

    const controller = new AbortController();
    activeAbort = controller;

    const contentBuffer = createRafDeltaBuffer((combined) => {
      if (activeAbort === controller && draft.value) {
        draft.value = { ...draft.value, content: draft.value.content + combined };
      }
    });
    const reasoningBuffer = createRafDeltaBuffer((combined) => {
      if (activeAbort === controller && draft.value) {
        draft.value = { ...draft.value, reasoning: draft.value.reasoning + combined };
      }
    });

    const handleEvent = (envelope: SseEnvelope): void => {
      if (activeAbort !== controller || !draft.value) {
        return;
      }
      const data = envelope.data;
      if (envelope.type === "content.delta") {
        const delta = typeof data["delta"] === "string" ? data["delta"] : "";
        contentBuffer.push(delta);
      } else if (envelope.type === "reasoning.delta") {
        const delta = typeof data["delta"] === "string" ? data["delta"] : "";
        reasoningBuffer.push(delta);
      } else if (envelope.type === "tool.call") {
        const call = data as unknown as ChatToolCallSummary;
        const existingIdx = draft.value.toolCalls.findIndex((item) => item.callId === call.callId);
        const updated = [...draft.value.toolCalls];
        if (existingIdx >= 0) {
          updated[existingIdx] = { ...updated[existingIdx], ...call };
        } else {
          updated.push(call);
        }
        draft.value = { ...draft.value, toolCalls: updated };
      } else if (envelope.type === "reference.source") {
        const nested = data["reference"];
        const candidate =
          typeof nested === "object" && nested !== null && !Array.isArray(nested) ? nested : data;
        if (typeof (candidate as Record<string, unknown>)["chunkId"] === "string") {
          const citation = candidate as unknown as ChatCitationReference;
          draft.value = { ...draft.value, citations: [...draft.value.citations, citation] };
        }
      } else if (envelope.type === "chat.warning") {
        const warning = typeof data["message"] === "string" ? data["message"] : "工具执行存在警告";
        draft.value = { ...draft.value, warnings: [...draft.value.warnings, warning] };
      } else if (envelope.type === "chat.error") {
        error.value = typeof data["message"] === "string" ? data["message"] : "流式生成出错";
      }
    };

    let streamFailed = false;
    try {
      await streamSse(apiClient, `/chat/sessions/${session.id}/messages:stream`, {
        method: "POST",
        body: { content: trimmed },
        signal: controller.signal,
        ...(fetchImpl ? { fetchImpl } : {}),
        onEvent: handleEvent
      });
      contentBuffer.flush();
      reasoningBuffer.flush();
    } catch (err: unknown) {
      streamFailed = true;
      contentBuffer.flush();
      reasoningBuffer.flush();
      if (
        apiClient.getSessionEpoch() === startEpoch &&
        !(err instanceof DOMException && err.name === "AbortError")
      ) {
        error.value = err instanceof ApiClientError ? err.message : "流式对话中断";
      }
    } finally {
      contentBuffer.cancel();
      reasoningBuffer.cancel();
      if (activeAbort === controller) {
        activeAbort = null;
        streaming.value = false;
        draft.value = null;
      }
      if (
        apiClient.getSessionEpoch() === startEpoch &&
        selectSeq === startSeq &&
        activeSession.value?.id === session.id
      ) {
        try {
          const detail = await endpoints.chat.getSession(session.id);
          if (apiClient.getSessionEpoch() === startEpoch && selectSeq === startSeq) {
            activeSession.value = detail.session;
            messages.value = [...detail.messages];
            memory.value = detail.memory;
            await refreshMessageFeedback(startEpoch, startSeq);
          }
        } catch {
          // Roll back unsaved optimistic user message if both stream and reload failed.
          if (streamFailed) {
            messages.value = messages.value.filter((msg) => msg.id !== optimisticId);
          }
        }
      }
    }
  }

  async function submitFeedback(targetId: string, rating: FeedbackRating): Promise<void> {
    const saved = await endpoints.feedback.upsert({
      targetType: "message",
      targetId,
      rating
    });
    feedbackByTarget.value = { ...feedbackByTarget.value, [targetId]: saved };
  }

  return {
    sessions,
    activeSession,
    messages,
    memory,
    prompts,
    skills,
    feedbackByTarget,
    loading,
    streaming,
    draft,
    error,
    reset,
    abortStream,
    loadWorkspaceData,
    selectSession,
    createSession,
    deleteSession,
    compactActiveSession,
    clearActiveSession,
    sendMessage,
    submitFeedback
  };
});
