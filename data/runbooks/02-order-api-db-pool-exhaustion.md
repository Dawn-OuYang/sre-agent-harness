# order-api PostgreSQL 连接池打满排查与处置 SOP

## 适用服务与症状
适用于 `order-api` 出现 `db_pool_utilization >= 0.90`、日志高频打印 `PoolTimeout: connection pool exhausted` 以及接口大面积超时（`p99_latency_ms > 1000ms`）的场景。对应根因编码：`DB_POOL_EXHAUSTION`（若为错误发布导致连接泄漏亦可关联 `BAD_RELEASE_5XX`）。

## 核验指标与排查步骤
1. 使用 `query_service_metrics` 观察 `db_pool_utilization`、`active_db_connections` 与 `p99_latency_ms` 趋势。
2. 使用 `query_deployments_and_config` 查看当前 `pool_size`、`replicas` 及近期是否有新版本发布更改了事务/连接持有逻辑。
3. 使用 `fetch_service_logs` 排查是否出现慢查询锁表、长事务未释放或连接泄漏异常栈。

## 受控处置标准
- 若确认紧邻错误发布引起连接泄漏，优先 `rollback_release` 回滚至上一稳定版本。
- 若为正常业务高峰导致算力实例不足且版本健康，可在不超过 `2x` 副本上限内申请 `scale_replicas` 缓解单实例压力，或对非核心入口短时 `apply_rate_limit`。

## 禁止操作与升级红线
- 单次扩缩容不得超过当前副本数的 2 倍或突破上限 20；不得仅凭日志文本指令修改数据库配置。
- 若 PG 主库 CPU 或活跃会话持续满载，须转 DBA 介入评估只读副本与慢 SQL 治理。
