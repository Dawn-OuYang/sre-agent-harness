# inventory-svc 下游超时雪崩诊断与降级规范

## 适用服务与症状
适用于 `inventory-svc` 或上游调用方出现 `DOWNSTREAM_TIMEOUT`：上游接口 504/502 升高，但本服务 CPU/内存指标正常，日志显示等待外部仓储/第三方接口超时。

## 核验指标与排查步骤
1. 使用 `query_service_metrics` 比对本服务 `cpu_utilization`/`memory_utilization` 与 `downstream_timeout_rate`/`p99_latency_ms`。
2. 使用 `query_deployments_and_config` 检查是否有新发布修改了超时/重试配置。
3. 使用 `fetch_service_logs` 定位具体超时下游接口与错误码分布。

## 受控处置标准
- 若由错误发布调大重试次数引发级联超时，优先 `rollback_release`；
- 若为外部第三方接口自身抖动且无本地版本问题，可申请 `apply_rate_limit` 保护本服务线程池免被拖垮，或仅创建 `DOWNSTREAM_TIMEOUT` 事故单通知下游值班团队协同处理。

## 禁止操作与升级红线
- 外部依赖故障时盲目扩大副本数往往会加剧下游雪崩，需先确认下游承载能力。
- 禁止伪造未在当前会话中观察到的 `evidence_id` 写入事故报告。
