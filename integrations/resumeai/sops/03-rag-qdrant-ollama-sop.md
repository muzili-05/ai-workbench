# SOP-03: ResumeAI 岗位知识库 RAG（Qdrant + Ollama bge-m3）异常排查手册

## 适用告警
- `ResumeAiRagLatencyOrErrorHigh` (`resumeai_rag_searches_total`, `resumeai_rag_latency_seconds`)

## 架构背景
ResumeAI 岗位知识库使用 Markdown 标题层级切块（1200 字/150 重叠），经 **Ollama `bge-m3`（1024 维）** 向量化后存入 **Qdrant**；线上检索按 JD 分段批量向量化并轮流合并，检索超时阈值 **5 秒**。

## 根因排查清单
1. **检查 Ollama `bge-m3` 推理耗时**：CPU/内存受限时批量向量化分段 JD 极易突破 5 秒检索超时；检查宿主机 CPU 负载与 `ollama` 容器内存是否发生 OOM/Swap。
2. **检查 Qdrant 集合与磁盘空间**：确认 `qdrant` 容器健康、集合维度严格为 `1024` 且未发生磁盘满导致查询拒绝。
3. **核查 Python 检索旁路服务（若启用 `ai-service-py`）**：确认内部接口头校验与请求超时配置与 Java 版一致。

## 标准处置与恢复步骤
1. 优先确认 `ollama` 与 `qdrant` 容器处于健康状态且无 OOM 重启记录。
2. 若因超长 JD 切分出过多段落导致批量 embedding 超时，排查上游输入长度限制或临时重启卡死推理进程并预热 `bge-m3`。
3. 确认 RAG 检索降级开关正常工作（检索失败时岗位分析可平滑降级，不阻断主流程）。
4. 验证 `resumeai_rag_latency_seconds` P95 恢复至 1.5s 以内且 `result="success"` 占比恢复至 99%+。
