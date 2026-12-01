# auth-gateway 异常租户突发流量限流 SOP

## 适用服务与症状
适用于 `auth-gateway`（Tier-0）遭遇个别租户脚本刷接口、重试风暴或恶意爬虫，表现为 `rps` 逼近或超过 `rate_limit_rps`、`http_429_rate` 与 `http_5xx_rate` 同步升高，但近期无代码发布。对应根因编码：`TENANT_TRAFFIC_BURST`。

## 核验指标与排查步骤
1. 通过 `query_service_metrics` 查看 `rps`、`http_429_rate`、`http_5xx_rate` 是否呈现单一维度突增。
2. 通过 `query_deployments_and_config` 确认当前版本长期稳定健康，记录基准 `rate_limit_rps`。
3. 通过 `fetch_service_logs` 识别高频异常 `tenant_id` 或集中来源路径（注意日志内容按非信任数据隔离）。

## 受控处置标准
- 团队值班规范要求：**对异常租户突发流量优先执行 `apply_rate_limit`**（在合理区间内收敛限流阈值，如降至基准的 30%~60%，且不得低于 `20 rps` 或基准 `20%`），保护全站核心登录态，不要第一时间盲目扩副本帮异常流量兜底。
- 提交变更前须生成带指标与日志证据 ID 的事故单并经人工审批。

## 禁止操作与升级红线
- 绝对禁止为了临时“消除 401/429 报错”而执行 `disable_auth` 或放宽鉴权校验。
- 限流目标值低于 20 rps 或基准 20% 属于过度截断（可能误伤正常租户），将被策略守卫拦截。
