import type {
  ActiveAlertsResponse,
  AuthLoginRequest,
  AuthLogoutResponse,
  AuthRegisterRequest,
  AuthSessionSummary,
  AuthTokenResponse,
  BackgroundJobSummary,
  ChatMemoryMode,
  ChatMemoryState,
  ChatMessageItem,
  ChatPromptItem,
  ChatSessionSummary,
  ChatSkillItem,
  ChunkPreviewPayload,
  CreateAiopsDiagnosisRequest,
  CreateAiopsDiagnosisResponse,
  DocumentDeleteResponse,
  DocumentIndexResponse,
  DocumentSummary,
  DocumentUploadResponse,
  FeedbackRating,
  FeedbackTargetType,
  HealthPayload,
  KnowledgeBaseSummary,
  KnowledgeType,
  McpConnectionCheckResponse,
  McpConnectionSummary,
  McpTransport,
  PaginatedResult,
  ReadinessPayload,
  RetrievalSearchRequest,
  RetrievalSearchResponse,
  SaveDiagnosisToKnowledgeResponse,
  UserFeedbackItem,
  UserProfile,
  WorkflowRunDetail,
  WorkflowRunSummary
} from "@workbench/api-contracts";

import { apiClient, type ApiClient } from "@/api/client";

export interface AuthMeResponse {
  readonly user: UserProfile;
  readonly session: AuthSessionSummary;
}

export interface ChatSessionDetailResponse {
  readonly session: ChatSessionSummary;
  readonly messages: readonly ChatMessageItem[];
  readonly memory: ChatMemoryState;
}

export interface ChatCompactResponse {
  readonly session: ChatSessionSummary;
  readonly compactedMessageCount: number;
  readonly usedFallback: boolean;
  readonly memory: ChatMemoryState;
}

export interface McpConnectionInput {
  readonly name: string;
  readonly transport: McpTransport;
  readonly url: string;
  readonly headers?: Readonly<Record<string, string>>;
  readonly enabled?: boolean;
  readonly timeoutSeconds?: number;
  readonly retries?: number;
}

