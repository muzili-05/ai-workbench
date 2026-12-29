<script setup lang="ts">
import type { ChatMemoryMode } from "@workbench/api-contracts";
import { onMounted, ref } from "vue";

import { useChatStore } from "@/stores/chat";
import { useSystemStore } from "@/stores/system";
import { useToastStore } from "@/stores/toast";

const chat = useChatStore();
const system = useSystemStore();
const toast = useToastStore();

const composerText = ref("");
const newDomain = ref("core");
const newMemoryMode = ref<ChatMemoryMode>("auto_70");

onMounted(() => {
  void chat.loadWorkspaceData();
});

async function handleCreateSession(): Promise<void> {
  const created = await chat.createSession({
    title: "新对话",
    domainId: newDomain.value,
    memoryMode: newMemoryMode.value
  });
  if (created) {
    toast.push("已新建会话", "success");
  }
}

async function handleSend(): Promise<void> {
  const text = composerText.value.trim();
  if (!text || chat.streaming) {
    return;
  }
  composerText.value = "";
  await chat.sendMessage(text);
}

async function handleCompact(): Promise<void> {
  await chat.compactActiveSession();
  toast.push("已完成上下文记忆压缩", "success");
}
</script>

<template>
  <div class="wb-grid-2">
    <section class="wb-card wb-stack">
      <div class="wb-row" style="justify-content: space-between">
        <h2 style="margin: 0; font-size: 1rem">对话会话</h2>
        <button type="button" class="wb-btn sm primary" @click="handleCreateSession">新建</button>
      </div>

      <div class="wb-row">
        <select v-model="newDomain" class="wb-select" aria-label="对话领域">
          <option v-for="domain in system.enabledDomains" :key="domain" :value="domain">
            领域: {{ domain }}
          </option>
        </select>
        <select v-model="newMemoryMode" class="wb-select" aria-label="记忆模式">
          <option value="auto_70">自动压缩 (70%)</option>
          <option value="every_30_turns">每 30 轮压缩</option>
          <option value="manual">仅手动压缩</option>
        </select>
      </div>

      <div v-if="chat.sessions.length === 0" class="wb-muted">暂无会话，点击“新建”或直接提问。</div>

      <div v-for="session in chat.sessions" :key="session.id" class="wb-row" style="justify-content: space-between">
        <button
          type="button"
          class="wb-btn sm"
          style="flex: 1; justify-content: flex-start"
          :class="{ primary: chat.activeSession?.id === session.id }"
          @click="chat.selectSession(session.id)"
        >
          {{ session.title }}
        </button>
        <button
          type="button"
          class="wb-btn sm danger"
          aria-label="删除会话"
          @click="chat.deleteSession(session.id)"
        >
          删
        </button>
      </div>
    </section>

    <section class="wb-card wb-stack" style="min-height: 70vh">
      <div class="wb-row" style="justify-content: space-between">
        <div>
          <h2 style="margin: 0; font-size: 1.05rem">
            {{ chat.activeSession?.title ?? "智能工作台对话" }}
          </h2>
          <div v-if="chat.memory" class="wb-muted">
            上下文估算: {{ chat.memory.estimatedTokens }} / {{ chat.memory.contextWindowTokens }} tokens
            ({{ Math.round(chat.memory.occupancyRatio * 100) }}%) · 领域 {{ chat.activeSession?.domainId }}
          </div>
        </div>
        <div class="wb-row">
          <button
            type="button"
            class="wb-btn sm"
            :disabled="!chat.activeSession || !chat.memory?.canCompact"
            @click="handleCompact"
          >
            手动压缩记忆
          </button>
          <button
            type="button"
            class="wb-btn sm danger"
            :disabled="!chat.activeSession"
            @click="chat.clearActiveSession()"
          >
            清空消息
          </button>
        </div>
      </div>

      <div v-if="chat.error" class="wb-error-banner" role="alert">{{ chat.error }}</div>

      <div class="wb-stack" style="flex: 1; max-height: 55vh; overflow-y: auto; padding-right: 4px">
        <div v-if="chat.messages.length === 0 && !chat.draft" class="wb-muted">
          输入问题开始对话，Agent 会按需调用已索引的知识库、渐进式 Skill 与受治理 MCP 工具。
        </div>

        <article
          v-for="msg in chat.messages"
          :key="msg.id"
          class="wb-card wb-stack"
          style="background: #131c2e"
        >
          <div class="wb-row" style="justify-content: space-between">
            <span class="wb-pill" :class="msg.role === 'user' ? '' : 'ok'">
              {{ msg.role === "user" ? "用户" : "助手" }}
            </span>
            <div v-if="msg.role === 'assistant'" class="wb-row">
              <button
                type="button"
                class="wb-btn sm"
                :class="{ primary: chat.feedbackByTarget[msg.id]?.rating === 'up' }"
                @click="chat.submitFeedback(msg.id, 'up')"
              >
                有用
              </button>
              <button
                type="button"
                class="wb-btn sm"
                :class="{ danger: chat.feedbackByTarget[msg.id]?.rating === 'down' }"
                @click="chat.submitFeedback(msg.id, 'down')"
              >
                需改进
              </button>
            </div>
          </div>

          <details v-if="msg.reasoning">
            <summary class="wb-muted" style="cursor: pointer">推理过程</summary>
            <pre class="wb-pre">{{ msg.reasoning }}</pre>
          </details>

          <pre class="wb-pre">{{ msg.content }}</pre>

          <div v-if="msg.toolCalls.length > 0" class="wb-row">
            <span v-for="tc in msg.toolCalls" :key="tc.callId" class="wb-pill warn">
              工具: {{ tc.toolName }} ({{ tc.status }})
            </span>
          </div>

          <div v-if="msg.citations.length > 0" class="wb-stack">
            <div class="wb-muted">知识库引用:</div>
            <div v-for="cit in msg.citations" :key="cit.chunkId" class="wb-pre">
              {{ cit.citationId }} {{ cit.filename }} ({{ cit.knowledgeType }}, score={{ cit.score.toFixed(3) }})
              — {{ cit.excerpt }}
            </div>
          </div>
        </article>

        <article v-if="chat.draft" class="wb-card wb-stack" style="background: #131c2e; border-color: var(--accent)">
          <span class="wb-pill">助手正在流式生成...</span>
          <details v-if="chat.draft.reasoning" open>
            <summary class="wb-muted">实时推理</summary>
            <pre class="wb-pre">{{ chat.draft.reasoning }}</pre>
          </details>
          <pre class="wb-pre">{{ chat.draft.content || "..." }}</pre>
          <div v-if="chat.draft.warnings.length > 0" class="wb-error-banner">
            {{ chat.draft.warnings.join("；") }}
          </div>
        </article>
      </div>

      <form class="wb-stack" @submit.prevent="handleSend">
        <textarea
          v-model="composerText"
          class="wb-textarea"
          rows="3"
          placeholder="输入消息，例如：请检索 Redis 连接池排障 SOP..."
          :disabled="chat.streaming"
        />
        <div class="wb-row" style="justify-content: flex-end">
          <button
            v-if="chat.streaming"
            type="button"
            class="wb-btn danger"
            @click="chat.abortStream()"
          >
            停止生成
          </button>
          <button type="submit" class="wb-btn primary" :disabled="chat.streaming || !composerText.trim()">
            发送消息
          </button>
        </div>
      </form>
    </section>
  </div>
</template>
