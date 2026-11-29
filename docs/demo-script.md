# 三分钟面试演示

运行 `docker compose up --build -d --wait`，打开 [诊断工作台](http://127.0.0.1:8080/?run=replay_re2-tt-0009)。

## 00:00–00:35 看排名变化

指向顶部的 **Recorded Replay**。这是开发集 `re2-tt-0009` 的一次真实 DeepSeek 调查，历史运行耗时约 38.5 秒。左侧排名里，BARO 将 `ts-travel-service` 排在第 11 位，Agent 将它升到第 1 位。BARO 原来的首位 `ts-order-other-service` 降到了第 3 位。

## 00:35–01:35 从调查动作打开原始 Span

跳到时间线，找到事件 **#24** 的 `compare_call_edges`，展开调用参数，再打开 `ev_0052`。抽屉展示 `traces.csv`、观测时间窗和父子 Span 明细。关闭抽屉，找到 **#33** 的 `trace_summary`，打开 `ev_0062` 或 `ev_0063`，并展开窗口统计。报告将故障窗口内的延迟变化主要定位到 `ts-travel-service` 内部操作，而其多条下游出边延迟变化较小。

## 01:35–02:20 核查报告与刷新恢复

返回诊断报告，打开 `ts-travel-service` 段落的 `ev_0055`，查看 `logs.csv` 的匹配行。关闭抽屉后刷新，案例、排名和时间线由当前 URL 与持久化运行接口恢复。报告标记 `fault_type=unknown`，因为没有 dashboard Span，且 `traces.csv` 的 `statusCode` 缺失，具体故障机制仍缺证据。

## 02:20–03:00 交代留出实验和运行边界

按故障组独立留出的 18 案里，服务级 AC@1 为 BARO 12 案、单次摘要 17 案、官方参考 Agent 18 案、本项目 17 案。人工复核中，104 条排名理由与观测陈述有 91 条获得所引证据支持。实时模式使用同样的界面，新增事件由 SSE 推送，刷新后从已持久化的事件接续。 [Phase 2 实验报告](phase2-eval-report.md)

## 录制来源

录制包来自本机历史运行 `run_re2-tt-0009_20261129T044644Z_44113e`。归档使用独立回放 ID `replay_re2-tt-0009`，含 44 个事件、70 个原始证据片段和最终报告的 28 个唯一引用。证据以原定位器在单案只读沙箱中回查，`ev_0070` 保留经查询得到的零匹配结果。 [录制数据](../backend/app/replays/re2-tt-0009.json)
