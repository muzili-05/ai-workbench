import type { BackgroundJobSummary } from "./jobs";

export const DOCUMENT_FORMATS = ["markdown", "text", "pdf", "docx"] as const;
export type DocumentFormat = (typeof DOCUMENT_FORMATS)[number];

export const PARSER_TRACKS = ["structured_text", "rich_layout"] as const;
export type ParserTrack = (typeof PARSER_TRACKS)[number];

export const DOCUMENT_STATUSES = ["ready", "deleted"] as const;
export type DocumentStatus = (typeof DOCUMENT_STATUSES)[number];

export const DOCUMENT_INDEX_STATUSES = ["pending", "indexing", "indexed", "failed"] as const;
export type DocumentIndexStatus = (typeof DOCUMENT_INDEX_STATUSES)[number];

export const CHUNKING_STRATEGIES = ["heading-aware", "fixed-character", "paragraph"] as const;
export type ChunkingStrategy = (typeof CHUNKING_STRATEGIES)[number];

export const KNOWLEDGE_TYPES = [
  "document",
  "sop",
  "diagnostic-case",
  "resume",
  "job-description",
  "reference"
] as const;
export type KnowledgeType = (typeof KNOWLEDGE_TYPES)[number];

export interface ChunkingConfig {
  readonly strategy: ChunkingStrategy;
  readonly maxCharacters: number;
  readonly overlapCharacters: number;
}

export interface KnowledgeBaseSummary {
  readonly id: string;
  readonly ownerUserId: string;
  readonly name: string;
  readonly domain: string;
  readonly description: string;
  readonly documentCount: number;
  readonly createdAt: string;
  readonly updatedAt: string;
}

export interface DocumentSummary {
  readonly id: string;
  readonly knowledgeBaseId: string;
  readonly ownerUserId: string;
  readonly filename: string;
  readonly format: DocumentFormat;
  readonly mimeType: string;
  readonly sizeBytes: number;
  readonly contentHash: string;
  readonly parserTrack: ParserTrack;
  readonly parserName: string;
  readonly pageCount: number | null;
  readonly characterCount: number;
  readonly chunkCount: number;
  readonly status: DocumentStatus;
  readonly indexStatus: DocumentIndexStatus;
  readonly activeIndexVersion: number;
  readonly knowledgeType: KnowledgeType;
  readonly chunking: ChunkingConfig;
  readonly indexedAt: string | null;
  readonly lastError: string | null;
  readonly createdAt: string;
  readonly updatedAt: string;
}

export interface ParsedDocumentSection {
  readonly headingPath: readonly string[];
  readonly text: string;
  readonly pageNumber: number | null;
  readonly sectionIndex: number;
}

export interface DocumentContentPayload {
  readonly documentId: string;
  readonly filename: string;
  readonly format: DocumentFormat;
  readonly parserTrack: ParserTrack;
  readonly parserName: string;
  readonly pageCount: number | null;
  readonly characterCount: number;
  readonly extractedText: string;
  readonly sections: readonly ParsedDocumentSection[];
  readonly warnings: readonly string[];
  readonly updatedAt: string;
}

export interface ChunkPreviewItem {
  readonly chunkIndex: number;
  readonly characterCount: number;
  readonly charStart: number;
  readonly charEnd: number;
  readonly headingPath: string | null;
  readonly pageNumber: number | null;
  readonly excerpt: string;
}

export interface ChunkPreviewPayload {
  readonly configuration: ChunkingConfig;
  readonly totalChunks: number;
  readonly truncated: boolean;
  readonly items: readonly ChunkPreviewItem[];
}

export interface DocumentUploadResponse {
  readonly document: DocumentSummary;
  readonly duplicateOfDocumentId: string | null;
  readonly overwritten: boolean;
  readonly job: BackgroundJobSummary | null;
}

export interface DocumentIndexResponse {
  readonly document: DocumentSummary;
  readonly job: BackgroundJobSummary;
}

export interface DocumentDeleteResponse {
  readonly deleted: boolean;
  readonly documentId: string;
  readonly vectorCleanupQueued: boolean;
}
