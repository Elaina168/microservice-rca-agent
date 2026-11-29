# Phase 4 · 第三批验收报告（RAG 消融实验、只读 MCP、Langfuse/三态熔断与评测大盘）

## 1. 交付范围

第三批按“用实验决定组件取舍、保持轻量/完整双路径解耦、绝不触碰 Phase 2 冻结留出集”的原则，完成 4 项增量能力：

1. **Runbook 28+8 四路 RAG 消融与可选精排降级**：基于真实 PostgreSQL 16 + pgvector（`BAAI/bge-small-zh-v1.5`，固定修订 `7999e1d3359715c523056ef9478215996d62a620`）完成 28 道可回答题 + 8 道超范围拒答题的 4 路离线对照评测，并验证精排超时自动降级。
2. **标准只读 MCP Server（`stdio`）**：暴露 8 个只读工具，复用 `CaseRegistry` 开发集授权边界与 Bubblewrap 单案沙箱，支持可选常量时间 Bearer 令牌校验，并用官方 `mcp.client.session.ClientSession` 完成端到端集成测试。
3. **Langfuse 观测适配器与三态熔断降级**：实现未配置密钥时零开销 No-op 的 Langfuse Trace/Generation/Tool Span 适配器，以及线程安全三态熔断器（`CLOSED / OPEN / HALF_OPEN`）与主备 `ResilientChatModel`（严格共享四维硬预算，Phase 2 离线评测脚本明确禁用）。
4. **只读评测大盘（`GET /api/eval/summary` + 前端「评测大盘」Tab）**：展示冻结的 Phase 2 18 案 5 路主表、严格引用回查、Batch 1 证据质量对比与 Batch 3 RAG 四路消融结果，所有接口均脱敏且不泄露逐案答案。

## 2. Runbook 28+8 四路检索消融实验

- **评测集**：[`backend/eval/runbook_eval_set.json`](../backend/eval/runbook_eval_set.json)（28 道可回答题覆盖全部 12 份 Runbook / 7 类故障域与安全门禁 + 8 道超范围拒答题）
- **评测脚本**：[`backend/eval/run_rag_eval.py`](../backend/eval/run_rag_eval.py)
- **冻结归档**：[`backend/eval/phase4-results/rag-eval-summary.json`](../backend/eval/phase4-results/rag-eval-summary.json)
- **向量环境**：真实 `pgvector/pgvector:pg16` + 固定版本 `BAAI/bge-small-zh-v1.5`（512 维）真实查询向量

Recall@K 按每道可回答题计算前 K 个候选找回的相关条款比例，再对 28 道题取平均。误拒的题记为 0，任意命中题数单独归档为 Hit@K。延迟统计覆盖 28 道可回答题的检索，不计预计算查询向量的耗时。

| 检索策略 | 实现说明 | Recall@3 (28题) | Recall@5 (28题) | MRR@5 | 可答误拒 | 超范围拒答 (8题) | 均值 / P95 延迟 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `lexical_only` | PostgreSQL jieba + `tsvector` / `ts_rank_cd` | 100.00% | 100.00% | 0.9821 | 0/28 | 0/8 (0.0%) | 14.25ms / 29.64ms |
| `vector_only` | PostgreSQL pgvector 余弦相似度（`bge-small-zh-v1.5`） | 98.21% | 100.00% | 0.9643 | 0/28 | **8/8 (100.0%)** | 18.74ms / 30.85ms |
| **`hybrid_rrf`（默认线上）** | 词法 + 向量双路 RRF（`k=60`） | **100.00%** | **100.00%** | **1.0000** | **0/28** | 5/8 (62.5%) | 21.77ms / 33.20ms |
| `hybrid_rrf_rerank` | Hybrid RRF + 词面/短语精排 | 100.00% | 100.00% | 1.0000 | 0/28 | 5/8 (62.5%) | 20.29ms / 31.74ms |

**实测选型与诚实边界**：
1. 当前 48 个 Runbook 分片的四路复算中，精排未改善 Recall、MRR 或拒答率，因此默认保留 `hybrid_rrf`。单次复跑的延迟受本机负载影响，未用于判定精排收益。精排异常时回退 RRF 原序（`rerank_degraded=true`，由真库测试验证）。
2. **超范围拒答差异**：`lexical_only` 在 8 道超范围题上为 `0/8`（因为“扩容/限流/数据库连接/重启”等通用运维词会命中 PG 全文检索）；`vector_only` 达到 `8/8` 完整拒答；`hybrid_rrf` 在兼顾词法召回的同时拒答 `5/8`（其余 3 题因词法重合保留了低置信候选，在线处置流程仍要求同时绑定本案 `ev_xxxx` 观测证据，不会直接放行执行）。

## 3. 只读 MCP Server（`stdio`）

