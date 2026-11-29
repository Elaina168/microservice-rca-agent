# Phase 4 · Batch 2 端到端处置闭环验收

本批次在 PostgreSQL 16 + pgvector 完整路径下落地「诊断观测 + Runbook 条款双绑定 → 版本锁定 HITL 人工审批 → 崩溃安全幂等 Dry-Run 台账 → 审计回放」闭环，同时保持既有轻量回放与离线单测零数据库依赖。

## 交付清单

1. **Runbook 知识库与固定维度混合检索**
   - 语料与预计算向量：[corpus.json](../backend/app/runbooks/corpus.json)（12 篇 SRE SOP、48 条结构化条款，覆盖 `cpu`/`mem`/`disk`/`socket`/`delay`/`loss`/`unknown` 全 7 类故障）、[build_embeddings.py](../backend/app/runbooks/build_embeddings.py) 与 [embeddings.json](../backend/app/runbooks/embeddings.json)（锁定 `BAAI/bge-small-zh-v1.5` 修订 `7999e1d3359715c523056ef9478215996d62a620`、`vector(512)`，含 48 条条款与 `re2-tt-0009` 固定演示查询的真实 512 维向量）。
   - 混合检索实现：[index.py](../backend/app/rag/index.py) 使用 `jieba` 分词 + PostgreSQL 原生 `tsvector`/`ts_rank_cd`（GIN 索引）与 `pgvector` `<=>` 余弦检索双路并行 + RRF（`k=60`）融合；未配置外部 Embedding 服务的新查询显式回退为 `lexical_fallback`，绝不以伪哈希向量冒充语义检索；数据库元信息与模型/维度不一致时启动阶段强制报错要求重建索引。
2. **LangGraph `PostgresSaver` 审批图与崩溃安全幂等台账**
   - 持久化与台账：[postgres.py](../backend/app/storage/postgres.py) 与 [remediation_graph.py](../backend/app/agent/remediation_graph.py)。
   - 审批门禁：仅当实时完成诊断且同一时间窗内同时命中内存阶跃与 OOM 日志证据时才生成高危候选 `restart`（Dry-Run）方案并经 `interrupt()` 挂起为 `awaiting_approval`；证据不足或未知故障机制（如 `replay_re2-tt-0009`）仅输出只读 `measure` 建议（`informational`），禁止触发高危动作。
   - 版本锁与崩溃语义：审批接口校验 `plan_version` 与 `plan_sha256`（不一致返回 `409`）。审批决定和备注先写入 PostgreSQL 检查点，执行节点再写台账认领。`action_ledger` 通过 `PRIMARY KEY (remediation_id, plan_version)` 与 `UNIQUE(action_fingerprint)` 保证同一获批方案最多认领一次。回归测试延迟检查点写入，并分别在认领后、模拟执行后退出进程。重启后原审批和备注仍可读取，台账进入 `unknown_needs_reconcile`。
3. **前端应急处置与 Runbook 抽屉 + 双路径容器编排与 CI**
   - 前端交互：[remediation.tsx](../frontend/src/remediation.tsx)、[drawer.tsx](../frontend/src/drawer.tsx)、[main.tsx](../frontend/src/main.tsx) 支持双绑定证据与 Runbook 条款抽屉（展示 `lexical_score` / `vector_score` / `rrf_score`）、`retrieval_mode` 徽章、审批/驳回与刷新恢复台账。
   - 双路径编排与 CI：[compose.yaml](../compose.yaml)（默认轻量无库、`--profile full` 启用 `pgvector/pgvector:pg16`）、[entrypoint.sh](../backend/entrypoint.sh) 与 [.github/workflows/ci.yml](../.github/workflows/ci.yml)（拆分 `backend-offline`、`backend-postgres`、`frontend` 三路独立 Job）。

## 实测验收结果

- **真实 PostgreSQL 16 + pgvector 集成测试**（`pytest -m postgres backend/tests -v`，连接真实 `pgvector/pgvector:pg16` 容器，每用例独立数据库）：**`8 passed`**
  - 覆盖：等待审批期间重启服务恢复同一版方案、篡改 `plan_version`/`plan_sha256` 返回 `409`、驳回不写入认领台账、跨双应用实例 6 线程并发审批严格认领与执行 1 次、子进程 `os._exit(81)` 注入 `after_claim` 与 `after_execute` 两类崩溃均安全恢复为 `unknown_needs_reconcile` 且禁止重跑、Dry-Run 失败持久化为 `failed`、模型/维度元信息不匹配拦截、`replay_re2-tt-0009` 返回 `hybrid` + `informational` + 仅 `measure` 条款。
- **全量轻量离线测试**（`pytest -m "not postgres" backend/tests -q`）：**`94 passed`**（零数据库依赖）。
- **前端构建与类型检查**（`cd frontend && npm run typecheck && npm run build`）：**0 错误通过**（527ms）。
- **双模式 Docker Compose 端到端实测**：
  - 轻量模式（`docker compose up --build -d --wait`）：`backend` + `frontend` 均 `Healthy`，`/api/health` 返回 `remediation_enabled: false`，`/api/runs/replay_re2-tt-0009/remediation` 返回 `503`；
  - 完整模式（`docker compose --profile full up -d --wait`）：`postgres` + `backend` + `frontend` 均 `Healthy`，`/api/health` 返回 `remediation_enabled: true`，生成 `replay_re2-tt-0009` 处置方案返回 `retrieval_mode: "hybrid"`、`status: "informational"`、首条条款 `rb_missing_next` 可查全文/向量/RRF 分数；执行 `docker compose --profile full restart backend` 重启后端容器后，原 `plan_sha256` 完整从 PostgreSQL 恢复。
