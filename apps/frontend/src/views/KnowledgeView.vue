<script setup lang="ts">
import type { KnowledgeType, RetrievalMode } from "@workbench/api-contracts";
import { onMounted, ref } from "vue";

import { useKnowledgeStore } from "@/stores/knowledge";
import { useToastStore } from "@/stores/toast";

const kbStore = useKnowledgeStore();
const toast = useToastStore();

const newKbName = ref("");
const newKbDomain = ref("core");
const newKbDesc = ref("");

const selectedFile = ref<File | null>(null);
const uploadKnowledgeType = ref<KnowledgeType>("sop");
const uploadAutoIndex = ref(true);

const searchQuery = ref("");
const searchMode = ref<RetrievalMode>("hybrid");
const searchTopK = ref(5);
const searchRerank = ref(true);

onMounted(() => {
  void kbStore.loadBases();
});

async function handleCreateKb(): Promise<void> {
  if (!newKbName.value.trim()) {
    return;
  }
  const ok = await kbStore.createBase(newKbName.value.trim(), newKbDomain.value, newKbDesc.value);
  if (ok) {
    newKbName.value = "";
    newKbDesc.value = "";
    toast.push("知识库创建成功", "success");
  }
}

function handleFileChange(event: Event): void {
  const input = event.target as HTMLInputElement;
  selectedFile.value = input.files?.[0] ?? null;
}

async function handleUpload(): Promise<void> {
  if (!selectedFile.value) {
    return;
  }
  const ok = await kbStore.uploadDocument(
    selectedFile.value,
    uploadKnowledgeType.value,
    uploadAutoIndex.value
  );
  if (ok) {
    selectedFile.value = null;
    toast.push("文档已上传并加入处理队列", "success");
  }
}

async function handleSearch(): Promise<void> {
  await kbStore.search({
    query: searchQuery.value,
    mode: searchMode.value,
    topK: searchTopK.value,
    useRerank: searchRerank.value
  });
}
</script>