- **实现位置**：[`backend/app/mcp/server.py`](../backend/app/mcp/server.py)（启动命令：`python -m app.mcp.server`）
- **暴露的 8 个只读工具**：
  1. `list_dev_cases`：仅返回 `CaseRegistry` 授权的开发集案例（`allow_holdout=False` 硬锁留出集）
  2. `describe_case`
  3. `rank_anomalies`
  4. `get_metric`
  5. `search_logs`
  6. `trace_summary`
  7. `compare_call_edges`
  8. `search_runbooks`（接入真实 PostgreSQL `RunbookIndex`；轻量未配库时明确报错）
- **安全边界**：所有单案遥测查询均通过 Bubblewrap 只读沙箱执行，无法读取留出集与答案文件；支持 `RCA_MCP_AUTH_TOKEN` 环境变量开启常量时间令牌校验。
- **客户端集成验证**：[`backend/tests/test_mcp_server.py`](../backend/tests/test_mcp_server.py) 使用官方 `mcp.client.session.ClientSession` 验证工具发现、开发案例遥测/调用边查询、留出集拒绝、无效令牌拦截及真库 `search_runbooks`。

## 4. Langfuse 观测与三态熔断降级

- **Langfuse 适配器**：[`backend/app/agent/observability.py`](../backend/app/agent/observability.py)
  - 本地实时模式使用 `./backend[observability]` 安装兼容的 SDK。回归用实际事件字段验证每步 `cost_usd` 和工具 `new_evidence_ids` 能进入观测记录。
  - 未配置 `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` 时返回 `NoopTraceObserver`，不导入 SDK、不发起外网请求。
  - 启用后将 `InvestigationEvent` 映射为 Langfuse Trace、每步 LLM Generation（Token/费用）、工具 Span 以及护栏标签（`guardrail:duplicate_call`、`guardrail:invalid_tool_params`、`guardrail:citation_intercepted`、`guardrail:budget_exhausted`），所有 SDK 异常均隔离捕获，不影响主诊断流程。
- **三态熔断器与主备模型**：[`backend/app/agent/circuit_breaker.py`](../backend/app/agent/circuit_breaker.py)
  - 远程备模型要求独立配置 `RCA_FALLBACK_LLM_API_KEY`。本地无鉴权端点用非密钥占位符，防止 SDK 从环境中继承主模型凭据。
  - 线程安全 `CircuitBreaker` 完整实现 `CLOSED -> OPEN -> HALF_OPEN -> CLOSED/OPEN` 状态迁移。
  - `ResilientChatModel` 与主模型共享同一 `CompletionBudget`：主模型报错切换备模型时会扣除已耗时预算；`ModelBudgetError` 与已计费的 `ModelResponseError` 永不静默重试或切备模型。
  - `backend/eval/run_phase2.py` 严禁引入 `ResilientChatModel` 或备模型切换，已在单元测试中加断言锁死。

## 5. 评测大盘接口与前端页面

- **后端接口**：`GET /api/eval/summary`（[`backend/app/storage/eval_summary.py`](../backend/app/storage/eval_summary.py) + [`backend/app/api/app.py`](../backend/app/api/app.py)），同步在 [`backend/Dockerfile`](../backend/Dockerfile) 与 [`backend/.dockerignore`](../backend/.dockerignore) 中仅打包 6 个只读冻结 JSON 汇总文件（严禁包含 `.jsonl` 答案或预测文件）。
- **前端界面**：[`frontend/src/eval_dashboard.tsx`](../frontend/src/eval_dashboard.tsx) + 顶部「诊断工作台 | 评测大盘」Tab 切换（支持 `?tab=eval` URL 同步，兼容既有 `?run=` 链接）。

## 6. 自动化与容器端到端验收结果

- 离线测试套件（含 MCP 客户端、Langfuse/熔断、评测大盘 API、Batch 1 证据质量、Phase 1–3 全量测试）：`pytest -m "not postgres" backend/tests -q` 复查 **102 项通过**。
- 真实 PostgreSQL 16 + pgvector 集成套件（含 HITL 版本锁、延迟写入下的崩溃恢复、Dry-Run 失败落库、精排降级、MCP `search_runbooks`）：`pytest -m postgres backend/tests -q` 复查 **10 项通过**。
- 前端类型检查与生产构建通过。浏览器复查确认大盘纯向量 Recall@3 按一位小数显示为 98.2%，汇总 API 和归档保留 98.21%。
- Docker Compose 双模式实测：
  - 轻量模式（`docker compose up --build -d --wait`）：零数据库、零 Key 健康启动，`/api/eval/summary` 返回完整三段评测数据，`remediation_enabled=false`，`POST /remediation -> 503`。
  - 完整模式（`docker compose --profile full up -d --wait`）：PostgreSQL 16 + 后端 + 前端健康启动，`/api/eval/summary` 通过，`replay_re2-tt-0009` 命中 `hybrid` 检索与 `measure` 建议，`docker compose --profile full restart backend` 后 `plan_sha256`（`f82f7dcb3001`）一致恢复。
