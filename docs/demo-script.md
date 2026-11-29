# 三分钟面试演示

运行 `docker compose up --build -d --wait`，打开 [诊断工作台](http://127.0.0.1:8080/?run=replay_re2-tt-0009)。

## 00:00–00:35 看排名变化

指向顶部的 **Recorded Replay**。这是开发集 `re2-tt-0009` 的一次真实 DeepSeek 调查，历史运行耗时约 38.5 秒。左侧排名里，BARO 将 `ts-travel-service` 排在第 11 位，Agent 将它升到第 1 位。BARO 原来的首位 `ts-order-other-service` 降到了第 3 位。

## 00:35–01:35 从调查动作打开原始 Span

跳到时间线，找到事件 **#24** 的 `compare_call_edges`，展开调用参数，再打开 `ev_0052`。抽屉展示 `traces.csv`、观测时间窗和父子 Span 明细。关闭抽屉，找到 **#33** 的 `trace_summary`，打开 `ev_0062` 或 `ev_0063`，并展开窗口统计。报告将故障窗口内的延迟变化主要定位到 `ts-travel-service` 内部操作，而其多条下游出边延迟变化较小。

## 01:35–02:20 核查报告与刷新恢复

返回诊断报告，打开 `ts-travel-service` 段落的 `ev_0055`，查看 `logs.csv` 的匹配行。关闭抽屉后刷新，案例、排名和时间线由当前 URL 与持久化运行接口恢复。报告标记 `fault_type=unknown`，因为没有 dashboard Span，且 `traces.csv` 的 `statusCode` 缺失，具体故障机制仍缺证据。

## 02:20–03:00 交代留出实验、评测大盘与运行边界

点击顶部 **评测大盘** Tab（或访问 [评测大盘](http://127.0.0.1:8080/?tab=eval)），直接展示冻结归档：18 案留出集上服务级 AC@1 为 BARO 12 案、单次摘要 17 案、官方参考 Agent 18 案、本项目 17 案，严格引用回查 690/690（100%）；同时展示 Phase 2 人工复核（91/104）、Phase 4 Batch 1 证据质量加固对照（37.0% → 55.6%）以及 Runbook 28+8 四路检索消融（`hybrid_rrf` MRR@5=1.0000）。实时模式使用同样的界面，新增事件由 SSE 推送，刷新后从已持久化的事件接续。 [Phase 2 实验报告](phase2-eval-report.md)

## 可选加时演示（完整模式：Runbook RAG + HITL 审批 + 重启恢复）

若需现场演示应急处置闭环，使用 `docker compose --profile full up --build -d --wait` 启动：

1. 在 `replay_re2-tt-0009` 页面点击 **生成应急处置方案**，展示 `hybrid` 双路检索结果：因本案为 `fault_type=unknown`，系统仅推荐「继续补充测量（`action_type=measure`）」并阻止误执行重启/限流；点开 `rb_*` 与 `ev_*` 抽屉可双向核验依据。
2. 对可审批的明确故障案例执行 `docker compose --profile full restart backend` 后刷新页面，方案版本与哈希（`plan_sha256`）从 PostgreSQL `PostgresSaver` 完整恢复，批准后 Dry-Run 仅认领一次并落入幂等审计台账。

## 录制来源

录制包来自本机历史运行 `run_re2-tt-0009_20261129T044644Z_44113e`。归档使用独立回放 ID `replay_re2-tt-0009`，含 44 个事件、70 个原始证据片段和最终报告的 28 个唯一引用。证据以原定位器在单案只读沙箱中回查，`ev_0070` 保留经查询得到的零匹配结果。 [录制数据](../backend/app/replays/re2-tt-0009.json)
