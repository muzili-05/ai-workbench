# SOP-04: ResumeAI AI 忠实度（幻觉声明）升高与模拟面试 SSE 失败排查手册

## 适用告警
- `ResumeAiHallucinationClaimsSpike` (`resumeai_ai_output_unsupported_claims_total`)
- `ResumeAiSseFailureSpike` (`resumeai_sse_requests_total{status!="success"}`)

## 根因排查清单
1. **忠实度告警（`unsupported_claims`）**：检查 `kind=number|technology` 分布，核查是否因 PDF 解析文本缺失、PII 脱敏边界过宽误删指标数字，或模型版本更新导致脱离原文编造量化数据。
2. **SSE 模拟面试失败**：检查 `career-service` 独立 SSE 线程池活跃线程数与拒绝数；核查 Nginx `proxy_buffering off` 与 `proxy_read_timeout` 是否小于 55 秒 AI 生成超时。
3. **提示注入干扰**：关联查看 `resumeai_ai_input_injection_suspected_total`，排除恶意简历/JD 文本诱导模型输出异常格式。

## 标准处置与恢复步骤
1. 针对 `unsupported_claims` 激增，抽样最近 `X-Request-ID` 对应脱敏摘要日志，核对输入解析文本完整性与 Prompt 约束。
2. 针对 SSE 断流或失败，检查 Nginx 网关日志与独立 SSE 线程池配置，确保客户端断开能及时释放上游生成任务。
3. 若确认上游模型输出不稳定，临时收紧温度参数或启用规则校对兜底并持续观测忠实度指标回落。
