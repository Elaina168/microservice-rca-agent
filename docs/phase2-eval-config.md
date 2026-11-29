# Phase 2 · 冻结评测配置与实验纪律

> **冻结时间**：2026-11-29（留出测试集 `test` 首次运行前固化）  
> **防泄露承诺**：本配置及所有提示词/预算/摘要规则均仅基于开发集（`dev`，含 3 案试跑 `re2-tt-0001` / `0003` / `0009`）调优定稿；在留出测试集 18 案全部预测落盘前，评测运行侧严格不读取任何测试集答案或原始带标签目录。

---

## 1. 数据集与测试清单

- **基准数据集**：RCAEval `RE2-TT`（TrainTicket）
- **上游版本固定**：`RCAEval==1.12.3`（Git Commit `3c3e25f3f50a511beb777117b63ead4acb8fdf5a`）
- **盲测目录**：`.phase0/blind/re2-tt/cases/<case_id>`（由官方 `rcaeval-agent export --dataset re2-tt` 生成，不含任何答案映射）
- **切分清单**：[backend/eval/phase0-split.json](../backend/eval/phase0-split.json)（按 `(service, fault)` 分组切分，开发集 72 案 / 24 组，留出测试集 18 案 / 6 组，组间重叠为 0）
- **留出测试集全部 18 案 ID**：
  `re2-tt-0013`, `re2-tt-0015`, `re2-tt-0017`, `re2-tt-0019`, `re2-tt-0021`, `re2-tt-0024`, `re2-tt-0027`, `re2-tt-0028`, `re2-tt-0044`, `re2-tt-0055`, `re2-tt-0060`, `re2-tt-0061`, `re2-tt-0062`, `re2-tt-0065`, `re2-tt-0067`, `re2-tt-0076`, `re2-tt-0086`, `re2-tt-0089`
- **人工抽样复核清单（用于「结论获证据支持率」，测试运行前按 ID 排序等距抽取 6 案 = 1/3 留出集，索引 `0, 3, 6, 9, 12, 15`）**：
  `re2-tt-0013`, `re2-tt-0019`, `re2-tt-0027`, `re2-tt-0055`, `re2-tt-0062`, `re2-tt-0076`

---

## 2. 统一模型、预算与计时计费口径

所有含大模型的对比路线严格共享以下固定参数，**关闭自动切换备用模型**：

| 配置项 | 冻结取值 | 说明 |
| :--- | :--- | :--- |
| 模型标识 | `deepseek/deepseek-chat` | 通过 LiteLLM 统一调用，单一固定模型，无自动降级切换 |
| 温度与重试 | `temperature=0.0`, `num_retries=0`, `max_retries=0`, `drop_params=False` | 降低采样方差，禁止隐藏重试绕过预算 |
| 价格表口径 | `LITELLM_LOCAL_MODEL_COST_MAP=True` | 使用 LiteLLM 本地内置价格表统一计算 `completion_cost`，避免远程拉取波动 |
| 最大 LLM 轮数 | **10 轮**（`our_agent` 与 `official_react` 统一设 `max_steps=10`，其中 `official_react` 仅在剩余 Token/费用/耗时未超限时于第 10 轮要求 `submit`，触及费用/Token/耗时上限立即停止不再追加强制提交） | 对齐两类多轮 Agent 的最大推理步数与四维硬预算上限 |
| 累计 Token 上限 | `max_tokens = 200000` | 基于 `dev` 试跑校准（`official_react` 在 8 步时已达 `97,583` token），避免多轮上下文累积提前误杀任一方 |
| 单案费用上限 | `max_cost_usd = 0.25` | 统一美元硬上限 |
| 单案墙钟超时 | `max_duration_s = 180.0` | 覆盖工具执行与模型请求全过程的同一单调时钟 |
| 共享输入边界 | `inject_time`、`standard_window`、`candidate_services` 及盲测目录下全部遥测文件 | 四路完全一致 |
| 超时/失败处理 | **全部保留并计入分母（18 案）**，无候选输出（`ranks: []`）按官方评分器计为未命中 | 严禁剔除坏样本或偷改测试集重试刷分 |

---

## 3. 四路对照与消融方法冻结定义

评测脚本固定为 [backend/eval/run_phase2.py](../backend/eval/run_phase2.py)：

