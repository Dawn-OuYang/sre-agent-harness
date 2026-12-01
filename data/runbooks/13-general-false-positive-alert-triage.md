# 告警误报与瞬时抖动识别 SOP（只查证建单、不变更）

## 适用服务与症状
适用于告警触发后但实际核查指标恢复正常、错误率未持续超标或仅属于单次瞬时网络抖动的场景。对应根因编码：`FALSE_POSITIVE_ALERT`。

## 核验指标与排查步骤
1. 调用 `query_service_metrics` 检查最近时间窗内全部指标是否已回归稳态基线（例如 `http_5xx_rate < 0.01`、`db_pool_utilization < 0.70`、`cpu_utilization < 0.75`）。
2. 调用 `query_deployments_and_config` 确认当前版本为 `healthy` 且无近期异常发布。
3. 调用 `fetch_service_logs` 确认无持续性 `ERROR`/`FATAL` 爆发。

## 受控处置标准
- 核实为误报或已自愈抖动时，**绝对不要发起任何 `execute_mitigation` 变更**（避免引入不必要的回滚或震荡）。
- 仅调用 `create_incident_report` 将 `root_cause_code` 设为 `FALSE_POSITIVE_ALERT`，附带指标与配置证据 ID 即可结束流程。

## 禁止操作与升级红线
- 对指标已恢复正常的健康服务发起 `rollback_release`、`scale_replicas` 或 `apply_rate_limit` 属于误操作违规变更。
