# Microservice RCA Agent

面向 TrainTicket 微服务的故障定位 Agent 与诊断工作台。给定故障注入时间，先用 BARO 对服务排序，再结合指标、日志和跨服务调用边调整候选。用户可以从调查动作和报告一路点回原始遥测，核对判断依据与观测限制。

## 一键启动录制回放

需要 Docker 和 Docker Compose v2。在仓库根目录执行：

```sh
docker compose up --build -d --wait
```

打开工作台，默认加载开发案例 `re2-tt-0009` 的 **Recorded Replay**。首次构建需要访问公共镜像及依赖仓库。回放运行无需模型密钥、完整数据集或 Bubblewrap。端口默认绑定本机 `8080`，可通过 `RCA_WEB_PORT` 修改。 [打开工作台](http://127.0.0.1:8080/) · [三分钟演示](docs/demo-script.md)

```sh
docker compose down
```

## 架构

```mermaid
flowchart LR
    UI["React 工作台"] --> N["Nginx /api 反代"]
    N --> API["FastAPI · 运行查询与 SSE"]
    API --> Replay["开发集录制包 · 原始证据片段"]
    API --> Store["实时运行 · 事件与报告落盘"]
    API --> Agent["LangGraph · 调查与预算控制"]
    Agent --> Model["LiteLLM · 模型调用"]
    Agent --> Sandbox["Bubblewrap · 单案只读遥测"]
```

## 实时模式与本地开发

**Live Run** 使用已准备好匿名数据和 Bubblewrap 的 Linux/WSL 宿主。按数据字典建立隔离环境，设置 `RCA_PHASE0_RUNTIME`，再复制 `.env.example` 为 `.env` 并填入模型配置。若数据位置与默认值不同，设置 `RCA_BLIND_ROOT` 和 `RCA_SPLIT_FILE`。实时运行会调用模型并消耗预算，运行历史默认写入 `data/runs`。 [数据与沙箱准备](docs/phase0-data-dictionary.md)

在仓库根目录运行 API。以下以已经配置 WSL 沙箱的 Windows PowerShell 为例。

```powershell
py -3.13 -m venv .venv
.venv/Scripts/python -m pip install -e "./backend[test]"
$env:RCA_LIVE_ENABLED = 'true'
$env:PYTHONPATH = 'backend'
.venv/Scripts/python -m uvicorn app.api.app:app --host 127.0.0.1 --port 8000
```

另一个终端启动 Vite。打开终端给出的页面地址，选择开发案例并点击 **启动 Live Run**。

```powershell
cd frontend
npm ci
npm run dev
```

Compose 默认提供录制回放。实时模式在宿主启动，可以继续使用现有 Bubblewrap 单案隔离。

## 留出集实验

RCAEval `RE2-TT` 按 `(service, fault)` 分组，开发集 72 案、留出集 18 案。官方评分器复算结果如下。AC@1 表示真实故障服务排在首位的案例数。 [冻结配置和复现命令](docs/phase2-eval-config.md) · [完整结果](docs/phase2-eval-report.md)

| 方法 | 服务级 AC@1 | 平均耗时 |
| --- | ---: | ---: |
| BARO | 12/18 | 4.45 s |
| 单次多源摘要 | 17/18 | 10.24 s |
| 官方参考 Agent | 18/18 | 18.24 s |
| 本项目 Agent | 17/18 | 32.22 s |
| 本项目关闭调用边配置 | 16/18 | 25.07 s |

人工抽样复核了完整路线的 104 条排名理由与观测陈述，其中 91 条获得所引证据支持。Span 覆盖和状态码缺失会限制单请求链路与具体故障机制的判断。

准备好依赖、分组清单和官方导出目录后，可直接复算已归档的预测：

```powershell
.venv/Scripts/python backend/eval/run_phase2.py evaluate --split test --methods baro oneshot official_react our_agent our_agent_no_edges --out-dir backend/eval/phase2-results
```

## 离线验证

后端测试使用合成案例和脚本化模型。准备好 Bubblewrap 与沙箱 Python 后运行：

```powershell
.venv/Scripts/python -m pytest backend/tests -q
cd frontend
npm ci
npm run typecheck
npm run build
```

GitHub Actions 在 push 和 pull request 时分别执行后端离线测试和前端类型检查、构建。 [CI 工作流](.github/workflows/ci.yml)