| 轨道 | 方法标识 | 工具与提示词版本 | 机制说明 |
| :--- | :--- | :--- | :--- |
| **Method 1 · BARO** | `baro` | `RCAEval==1.12.3` 官方 `RCAEval.e2e.baro` + `service_ranks` | 隔离沙箱内直接计算标准窗口指标异常服务排名，无 LLM 调用（0 Token / `$0`）。 |
| **Method 2 · 单次摘要** | `oneshot` | 提示词 `phase2-oneshot-v1`（见 `run_phase2.py`） | 固定确定性规则在只读沙箱提取 6 项摘要：`describe_case`、`rank_anomalies(metrics, top_k=15)`、`rank_anomalies(logs, top_k=10)`、`rank_anomalies(trace_latency, top_k=10)`、`trace_summary(top_k=10)`、`compare_call_edges(top_k=10)`（单项上限 5,000 字符），经同一模型单次 JSON 输出 5–10 个候选服务排名。 |
| **Method 3 · 官方参考 Agent** | `official_react` | `RCAEval.agent.react`（`PROMPT_VERSION="2"`）+ 官方 `CaseToolkit` | 使用官方参考提示词与官方工具集（`describe_case` / `list_metrics` / `get_metric` / `rank_anomalies` / `search_logs` / `trace_summary` / `call_graph` / `submit`）。评测脚本通过 `OfficialSandboxSession`（复用 `backend/eval/blind_worker.py` + 单案 Bubblewrap 只读进程与单次超时强停）及统一 `LiteLLMChatModel` 门禁执行四维硬预算与零重试约束。 |
| **Method 4 · 本项目 Agent（完整路线 B）** | `our_agent` | `PROMPT_VERSION="phase2-route-b-v2"`, `enable_call_edges=True` | WSL2/Linux Bubblewrap 单案只读沙箱 + LangGraph 五节点状态机 + BARO 初始化 + 路线 B `compare_call_edges` + `ROUTE_B_SYSTEM_PROMPT` + Pydantic v2 强参数校验 + 重复调用拦截 + 越界 `evidence_id` 强校验。工具单次返回裁剪上限 `tool_max_chars=6000`。 |
| **消融对照 · 关闭调用边配置** | `our_agent_no_edges` | `PROMPT_VERSION="phase2-route-b-v2-no-edges"`, `enable_call_edges=False` | 相对 Method 4 关闭 `compare_call_edges` 工具（从函数定义移除且调用时显式拦截）并切换至对应的 `ROUTE_B_NO_CALL_EDGES_SYSTEM_PROMPT` 与初始工具指引（其余模型、基线初始化、工具、预算、证据强校验完全一致）；结果表述为这两套配置的对照。 |

---

## 4. 开发集调优与试跑记录（冻结前验证）

在留出测试集锁定前，仅在开发集 3 案（`re2-tt-0001`、`re2-tt-0003`、`re2-tt-0009`）上验证了全部四路脚本、官方评分器与自动化引用回查流程：

- **调整项 1（提示词 `phase2-route-b-v2`）**：补充调用 `get_metric` 前先查 `list_metrics(service=...)` 避免猜测不存在指标后缀的指引，并明确区分自身资源瓶颈与下游传播延迟。试跑中 `our_agent` 的 `invalid_params` 从 Phase 1 的 1 次降至 **0 次**，`duplicate_calls=0`，`citation_intercepts=0`。
- **调整项 2（Token 上限对齐）**：试跑发现 `official_react` 在 8 步时已消耗 `97,583` Token，因此将统一 `max_tokens` 从 `120,000` 调整为 `200,000`，确保 10 轮上限下两类多轮 Agent 均不被 Token 预算提前截断。
- **开发集 3 案试跑实测结果**（输出目录 `.phase0/eval/phase2/dev_pilot`）：
  - `baro`：AC@1 `1/3`（0.33），AC@3 `1/3`，均值耗时 `3.98s`，`$0.00`
  - `oneshot`：AC@1 `3/3`（1.00），均值耗时 `11.17s`，均值 Token `7,809`，均值费用 `$0.001331`
  - `official_react`：AC@1 `3/3`（1.00），均值耗时 `15.91s`，均值 Token `80,683`，均值费用 `$0.003909`，均值步数 `7.67`
  - `our_agent`：AC@1 `3/3`（1.00），均值耗时 `33.09s`，均值 Token `68,562`，均值费用 `$0.005449`，均值步数 `5.67`，自动化引用回查 **`102/102`（100%，按陈述引次 `195/195`）**。

---

## 5. 留出测试集复现命令

```powershell
chcp 65001 | Out-Null
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$env:PYTHONUTF8 = '1'
$env:RCA_PHASE0_RUNTIME = '/home/elaina/.cache/rca-phase0-runtime'

# 1. 运行四路公平对照与消融实验（18 案留出测试集，盲测只读）
.venv/Scripts/python backend/eval/run_phase2.py run `
  --split test `
  --methods baro oneshot official_react our_agent our_agent_no_edges `
  --out-dir .phase0/eval/phase2/test `
  --max-steps 10 --max-tokens 200000 --max-cost-usd 0.25 --max-duration-s 180.0

# 2. 程序化批量回查本项目 Agent 报告中的每一条 evidence_id
.venv/Scripts/python backend/eval/run_phase2.py verify-citations --out-dir .phase0/eval/phase2/test --method our_agent
.venv/Scripts/python backend/eval/run_phase2.py verify-citations --out-dir .phase0/eval/phase2/test --method our_agent_no_edges

# 3. 调用 RCAEval 官方独立评分器汇总主表与逐案胜负对比
.venv/Scripts/python backend/eval/run_phase2.py evaluate `
  --split test `
  --methods baro oneshot official_react our_agent our_agent_no_edges `
  --out-dir .phase0/eval/phase2/test
```
