import { describe, expect, it } from "vitest";

import {
  AIOPS_SEVERITY_LEVELS,
  ALERT_SOURCE_TYPES,
  BACKGROUND_JOB_STATUSES,
  CHAT_MEMORY_MODES,
  CHUNKING_STRATEGIES,
  DOCUMENT_FORMATS,
  ERROR_CATALOG,
  ERROR_CODES,
  FEEDBACK_TARGET_TYPES,
  MCP_TRANSPORTS,
  RETRIEVAL_MODES,
  WORKFLOW_RUN_STATUSES,
  isSseEnvelope,
  type ActiveAlertsResponse,
  type AiopsStructuredReport,
  type ApiSuccessResponse,
  type AuthTokenResponse,
  type BackgroundJobSummary,
  type ChatSessionSummary,
  type DocumentSummary,
  type McpConnectionSummary,
  type PaginatedResult,
  type RetrievalSearchResponse,
  type UserFeedbackItem,
  type WorkflowRunDetail
} from "../src/index";

describe("@workbench/api-contracts Stage 1", () => {
  it("keeps error catalog aligned with ERROR_CODES", () => {
    expect(Object.keys(ERROR_CATALOG).sort()).toEqual([...ERROR_CODES].sort());
    for (const code of ERROR_CODES) {
      expect(ERROR_CATALOG[code].code).toBe(code);
      expect(ERROR_CATALOG[code].httpStatus).toBeGreaterThanOrEqual(400);
    }
  });

  it("validates strict SSE envelope guards", () => {
    expect(
      isSseEnvelope({
        id: "evt_1",
        sequence: 1,
        type: "job.status",
        timestamp: "2026-01-01T00:00:00Z",
        data: { status: "running" }
      })
    ).toBe(true);

    expect(
      isSseEnvelope({
        id: "evt_2",
        sequence: 2,
        type: "unknown.event",
        timestamp: "2026-01-01T00:00:00Z",
        data: {}
      })
    ).toBe(false);
  });

  it("supports typed paginated and auth envelopes", () => {
    const response: ApiSuccessResponse<PaginatedResult<BackgroundJobSummary>> = {
      ok: true,
      data: {
        items: [],
        total: 0,
        limit: 20,
        offset: 0,
        hasMore: false
      },
      meta: {
        requestId: "req_123",
        timestamp: "2026-01-01T00:00:00Z"
      }
    };
    const token: AuthTokenResponse = {
      accessToken: "tok_sample",
      tokenType: "Bearer",
      expiresAt: "2026-01-08T00:00:00Z",
      user: {
        id: "usr_1",
        email: "dev@example.com",
        displayName: "Dev",
        createdAt: "2026-01-01T00:00:00Z"
      }
    };
    expect(response.ok).toBe(true);
    expect(token.tokenType).toBe("Bearer");
    expect(BACKGROUND_JOB_STATUSES).toContain("cancelled");
  });

  it("supports Stage 2 knowledge document and hybrid retrieval contracts", () => {
    const doc: DocumentSummary = {
      id: "doc_1",
      knowledgeBaseId: "kb_1",
      ownerUserId: "usr_1",
      filename: "resume.pdf",
      format: "pdf",
      mimeType: "application/pdf",
      sizeBytes: 2048,
      contentHash: "sha256:abc",
      parserTrack: "rich_layout",
      parserName: "pymupdf_layout",
      pageCount: 2,
      characterCount: 1800,
      chunkCount: 3,
      status: "ready",
      indexStatus: "indexed",
      activeIndexVersion: 1,
      knowledgeType: "resume",
      chunking: {
        strategy: "heading-aware",
        maxCharacters: 1000,
        overlapCharacters: 150
      },
      indexedAt: "2026-01-02T00:00:00Z",
      lastError: null,
      createdAt: "2026-01-02T00:00:00Z",
      updatedAt: "2026-01-02T00:00:00Z"
    };
    const search: RetrievalSearchResponse = {
      query: "FastAPI Milvus",
      mode: "hybrid",
      totalCandidates: 1,
      vectorApplied: true,
      lexicalApplied: true,
      rerankApplied: false,
      degraded: true,
      rerankSkippedReason: "provider_error",
      warnings: ["Rerank degraded to RRF ranking"],
      hits: [
        {
          chunkId: "doc_1_v1_c0000",
          documentId: doc.id,
          knowledgeBaseId: doc.knowledgeBaseId,
          filename: doc.filename,
          knowledgeType: "resume",
          chunkIndex: 0,
          headingPath: "Experience",
          pageNumber: 1,
          content: "Built FastAPI + Milvus hybrid RAG",
          excerpt: "Built FastAPI + Milvus hybrid RAG",
          score: 0.032,
          vectorRank: 1,
          vectorScore: 0.91,
          lexicalRank: 1,
          lexicalScore: 3.4,
          rrfScore: 0.032,
          rerankRank: null,
          rerankScore: null,
          metadata: {}
        }
      ],
      citations: [
        {
          citationId: "[1]",
          chunkId: "doc_1_v1_c0000",
          documentId: doc.id,
          knowledgeBaseId: doc.knowledgeBaseId,
          filename: doc.filename,
          knowledgeType: "resume",
          headingPath: "Experience",
          pageNumber: 1,
          excerpt: "Built FastAPI + Milvus hybrid RAG",
          score: 0.032
        }
      ]
    };
    expect(DOCUMENT_FORMATS).toContain("docx");
    expect(CHUNKING_STRATEGIES).toContain("heading-aware");
    expect(RETRIEVAL_MODES).toEqual(["hybrid", "lexical", "vector"]);
    expect(search.hits[0]?.documentId).toBe("doc_1");
  });

  it("supports Stage 3 chat, MCP, feedback, and chat SSE contracts", () => {
    const session: ChatSessionSummary = {
      id: "chat_1",
      title: "STAR 简历优化",
      domainId: "core",
      memoryMode: "auto_70",
      contextWindowTokens: 64000,
      estimatedContextTokens: 1200,
      summarizedUntilSeq: 0,
      systemPromptId: null,
      skillIds: ["skl_1"],
      createdAt: "2026-01-03T00:00:00Z",
      updatedAt: "2026-01-03T00:00:00Z"
    };
    const conn: McpConnectionSummary = {
      id: "mcp_1",
      name: "GitHub MCP",
      transport: "sse",
      url: "https://mcp.example.com/sse",
      headerKeys: ["Authorization"],
      enabled: true,
      timeoutSeconds: 15,
      retries: 1,
      lastCheckOk: true,
      lastCheckError: null,
      lastCheckAt: "2026-01-03T00:00:00Z",
      discoveredTools: [],
      createdAt: "2026-01-03T00:00:00Z",
      updatedAt: "2026-01-03T00:00:00Z"
    };
    const fb: UserFeedbackItem = {
      id: "fbk_1",
      targetType: "citation",
      targetId: "cit_1",
      rating: "up",
      issueType: null,
      comment: null,
      correction: null,
      createdAt: "2026-01-03T00:00:00Z",
      updatedAt: "2026-01-03T00:00:00Z"
    };
    expect(CHAT_MEMORY_MODES).toContain("auto_70");
    expect(MCP_TRANSPORTS).toContain("streamable_http");
    expect(FEEDBACK_TARGET_TYPES).toContain("report");
    expect(session.id).toBe("chat_1");
    expect(conn.headerKeys).toEqual(["Authorization"]);
    expect(fb.rating).toBe("up");
    expect(
      isSseEnvelope({
        id: "cev_1",
        sequence: 1,
        type: "reasoning.delta",
        timestamp: "2026-01-03T00:00:00Z",
        data: { delta: "思考中" }
      })
    ).toBe(true);
  });

  it("supports Stage 4 generic workflows, AIOps diagnostics, and workflow SSE contracts", () => {
    const alerts: ActiveAlertsResponse = {
      alerts: [
        {
          fingerprint: "fp_1",
          sourceId: "prom-main",
          sourceType: "prometheus-v1",
          name: "HighErrorRate",
          severity: "critical",
          status: "firing",
          service: "checkout-api",
          summary: "5xx error rate above 5%",
          labels: { alertname: "HighErrorRate", service: "checkout-api" },
          annotations: { summary: "5xx error rate above 5%" },
          startsAt: "2026-01-04T00:00:00Z",
          generatorUrl: "http://prom.internal/graph"
        }
      ],
      warnings: []
    };
    const structured: AiopsStructuredReport = {
      rootCause: "Redis connection pool exhaustion under burst traffic",
      remediation: ["Increase pool max_connections", "Enable circuit breaker"],
      severity: "critical",
      confidence: 0.9,
      summary: "Confirmed via SOP and CLS error logs",
      evidenceIds: ["ev_1", "ev_2"]
    };
    const detail: WorkflowRunDetail = {
      run: {
        id: "wfr_1",
        ownerUserId: "usr_1",
        domainId: "aiops",
        workflowType: "aiops.diagnosis",
        threadId: "thr_wfr_1",
        jobId: "job_1",
        status: "succeeded",
        title: "[checkout-api] HighErrorRate",
        input: { serviceName: "checkout-api" },
        plan: [],
        interruptPayload: null,
        output: { report: structured },
        errorMessage: null,
        createdAt: "2026-01-04T00:00:00Z",
        updatedAt: "2026-01-04T00:00:10Z",
        startedAt: "2026-01-04T00:00:01Z",
        finishedAt: "2026-01-04T00:00:10Z"
      },
      steps: [],
      evidence: [],
      report: {
        id: "rpt_1",
        runId: "wfr_1",
        title: "诊断报告",
        markdownContent: "# Report",
        structured: structured as unknown as Readonly<Record<string, unknown>>,
        savedDocumentId: null,
        createdAt: "2026-01-04T00:00:10Z",
        updatedAt: "2026-01-04T00:00:10Z"
      }
    };
    expect(WORKFLOW_RUN_STATUSES).toContain("waiting_input");
    expect(ALERT_SOURCE_TYPES).toEqual(["prometheus-v1", "alertmanager-v2"]);
    expect(AIOPS_SEVERITY_LEVELS).toContain("critical");
    expect(alerts.alerts[0]?.service).toBe("checkout-api");
    expect(detail.report?.id).toBe("rpt_1");
    for (const evtType of [
      "workflow.plan",
      "workflow.step",
      "workflow.evidence",
      "workflow.interrupt",
      "workflow.report"
    ]) {
      expect(
        isSseEnvelope({
          id: `evt_${evtType}`,
          sequence: 1,
          type: evtType,
          timestamp: "2026-01-04T00:00:05Z",
          data: { runId: "wfr_1" }
        })
      ).toBe(true);
    }
  });
});
