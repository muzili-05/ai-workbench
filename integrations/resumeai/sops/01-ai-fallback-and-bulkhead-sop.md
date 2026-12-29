# SOP-01: ResumeAI AI 服务降级、Resilience4j 熔断与并发满载（503 AI_SERVICE_BUSY）排查手册

## 适用告警
- `ResumeAiClientBulkheadBusy` (`resumeai_ai_client_calls_total{result=~"busy|timeout|failed"}`)
- `ResumeAiClientConcurrencyNearLimit` (`resumeai_ai_client_inflight >= 14`)
- `ResumeAiFallbackRateSpike` (`resumeai_ai_fallbacks_total`)
- `ResumeAiServiceDown` (`up{job=~"resumeai-.*"} == 0`)

## 根因排查清单
1. **核查并发舱壁上限**：`career-service` 调用 `career-ai-service` 的并发上限默认为 16，超过会直接返回 `503 AI_SERVICE_BUSY`（拒绝排队）。检查 `resumeai_ai_client_inflight` 是否长时间贴近 16。
2. **定位上游模型耗时**：对比 `resumeai_ai_model_latency_seconds` 与 `resumeai_ai_client_latency_seconds`。若上游 DeepSeek 响应超过 55 秒超时阈值，会拖慢在途连接并触发 Resilience4j 熔断。
3. **检查降级原因标签**：查看 `resumeai_ai_fallbacks_total` 的 `reason` 标签（`timeout`、`circuit_open`、`json_parse_error`），判断是上游不可用还是结构化 JSON 格式漂移。
4. **核查共享内部鉴权令牌与容器健康**：确认 `career-ai-service:8081/actuator/health` 正常，且 `/internal/v1` 共享令牌未在配置变更中失配。

## 标准处置与恢复步骤
1. 立即查看 `career-ai-service` 容器状态与最近错误日志（按 `X-Request-ID` 串查全链路）。
2. 若确认 DeepSeek 上游抖动导致熔断打开，保留确定性规则降级保底，避免盲目放大超时时间拖垮线程池。
3. 若为突发流量触发 `AI_SERVICE_BUSY`，结合 Redis 限流阈值与并发评估扩容 `career-ai-service` 或引导客户端退避重试。
4. 恢复后确认 `resumeai_ai_client_inflight < 8` 且 `resumeai_ai_fallbacks_total` 增速归零。
