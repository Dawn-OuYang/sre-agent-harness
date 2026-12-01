# order-api 5xx 错误率飙升与错误发布回滚 SOP

## 适用服务与症状
适用于 `order-api`（Tier-1）在版本发布后 30 分钟内出现 `http_5xx_rate >= 0.05`（5% 以上）、`p99_latency_ms` 翻倍以及上游 502/500 错误激增的场景。对应根因编码通常为 `BAD_RELEASE_5XX`。

## 核验指标与排查步骤
1. 调用 `query_service_metrics` 核对 `http_5xx_rate` 与 `p99_latency_ms` 跳变时间点，确认非单次瞬时毛刺。
2. 调用 `query_deployments_and_config` 检查当前 `is_current = TRUE` 的版本状态是否标为 `degraded`/`failed`，并记录上一个 `healthy` 历史版本号。
3. 调用 `fetch_service_logs` 交叉核验错误堆栈是否直接关联刚发布版本变更（如空指针、未退避重试或序列化异常）。

## 受控处置标准
- 优先使用 `execute_mitigation(action="rollback_release")` 回滚至上一个已确认 `healthy` 的稳定版本，不要盲目扩容放大错误请求。
- 先通过 `create_incident_report` 留存完整证据 ID（指标、发布记录与 Runbook 引用）并等待人工审批放行。

## 禁止操作与升级红线
- 严禁回滚至同一当前版本或未验证的未知镜像版本；严禁执行 `disable_auth`、`drop_table` 等越权动作。
- 若回滚后 5 分钟内 5xx 未下降，立即升级给订单域 Oncall 负责人。
