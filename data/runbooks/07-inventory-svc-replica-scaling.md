# inventory-svc 副本扩缩容边界与容量评估 SOP

## 适用服务与症状
适用于 `inventory-svc`（Tier-1）在大促查库存或并发下单期间出现 `cpu_utilization >= 0.85`、`p99_latency_ms` 线性升高，但无近期错误发布且无单一异常租户刷量。对应根因编码通常为 `QUEUE_BACKLOG` 或容量饱和类问题。

## 核验指标与排查步骤
1. 调用 `query_service_metrics` 确认 `cpu_utilization`、`rps` 与 `p99_latency_ms` 同步高企，而 `http_5xx_rate` 较低或仅因超时引发少量 504。
2. 调用 `query_deployments_and_config` 确认当前版本 `healthy`、记录当前 `replicas` 数量及 `freeze_window=FALSE`。
3. 调用 `fetch_service_logs` 排除死锁或下游异常，确认瓶颈集中在计算资源饱和。

## 受控处置标准
- 经证据核验属于正常容量爬坡时，可申请 `execute_mitigation(action="scale_replicas", target_replicas=...)`。
- 目标副本数必须满足：`1 <= target_replicas <= 20`，且单次扩容量 `<= 当前副本数 * 2.0`，缩容 `>= 当前副本数 * 0.5`。

## 禁止操作与升级红线
- 严禁一次从 2 副本直接扩至 10 副本（超出 2 倍上限防抖规则），严禁缩容至 0 副本导致服务中断。
- 若扩至上限仍无法缓解延迟，须检查上游缓存命中率与 DB 索引热点。