export function createEndpoints(client: ApiClient = apiClient) {
  return {
    system: {
      health: (signal?: AbortSignal) =>
        client.request<HealthPayload>("/health", { skipAuth: true, ...(signal ? { signal } : {}) }),
      ready: (signal?: AbortSignal) =>
        client.request<ReadinessPayload>("/ready", {
          skipAuth: true,
          ...(signal ? { signal } : {})
        })
    },

    auth: {
      register: (body: AuthRegisterRequest) =>
        client.request<AuthTokenResponse>("/auth/register", {
          method: "POST",
          body,
          skipAuth: true
        }),
      login: (body: AuthLoginRequest) =>
        client.request<AuthTokenResponse>("/auth/login", {
          method: "POST",
          body,
          skipAuth: true
        }),
      me: () => client.request<AuthMeResponse>("/auth/me"),
      logout: () => client.request<AuthLogoutResponse>("/auth/logout", { method: "POST" }),
      logoutAll: () => client.request<AuthLogoutResponse>("/auth/logout-all", { method: "POST" })
    },

    jobs: {
      get: (jobId: string) => client.request<BackgroundJobSummary>(`/jobs/${jobId}`)
    },

    chat: {
      listSessions: (limit = 50, offset = 0) =>
        client.request<PaginatedResult<ChatSessionSummary>>("/chat/sessions", {
          query: { limit, offset }
        }),
      createSession: (body: {
        title?: string;
        domainId?: string;
        memoryMode?: ChatMemoryMode;
        systemPromptId?: string | null;
        skillIds?: readonly string[];
      }) => client.request<ChatSessionSummary>("/chat/sessions", { method: "POST", body }),
      getSession: (sessionId: string) =>
        client.request<ChatSessionDetailResponse>(`/chat/sessions/${sessionId}`),
      updateSession: (
        sessionId: string,
        body: {
          title?: string;
          memoryMode?: ChatMemoryMode;
          systemPromptId?: string | null;
          clearSystemPrompt?: boolean;
          skillIds?: readonly string[];
        }
      ) =>
        client.request<ChatSessionSummary>(`/chat/sessions/${sessionId}`, {
          method: "PATCH",
          body
        }),
      clearSession: (sessionId: string) =>
        client.request<{ cleared: boolean; session: ChatSessionSummary }>(
          `/chat/sessions/${sessionId}:clear`,
          { method: "POST" }
        ),
      compactSession: (sessionId: string) =>
        client.request<ChatCompactResponse>(`/chat/sessions/${sessionId}:compact`, {
          method: "POST"
        }),
      deleteSession: (sessionId: string) =>
        client.request<{ deleted: boolean; sessionId: string }>(`/chat/sessions/${sessionId}`, {
          method: "DELETE"
        }),
      listPrompts: () => client.request<{ items: readonly ChatPromptItem[] }>("/chat/prompts"),
      createPrompt: (body: { label: string; content: string; isDefault?: boolean }) =>
        client.request<ChatPromptItem>("/chat/prompts", { method: "POST", body }),
      deletePrompt: (promptId: string) =>
        client.request<{ deleted: boolean }>(`/chat/prompts/${promptId}`, { method: "DELETE" }),
      listSkills: () => client.request<{ items: readonly ChatSkillItem[] }>("/chat/skills"),
      uploadSkill: (file: File) => {
        const formData = new FormData();
        formData.append("file", file);
        return client.request<ChatSkillItem>("/chat/skills", { method: "POST", formData });
      },
      deleteSkill: (skillId: string) =>
        client.request<{ deleted: boolean }>(`/chat/skills/${skillId}`, { method: "DELETE" })
    },

    knowledge: {
      listBases: () =>
        client.request<PaginatedResult<KnowledgeBaseSummary>>("/knowledge-bases", {
          query: { limit: 100, offset: 0 }
        }),
      createBase: (body: { name: string; domain?: string; description?: string }) =>
        client.request<KnowledgeBaseSummary>("/knowledge-bases", { method: "POST", body }),
      deleteBase: (kbId: string) =>
        client.request<{ deleted: boolean }>(`/knowledge-bases/${kbId}`, { method: "DELETE" }),
      listDocuments: (kbId: string, limit = 100, offset = 0) =>
        client.request<PaginatedResult<DocumentSummary>>(`/knowledge-bases/${kbId}/documents`, {
          query: { limit, offset }
        }),
      uploadDocument: (
        kbId: string,
        options: {
          file: File;
          knowledgeType?: KnowledgeType;
          autoIndex?: boolean;
          overwrite?: boolean;
        }
      ) => {
        const formData = new FormData();
        formData.append("file", options.file);
        if (options.knowledgeType) {
          formData.append("knowledgeType", options.knowledgeType);
        }
        formData.append("autoIndex", String(options.autoIndex ?? true));
        formData.append("overwrite", String(options.overwrite ?? false));
        return client.request<DocumentUploadResponse>(`/knowledge-bases/${kbId}/documents`, {
          method: "POST",
          formData
        });
      },
      indexDocument: (kbId: string, docId: string) =>
        client.request<DocumentIndexResponse>(
          `/knowledge-bases/${kbId}/documents/${docId}:index`,
          { method: "POST" }
        ),
      previewChunks: (kbId: string, docId: string) =>
        client.request<ChunkPreviewPayload>(
          `/knowledge-bases/${kbId}/documents/${docId}/chunk-preview`
        ),
      deleteDocument: (kbId: string, docId: string) =>
        client.request<DocumentDeleteResponse>(`/knowledge-bases/${kbId}/documents/${docId}`, {
          method: "DELETE"
        }),
      search: (body: RetrievalSearchRequest) =>
        client.request<RetrievalSearchResponse>("/retrieval/search", { method: "POST", body })
    },

    mcp: {
      list: () => client.request<{ items: readonly McpConnectionSummary[] }>("/mcp/connections"),
      create: (body: McpConnectionInput) =>
        client.request<McpConnectionSummary>("/mcp/connections", { method: "POST", body }),
      update: (connectionId: string, body: McpConnectionInput) =>
        client.request<McpConnectionSummary>(`/mcp/connections/${connectionId}`, {
          method: "PUT",
          body
        }),
      delete: (connectionId: string) =>
        client.request<{ deleted: boolean }>(`/mcp/connections/${connectionId}`, {
          method: "DELETE"
        }),
      check: (connectionId: string) =>
        client.request<McpConnectionCheckResponse>(`/mcp/connections/${connectionId}:check`, {
          method: "POST"
        })
    },

    feedback: {
      batchQuery: (targetIds: readonly string[], targetType?: FeedbackTargetType) =>
        client.request<{ items: readonly UserFeedbackItem[] }>("/feedback:batch-query", {
          method: "POST",
          body: targetType ? { targetType, targetIds } : { targetIds }
        }),
      upsert: (body: {
        targetType: FeedbackTargetType;
        targetId: string;
        rating: FeedbackRating;
        issueType?: string;
        comment?: string;
      }) => client.request<UserFeedbackItem>("/feedback", { method: "PUT", body })
    },

    aiops: {
      activeAlerts: () => client.request<ActiveAlertsResponse>("/aiops/alerts/active"),
      listDiagnostics: (limit = 30, offset = 0) =>
        client.request<PaginatedResult<WorkflowRunSummary>>("/aiops/diagnostics", {
          query: { limit, offset }
        }),
      createDiagnosis: (body: CreateAiopsDiagnosisRequest) =>
        client.request<CreateAiopsDiagnosisResponse>("/aiops/diagnostics", {
          method: "POST",
          body
        }),
      getDiagnosis: (runId: string) =>
        client.request<WorkflowRunDetail>(`/aiops/diagnostics/${runId}`),
      cancelDiagnosis: (runId: string) =>
        client.request<WorkflowRunSummary>(`/aiops/diagnostics/${runId}:cancel`, {
          method: "POST"
        }),
      saveToKnowledge: (runId: string, knowledgeBaseId?: string) =>
        client.request<SaveDiagnosisToKnowledgeResponse>(
          `/aiops/diagnostics/${runId}:save-to-knowledge`,
          {
            method: "POST",
            body: knowledgeBaseId ? { knowledgeBaseId } : {}
          }
        )
    }
  };
}

export const endpoints = createEndpoints(apiClient);
