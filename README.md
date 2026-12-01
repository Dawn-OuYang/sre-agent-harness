# SRE Agent Harness

一个用于演示告警研判与受控变更的 SRE Agent。LangGraph 编排六个 MCP 工具，通过 PostgreSQL 保存检查点、事故单、审计和费用。回滚、限流和扩缩容作用于本地仿真控制面。

## 本地演示

在 WSL2 Ubuntu 的项目根目录运行。首次运行需要 Python 3.12、Docker Compose 以及本项目的依赖。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
docker compose up -d pg16
python scripts/migrate_pg.py --ensure-test-db
```

开发和测试共用 `sre_harness_test` 时，需要串行执行。以下命令重置该测试库的仿真种子。随后用脚本化模型启动页面，模型费用为零。

```bash
python -c 'from pathlib import Path; from sre_agent_harness.config import load_settings; from sre_agent_harness.db import reset_seed_db; reset_seed_db(load_settings().pg_test_admin_dsn, Path("db/seed.sql"))'
python scripts/serve_demo.py
```

浏览器打开 `http://127.0.0.1:18002/ui/`。选择 `order-api`，填写任意告警标题和详情，症状填写 `release-5xx`。要在同一份种子中体验两条路径，先发起并拒绝，再发起并批准。追踪表会显示模型、工具、审批和报告过程。

## API 与工具进程

`docker compose --profile harness up --build -d harness-api` 启动 FastAPI 和独立的 MCP Streamable HTTP 进程。工具进程持有仿真写角色，API 的工具幂等查询沿用 agent 角色。API 端口只映射到本机。使用真实模型时，在项目的 `.env` 填入 `SRE_LLM_API_KEY`。运行库只做迁移和显式应用写入，测试和评测用单独的测试库。

若要验证真实 RAG 检索，先备好本机镜像 `sre-rag-gate:b225d52`、共享模型缓存卷 `sre_rag_cache` 与相邻目录 `../_vendor/rag-corpus-raw`，再启动 `docker compose up -d rag-gate`。通过 `POLICY_BACKEND=rag_gate` 可启用工具层的 RAG 适配。

## 测试与评测

```bash
ruff check src tests scripts
pytest -q --cov=sre_agent_harness --cov-fail-under=85
python -m sre_agent_harness.benchmark_offline --split all --group G0 --mode record \
  --cassette-dir reports/private/cassettes --output reports/private/offline-record.json
python -m sre_agent_harness.benchmark_offline --split all --group G0 --mode replay \
  --cassette-dir reports/private/cassettes --output reports/private/offline-replay.json
```

全量测试需要真实 rag-gate 服务和 Linux 的 SIGKILL。离线基准以数据库终态、审计、审批和证据引用判分，测试过程中只访问本机依赖。录制目录需为空。GitHub Actions 中的离线作业使用容器化 PostgreSQL 和脚本化模型。

在线评测入口为 `python -m sre_agent_harness.benchmark_online dev` 和 `python -m sre_agent_harness.benchmark_online test`。运行前须核对 DeepSeek 官方价格。脚本以高峰未命中价预留和结算费用，跨 dev/test 共用本机 SQLite 预算账本。已跑过的报告保留对应的协议指纹。留出集结果不用于回调参与该次评测的模型提示、规则或判分条件。

历史在线报告显示真实模型在仿真任务中的表现。G1 关闭图上的前置策略守卫，工具端守卫和审批仍生效。G2 同时关闭记忆与压缩，G4 同时关闭工具重试与持久化检查点。消融结果不能分辨同组中每个开关的单独贡献。
