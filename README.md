# Microservice RCA Agent

面向微服务（RCAEval `RE2-TT` / TrainTicket）的可回放故障定位诊断 Agent。在已知故障注入时间的条件下，先以官方指标异常排名 **BARO** 初始化基线候选，再通过隔离只读沙箱按时间窗对比服务指标、日志与跨服务调用边变化，输出句句可回查至原始遥测记录的结构化诊断报告。

## 当前阶段进度

- **Phase 0（已完成）**：固定 `RCAEval==1.12.3` 与官方 `rcaeval-agent export` 盲测导出流程，完成 `RE2-TT` 90 案数据字典核查、按 `(service, fault)` 分组切分（开发集 72 案 / 留出测试集 18 案）、Bubblewrap 盲测隔离回归测试与开发集 5 案盲查复盘，确定采用**路线 B（服务与跨服务调用边时间窗对比）**。
- **Phase 1**：实现单案只读工具层、LangGraph 调查状态机、四维预算、FastAPI + SSE 和证据回查。保留开发案例 `re2-tt-0009` 的 `deepseek-chat` 历史调查轨迹。轨迹记录当时的运行结果，新版本对零匹配证据会重新执行原查询。
- **Phase 2（待启动）**：开发集参数冻结、留出测试集四路公平对照实验与失败案例复盘。
- **Phase 3（待启动）**：React + TypeScript + Vite 诊断回放工作台、Docker Compose 与 GitHub Actions CI。

## 仓库目录结构

```text
.
├── backend/
│   ├── app/
│   │   ├── agent/          # LangGraph 调查状态机、LiteLLM 适配、提示词与证据越界校验
│   │   ├── api/            # FastAPI 路由、SSE 流式事件广播与盲测案例授权注册表
│   │   ├── storage/        # 按 run_id 落盘的结构化事件、证据索引与报告存储
│   │   ├── tools/          # Bubblewrap 只读沙箱会话、路线 B 调用边对比与原始证据回查
│   │   ├── cli.py          # 单案真实模型运行与全量报告引用接口回查验收入口
│   │   ├── config.py       # 环境变量与运行配置加载
│   │   └── models.py       # Pydantic v2 领域与接口模型
│   ├── eval/               # Phase 0 隔离参考、案例分组清单与描述性巡检脚本
│   ├── tests/              # 离线确定性回归测试套件
│   └── pyproject.toml
├── docs/
│   ├── execution-plan.md                # 分阶段执行计划与验收门禁
│   ├── handoff.md                       # 阶段交接说明
│   ├── phase0-data-dictionary.md        # RE2-TT 字段、时间单位与 Linux 沙箱说明
│   ├── phase0-blind-notes.md            # 开发集五案盲查原始记录
│   ├── phase0-report.md                 # 五案揭晓复盘与路线 B 决定
│   └── phase1-re2-tt-0009-trajectory.json # Phase 1 真实模型调查与全量证据回查样本轨迹
└── .env.example                         # 环境变量配置模板（不含密钥）
```

## 快速复现与验证

### 1. 安装依赖与准备环境

数据导出与 Linux/WSL2 `Bubblewrap` 只读运行时配置详见 [docs/phase0-data-dictionary.md](docs/phase0-data-dictionary.md)。

```powershell
py -3.13 -m venv .venv
.venv/Scripts/python -m pip install -e "./backend[test]"
```

### 2. 运行离线回归测试（无需真实模型 API Key）

```powershell
$env:RCA_PHASE0_RUNTIME = '/home/elaina/.cache/rca-phase0-runtime'
.venv/Scripts/python -m pytest backend/tests -v
```

### 3. 运行单案真实模型诊断与证据回查校验

将 `.env.example` 复制为 `.env` 并填入模型配置（如 `RCA_LLM_MODEL` 与 `RCA_LLM_API_KEY`），然后执行：

```powershell
$env:PYTHONPATH = 'backend'
.venv/Scripts/python -m app.cli --case-id re2-tt-0009 --max-tokens 100000
```

模型请求前优先用 LiteLLM 按模型、消息和工具定义估算输入 Token，预留分词估算值的 115%（向上取整）加 64。分词不可用时按 UTF-8 字节数折算并预留协议开销。剩余 Token、费用和时间共同限制输出与等待。应用在后台加载 LiteLLM，默认采用内置价格表，可通过 `LITELLM_LOCAL_MODEL_COST_MAP=False` 启用远程价格表。单价未知时停手，自定义网关需同时配置 `RCA_LLM_INPUT_COST_PER_1M` 和 `RCA_LLM_OUTPUT_COST_PER_1M`。实际用量和费用以供应商回执为准，请求超时可能已产生费用。

启动后端 API 服务：

```powershell
$env:PYTHONPATH = 'backend'
.venv/Scripts/python -m uvicorn app.api.app:app --reload --port 8000
```
