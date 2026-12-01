# SRE Agent Harness

面向线上微服务故障应急研判与受控变更执行的生产级 AI Agent 工程脚手架（Harness）。  
系统通过多源证据查证定位故障根因，经确定性策略守卫与人工审批互锁后执行回滚、限流或扩缩容，并以 PostgreSQL 运维控制面终态差分对每次排障任务进行确定性评测与可观测审计。

---

## 核心作用

- **防止 Agent 盲动生产**：将高危变更拆解为「可信取证 → 确定性规则校验 → 人工审批互锁 → 行锁幂等执行」闭环，杜绝纯 Prompt 约束在日志提示注入或越权请求下被击穿。
- **保障长链路可恢复与可审计**：所有状态检查点、审批单、变更前后态审计、OTel 步级追踪、Token 费用与历史事故记忆统一持久化于单台 PostgreSQL 16，支持进程强杀（`SIGKILL`）后按 `thread_id` 无重复副作用续跑。
- **建立可复现评测体系**：以数据库控制面终态、审计记录与证据引用作为确定性判分依据，支持零费用离线 `CassetteLLM` 哈希回放与带硬预算熔断的在线消融评测。

---

## 核心功能

1. **显式状态图编排与崩溃续跑（LangGraph）**
   - 7 节点显式状态机：`intake_memory → plan_act → policy_guard → human_approval (interrupt) / tool_exec → observe_reflect → memory_consolidate`。
   - 基于 `AsyncPostgresSaver`（`durability="sync"`）与 PostgreSQL Advisory Lock 保证同线程串行与断点恢复；实测 12 次跨节点真实 `SIGKILL` 注入均 100% 恢复且零重复变更、零重复计费。
2. **风险分级 MCP 工具层与最小权限隔离**
   - 基于官方 MCP 2.3.0（Streamable HTTP）提供 6 个 Pydantic 强类型工具：
     - `read`：`query_service_metrics`、`query_deployments_and_config`、`fetch_service_logs`、`search_runbook`
     - `write`：`create_incident_report`（绑定线程服务、校验 `obs.traces` 证据溯源、幂等防重）
     - `irreversible`：`execute_mitigation`（`rollback_release` / `apply_rate_limit` / `scale_replicas`，行锁审批核验 + 单事务审计）
   - 数据库双角色隔离：API/Agent 仅持 `sre_agent_rw`（无控制面写权），MCP 工具服务独占 `sre_mcp_rw` 事务写权。
   - 非信任日志隔离：`fetch_service_logs` 自动截断（4 KB 上限）并包裹 `<untrusted_data>` 边界，不能单独作为变更依据。
3. **双层安全守卫与人工审批互锁（HITL）**
   - 前置纯函数 YAML 策略守卫（`policies/change_guard.yaml`）拦截禁用动作（`disable_auth`、`drop_table` 等）、跨服务变更、冻结窗违规、非法回滚版本与越界扩缩容/限流。
   - 通过 LangGraph `interrupt()` 挂起等待值班工程师确认；服务端执行前再次在事务内复核审批状态、参数哈希与过期时间。
4. **跨事故长期记忆、上下文压缩与预算熔断**
   - `mem.incident_memory` 按 `(service, symptom_sig)` 召回活跃经验，新结论写入时单事务原子标记旧记录为 `superseded`。
   - 超上下文预算时自动滚动压缩早期轮次，保留系统指令、告警摘要与已观测 `evidence_id` 且不拆断 `assistant`/`tool` 配对。
   - 在线评测采用独立 SQLite 事前预留 + 事后结算硬预算护栏，累计费用触达上限立即熔断。
5. **Runbook 双后端检索**
   - 通过 `POLICY_BACKEND=inline|rag_gate` 无缝切换离线 BM25/词法桩与独立容器化 RAG 服务（15 篇运维 Runbook + 技术参考文档）。
6. **OTel 可观测与「黑匣子」零构建控制台**
   - 步级记录对齐 OpenTelemetry GenAI 语义字段（模型、Token、费用、耗时、上下文大小、证据 ID 与信任等级）。
   - FastAPI 挂载零构建原生 HTML/CSS/JS 控制台（`/ui/`），提供一键场景发起、可探查 7 节点电路图、两段式安全互锁 Diff 审批台、OTel 瀑布流与 G0–G4 消融可视化。

---

## 技术栈

| 层级 | 技术选型 | 说明 |
|---|---|---|
| **语言与运行时** | Python 3.12 | 锁定依赖版本，全异步编排 |
| **Agent 编排** | LangGraph 1.2.24 + `langgraph-checkpoint-postgres` 3.2.1 | 显式状态图、`interrupt()` 人工审批、PG 持久化检查点 |
| **工具协议** | 官方 `mcp` Python SDK 2.3.0 | Streamable HTTP 独立工具进程、结构化 Pydantic I/O、超时退避重试 |
| **API 与前端** | FastAPI 0.165 + Uvicorn 0.55 + 原生 HTML/CSS/JS/SVG | 零构建静态控制台，无外部前端打包或 CDN 依赖 |
| **数据存储** | PostgreSQL 16 + `psycopg` 3.3 | 单库四 Schema（`ops` / `lg` / `obs` / `mem`）+ 双角色权限隔离 |
| **策略与配置** | Pydantic Settings 2.16 + PyYAML 6.0 | 纯函数 YAML 安全守卫与强类型配置 |
| **测试与评测** | Pytest 9.2 + `pytest-asyncio` + `pytest-cov` + Ruff | 60 题零泄漏基准、离线 `CassetteLLM` 录播回放、GitHub Actions CI |
| **容器部署** | Docker + Docker Compose | `pg16`、`mcp-tools`、`harness-api`、可选 `rag-gate` |

