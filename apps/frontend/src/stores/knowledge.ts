import type {
  ChunkPreviewPayload,
  DocumentSummary,
  KnowledgeBaseSummary,
  KnowledgeType,
  RetrievalMode,
  RetrievalSearchResponse
} from "@workbench/api-contracts";
import { defineStore } from "pinia";
import { ref } from "vue";

import { apiClient, ApiClientError } from "@/api/client";
import { endpoints } from "@/api/endpoints";
import { registerStoreReset } from "@/stores/registry";

export const useKnowledgeStore = defineStore("knowledge", () => {
  const knowledgeBases = ref<KnowledgeBaseSummary[]>([]);
  const activeKbId = ref<string | null>(null);
  const documents = ref<DocumentSummary[]>([]);
  const chunkPreview = ref<ChunkPreviewPayload | null>(null);
  const searchResult = ref<RetrievalSearchResponse | null>(null);
  const loading = ref<boolean>(false);
  const uploading = ref<boolean>(false);
  const searching = ref<boolean>(false);
  const error = ref<string | null>(null);

  let loadDocsSeq = 0;
  let previewSeq = 0;
  let searchSeq = 0;

  function reset(): void {
    loadDocsSeq += 1;
    previewSeq += 1;
    searchSeq += 1;
    knowledgeBases.value = [];
    activeKbId.value = null;
    documents.value = [];
    chunkPreview.value = null;
    searchResult.value = null;
    loading.value = false;
    uploading.value = false;
    searching.value = false;
    error.value = null;
  }

  registerStoreReset(reset);

  async function loadBases(): Promise<void> {
    const startEpoch = apiClient.getSessionEpoch();
    loading.value = true;
    error.value = null;
    try {
      const page = await endpoints.knowledge.listBases();
      if (apiClient.getSessionEpoch() !== startEpoch) {
        return;
      }
      knowledgeBases.value = [...page.items];
      const first = knowledgeBases.value[0];
      if (!activeKbId.value && first) {
        await selectBase(first.id);
      } else if (activeKbId.value) {
        await loadDocuments(activeKbId.value);
      }
    } catch (err: unknown) {
      if (
        apiClient.getSessionEpoch() === startEpoch &&
        !(err instanceof DOMException && err.name === "AbortError")
      ) {
        error.value = err instanceof ApiClientError ? err.message : "加载知识库失败";
      }
    } finally {
      if (apiClient.getSessionEpoch() === startEpoch) {
        loading.value = false;
      }
    }
  }

  async function selectBase(kbId: string): Promise<void> {
    activeKbId.value = kbId;
    chunkPreview.value = null;
    await loadDocuments(kbId);
  }

  async function loadDocuments(kbId: string): Promise<void> {
    const startEpoch = apiClient.getSessionEpoch();
    loadDocsSeq += 1;
    const reqSeq = loadDocsSeq;
    loading.value = true;
    error.value = null;
    try {
      const page = await endpoints.knowledge.listDocuments(kbId);
      if (apiClient.getSessionEpoch() !== startEpoch || reqSeq !== loadDocsSeq) {
        return;
      }
      documents.value = [...page.items];
    } catch (err: unknown) {
      if (
        apiClient.getSessionEpoch() === startEpoch &&
        reqSeq === loadDocsSeq &&
        !(err instanceof DOMException && err.name === "AbortError")
      ) {
        error.value = err instanceof ApiClientError ? err.message : "加载文档列表失败";
      }
    } finally {
      if (apiClient.getSessionEpoch() === startEpoch && reqSeq === loadDocsSeq) {
        loading.value = false;
      }
    }
  }

  async function createBase(name: string, domain: string, description: string): Promise<boolean> {
    error.value = null;
    try {
      const created = await endpoints.knowledge.createBase({ name, domain, description });
      knowledgeBases.value = [created, ...knowledgeBases.value];
      await selectBase(created.id);
      return true;
    } catch (err: unknown) {
      error.value = err instanceof ApiClientError ? err.message : "创建知识库失败";
      return false;
    }
  }

  async function uploadDocument(
    file: File,
    knowledgeType: KnowledgeType,
    autoIndex: boolean
  ): Promise<boolean> {
    if (!activeKbId.value) {
      return false;
    }
    uploading.value = true;
    error.value = null;
    try {
      await endpoints.knowledge.uploadDocument(activeKbId.value, {
        file,
        knowledgeType,
        autoIndex,
        overwrite: false
      });
      await loadDocuments(activeKbId.value);
      return true;
    } catch (err: unknown) {
      error.value = err instanceof ApiClientError ? err.message : "上传文档失败";
      return false;
    } finally {
      uploading.value = false;
    }
  }

  async function indexDocument(docId: string): Promise<void> {
    if (!activeKbId.value) {
      return;
    }
    await endpoints.knowledge.indexDocument(activeKbId.value, docId);
    await loadDocuments(activeKbId.value);
  }

  async function loadChunkPreview(docId: string): Promise<void> {
    const kbId = activeKbId.value;
    if (!kbId) {
      return;
    }
    const startEpoch = apiClient.getSessionEpoch();
    const reqSeq = ++previewSeq;
    const result = await endpoints.knowledge.previewChunks(kbId, docId);
    if (
      apiClient.getSessionEpoch() !== startEpoch ||
      reqSeq !== previewSeq ||
      activeKbId.value !== kbId
    ) {
      return;
    }
    chunkPreview.value = result;
  }

  async function deleteDocument(docId: string): Promise<void> {
    const kbId = activeKbId.value;
    if (!kbId) {
      return;
    }
    const startEpoch = apiClient.getSessionEpoch();
    await endpoints.knowledge.deleteDocument(kbId, docId);
    if (apiClient.getSessionEpoch() === startEpoch && activeKbId.value === kbId) {
      documents.value = documents.value.filter((doc) => doc.id !== docId);
    }
  }

  async function search(options: {
    query: string;
    mode: RetrievalMode;
    topK: number;
    useRerank: boolean;
    knowledgeTypes?: readonly KnowledgeType[];
  }): Promise<void> {
    if (!options.query.trim()) {
      return;
    }
    const startEpoch = apiClient.getSessionEpoch();
    const reqSeq = ++searchSeq;
    const kbId = activeKbId.value;
    searching.value = true;
    error.value = null;
    try {
      const res = await endpoints.knowledge.search({
        query: options.query.trim(),
        mode: options.mode,
        topK: options.topK,
        useRerank: options.useRerank,
        ...(kbId ? { knowledgeBaseIds: [kbId] } : {}),
        ...(options.knowledgeTypes && options.knowledgeTypes.length > 0
          ? { knowledgeTypes: options.knowledgeTypes }
          : {})
      });
      if (
        apiClient.getSessionEpoch() !== startEpoch ||
        reqSeq !== searchSeq ||
        activeKbId.value !== kbId
      ) {
        return;
      }
      searchResult.value = res;
    } catch (err: unknown) {
      if (
        apiClient.getSessionEpoch() === startEpoch &&
        reqSeq === searchSeq &&
        !(err instanceof DOMException && err.name === "AbortError")
      ) {
        error.value = err instanceof ApiClientError ? err.message : "混合检索失败";
      }
    } finally {
      if (apiClient.getSessionEpoch() === startEpoch && reqSeq === searchSeq) {
        searching.value = false;
      }
    }
  }

  return {
    knowledgeBases,
    activeKbId,
    documents,
    chunkPreview,
    searchResult,
    loading,
    uploading,
    searching,
    error,
    reset,
    loadBases,
    selectBase,
    loadDocuments,
    createBase,
    uploadDocument,
    indexDocument,
    loadChunkPreview,
    deleteDocument,
    search
  };
});
