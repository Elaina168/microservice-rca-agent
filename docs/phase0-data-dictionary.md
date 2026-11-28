# Phase 0 · RE2-TT 数据字典

## 上游版本与导出

本次使用 RCAEval `1.12.3`，其 Git 标签指向 `3c3e25f3f50a511beb777117b63ead4acb8fdf5a`。命令行入口为 `rcaeval-agent`，等价模块为 `python -m RCAEval.agent`。上游同时提供 `CaseToolkit` 查询接口、`rcaeval-agent run` 参考 Agent、`rcaeval-agent mcp` 单案工具服务和 `rcaeval-agent evaluate` 独立评分入口。本阶段的 BARO 排名用同一提交的 `docs/examples/baro_agent.py` 生成。 [上游使用说明](https://github.com/phamquiluan/RCAEval/blob/3c3e25f3f50a511beb777117b63ead4acb8fdf5a/docs/AGENTS.md)

数据来自 Zenodo 记录 `14590730` 的 `RE2-TT.zip`，官方记录的归档长度为 `2801345134` 字节。此次用 HTTP Range 读取 ZIP 中央目录和文件条目，按 ZIP CRC 解压校验了全部 1,080 个文件条目，得到 90 个案例。这个方法核验的是条目 CRC。复现时也可下载整包、核验 Zenodo 公布的 MD5 `a7fbcd1ada406067dcc50771ae398408`，然后解压到 `.phase0/eval/raw/`。 [Zenodo 数据](https://zenodo.org/records/14590730)

```powershell
chcp 65001 | Out-Null
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
git clone --depth 1 --branch 1.12.3 https://github.com/phamquiluan/RCAEval.git .phase0/upstream
git -C .phase0/upstream rev-parse HEAD
py -3.13 -m venv .venv
.venv/Scripts/python -m pip install -e './backend[test]'
.venv/Scripts/rcaeval-agent export --dataset re2-tt --data-root .phase0/eval/raw/RE2-TT --out .phase0/blind --copy
Move-Item -LiteralPath .phase0/blind/re2-tt.answers.jsonl -Destination .phase0/eval/final-re2-tt.answers.jsonl
.venv/Scripts/python backend/eval/split_cases.py --answers .phase0/eval/final-re2-tt.answers.jsonl --out backend/eval/phase0-split.json --blind-selection backend/eval/phase0-blind-selection.json
```

评测侧持有 `.phase0/eval/raw/RE2-TT` 和答案文件。原始单案目录按服务、故障及实验序号命名，且带有 `inject_time.txt`、`metrics_postprocess.log` 和两个 `pod-node-*.csv`。官方导出将时间写入任务描述、将标签保存在相邻答案文件、将遥测复制到匿名案例目录。最终 `.phase0/blind/re2-tt/manifest.json` 的 `schema_version` 为 1，`n_cases` 为 90。每案有 `task.json` 和八个遥测文件。评测文件和大数据目录已纳入忽略规则。

## 文件和时钟

以下列名直接来自预选的五份开发集样本。宽表列随案例变化，宽表完整表头可由 `backend/eval/inspect_case.py` 逐案导出。

| 官方盲测文件 | 原始文件 | 实际表头及含义 |
| --- | --- | --- |
| `task.json` | 导出生成 | `schema_version`、`case_id`、`dataset`、`system`、`inject_time`、`standard_window`、`files`、`candidate_services`、`candidate_indicators`、`answer_format`。时间为 Unix 秒，`standard_window` 的起点和终点距注入时间各 600 秒。 |
| `metrics.csv` | `simple_metrics.csv` | CSV 宽表。首列为 Unix 秒 `time`，后续列形如 `ts-auth-service_cpu`。五案实际后缀为 `cpu`、`diskio`、`error`、`latency-50`、`latency-90`、`mem`、`socket`、`workload`。总列数 347–368。每案连续 1 秒采样，标准窗口两侧各 600 行。 |
| `metrics_raw.csv` | `metrics.csv` | CSV 宽表。Unix 秒 `time` 加原始指标列，如 `ts-admin-basic-info-service_container-cpu-system-seconds-total`。五案总列数 1,516–1,573。物理量单位按具体指标定义，盲查只比较同一序列的原始数值。 |
| `logs.csv` | 同名 | `time`、`timestamp`、`container_name`、`message`、`level`、`req_path`、`error`。`timestamp` 为 Unix 纳秒整数，`time` 为分钟显示串。五案首记录的 `time` 均与纳秒值转 UTC 时间的 `HH:mm` 相符。五案 `level`、`req_path`、`error` 全空，因此可用 `message` 检索，结构化字段无法用于统计错误。 |
| `logts.csv` | 同名 | `time` 加 `<container_name>_<模板编号>`，例如 `ts-order-other-service_1`。Unix 秒，15 秒一格，五案各 97 行。观测值为日志模板命中计数。 |
| `log_templates.json` | `cluster_info.json` | 以模板编号的字符串为键，值包含 `template` 与 `container`。例如 0001 有 167 个模板，与 `logts.csv` 的 167 个模板列对应。 |
| `traces.csv` | 同名 | `time`、`traceID`、`spanID`、`serviceName`、`methodName`、`operationName`、`startTimeMillis`、`startTime`、`duration`、`statusCode`、`parentSpanID`。以 `startTime`（Unix 微秒）为主时钟，`startTimeMillis` 为 Unix 毫秒，`duration` 为微秒，`time` 为 `HH:mm` 显示串。 |
| `tracets_err.csv`、`tracets_lat.csv` | 同名 | `time` 加 `<serviceName>_<规范化操作名>`，例如 `ts-order-other-service_POST-orderOtherService-orderOther-tickets`。Unix 秒，15 秒一格，五案各 96–97 行。有空单元格。抽样的 `tracets_err.csv` 所有非空值为 0，与原始 `statusCode` 全空一起看，无法确认请求级错误。`tracets_lat.csv` 为聚合信号，实际观测值为非负小整数，单请求时长应从原始 `duration` 取得。 |

样本 0001 在观测起点附近有 `metrics.csv.time=1706025980`、`logs.csv.timestamp=1706025980004529738`、`traces.csv.startTime=1706025980003000` 和 `startTimeMillis=1706025980003`。不同来源可在同一秒对齐，各条记录之间无一一对应关系。五案共 3,241,666 个 Span，逐行验证 `startTime // 1000 == startTimeMillis`。第一条 `duration=40961` 换算为 40.961 ms，与官方 Toolkit 采用的 Jaeger 微秒口径一致。 [官方 Toolkit](https://github.com/phamquiluan/RCAEval/blob/3c3e25f3f50a511beb777117b63ead4acb8fdf5a/RCAEval/agent/toolkit.py)

## 服务名与父子关系

五案日志的 `container_name` 和 Trace 的 `serviceName` 实际值均能直接在对应的 `candidate_services` 找到。指标按第一个下划线切出服务名，再按上游口径折叠 `-db`，如有多个指标命中同一服务则保留首次排名。导出移除 `time`、`time.1` 和 `*_latency-50`，将 `*_latency-90` 表示为候选 `*_latency`。操作名中出现数据库名时保留原始 `serviceName`，例如 `find ts-auth-mongo.user` 的采集服务是 `ts-auth-service`。 [上游服务排名函数](https://github.com/phamquiluan/RCAEval/blob/3c3e25f3f50a511beb777117b63ead4acb8fdf5a/RCAEval/benchmark/scoring.py)

父子关联使用同一 `traceID` 内的 `parentSpanID = spanID`，CSV 中 ID 必须按字符串读入。空父字段表示可见根候选，各案空父行数和关联覆盖率见阶段报告。五案的 `traceID`、`spanID`、两个启动时间字段和 `duration` 均无缺失，无重复的 `(traceID, spanID)`，`duration` 全为正，`statusCode` 全空。五案均无 `ts-ui-dashboard` Span，入口指标和下游观测无法按 dashboard 请求 ID 连接。

## Linux 只读进程

本机使用 WSL2 Ubuntu 22.04 的 Bubblewrap。诊断进程隔离网络及进程命名空间，只读挂载专用 Python 环境、工具和当前案例白名单文件。宿主数据根、相邻案例、评测文件均在挂载范围之外。标准库及系统动态库从 Linux 系统目录读取。路径由工具调用方选择一次，工具 JSON 请求无法改变绑定。上游错误中可能带参数或路径，诊断侧将失败映射为固定错误文本。

Linux 或 WSL 使用已装有 Bubblewrap 与 uv 的环境。以下命令在 Linux/WSL 执行，`<backend>` 替换为 Linux 下的实际项目路径。

```bash
runtime="$HOME/.cache/rca-phase0-runtime"
export UV_PYTHON_INSTALL_DIR="$runtime/python"
uv python install 3.13
uv venv --python 3.13 "$runtime/venv"
uv pip install --python "$runtime/venv/bin/python" '<backend>'
printf '%s\n' "$runtime"
```

本机 PowerShell 复查命令如下。`RCA_PHASE0_WSL_DISTRO` 默认为 `Ubuntu-22.04`。

```powershell
$env:RCA_PHASE0_RUNTIME = '/home/elaina/.cache/rca-phase0-runtime'
.venv/Scripts/python -m pytest backend/tests/test_blind_boundary.py -q
.venv/Scripts/python backend/eval/inspect_case.py .phase0/blind/re2-tt/cases/re2-tt-0001
```
