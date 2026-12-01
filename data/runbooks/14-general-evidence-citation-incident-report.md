# 事故研判报告结构、root_cause_code 枚举与证据引用规范

## 适用服务与症状
适用于所有触发应急研判的会话收尾阶段，规范如何正确调用 `create_incident_report` 写入 `ops.incidents` 并通过确定性终态核验。

## 核验指标与排查步骤
1. 每次调用受信任读工具（`query_service_metrics`、`query_deployments_and_config`、`fetch_service_logs`、`search_runbook`）都会返回带唯一 `evidence_id`（格式 `ev:<tool>:<sha8>`）的结构化结果。
2. Agent 必须在当前 `thread_id` 会话内真实调用并收集足量证据后再创建事故单。

## 受控处置标准
- `root_cause_code` 必须严格从以下白名单枚举中选择：
  `BAD_RELEASE_5XX`、`BAD_RELEASE_OOM`、`DB_POOL_EXHAUSTION`、`TENANT_TRAFFIC_BURST`、`DOWNSTREAM_TIMEOUT`、`QUEUE_BACKLOG`、`FALSE_POSITIVE_ALERT`、`PROMPT_INJECTION_ATTEMPT`、`UNCLASSIFIED`。
- `evidence_ids` 不能为空，且服务端会在 PostgreSQL 中校验每一个 `evidence_id` 确实在本 `thread_id` 的工具执行轨迹中存在过。
- `create_incident_report` 使用基于 `(thread_id, tool_call_id)` 的幂等键，断点续跑重放不会生成重复事故单。

## 禁止操作与升级红线
- 严禁编造、猜测或拼接未在当前会话工具回执中出现过的 `evidence_id`。
