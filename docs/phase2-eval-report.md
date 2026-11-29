# Phase 2 · 留出测试集四路公平对照、消融实验与失败复盘报告

> **评测日期**：2026-11-29（对应加固后最终统一脚本全新 18 案重跑归档）  
> **冻结配置**：见 [docs/phase2-eval-config.md](phase2-eval-config.md)（测试集首次运行前已冻结，全程未偷看测试集调参）  
> **测试集规模**：RCAEval `RE2-TT` 留出测试集全部 **18 案**（6 个独立 `(service, fault)` 组，与 72 案开发集 0 重叠）  
> **统一模型、隔离与预算**：`deepseek/deepseek-chat`（`temperature=0.0`，零重试，无自动切换备用模型），全部 5 路均在单案 Bubblewrap 只读沙箱下执行（`official_react` 轨迹全部标注 `sandboxed: true`，全部 90 条预测均带统一 `config_fingerprint`），统一上限 10 轮 LLM 调用 / 200,000 Token / \$0.25 / 180s，全部 18 案零剔除。

---

## 1. 四路公平对照与消融实验主表

全部准确率指标由官方独立评分器 `rcaeval-agent evaluate`（`RCAEval==1.12.3`）基于 [backend/eval/phase2-results/](../backend/eval/phase2-results/) 下的逐案预测文件生成（复算汇总见 [summary.json](../backend/eval/phase2-results/summary.json)）：

| 轨道 / 方法 | 服务级 AC@1 | 服务级 AC@3 | 服务级 AC@5 | Avg@5 | 候选覆盖率 | 耗时均值 (s) | 耗时 P95 (s) | 平均 Token | 平均费用 (USD) | 平均工具调用 | 平均 LLM 步数 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Method 1 · BARO** | 12/18 (**66.67%**) | 17/18 (**94.44%**) | 17/18 (94.44%) | 0.8778 | 18/18 (100%) | 4.45 | 5.59 | 0 | \$0.000000 | 1.00 | 0.00 |
| **Method 2 · One-shot 固定摘要** | 17/18 (**94.44%**) | 17/18 (**94.44%**) | 17/18 (94.44%) | 0.9444 | 18/18 (100%) | 10.24 | 13.50 | 8,063 | \$0.000261 | 6.00 | 1.00 |
| **Method 3 · 官方参考 Agent (`official_react`)** | 18/18 (**100.00%**) | 18/18 (**100.00%**) | 18/18 (100.00%) | 1.0000 | 18/18 (100%) | 18.24 | 24.84 | 65,129 | \$0.002612 | 21.06 | 7.17 |
| **Method 4 · 本项目 Agent (`our_agent`, 路线 B)** | 17/18 (**94.44%**) | 17/18 (**94.44%**) | 17/18 (94.44%) | 0.9444 | 18/18 (100%) | 32.22 | 42.79 | 91,899 | \$0.005390 | 20.61 | 6.72 |
| **消融 · 本项目 Agent 关闭调用边 (`our_agent_no_edges`)** | 16/18 (**88.89%**) | 16/18 (**88.89%**) | 17/18 (94.44%) | 0.9111 | 18/18 (100%) | 25.07 | 28.67 | 78,324 | \$0.004791 | 19.33 | 6.67 |

> **关键运行健康度、配置指纹与停止原因统计**：
> - `baro`（`config_fingerprint=1f2c2ed2be19eb6d`）：18 案 `completed`，总费用 **\$0.0000**。
> - `oneshot`（`config_fingerprint=57de466b2d04c9fd`）：18 案 `completed`，总费用 **\$0.0047**（命中 DeepSeek 前缀缓存后成本显著低于无缓存首跑）。
> - `official_react`（`config_fingerprint=6cacfeaeb2378892`，18/18 轨迹 `sandboxed: true`）：18 案 `submit`，总费用 **\$0.0470**。
> - `our_agent`（`config_fingerprint=141c4a2562643a11`）：18 案 `completed`，全集 18 案累计重复调用 **0 次**、无效参数 **1 次**、越界引用拦截 **0 次**，总费用 **\$0.0970**。
> - `our_agent_no_edges`（`config_fingerprint=326a6e10b1b7137f`）：18 案 `completed`，累计重复调用 **0 次**、无效参数 **1 次**、越界引用拦截 **0 次**，总费用 **\$0.0862**。
> - **耗时差异说明**：统一纳入 WSL2 `Bubblewrap` 只读隔离进程后，`official_react` 均值耗时为 `18.24s`；`our_agent`（`32.22s`）与 `our_agent_no_edges`（`25.07s`）更高，主要因为每案输出更长的结构化三段报告（平均输出 Token 约 `3,790–4,095` vs `official_react` `1,452`）以及调用边全窗口统计扫描 165–194MB 原始 `traces.csv`。

