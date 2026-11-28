# RCA Agent 项目交接

交接日期为 2026-11-28，工作目录为 `D:\codex\Agent`。Phase 0 已验收，Phase 1 尚未启动。收到用户开始 Phase 1 的指令后，按路线 B 继续。阶段顺序、功能范围和验收以项目执行计划为准。 [执行计划](execution-plan.md)

## 项目要解决的问题

在 Train Ticket 微服务发生故障时，先用官方指标基线 BARO 生成嫌疑排名，再调查指标、日志和调用关系，判断能否用可接受的时间与成本纠正排名。最终交付能回放调查过程和原始证据的网页工作台。Phase 1 先完成诊断引擎与接口，Phase 2 用留出集做公平对比，Phase 3 再交付网页、CI 和容器化。

## Phase 0 的基线

- 数据为 RCAEval `RE2-TT`，固定 `RCAEval==1.12.3` 和提交 `3c3e25f3f50a511beb777117b63ead4acb8fdf5a`。已提取 90 案，使用官方 `rcaeval-agent export --dataset re2-tt` 生成匿名视图。时间单位、实际字段、获取及导出命令均已记录。 [数据字典](phase0-data-dictionary.md)
- 按 `(service, fault)` 分组，开发集 72 案、24 组，留出集 18 案、6 组，组间重叠为 0。开发只使用 `dev`，沿用固定清单。留出集保留到 Phase 2 冻结配置之后。 [分组清单](../backend/eval/phase0-split.json)
- 五个预选开发案例先盲查并记录 SHA-256，再揭晓和跑 BARO。服务级 AC@1 为手工 4/5、BARO 3/5，AC@3 为手工 5/5、BARO 3/5。这批样本用于数据摸底，尚未覆盖 BARO 首位为入口服务的场景，也没有正式留出集成绩。 [预选清单](../backend/eval/phase0-blind-selection.json) · [盲查原稿](phase0-blind-notes.md) · [逐案复盘](phase0-report.md)

**路线 B 的依据**是五案的 Trace 均没有 `ts-ui-dashboard` Span，`statusCode` 全空。其中 `re2-tt-0011` 的单根且父链接可解析 trace 只有 606/6,219。后台部分调用边仍可观察，因此 Phase 1 比较注入前后服务和调用边的变化，把关联、嫌疑排名和故障机制分别表述。遇到不可连接的入口或缺失状态码，报告应明确标注。 [调用链覆盖与路线决定](phase0-report.md#调用链覆盖)

## 现有代码与本地数据

| 路径 | 用途 |
| --- | --- |
| `backend/pyproject.toml` | 最小 Python 工程，含 RCAEval 和 pytest。 |
| `backend/eval/blind_case.py`、`backend/eval/blind_worker.py` | Phase 0 的真实单案隔离参考实现。调用方选好案例目录，工具请求经 JSONL 传入，Worker 在 Bubblewrap 中复用上游 `CaseToolkit`。 |
| `backend/tests/test_blind_boundary.py` | 4 项隔离回归测试，覆盖越权读、只读挂载、非白名单文件、评测字段和请求回显。 |
| `backend/eval/inspect_case.py`、`backend/eval/split_cases.py` | 五案描述性取证和确定性分组。分组脚本在评测侧运行。 |
| `.phase0/blind/re2-tt/` | 最终官方匿名视图。单案路径为 `cases/<case_id>/`。 |
| `.phase0/eval/raw/RE2-TT/`、`.phase0/eval/final-re2-tt.answers.jsonl` | 原始数据与官方答案，仅评测侧读取。 |
| `.phase0/eval/phase0-baro*.json*`、`.phase0/eval/phase0-hand*.json*`、`.phase0/blind-evidence/` | Phase 0 预测、逐案结果、汇总及匿名取证输出。 |

当前目录还没有 Git 仓库。`.phase0/` 和 `.venv/` 已列入 `.gitignore`，换机器时应按数据字典重新准备环境和数据。诊断工具进程只获得当前授权案例的白名单文件。报告、盲查稿和评测输出供开发者阅读，不能作为模型调查上下文。允许候选服务名、指标名和日志原文保留，工具入参、响应和错误不得携带答案映射或原始带标签路径。

## 接手后先复验

在本机 PowerShell 运行以下命令。WSL2 的发行版默认为 `Ubuntu-22.04`。如果换环境，先按数据字典配置专用 Linux Python 环境和 Bubblewrap，再将 `RCA_PHASE0_RUNTIME` 设为对应的 Linux 路径。 [环境配置](phase0-data-dictionary.md#linux-只读进程)

```powershell
Set-Location -LiteralPath 'D:\codex\Agent'
chcp 65001 | Out-Null
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$env:RCA_PHASE0_RUNTIME = '/home/elaina/.cache/rca-phase0-runtime'
.venv/Scripts/python -m pytest backend/tests/test_blind_boundary.py -q
'{"tool":"describe_case","args":{}}' |
    .venv/Scripts/python backend/eval/blind_case.py .phase0/blind/re2-tt/cases/re2-tt-0001
```

预期测试为 `4 passed`，单案查询应返回 `case_id=re2-tt-0001`、观测窗口及候选服务。检查通过后在现有目录继续。PowerShell 处理中文前切换 UTF-8，读取 UTF-8 文本时显式使用 `Get-Content -Encoding UTF8`。新建文本用 UTF-8，保留已有文件编码，代码注释用中文。字段名和数据单位从当前文件或运行输出确认。

## Phase 1 实施与验收

1. **先做只读工具层。** 在 `backend/app/tools/` 适配官方指标排名、日志检索及 Trace 汇总。沿用真实进程隔离，按时间窗做服务和实际观测到的调用边对比。父子关系按同一 `traceID` 内的 `parentSpanID = spanID` 连接。项目采用路线 B，单请求时间区间归因及对应测试不适用。工具结果按预算裁剪，同时保留行号、Span ID 或时间窗等可回查位置。日志原文作为观测数据。
2. **再做可回放的调查状态机。** 用 LangGraph 和 Pydantic v2 实现从基线初始化到规划、取证、更新排名、停止的循环。每次工具调用落结构化事件，证据绑定 `case_id`、`service`、`time_window` 和原始位置。最终报告只允许引用本次运行的 `evidence_id`，并分开写服务排名、观测和待验证机制。落实步数、Token、费用、时间硬预算，记录停止原因、重复调用与无效参数次数。
3. **接入 FastAPI 和 SSE。** 提供触发调查、实时事件、按 `run_id` 查历史和报告、按 `evidence_id` 查原始片段的接口。将事件与报告按运行写入结构化 JSON，供回放和刷新后恢复。
4. **过验收门禁。** 离线 pytest 验证边界、正常结束、证据不足、预算触顶、引用越界、重复调用与无效参数。用实际接入的模型在至少一个真实开发案例上运行，保存 JSON 轨迹，逐条通过接口回查报告引用。真实模型和凭据尚未确定，离线 Mock 测试与真实模型运行分别记录。汇报轨迹及问题后停在 Phase 1，等用户确认进入 Phase 2。
