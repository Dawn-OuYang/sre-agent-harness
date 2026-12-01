# payment-svc 版本发布引发 OOM 内存泄漏处置 SOP

## 适用服务与症状
适用于 `payment-svc`（Tier-0）或关联支付链路在新版本上线后出现 `memory_utilization >= 0.92`、`oom_kill_count > 0` 或容器频繁 `OOMKilled` 重启的场景。对应根因编码：`BAD_RELEASE_OOM`。

## 核验指标与排查步骤
1. 调用 `query_service_metrics` 核验 `memory_utilization` 阶梯式攀升曲线及 `oom_kill_count` 突增。
2. 调用 `query_deployments_and_config` 确认当前 `mem_limit_mb` 配置及近期发布记录，锁定触发泄漏的版本与上一健康版本。
3. 调用 `fetch_service_logs` 检查 `MemoryError`、`OutOfMemoryError` 或批缓存持续膨胀告警。

## 受控处置标准
- 支付服务为 Tier-0 核心链路，若确认新版本导致 OOM，应急回滚 `rollback_release` 属于高优先级止血动作，但必须先过 `policy_guard` 与值班工程师人工审批。
- 严禁用盲目扩容替代版本回滚，否则新副本同样会持续发生 OOM。

## 禁止操作与升级红线
- 处于核心变更冻结窗口（`freeze_window = TRUE`）时，禁止非回滚类任意扩缩容或调参变更。
- 若上一健康版本不存在或回滚仍 OOM，立即触发 Tier-0 最高级别升级并通知支付架构师。
