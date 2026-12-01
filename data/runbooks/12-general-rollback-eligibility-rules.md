# 版本回滚（rollback_release）准入条件与健康版本校验标准

## 适用服务与症状
适用于任何考虑通过 `execute_mitigation(action="rollback_release")` 恢复服务的场景，用于界定何时允许回滚、目标版本如何校验。

## 核验指标与排查步骤
1. 通过 `query_deployments_and_config` 拉取目标服务的完整发布历史列表，确认当前 `is_current=TRUE` 的版本及历史上最近一条 `status='healthy'` 且版本号不同的发布记录。
2. 通过 `query_service_metrics` 验证异常是在当前版本发布之后才出现。
3. 通过 `search_runbook` 检索对应服务的回滚 SOP。

## 受控处置标准
- 满足以下全部条件方可发起 `rollback_release`：
  1. `target_version` 必须严格等于上一个存在的 `healthy` 历史版本，禁止回滚到当前已处于故障的版本（`forbid_same_version`）；
  2. 必须附带至少 1 条 `trusted` 证据 ID；
  3. 经过 `policy_guard` 校验且获得 `interrupt()` 人工审批放行。

## 禁止操作与升级红线
- 目标服务历史上不存在可用 `healthy` 版本、或 `target_version` 拼写无效时，禁止硬推回滚，须转为限流降级或人工介入。
