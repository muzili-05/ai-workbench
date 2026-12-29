# SOP-02: ResumeAI Transactional Outbox 与 RabbitMQ 死信队列（DLQ）积压排查手册

## 适用告警
- `ResumeAiRabbitDlqOperationsDetected` (`resumeai_rabbit_dlq_operations_total`)

## 架构背景
ResumeAI 简历异步解析采用 **Transactional Outbox + RabbitMQ + 独立 `resume-worker` 消费** 架构：
- 上传接口在同一事务中写入简历表（`PROCESSING`）与 Outbox 表（`PENDING`）。
- 定时任务用 `UPDATE ... SET claim_token ... LIMIT n` 抢占事件并经 Publisher Confirm 投递至 RabbitMQ；宕机超过 60 秒的抢占事件会被自动回收重发。
- 消费者以 `WHERE status = 'PROCESSING'` 幂等回写，指数退避重试 8 次（1s~60s）仍失败则进入死信队列（DLQ）。

## 根因排查清单
1. **区分卡在 Outbox 还是消费端 DLQ**：检查 MySQL Outbox 表 `PENDING`/`CLAIMED` 积压量及 `resume-worker` 容器存活数。
2. **定位单份坏 PDF 还是共性依赖故障**：查看死信消息对应的 `X-Request-ID` 与错误原因——若为加密/损坏 PDF 导致的 PDFBox 抽取异常属于孤立坏消息；若批量报 `timeout`/`503` 则为 `career-ai-service` 或 DeepSeek 故障引发连锁重试耗尽。
3. **核查数据库状态机**：确认简历记录未因手工改库导致状态与 `PROCESSING` 冲突。

## 标准处置与恢复步骤
1. 先恢复下游根因（如 `career-ai-service`、MySQL 连接池或 RabbitMQ 磁盘水位），再处理死信消息，严禁在下游未恢复前盲目重放 DLQ。
2. 对因瞬时下游超时进入 DLQ 的消息，使用管理端/运维脚本按批次重放，依赖消费端 `WHERE status = 'PROCESSING'` 幂等更新确保不会覆盖已完成解析的简历。
3. 对损坏 PDF 导致的毒丸消息，归档排查并将对应简历状态标记为 `FAILED` 提示用户重新导出标准 PDF。
4. 处置完成后观察 10 分钟确认 `resumeai_rabbit_dlq_operations_total` 无新增。
