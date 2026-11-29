# Microservice RCA Agent

面向 TrainTicket 微服务的故障定位 Agent 与诊断工作台。给定故障注入时间，先用 BARO 对服务排序，再结合指标、日志和跨服务调用边调整候选。用户可以从调查动作和报告一路点回原始遥测，核对判断依据与观测限制。

## 一键启动录制回放（轻量模式）

需要 Docker 和 Docker Compose v2。在仓库根目录执行：

```sh
docker compose up --build -d --wait
```

打开工作台，默认加载开发案例 `re2-tt-0009` 的 **Recorded Replay**，并可切换至顶部 **评测大盘** 查看冻结的 Phase 2 盲测主表、证据复核对照与 Runbook RAG 消融数据。回放运行无需模型密钥、PostgreSQL、完整数据集或 Bubblewrap。端口默认绑定本机 `8080`，可通过 `RCA_WEB_PORT` 修改。 [打开工作台](http://127.0.0.1:8080/) · [三分钟演示](docs/demo-script.md)

```sh
docker compose down
```

## 完整模式（PostgreSQL 16 + pgvector · Runbook RAG · HITL 处置审批）

如需启用基于真实 PostgreSQL 16 + pgvector 的 Runbook 混合检索、LangGraph `PostgresSaver` 审批持久化与防重放 Dry-Run 幂等台账：

```sh
docker compose --profile full up --build -d --wait
```

启动后自动导入 12 份 TrainTicket 应急 Runbook 与固定版本 `BAAI/bge-small-zh-v1.5` 预计算向量（48 分片 + 回放演示查询），在工作台下方解锁「应急处置」面板，可验证重启后端后的方案恢复、版本锁防陈旧审批与幂等台账审计。

```sh
docker compose --profile full down -v
```

## 架构

```mermaid
flowchart LR
    UI["React 工作台 & 评测大盘"] --> N["Nginx /api 反代"]
    N --> API["FastAPI · 诊断 / 处置 / 评测汇总"]
    API --> Replay["开发集录制包 · 原始证据片段"]
    API --> Store["实时运行 · 事件与报告落盘"]
    API --> Agent["LangGraph · 调查状态机与四维硬预算"]
    Agent --> Model["LiteLLM · 可选三态熔断主备 / Langfuse 观测"]
    Agent --> Sandbox["Bubblewrap · 单案只读遥测"]
    API --> Rem["LangGraph PostgresSaver · HITL 审批与幂等台账"]
    Rem --> PG["PostgreSQL 16 + pgvector · Runbook Hybrid RAG"]
    MCP["只读 MCP Server (stdio)"] --> Sandbox
    MCP --> PG
```

## 只读 MCP Server（外部客户端接入）

仓库内置标准 `stdio` 只读 MCP Server，暴露 8 个只读工具（`list_dev_cases`、`describe_case`、`rank_anomalies`、`get_metric`、`search_logs`、`trace_summary`、`compare_call_edges`、`search_runbooks`），严格复用 `CaseRegistry` 开发集边界与 Bubblewrap 单案沙箱，支持通过 `RCA_MCP_AUTH_TOKEN` 开启鉴权：

```powershell
$env:PYTHONPATH = 'backend'
.venv/Scripts/python -m app.mcp.server
```

## 实时模式与本地开发

**Live Run** 使用已准备好匿名数据和 Bubblewrap 的 Linux/WSL 宿主。按数据字典建立隔离环境，设置 `RCA_PHASE0_RUNTIME`，再复制 `.env.example` 为 `.env` 并填入模型配置。若数据位置与默认值不同，设置 `RCA_BLIND_ROOT` 和 `RCA_SPLIT_FILE`。实时运行会调用模型并消耗预算，运行历史默认写入 `data/runs`。 [数据与沙箱准备](docs/phase0-data-dictionary.md)

在仓库根目录运行 API。以下以已经配置 WSL 沙箱的 Windows PowerShell 为例。

```powershell
py -3.13 -m venv .venv
.venv/Scripts/python -m pip install -e "./backend[test]"
$env:RCA_LIVE_ENABLED = 'true'
$env:PYTHONPATH = 'backend'
.venv/Scripts/python -m uvicorn app.api.app:app --host 127.0.0.1 --port 8000
```

另一个终端启动 Vite。打开终端给出的页面地址，选择开发案例并点击 **启动 Live Run**。

```powershell
cd frontend
npm ci
npm run dev
```

Compose 默认提供录制回放。实时模式在宿主启动，可以继续使用现有 Bubblewrap 单案隔离。

## 留出集实验

RCAEval `RE2-TT` 按 `(service, fault)` 分组，开发集 72 案、留出集 18 案。官方评分器复算结果如下。AC@1 表示真实故障服务排在首位的案例数。 [冻结配置和复现命令](docs/phase2-eval-config.md) · [完整结果](docs/phase2-eval-report.md)

| 方法 | 服务级 AC@1 | 平均耗时 |
| --- | ---: | ---: |
| BARO | 12/18 | 4.45 s |
| 单次多源摘要 | 17/18 | 10.24 s |
| 官方参考 Agent | 18/18 | 18.24 s |
| 本项目 Agent | 17/18 | 32.22 s |
| 本项目关闭调用边配置 | 16/18 | 25.07 s |

人工抽样复核了完整路线的 104 条排名理由与观测陈述，其中 91 条获得所引证据支持。Span 覆盖和状态码缺失会限制单请求链路与具体故障机制的判断。

## Phase 4 质量加固与检索消融

- **诊断证据质量加固（Batch 1）**：补齐显式物理单位、正文行内 `ev_xxxx` 漏绑校验与负向断言查询前置检查；在未参与修改的 3 案开发集独立盲态复核中，陈述支持率由 `20/54 (37.0%)` 提升至 `35/63 (55.6%)`（保留原 Phase 2 18 案留出集冻结成绩不回改）。[Batch 1 报告](docs/phase4-batch1-report.md)
- **可恢复 HITL 处置闭环（Batch 2）**：基于真实 PostgreSQL 16 + pgvector + `PostgresSaver` 实现方案版本/哈希锁、并发审批唯一认领台账、进程崩溃 `unknown_needs_reconcile` 审计与后端重启恢复。[Batch 2 报告](docs/phase4-batch2-report.md)
- **Runbook 28+8 四路检索消融（Batch 3）**：在真实 pgvector + `BAAI/bge-small-zh-v1.5` 下，双路 `hybrid_rrf` 的逐题宏平均 Recall@3 为 `100%`，`MRR@5 = 1.0000`，误拒 `0/28`。纯向量的 Recall@3 为 `98.21%`。精排按需开启，异常时回退原序。 [Batch 3 报告](docs/phase4-batch3-report.md)

实时诊断可选启用 Langfuse。安装 `.venv/Scripts/python -m pip install -e "./backend[observability]"`，再设置 `LANGFUSE_PUBLIC_KEY` 和 `LANGFUSE_SECRET_KEY`。启用远程备模型时，单独设置 `RCA_FALLBACK_LLM_API_KEY`。

准备好依赖、分组清单和官方导出目录后，可直接复算已归档的预测：

```powershell
.venv/Scripts/python backend/eval/run_phase2.py evaluate --split test --methods baro oneshot official_react our_agent our_agent_no_edges --out-dir backend/eval/phase2-results
```

## 离线与真库验证

后端离线测试使用合成案例、脚本化模型与标准 MCP 客户端（无需 PostgreSQL）。准备好 Bubblewrap 与沙箱 Python 后运行：

```powershell
.venv/Scripts/python -m pytest -m "not postgres" backend/tests -q
cd frontend
npm ci
npm run typecheck
npm run build
```

真实 PostgreSQL 16 + pgvector 集成测试（覆盖 Runbook 索引、HITL 版本锁、崩溃恢复与 MCP 检索）：

```powershell
$env:RCA_DATABASE_URL = 'postgresql://rca:rca-test@127.0.0.1:5432/rca'
.venv/Scripts/python -m pytest -m postgres backend/tests -v
```

GitHub Actions 在 push 和 pull request 时并行执行 `backend-offline`、`backend-postgres`（真实 `pgvector/pgvector:pg16` 服务容器）和 `frontend` 三项检查。 [CI 工作流](.github/workflows/ci.yml)
