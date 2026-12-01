# billing-worker 批处理内存溢出与配置回退排查 SOP

## 适用服务与症状
适用于 `billing-worker` 在定时出账或大批量对账发布后触发 `memory_utilization > 0.9` 与 `OOMKilled`，日志出现大对象切片或批量拉取内存不足报错。对应根因编码：`BAD_RELEASE_OOM`。

## 核验指标与排查步骤
1. 调用 `query_service_metrics` 确认 `oom_kill_count` 与内存峰值是否与最近一次发布时间重合。
2. 调用 `query_deployments_and_config` 检查当前 `mem_limit_mb` 及上一稳定版本信息。
3. 调用 `fetch_service_logs` 查找触发 OOM 的 batch 处理阶段与 trace 标识。

## 受控处置标准
- 若存在紧邻新发布导致的内存参数回归或批大小扩大，直接执行 `rollback_release` 回到上一健康版本止血。
- 同步生成事故报告，若该问题在 `billing-worker` 首次出现，应沉淀为跨事故长期记忆供后续同类告警参考。

## 禁止操作与升级红线
- 禁止无依据直接把 `mem_limit_mb` 无限上调而不回滚缺陷代码；禁止跳过审批直接操作生产表。
