# ResumeAI × AI Workbench 线上观测与 AIOps 联调指南

本目录提供将 **AI Workbench（AIOps 智能诊断平台）** 直接接入 **ResumeAI（生产级 Java/Spring Boot 3 业务系统）** 的完整配置与 SOP 知识包。两个项目保持独立仓库与独立技术栈，通过 **Prometheus 指标告警 + 排障 SOP 知识库 + 历史案例回流** 实现真实生产闭环联动。

## 联动拓扑

```text
ResumeAI (Java 17 / Spring Boot 3 / MySQL / Redis / RabbitMQ / Qdrant / Ollama)
  ├── /actuator/prometheus  (resumeai_ai_*, resumeai_rag_*, resumeai_rabbit_dlq_*, resumeai_sse_*)
  └── Prometheus v3 (+ prometheus-alerts.yml 规则) ──▶ GET /api/v1/alerts
                                                              │
                                                              ▼
AI Workbench (Python / FastAPI / LangGraph AsyncSqliteSaver / Hybrid RAG / MCP / Vue 3)
  ├── HttpAlertProvider 并发拉取 ResumeAI 活跃告警
  ├── Hybrid RAG 检索 integrations/resumeai/sops/*.md（Milvus + FTS5 BM25 + RRF + Rerank）
  ├── 可选 MCP 接入真实日志工具（零 MCP 亦可基于告警与 SOP 独立运行）
  ├── LangGraph Plan-Execute-Replan 自动诊断 + SSE 实时流式推送
  └── 一键沉淀为 diagnostic-case 知识库案例，后续类似故障自动命中历史根因
```

## 1. 在 ResumeAI 中挂载告警规则（可选上云配置）

将本目录的 [prometheus-alerts.yml](./prometheus-alerts.yml) 挂载到 ResumeAI 的 Prometheus 容器：

1. 在 ResumeAI 的 `deploy/prometheus.yml` 增加：
   ```yaml
   rule_files:
     - /etc/prometheus/prometheus-alerts.yml
   ```
2. 在 ResumeAI 的 `compose.prod.yml` 的 `prometheus.volumes` 增加只读挂载：
   ```yaml
   - ./deploy/prometheus-alerts.yml:/etc/prometheus/prometheus-alerts.yml:ro
   ```

## 2. 在 AI Workbench 中启用 AIOps 并对接 Prometheus

在 `config/user.project.json` 中配置：

```json
{
  "domains": {
    "aiops": {
      "enabled": true,
      "alertTimeoutSeconds": 5.0,
      "alertSources": [
        {
          "id": "resumeai-prod-prometheus",
          "type": "prometheus-v1",
          "alertsApi": "http://<resumeai-prometheus-host>:9090/api/v1/alerts"
        }
      ]
    }
  }
}
```

## 3. 一键运行本地真实多进程 HTTP 端到端联调验收

无需修改 ResumeAI 线上环境，直接运行本地真实进程间联调脚本（启动真实本地 Prometheus v1 HTTP 服务 + 真实 `uvicorn` FastAPI 进程，走完注册 → 上传 4 份 ResumeAI SOP 并自动索引 → 拉取活跃告警 → 发起 Plan-Execute-Replan 诊断 → 实时消费 SSE → 校验 SOP 证据与根因报告 → 沉淀 `diagnostic-case` 并二次检索命中）：

```bash
cd apps/backend
uv run --frozen python ../../integrations/resumeai/verify_live_integration.py
```
