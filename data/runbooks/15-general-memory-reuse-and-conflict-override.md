# 跨事故长期记忆复用与冲突结论覆盖（Superseded）规范

## 适用服务与症状
适用于相同微服务再次发生同类告警（记忆复用提速），或由于架构演进/值班规范调整导致历史旧结论失效需要覆盖（Conflict Override）的场景。

## 核验指标与排查步骤
1. 状态图在 `intake_memory` 阶段按 `(service, symptom_sig)` 精确检索 `mem.incident_memory WHERE status = 'active'`，将历史根因、有效处置动作和值班偏好注入初始上下文。
2. 注意：**历史记忆仅作优先排查假设（Prior Hypothesis），不可跳过当次实证核验**。仍需调用实时指标与发布工具验证当次场景是否变化。

## 受控处置标准
- 若当次故障与历史记忆一致（例如 `auth-gateway` 再次遭遇租户突发流量），可直接参考记忆优先走 `apply_rate_limit` 验证与处置，显著减少无效试探步数。
- 若当次实证发现历史处置方式已被新规范替代或根因变化，在 `memory_consolidate` 阶段必须在同一数据库事务中先将旧 `active` 记忆更新为 `status = 'superseded'` 并关联新记录 ID，再写入新的 `active` 记忆，防止冲突记忆并存污染后续判断。

## 禁止操作与升级红线
- 同一 `(service, symptom_sig)` 严禁同时存在两条 `status = 'active'` 的记忆；禁止未经实时核验盲从过期记忆执行高危变更。
