export const CHAT_MEMORY_MODES = ["auto_70", "every_30_turns", "manual"] as const;
export type ChatMemoryMode = (typeof CHAT_MEMORY_MODES)[number];

export interface ChatMemoryState {
  readonly mode: ChatMemoryMode;
  readonly contextWindowTokens: number;
  readonly estimatedTokens: number;
  readonly occupancyRatio: number;
  readonly summaryText: string;
  readonly summarizedUntilSeq: number;
  readonly uncompactedMessageCount: number;
  readonly canCompact: boolean;
}

export interface ChatSessionSummary {
  readonly id: string;
  readonly title: string;
  readonly domainId: string;
  readonly memoryMode: ChatMemoryMode;
  readonly contextWindowTokens: number;
  readonly estimatedContextTokens: number;
  readonly summarizedUntilSeq: number;
  readonly systemPromptId: string | null;
  readonly skillIds: readonly string[];
  readonly createdAt: string;
  readonly updatedAt: string;
}

export interface ChatToolCallSummary {
  readonly callId: string;
  readonly auditId: string;
  readonly toolName: string;
  readonly serverName: string;
  readonly status: "started" | "succeeded" | "error";
  readonly resultSummary?: string;
  readonly error?: string;
  readonly latencyMs?: number;
}

export interface ChatCitationReference {
  readonly citationId: string;
  readonly chunkId: string;
  readonly documentId: string;
  readonly knowledgeBaseId: string;
  readonly filename: string;
  readonly knowledgeType: string;
  readonly headingPath: string | null;
  readonly pageNumber: number | null;
  readonly excerpt: string;
  readonly score: number;
  readonly vectorRank: number | null;
  readonly vectorScore: number | null;
  readonly lexicalRank: number | null;
  readonly lexicalScore: number | null;
  readonly rrfScore: number | null;
  readonly rerankRank: number | null;
  readonly rerankScore: number | null;
}

export interface ChatMessageItem {
  readonly id: string;
  readonly sessionId: string;
  readonly sequence: number;
  readonly role: "user" | "assistant" | "system" | "tool";
  readonly content: string;
  readonly reasoning: string | null;
  readonly toolCalls: readonly ChatToolCallSummary[];
  readonly citations: readonly ChatCitationReference[];
  readonly tokenEstimate: number;
  readonly createdAt: string;
}

export interface ChatPromptItem {
  readonly id: string;
  readonly label: string;
  readonly content: string;
  readonly isDefault: boolean;
  readonly createdAt: string;
  readonly updatedAt: string;
}

export interface ChatSkillItem {
  readonly id: string;
  readonly name: string;
  readonly filename: string;
  readonly description: string;
  readonly sizeBytes: number;
  readonly createdAt: string;
  readonly updatedAt: string;
}

export interface ToolCallAuditItem {
  readonly id: string;
  readonly sessionId: string | null;
  readonly jobId: string | null;
  readonly toolName: string;
  readonly serverName: string | null;
  readonly argumentsSummary: string;
  readonly resultSummary: string | null;
  readonly status: "started" | "succeeded" | "error" | "cancelled";
  readonly errorSummary: string | null;
  readonly latencyMs: number | null;
  readonly createdAt: string;
  readonly finishedAt: string | null;
}