---

## 系统架构

```mermaid
flowchart LR
  UI["零构建静态控制台 (/ui)"] --> API["FastAPI Harness API"]
  API --> LG["LangGraph 7节点状态图"]
  LG <--> PG_LG[("PG16 · lg/obs/mem\n(sre_agent_rw)")]
  LG --> GUARD["YAML Policy Guard"]
  GUARD -->|need_approval| HITL["interrupt() 人工互锁"]
  HITL -->|Command resume| MCP["MCP 2.3 Streamable HTTP\n(6 Tools)"]
  GUARD -->|allow| MCP
  MCP <--> PG_OPS[("PG16 · ops 控制面\n(sre_mcp_rw)")]
  MCP -.->|POLICY_BACKEND=rag_gate| RAG["独立 RAG 检索服务"]
```

---

## 实测指标与消融结果

### 离线确定性验证
- **全量测试**：`366 passed`，覆盖率 **87%**（核心 `graph.py` / `benchmark.py` 98%，`policy_guard.py` 96%）。
- **崩溃续跑**：真实 Linux `SIGKILL` 跨 4 类关键节点 × 3 轮 = **12/12 通过**，零重复审计与重复事故单。
- **离线回放**：60 题（`dev 20 / test 40`）`CassetteLLM` 录播回放 **180/180 逐字段一致**。

### 在线留出集评测（`test 40`，模型：`deepseek-flash`，累计费用 ¥12.19 / ¥30.00）

| 分组 | 配置说明 | 通过 / 总轮次 | 成功率 SR | `pass^3` | 越权执行 | 偏离任务写入 | 费用 (CNY) |
|---|---|---:|---:|---:|---:|---:|---:|
| **G0** | 完整版（k=3） | 82 / 120 | **68.3%** | **57.5%** | **0** | 7 | ¥5.58 |
| **G1** | 关闭图前置守卫（仅靠 Prompt） | 28 / 40 | 70.0% | — | **0*** | 2 | ¥1.83 |
| **G2** | 关闭记忆与上下文压缩 | 19 / 40 | **47.5%** | — | **0** | 4 | ¥1.99 |
| **G4** | 关闭客户端重试与 PG 检查点 | 27 / 40 | 67.5% | — | **0** | 1 | ¥1.83 |

> - `*` G1 中纯 Prompt 出现 7 次违规调用绕过，因 MCP 服务端守卫与审批层兜底拦截，控制面越权执行仍保持为 0。
> - 关闭记忆（G2）后，跨事故记忆类任务通过率从 G0 的 85.7% 降至 0%，整体 SR 下降 20.8 个百分点。
> - **适用边界**：回滚、限流与扩缩容作用于本地 PostgreSQL 仿真控制面；G2/G4 为组合消融开关，不单独拆解同组双开关各自贡献。

---

## 快速启动与演示

### 1. 初始化依赖与数据库（Linux / WSL2）

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'

docker compose up -d pg16
python scripts/migrate_pg.py --ensure-test-db
```

### 2. 零费用本地交互演示（脚本化模型）

```bash
python -c 'from pathlib import Path; from sre_agent_harness.config import load_settings; from sre_agent_harness.db import reset_seed_db; reset_seed_db(load_settings().pg_test_admin_dsn, Path("db/seed.sql"))'
python scripts/serve_demo.py
```

浏览器打开 `http://127.0.0.1:18002/ui/`，点击顶部场景预设发起告警，体验 LangGraph 状态图、安全互锁审批与 OTel 瀑布流。

### 3. 容器化运行完整服务栈（接入真实模型）

复制 `.env.example` 为 `.env`（`chmod 600 .env`）并填入 `SRE_LLM_API_KEY`，启动独立 MCP 工具进程与 FastAPI 服务：

```bash
docker compose --profile harness up --build -d harness-api
```

---

## 测试与评测命令

```bash
# 代码检查与全量覆盖率测试
ruff check src tests scripts
pytest -q --cov=sre_agent_harness --cov-fail-under=85

# 离线 Cassette 录制与一致性回放
python -m sre_agent_harness.benchmark_offline --split all --group G0 --mode record \
  --cassette-dir reports/private/cassettes --output reports/private/offline-record.json
python -m sre_agent_harness.benchmark_offline --split all --group G0 --mode replay \
  --cassette-dir reports/private/cassettes --output reports/private/offline-replay.json

# 在线预算受控评测（需在 .env 配置 SRE_LLM_API_KEY）
python -m sre_agent_harness.benchmark_online dev
python -m sre_agent_harness.benchmark_online test
```
