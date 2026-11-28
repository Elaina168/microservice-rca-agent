# Phase 0 · RE2-TT 五案验收

**路线 B。Phase 1 收窄到服务和调用边级别分析。** 上游把 `ts-ui-dashboard_latency` 定为 Train Ticket 的入口 SLI。五案的 Trace 都没有来自 `ts-ui-dashboard` 的 Span。可重建的树从认证、行程、食品等后端服务开始，能说明这些已观测调用中的等待关系。另有一案只有 9.74% 的可见 trace 满足单根及父链接检查。现有证据支持按时间窗和调用边对比异常，无法把特定 dashboard 慢请求追到后端。本批也没有出现 BARO 把 dashboard 排第一的例子。 [上游 SLI 配置](https://github.com/phamquiluan/RCAEval/blob/3c3e25f3f50a511beb777117b63ead4acb8fdf5a/RCAEval/benchmark/sli.py)

## 分组与盲查顺序

- 全量 90 案、30 个 `(service, fault)` 组。每组 3 案。按故障类型在组级别分层，以 `re2-tt-phase0-v1:<service>:<fault>` 的 SHA-256 排组，每类 5 组取 1 组入测试。开发集 72 案、24 组，留出集 18 案、6 组。每种故障按案为 12/3。两集合并覆盖导出清单，交叉案例数和交叉组数均为 0。 [分组清单](../backend/eval/phase0-split.json)
- 评测侧每种故障先在开发集中取最小匿名 ID，再从代表中按 ID 取前五个。盲查输入只有 `0001`、`0002`、`0003`、`0009`、`0011` 的完整匿名任务与遥测。全量导出后重算分组和选案，结果相同。抽查阶段与最终导出的五案共 45 个文件逐个 SHA-256 相同。 [预选清单](../backend/eval/phase0-blind-selection.json)
- 先将五案手工判断、候选排名与证据写入独立 Markdown，再生成 BARO 排名和揭晓答案。盲查稿落盘的 UTC 时间为 2026-11-28 12:23:21，SHA-256 为 `d8a66e2ca8aab2fe2e2384687dacb0872635bf4caeb9ace3d7fd9106a3c2782c`。 [盲查原始记录](phase0-blind-notes.md)

## 调用链覆盖

“父链接命中”以 `parentSpanID` 非空的 Span 为分母，在同一 `traceID` 内匹配父 Span。“单根且父链接可解析”要求只有一个空父候选且所有非空父链接都有匹配。这个结构检查仍可能遗漏采集侧从未记录的子 Span。

| 案例 | Span 总数 | 空父 Span | 父链接命中 | 匹配边中子区间完全落在父区间内 | 单根且父链接可解析 / 可见 trace |
| --- | ---: | ---: | ---: | ---: | ---: |
| 0001 | 1,088,958 | 6,503 | 1,082,422 / 1,082,455 | 1,056,619 / 1,082,422 | 6,503 / 6,507 |
| 0002 | 125,549 | 6,643 | 118,906 / 118,906 | 114,156 / 118,906 | 6,643 / 6,643 |
| 0003 | 824,619 | 6,248 | 818,348 / 818,371 | 799,227 / 818,348 | 6,248 / 6,250 |
| 0009 | 877,130 | 7,345 | 869,754 / 869,785 | 844,713 / 869,754 | 7,345 / 7,346 |
| 0011 | 325,410 | 2,432 | 124,485 / 322,978 | 121,238 / 124,485 | 606 / 6,219 |

五案的 `statusCode`、日志结构化 `level`、`req_path`、`error` 全空。附加 Trace 错误序列只有零值和空值，故障类型揭晓来自官方答案。 [数据字典](phase0-data-dictionary.md)

## 揭晓与官方 BARO 核对

BARO 用官方参考脚本执行，两侧各 600 行指标。排名经官方服务归并与去重。以下根因位次为完整服务排名中的位置。

| 案例 | 注入答案 | 手工第一，根因位次 | BARO 第一指标，根因位次 |
| --- | --- | --- | --- |
| 0001 | `ts-auth-service` · `mem` | `ts-auth-service`，1 | `ts-auth-service_mem`，1 |
| 0002 | `ts-route-service` · `cpu` | `ts-route-service`，1 | `ts-route-service_cpu`，1 |
| 0003 | `ts-travel-service` · `delay` | `ts-seat-service`，2 | `ts-train-service_latency`，9 |
| 0009 | `ts-travel-service` · `loss` | `ts-travel-service`，1 | `ts-order-other-service_latency`，11 |
| 0011 | `ts-route-service` · `disk` | `ts-route-service`，1 | `ts-route-service_diskio`，1 |

- **0001** · 登录和仓储时延同步变差，认证服务内存 P95 跳升。两种方法都把认证放在首位。认证 Trace 里有一次 2,105.82 ms 的登录，但两个可见直接子 Span 各约 2 ms。数据库操作在认证服务下采集，无法单凭 Trace 将剩余时段归于数据库或确认内存机制。
- **0002** · 管理员行程表象最慢，实际样本能从行程请求连接到路由。路由接口 P95 由 3.87 升至 58.19 ms，同服务 CPU 指标显著上升，手工和 BARO 都首选路由。状态字段依然缺失。
- **0003** · 行程余票操作 P95 从 747.69 升至 16,125.26 ms；行程出站与其直接座位子 Span 都变慢。BARO 首项是 `ts-train-service_latency`，手工虽把正确服务升至第 2，仍把一个显著变慢的下游座位服务错放第一。揭晓后可确认注入对象是行程，局部父子时延不足以分清注入方向。
- **0009** · 观察到管理员请求经直接出站调用落入行程，样本里的 1,193.35 ms 出站与 1,190.11 ms 行程处理相近。其他请求还有慢座位子调用。多条路径的证据将行程排第一，BARO 只排第 11。Trace 没有可核验的请求级错误字段，不能从该样本区分丢包、重试和其他等待机制。
- **0011** · 行程根操作的时延表象最明显，路由的 CPU、内存和磁盘序列同时上升。两种方法都首选路由。部分管理员到行程及路由相关的 Span 仍可对照，示例 trace 缺根，64 ms 的仓储片段不足以单独证明磁盘机制。

官方评分器的服务级成绩为手工 AC@1 **4/5**、AC@3 **5/5**，BARO AC@1 **3/5**、AC@3 **3/5**。两者覆盖 **5/5**。逐案根因排名改善 2 案、持平 3 案、下降 0 案，其中 0003 改善后首选仍错误。五案用于开发集可行性判断，没有跑留出集。手工只提交服务，指标级结果不作比较。

## 复现与验收

字段、获取方式及隔离环境见数据字典。边界测试覆盖工作进程访问真实宿主路径和相对越界路径、只读写入拒绝、白名单以外文件、含评测字段的任务，以及工具响应和异常回显。实跑结果为 `4 passed`。

```powershell
$ids = Get-Content -Raw -Encoding UTF8 backend/eval/phase0-blind-selection.json | ConvertFrom-Json
.venv/Scripts/python .phase0/upstream/docs/examples/baro_agent.py .phase0/blind/re2-tt .phase0/eval/phase0-baro.jsonl --cases @ids
.venv/Scripts/rcaeval-agent evaluate --answers .phase0/eval/phase0-five.answers.jsonl --predictions .phase0/eval/phase0-baro.jsonl --per-case-out .phase0/eval/phase0-baro-results.jsonl --json-out .phase0/eval/phase0-baro-summary.json
.venv/Scripts/rcaeval-agent evaluate --answers .phase0/eval/phase0-five.answers.jsonl --predictions .phase0/eval/phase0-hand.jsonl --per-case-out .phase0/eval/phase0-hand-results.jsonl --json-out .phase0/eval/phase0-hand-summary.json
```

评测侧的 `phase0-five.answers.jsonl` 由最终官方答案按预选 ID 过滤，手工 JSONL 来自原始盲查稿给出的服务排名。独立评分以五案为分母。两种预测、评分 JSON/JSONL 与五案巡检输出已保存在本机 `.phase0/`。下一阶段以时间窗对比服务指标、日志文本和实际观测到的调用边，报告应标明不可连接的入口和缺失状态码。
