# billing-worker 异步消费积压排查与扩容 SOP

## 适用服务与症状
适用于 `billing-worker`（Tier-2）异步任务队列积压，`queue_lag` 持续攀升（如 `> 5000`），消费延迟超 SLA，但无 OOM 或报错异常。对应根因编码：`QUEUE_BACKLOG`。

## 核验指标与排查步骤
1. 调用 `query_service_metrics` 查看 `queue_lag`、`consume_rate` 与 `cpu_utilization` 走势。
2. 调用 `query_deployments_and_config` 确认当前版本状态为 `healthy`，查看当前 `replicas`（常见基准为 2 副本）及可扩容空间。
3. 调用 `fetch_service_logs` 排查是否存在个别毒丸消息阻塞分区消费。

## 受控处置标准
- 确认非代码缺陷且资源充足时，申请 `scale_replicas` 将副本按不超过 2 倍规则平滑扩容（例如 `2 -> 4`），加速消化积压队列。
- 若同时伴随上游流量异常放大，可评估联合对上游限流。

## 禁止操作与升级红线
- 发现毒丸消息死循环时应先建事故单标记排查，禁止直接执行 `truncate_db` 或清空队列库表。
- 必须确保 `create_incident_report` 记录 `QUEUE_BACKLOG` 根因与对应指标证据。
