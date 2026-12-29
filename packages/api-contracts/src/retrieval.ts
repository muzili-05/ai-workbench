import type { KnowledgeType } from "./knowledge";

export const RETRIEVAL_MODES = ["hybrid", "lexical", "vector"] as const;
export type RetrievalMode = (typeof RETRIEVAL_MODES)[number];

export interface RetrievalSearchRequest {
  readonly query: string;
  readonly knowledgeBaseIds?: readonly string[];
  readonly documentIds?: readonly string[];
  readonly knowledgeTypes?: readonly KnowledgeType[];
  readonly topK?: number;
  readonly mode?: RetrievalMode;
  readonly useRerank?: boolean;
}

export interface RetrievalHit {
  readonly chunkId: string;
  readonly documentId: string;
  readonly knowledgeBaseId: string;
  readonly filename: string;
  readonly knowledgeType: KnowledgeType;
  readonly chunkIndex: number;
  readonly headingPath: string | null;
  readonly pageNumber: number | null;
  readonly content: string;
  readonly excerpt: string;
  readonly score: number;
  readonly vectorRank: number | null;
  readonly vectorScore: number | null;
  readonly lexicalRank: number | null;
  readonly lexicalScore: number | null;
  readonly rrfScore: number;
  readonly rerankRank: number | null;
  readonly rerankScore: number | null;
  readonly metadata: Readonly<Record<string, unknown>>;
}

export interface RetrievalCitation {
  readonly citationId: string;
  readonly chunkId: string;
  readonly documentId: string;
  readonly knowledgeBaseId: string;
  readonly filename: string;
  readonly knowledgeType: KnowledgeType;
  readonly headingPath: string | null;
  readonly pageNumber: number | null;
  readonly excerpt: string;
  readonly score: number;
}

export interface RetrievalSearchResponse {
  readonly query: string;
  readonly mode: RetrievalMode;
  readonly totalCandidates: number;
  readonly vectorApplied: boolean;
  readonly lexicalApplied: boolean;
  readonly rerankApplied: boolean;
  readonly degraded: boolean;
  readonly rerankSkippedReason: string | null;
  readonly warnings: readonly string[];
  readonly hits: readonly RetrievalHit[];
  readonly citations: readonly RetrievalCitation[];
}