<template>
  <div class="wb-stack">
    <div v-if="kbStore.error" class="wb-error-banner" role="alert">{{ kbStore.error }}</div>

    <div class="wb-grid-2">
      <section class="wb-card wb-stack">
        <h2 style="margin: 0; font-size: 1rem">知识库列表</h2>

        <div class="wb-stack">
          <button
            v-for="kb in kbStore.knowledgeBases"
            :key="kb.id"
            type="button"
            class="wb-btn sm"
            style="justify-content: space-between"
            :class="{ primary: kbStore.activeKbId === kb.id }"
            @click="kbStore.selectBase(kb.id)"
          >
            <span>{{ kb.name }}</span>
            <span class="wb-pill">{{ kb.domain }} · {{ kb.documentCount }}</span>
          </button>
        </div>

        <hr style="border: 0; border-top: 1px solid var(--border-subtle); width: 100%" />

        <form class="wb-stack" @submit.prevent="handleCreateKb">
          <label class="wb-label">新建知识库</label>
          <input v-model="newKbName" class="wb-input" placeholder="例如：ResumeAI 线上 SOP 库" required />
          <select v-model="newKbDomain" class="wb-select">
            <option value="core">core（通用）</option>
            <option value="aiops">aiops（运维/SOP/案例）</option>
          </select>
          <input v-model="newKbDesc" class="wb-input" placeholder="简短说明（可选）" />
          <button type="submit" class="wb-btn sm primary">创建知识库</button>
        </form>
      </section>

      <section class="wb-stack">
        <div class="wb-card wb-stack">
          <h2 style="margin: 0; font-size: 1rem">双轨文档入库（Markdown / PDF / DOCX）</h2>
          <div class="wb-row">
            <input type="file" accept=".md,.txt,.pdf,.docx" @change="handleFileChange" />
            <select v-model="uploadKnowledgeType" class="wb-select" style="width: auto">
              <option value="sop">SOP 排障手册</option>
              <option value="diagnostic-case">历史诊断案例</option>
              <option value="document">通用技术文档</option>
              <option value="reference">参考资料</option>
            </select>
            <label class="wb-row" style="font-size: 0.85rem">
              <input v-model="uploadAutoIndex" type="checkbox" />
              上传后自动索引
            </label>
            <button
              type="button"
              class="wb-btn primary sm"
              :disabled="!selectedFile || kbStore.uploading"
              @click="handleUpload"
            >
              {{ kbStore.uploading ? "上传中..." : "上传文档" }}
            </button>
          </div>

          <div v-if="kbStore.documents.length === 0" class="wb-muted">当前知识库暂无文档。</div>
          <div v-for="doc in kbStore.documents" :key="doc.id" class="wb-card" style="background: #131c2e">
            <div class="wb-row" style="justify-content: space-between">
              <div>
                <strong>{{ doc.filename }}</strong>
                <div class="wb-muted">
                  {{ doc.format }} · {{ doc.parserTrack }} · {{ doc.knowledgeType }} · v{{ doc.activeIndexVersion }} ·
                  {{ doc.chunkCount }} chunks
                </div>
              </div>
              <div class="wb-row">
                <span
                  class="wb-pill"
                  :class="doc.indexStatus === 'indexed' ? 'ok' : doc.indexStatus === 'failed' ? 'danger' : 'warn'"
                >
                  {{ doc.indexStatus }}
                </span>
                <button type="button" class="wb-btn sm" @click="kbStore.loadChunkPreview(doc.id)">分块预览</button>
                <button type="button" class="wb-btn sm" @click="kbStore.indexDocument(doc.id)">重建索引</button>
                <button type="button" class="wb-btn sm danger" @click="kbStore.deleteDocument(doc.id)">删除</button>
              </div>
            </div>
          </div>

          <div v-if="kbStore.chunkPreview" class="wb-stack">
            <div class="wb-muted">
              分块预览（共 {{ kbStore.chunkPreview.totalChunks }} 块，策略 {{ kbStore.chunkPreview.configuration.strategy }}）
            </div>
            <pre
              v-for="chunk in kbStore.chunkPreview.items"
              :key="chunk.chunkIndex"
              class="wb-pre"
            >#{{ chunk.chunkIndex }} [{{ chunk.headingPath ?? "正文" }}] {{ chunk.excerpt }}</pre>
          </div>
        </div>

        <div class="wb-card wb-stack">
          <h2 style="margin: 0; font-size: 1rem">Hybrid RAG 混合检索调试台（Milvus + FTS5 BM25 + RRF + Rerank）</h2>
          <form class="wb-row" @submit.prevent="handleSearch">
            <input
              v-model="searchQuery"
              class="wb-input"
              style="flex: 1; min-width: 220px"
              placeholder="输入查询语句，验证召回、RRF 融合与重排评分..."
              required
            />
            <select v-model="searchMode" class="wb-select" style="width: auto">
              <option value="hybrid">hybrid 混合</option>
              <option value="lexical">lexical 词法 BM25</option>
              <option value="vector">vector 向量</option>
            </select>
            <label class="wb-row" style="font-size: 0.85rem">
              <input v-model="searchRerank" type="checkbox" />
              Rerank
            </label>
            <button type="submit" class="wb-btn primary sm" :disabled="kbStore.searching">
              {{ kbStore.searching ? "检索中..." : "执行检索" }}
            </button>
          </form>

          <div v-if="kbStore.searchResult" class="wb-stack">
            <div class="wb-row">
              <span class="wb-pill">命中 {{ kbStore.searchResult.hits.length }} 条</span>
              <span v-if="kbStore.searchResult.vectorApplied" class="wb-pill ok">Vector</span>
              <span v-if="kbStore.searchResult.lexicalApplied" class="wb-pill ok">FTS5 BM25</span>
              <span v-if="kbStore.searchResult.rerankApplied" class="wb-pill ok">Rerank</span>
              <span v-if="kbStore.searchResult.degraded" class="wb-pill warn">已自动降级</span>
            </div>
            <div v-if="kbStore.searchResult.warnings.length > 0" class="wb-error-banner">
              {{ kbStore.searchResult.warnings.join("；") }}
            </div>
            <div v-for="hit in kbStore.searchResult.hits" :key="hit.chunkId" class="wb-pre">
              <strong>{{ hit.filename }}</strong> ({{ hit.knowledgeType }}) · score={{ hit.score.toFixed(4) }} ·
              rrf={{ hit.rrfScore.toFixed(4) }} · vecRank={{ hit.vectorRank ?? "-" }} · bm25Rank={{ hit.lexicalRank ?? "-" }}
              {{ "\n" + hit.excerpt }}
            </div>
          </div>
        </div>
      </section>
    </div>
  </div>
</template>