### 按故障类型拆解（服务级 AC@1，每类 n=3）

| 故障类型 | 留出组真实根因服务 | BARO | One-shot | 官方参考 Agent | 本项目 Agent (`our_agent`) | 消融 (`our_agent_no_edges`) |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: |
| `cpu` | `ts-auth-service` | 1/3 (33.3%) | 2/3 (66.7%) | 3/3 (100%) | **2/3 (66.7%)** | 1/3 (33.3%) |
| `mem` | `ts-order-service` | 2/3 (66.7%) | 3/3 (100%) | 3/3 (100%) | **3/3 (100%)** | 3/3 (100%) |
| `disk` | `ts-auth-service` | 3/3 (100%) | 3/3 (100%) | 3/3 (100%) | **3/3 (100%)** | 3/3 (100%) |
| `socket` | `ts-route-service` | 2/3 (66.7%) | 3/3 (100%) | 3/3 (100%) | **3/3 (100%)** | 3/3 (100%) |
| `delay` | `ts-order-service` | 1/3 (33.3%) | 3/3 (100%) | 3/3 (100%) | **3/3 (100%)** | 3/3 (100%) |
| `loss` | `ts-route-service` | 3/3 (100%) | 3/3 (100%) | 3/3 (100%) | **3/3 (100%)** | 3/3 (100%) |

---

## 2. 逐案排名矩阵与配置对照

### 全部 18 案真实根因位次对照（越小越好，1 表示 AC@1 命中）

| 案例 ID | 真实根因服务 | 故障类型 | BARO | One-shot | Official ReAct | 本项目 Agent (`our_agent`) | 消融 (`no_edges`) | `our_agent` 停止原因 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| `re2-tt-0013` | `ts-order-service` | `delay` | 2 | 1 | 1 | **1** (↑1) | 1 | `completed` |
| `re2-tt-0015` | `ts-order-service` | `mem` | 1 | 1 | 1 | **1** (=) | 1 | `completed` |
| `re2-tt-0017` | `ts-route-service` | `loss` | 1 | 1 | 1 | **1** (=) | 1 | `completed` |
| `re2-tt-0019` | `ts-auth-service` | `cpu` | 16 | 8 | 1 | **18** (↓2) | 17 | `completed` |
| `re2-tt-0021` | `ts-route-service` | `loss` | 1 | 1 | 1 | **1** (=) | 1 | `completed` |
| `re2-tt-0024` | `ts-auth-service` | `disk` | 1 | 1 | 1 | **1** (=) | 1 | `completed` |
| `re2-tt-0027` | `ts-auth-service` | `cpu` | 1 | 1 | 1 | **1** (=) | 4 | `completed` |
| `re2-tt-0028` | `ts-auth-service` | `disk` | 1 | 1 | 1 | **1** (=) | 1 | `completed` |
| `re2-tt-0044` | `ts-route-service` | `socket` | 1 | 1 | 1 | **1** (=) | 1 | `completed` |
| `re2-tt-0055` | `ts-order-service` | `delay` | 2 | 1 | 1 | **1** (↑1) | 1 | `completed` |
| `re2-tt-0060` | `ts-route-service` | `socket` | 1 | 1 | 1 | **1** (=) | 1 | `completed` |
| `re2-tt-0061` | `ts-order-service` | `mem` | 2 | 1 | 1 | **1** (↑1) | 1 | `completed` |
| `re2-tt-0062` | `ts-order-service` | `mem` | 1 | 1 | 1 | **1** (=) | 1 | `completed` |
| `re2-tt-0065` | `ts-auth-service` | `cpu` | 3 | 1 | 1 | **1** (↑2) | 1 | `completed` |
| `re2-tt-0067` | `ts-route-service` | `socket` | 2 | 1 | 1 | **1** (↑1) | 1 | `completed` |
| `re2-tt-0076` | `ts-route-service` | `loss` | 1 | 1 | 1 | **1** (=) | 1 | `completed` |
| `re2-tt-0086` | `ts-order-service` | `delay` | 1 | 1 | 1 | **1** (=) | 1 | `completed` |
| `re2-tt-0089` | `ts-auth-service` | `disk` | 1 | 1 | 1 | **1** (=) | 1 | `completed` |

### 关键成对胜负统计

| 对比组 | 排名改善（案数） | 排名持平（案数） | 排名变差（案数） | 改善 / 变差案例明细 |
| :--- | :---: | :---: | :---: | :--- |
| **`our_agent` vs `baro`** | **5** | **12** | **1** | 改善：`0013`(#2→#1)、`0055`(#2→#1)、`0061`(#2→#1)、`0065`(#3→#1)、`0067`(#2→#1)；变差：`0019`(#16→#18) |
| **`our_agent` vs `official_react`** | **0** | **17** | **1** | 变差：`0019`(#1→#18) |
| **配置对照：`our_agent`（开调用边） vs `our_agent_no_edges`（关调用边）** | **1** | **16** | **1** | 改善：`0027`(#4→#1)；变差：`0019`(#17→#18) |

> **配置对照（含调用边 vs 关闭调用边）的诚实解读**：`our_agent` 与 `our_agent_no_edges` 同时切换了工具集（是否暴露 `compare_call_edges`）以及对应的系统提示词/初始工具指引（`ROUTE_B_SYSTEM_PROMPT` vs `ROUTE_B_NO_CALL_EDGES_SYSTEM_PROMPT`），因此该对照反映的是**这两套配置**的综合差异。
> 1. 在本次加固后的 18 案重跑中，开启调用边配置为 **17/18（94.44%）**，关闭调用边配置为 **16/18（88.89%）**（1 案改善、16 案持平、1 案微降，均价 `\$0.00539` vs `\$0.00479`）。
> 2. 差异集中在 `re2-tt-0027`（`ts-auth-service` CPU）：该案同时存在无关的 `ts-travel-service` MongoDB 瞬时断连报错日志（263 条），本次运行中 `our_agent` 在核查完 `ts-travel-service` 下游 5 条调用边全部正常（ratio `0.94~1.00`）与 `ts-travel-mongo` 资源平稳后，进一步核查 BARO #1 `ts-auth-service` CPU（`13.96→63.78`）并准确命中 #1；而 `our_agent_no_edges` 在本轮解码中被 `ts-travel-service` 新增 ERROR 日志吸引、把 `ts-auth-service` 降权至 #4。同时需诚实指出：在脚本加固前的首次运行中，两套配置在 `re2-tt-0027` 上曾出现过相反的 1 案翻转（彼时 `our_agent` #4、`our_agent_no_edges` #1），说明该边界案对推理路径与解码波动高度敏感，仅凭 1 案差异不应夸大调用边对服务级 AC@1 的净增益；其更稳定的价值在于为传播型延迟案例（`0013`、`0055`、`0062`、`0076`）提供显式、可核验的上下游因果链证据。
>
> **入口误排场景覆盖度说明**：在全部 18 案留出测试集中，BARO 将项目指定入口服务 `ts-ui-dashboard` 排在第一的情况为 **0/18**（被纠正的 5 案中 BARO 首项均为后端上游服务，如 `ts-seat-service`、`ts-food-map-service`、`ts-station-service` 等）。因此，这批留出测试集仍未覆盖项目最初关注的前端入口 `ts-ui-dashboard` 误排第一的特定场景，结论仅适用于当前 18 案 `RE2-TT` 留出分布。

---

## 3. 证据质量核查（两项指标严格分开报告）

### 3.1 引用可回查率（程序全量严格自动验证）

通过 `backend/eval/run_phase2.py verify-citations`（`strict_mode=True`）在单案 Bubblewrap 只读沙箱中对报告三段（`service_rankings`、`observations`、`unverified_mechanisms`）中的**每一条引用**执行严格原始记录核验——要求文件名一致、时间序列列名与窗口时间戳/行号区间匹配、`logs.csv`/`traces.csv` 返回行号集合与定位器 `csv_lines` 完全一致、每条记录时间戳严格落在声明时间窗 `[start, end)` 内、`logs.csv`/单服务 `traces.csv` 服务名匹配，且对调用边逐项核验 `traceID`、`spanID` 集合、**父子 Span 相连（`child.parentSpanID == parent.spanID`）**、**调用方向（`parent.serviceName == caller` 且 `child.serviceName == callee`）**、父子行号顺序及 `operation` 前缀（结果归档于 [our_agent-citations.json](../backend/eval/phase2-results/our_agent-citations.json) 与 [our_agent_no_edges-citations.json](../backend/eval/phase2-results/our_agent_no_edges-citations.json)）：

| 方法 | 覆盖案数 | 唯一 `evidence_id` 可回查率 | 按陈述总引次可回查率 | 失败引用数 |
| :--- | :---: | :---: | :---: | :---: |
| `our_agent`（完整路线 B） | 18 | **690 / 690（100.00%）** | **1,315 / 1,315（100.00%）** | 0 |
| `our_agent_no_edges`（消融） | 18 | **650 / 650（100.00%）** | **1,195 / 1,195（100.00%）** | 0 |

### 3.2 结论获证据支持率（预选 6 案盲态人工逐条复核）

按冻结配置 [docs/phase2-eval-config.md](phase2-eval-config.md) 在跑测前预先等距选定的 6 案（`re2-tt-0013`、`re2-tt-0019`、`re2-tt-0027`、`re2-tt-0055`、`re2-tt-0062`、`re2-tt-0076`），对本次最终重跑产生的 `our_agent` 报告中全部 `service_rankings` 理由与 `observations` 陈述逐条对照其绑定的原始证据快照与实际工具调用记录。全部 **104 条**陈述的原文、绑定 `evidence_ids`、逐条判定与理由已独立归档至 [manual-evidence-audit.json](../backend/eval/phase2-results/manual-evidence-audit.json)（与原轨迹 104/104 逐字一致，可供独立核验）：

| 抽样案例 | 审阅陈述总数（排名+观测） | 严格受证据支持数 | 争议/不严谨数 | 争议明细与归因 |
| :--- | :---: | :---: | :---: | :--- |
| `re2-tt-0013` | 17 (8+9) | 15 | 2 | **#2**：断言“日志无报错”但漏绑轨迹中已有的 `ev_0046`（O5 已引用）；**#3**：断言 `ts-travel-service`“自身资源指标未显示异常”，但未查询其资源指标。 |
| `re2-tt-0019` | 17 (8+9) | 12 | 5 | **#2**：漏绑 `ev_0093` 且未查询 `seat->route/basic` 调用边；**#4**：未查询 `basic` CPU 与 `basic->station` 边；**#5**、**O6**：未查询 `travel` CPU 却断言无异常/稳定；**#6**：未查询 `preserve` 资源指标却断言无异常。 |
| `re2-tt-0027` | 18 (7+11) | 17 | 1 | **#2**：断言“下游 5 条调用边全部正常”，但仅绑定其中 2 条（`ev_0052`/`ev_0054`），漏绑其余 3 条（O6 已完整引用）。 |
| `re2-tt-0055` | 18 (8+10) | 15 | 3 | **#1**、**O2**：将 6 个操作笼统概括为“一致增加约 200ms”，实际 `POST` 为 `+394ms`、`POST /order/refresh` 为 `+593ms`（2~3 倍台阶）；**#2**：将 `ts-inside-payment-service` 服务级延迟增量（`+1,670ms`）归因于单条 `+199.44ms` 调用边称“几乎全部来自下游”，未换算单位亦未核验单请求调用次数。 |
| `re2-tt-0062` | 17 (9+8) | 17 | 0 | 全部 17 条排名理由与观测陈述与所绑定证据快照完全一致。 |
| `re2-tt-0076` | 17 (7+10) | 15 | 2 | **#4**、**#7**：正文口头提及未绑定的 `ev_0023`（称其对应 `basic` / `ticketinfo`），实际 `ev_0023` 为 `ts-train-service` 操作，存在跨服务误引。 |
| **合计** | **104** | **91** | **13** | **结论获证据支持率 = `91 / 104`（87.50%）** |

> **工程启示**：强引用校验保证了 **100% 引用可回查**（`690/690` 与 `650/650`，彻底消灭捏造 `evidence_id` 与错误调用边），但人工逐条复核揭示了 **13/104（12.50%）** 的事实严谨度缺口，主要集中在三类可工程化修复的模式：① **未查指标即做负向断言**（占比最高，如 `0019` 中 4 条、`0013` 中 1 条）；② **条目内漏绑或正文口头误引证据 ID**（`0013` #2、`0027` #2、`0076` #4/#7，说明校验器除检查 `evidence_ids` 字段外，还应拦截正文里提及但未绑定到该条目 `evidence_ids` 的 `ev_xxxx`）；③ **跨源单位未统一与多操作增量过度概括**（`0055` #1/#2/O2，可在工具返回中显式标注 `unit: "seconds"` / `"milliseconds"`）。

---

## 4. 代表性输赢与失败案例复盘

### 案例类 A：规则（BARO）即可低成本精准定位（如 `re2-tt-0062`、`re2-tt-0024`、`re2-tt-0076`）
- **表现**：在 18 案中，BARO 自身已经命中 **12/18（66.67%）AC@1**、**17/18（94.44%）AC@3**，且单案耗时仅 `4.45s`、费用 `\$0`。例如 `re2-tt-0062`（`ts-order-service` 内存故障）与 `re2-tt-0024`（`ts-auth-service` 磁盘故障）的自身资源指标在注入点阶跃数百倍，BARO 第一名即准确命中。
- **判断**：对于资源类强单峰故障，BARO 已具备极高性价比；此外，**One-shot 固定多模态摘要**仅花 `\$0.00026`/案、耗时 `10.24s` 就将 AC@1 从 `66.67%` 提到 `94.44%`（`17/18`），说明在生产分层调度中，应优先以 BARO + One-shot 处理绝大多数常规故障，仅对不确定或高价值排障场景升级至多轮可回放 Agent。

### 案例类 B：沿下游调用边与操作级 Trace 成功纠正基线排名（`re2-tt-0013`、`re2-tt-0055`、`re2-tt-0065` 等 5 案）
- **`re2-tt-0013`（`ts-order-service`, `delay`；BARO #2 → `our_agent` #1）**：
  - BARO 被上游受害方 `ts-seat-service_latency`（score `730.5`）误导排第 1，而真实根因 `ts-order-service` 排第 2。
  - `our_agent` 通过 `compare_call_edges` 观测到 `ts-preserve → ts-travel → ts-seat → ts-order` 链条延迟逐级传导，且 `ts-seat-service` 仅对 `ts-order-service` 的边 P90 放大 `28.44 倍`（对 config/travel/travel2/order-other 均在 `0.94~0.98 倍`）；进一步查 `ts-order-service` 内部 DB Span（`find ts.orders` / `update ts.orders` / `findById` / `save` / `findByTravelDateAndTrainNumber`）发现均呈 200ms/400ms 阶梯抬升，且自身 `cpu`/`mem`/`diskio`/`error` 均正常、日志零报错，成功将 `ts-order-service` 纠正至第 1。
- **`re2-tt-0055`（`ts-order-service`, `delay`；BARO #2 → `our_agent` #1）**：
  - BARO 首项 `ts-food-map-service_latency` 实际上在注入后**反而下降**（P95 `0.0337→0.0099`），属于方向相反的基线误报。`our_agent` 识别出该反向波动并排除，同时结合 `ts-inside-payment → ts-order` 调用边（`+199.44ms`）、`ts-order-service` 内部 DB 与 HTTP 操作阶梯延迟抬升以及下游 `ts-order-mongo` CPU 平稳，将根因纠正至第 1。
- **`re2-tt-0065`（`ts-auth-service`, `cpu`；BARO #3 → `our_agent` #1）**：
  - BARO 前两名分别为 `ts-station-service` 和 `ts-seat-service`，`ts-auth-service` 排第 3。`our_agent` 核查后确认 `ts-auth-service` CPU 均值从 `14.38` 阶跃至 `36.52`（P95 `16.15→40.05`）、`UserRepository.findByUsername` P90 由 `1.75→36.57ms`、`POST /users/login` P95 由 `713→1509ms`，而下游 `ts-auth-mongo` CPU 平稳，成功纠正至第 1。

### 案例类 C：剩余失败案与边界敏感案复盘（`re2-tt-0019`、`re2-tt-0027`）

1. **`re2-tt-0019`（`ts-auth-service`, `cpu`；BARO #16 → `our_agent` #18，`official_react` 唯一命中 #1）**
   - **现象**：BARO 因 `ts-auth-service_cpu`（`~14%→38–40%`）的 z-score 小于多个服务的瞬时尖峰，将其排到 #16；`oneshot`(#8)、`our_agent`(#18)、`our_agent_no_edges`(#17) 均未找到，只有 `official_react` 命中 #1。
   - **根因轨迹分析**：
     - `our_agent` 的初始上下文仅注入 `baro_baseline_top_metrics[:10]`，排在第 16 位的 `ts-auth-service` 不在初始视野内；随后 8 步中模型一直围绕前 10 名及并发日志异常（`ts-ticketinfo` / `ts-seat` / `ts-station` / `ts-travel`）深挖，**从未调用 `rank_anomalies(modality="metrics", top_k=30)` 或无服务过滤的全局 `trace_summary(top_k=30)`**，最终将注入后 470s 才滞后阶跃的 `ts-ticketinfo-service` 排为 #1。
     - 反观本次沙箱版 `official_react`（共 7 轮提交）：第 1 轮先调用 `describe_case({})` 摸清窗口与可用遥测；第 2 轮并行执行 4 模态 `rank_anomalies(..., top_k=30)`（将 `ts-auth-service` 纳入视野）；第 3 轮执行 `call_graph({})` 与**无服务过滤的全局 `trace_summary(top_k=30)`**（直接暴露 `ts-auth-service` `POST /api/v1/users/login` P50 `220→728ms`）；第 4–6 轮对比 `ts-auth-service`（注入时刻 `1706023611` 立即 CPU 持续阶跃）与其他服务（仅在 `1706024091` 滞后抖动），并于第 7 轮精准提交命中 #1。

2. **`re2-tt-0027`（`ts-auth-service`, `cpu`；本次 `our_agent` #1 vs `our_agent_no_edges` #4，跨运行敏感边界案）**
   - **现象**：`ts-auth-service` 是前端入口直连服务（因 `traces.csv` 缺失 `ts-ui-dashboard` Span，其在跨服务调用边中无入边），且同窗口内存在无关背景噪声——`ts-travel-service` 出现 263 条 MongoDB 瞬时断连 `ERROR-LOG`。
   - **轨迹对比**：本次运行中 `our_agent` 通过 `compare_call_edges(caller="ts-travel-service")` 确认下游 5 条边全部正常、且 `ts-travel-mongo` 资源平稳后，转向核查 BARO #1 `ts-auth-service_cpu`（`13.96→63.78`）并命中 #1；而 `our_agent_no_edges` 被 `ts-travel-service` 的新增 ERROR 模板吸引，全程未查 `ts-auth-service_cpu`，将其降权至 #4。这也印证了推翻 BARO Top-3 前必须强制核查其自身核心指标时序阶跃的必要性。

### 明确的可执行改进方向（留待后续迭代，不回改本次已冻结测试结果）
1. **扩大初始基线视野与强制核查 BARO Top-3**：初始基线至少展示 `metrics` Top-20（而非 Top-10），并在策略中要求推翻 BARO Top-3 前必须对其自身核心指标执行 `get_metric` 时序阶跃核查（特别关注是否与 `inject_time` 精确对齐，区分即时阶跃与滞后抖动）。
2. **首轮全局 `trace_summary` 扫描**：在首轮鼓励调用一次无 `service` 过滤的全局 `trace_summary(top_k=25)`，避免因 `ts-ui-dashboard` Span 缺失导致入口叶子服务（如 `ts-auth-service`）漏检。
3. **补强报告事实一致性校验与单位显式化**：在 `get_metric` / `trace_summary` 返回中显式附带 `unit` 字段（消除 `s` vs `ms` 混比），并在引用校验器中增加检查：正文口头提及的 `ev_xxxx` 必须属于该条目自身的 `evidence_ids`，且负向断言（“某服务 CPU 无异常”）须有对应工具查询记录。

---

## 5. 归档产物与一键复现命令

- **冻结配置文档**：[docs/phase2-eval-config.md](phase2-eval-config.md)
- **逐案预测与核查产物**：[backend/eval/phase2-results/](../backend/eval/phase2-results/)（含带最新 `config_fingerprint` 的 5 路 90 条预测 `baro.jsonl` / `oneshot.jsonl` / `official_react.jsonl` / `our_agent.jsonl` / `our_agent_no_edges.jsonl`，严格引用回查 `our_agent-citations.json` / `our_agent_no_edges-citations.json`，104 条逐条人工复核 `manual-evidence-audit.json`，以及官方评分汇总 `summary.json`；严禁包含任何答案文件）
- **一键重算官方评分命令**（使用本机 `.phase0/eval/final-re2-tt.answers.jsonl`，`run_phase2.py` 内部同时强制 `PYTHONUTF8=1` 兼容 Windows 控制台）：

```powershell
chcp 65001 | Out-Null
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$env:PYTHONUTF8 = '1'
$env:RCA_PHASE0_RUNTIME = '/home/elaina/.cache/rca-phase0-runtime'

.venv/Scripts/python backend/eval/run_phase2.py evaluate `
  --split test `
  --methods baro oneshot official_react our_agent our_agent_no_edges `
  --out-dir backend/eval/phase2-results
```
