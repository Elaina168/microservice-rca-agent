import { useEffect, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { api, eventTypes, runPath } from './api'
import type { InvestigationEvent, RawEvidence, Report, Run } from './api'
import { Drawer, EvidenceLinks } from './drawer'
import { EvalDashboard } from './eval_dashboard'
import { RemediationPanel } from './remediation'
import './styles.css'

const eventLabels: Record<InvestigationEvent['event_type'], string> = {
  run_started: '开始诊断', baseline_initialized: '初始化 BARO 排名',
  step_planned: '制定调查计划', tool_called: '执行调查工具',
  tool_validation_error: '工具参数校验失败', duplicate_call_intercepted: '拦截重复调用',
  evidence_registered: '登记证据', ranking_updated: '更新候选排名',
  citation_intercepted: '拦截无效引用', budget_triggered: '触及预算',
  run_completed: '停止调查', run_failed: '诊断失败',
}
const stopLabels: Record<string, string> = {
  completed: '调查完成', insufficient_evidence: '证据不足', budget_exhausted: '预算耗尽',
}
const statusLabels = { running: '运行中', completed: '已完成', failed: '已失败' }
const modeLabel = (run: Run) => run.mode === 'replay' ? 'Recorded Replay' : 'Live Run'
const urlRun = () => new URLSearchParams(window.location.search).get('run') ?? ''
const urlTab = (): 'workbench' | 'eval' => new URLSearchParams(window.location.search).get('tab') === 'eval' ? 'eval' : 'workbench'
const printValue = (value: unknown) => typeof value === 'string' ? value : JSON.stringify(value) ?? '—'
const errorText = (error: unknown) => error instanceof Error ? error.message : String(error)

function EvidenceDrawer({ runId, id, close }: { runId: string; id: string; close: () => void }) {
  const [raw, setRaw] = useState<RawEvidence>()
  const [error, setError] = useState('')
  useEffect(() => {
    const request = new AbortController()
    api<RawEvidence>(`${runPath(runId)}/evidence/${encodeURIComponent(id)}`, { signal: request.signal })
      .then(setRaw).catch(error => { if (!request.signal.aborted) setError(errorText(error)) })
    return () => request.abort()
  }, [id, runId])
  const columns = raw ? [...new Set(raw.records.flatMap(row => Object.keys(row)))] : []
  return <Drawer kind="原始遥测" title={id} closeLabel="关闭证据" close={close}>
    {error && <p role="alert" className="error">{error}</p>}
    {!raw && !error && <p role="status">正在读取…</p>}
    {raw && <>
      <p>{raw.evidence.summary}</p>
      <dl className="facts">
        <div><dt>来源文件</dt><dd>{raw.raw_file}</dd></div>
        <div><dt>观测时间窗（Unix 秒）</dt><dd>[{raw.evidence.time_window.start}, {raw.evidence.time_window.end})</dd></div>
        <div><dt>故障注入（Unix 秒）</dt><dd>{raw.evidence.time_window.inject_time ?? '—'}</dd></div>
      </dl>
      <h3>原始记录 · {raw.records.length} 条</h3>
      {raw.records.length > 0 ? <div className="table-scroll raw-table"><table>
        <thead><tr>{columns.map(column => <th key={column}>{column}</th>)}</tr></thead>
        <tbody>{raw.records.map((row, index) => <tr key={index}>
          {columns.map(column => <td key={column}>{printValue(row[column])}</td>)}
        </tr>)}</tbody>
      </table></div> : <p className="muted">此时间窗的查询未匹配到记录。</p>}
      {raw.note && <p className="muted">{raw.note}</p>}
      {Object.keys(raw.window_stats).length > 0 &&
        <details><summary>窗口统计</summary><pre>{JSON.stringify(raw.window_stats, null, 2)}</pre></details>}
    </>}
  </Drawer>
}

function Ranking({ report, events }: { report?: Report; events: InvestigationEvent[] }) {
  const baseline = events.find(event => event.event_type === 'baseline_initialized')?.payload.baseline_top_services ?? []
  const ranks = report?.rank_changes.length ? report.rank_changes : baseline.map((service, index) => ({
    service, baseline_rank: index + 1, final_rank: null, delta: null, direction: 'unchanged' as const,
  }))
  const directions = { up: '↑', down: '↓', unchanged: '—', new: '新增' }
  return <section className="card" aria-labelledby="ranking-title">
    <div className="section-head"><div><h2 id="ranking-title">服务排名</h2><p>BARO 基线与 Agent 最终候选</p></div></div>
    {ranks.length ? <div className="table-scroll"><table className="rank-table">
      <thead><tr><th>服务</th><th>BARO</th><th>Agent</th><th>变化</th></tr></thead>
      <tbody>{ranks.map(row => <tr key={row.service}>
        <td>{row.service}</td><td>{row.baseline_rank ?? '—'}</td><td>{row.final_rank ?? '—'}</td>
        <td><span className={`delta ${row.direction}`}>{directions[row.direction]} {row.delta ? Math.abs(row.delta) : ''}</span></td>
      </tr>)}</tbody>
    </table></div> : <p className="muted panel-body">暂无候选排名。</p>}
  </section>
}

function Timeline({ events, open }: { events: InvestigationEvent[]; open: (id: string) => void }) {
  const [showAll, setShowAll] = useState(false)
  const visible = showAll ? events : events.filter(event => event.event_type !== 'evidence_registered')
  const summaries = new Map(events.flatMap(event => event.payload.items ?? []).map(item => [item.evidence_id, item.summary]))
  return <section className="card" id="timeline" aria-labelledby="timeline-title">
    <div className="section-head">
      <div><h2 id="timeline-title">调查时间线</h2><p>{events.length} 条事件，按发生顺序排列</p></div>
      <label className="toggle"><input type="checkbox" checked={showAll} onChange={event => setShowAll(event.target.checked)} /> 展开证据登记</label>
    </div>
    <ol className="timeline">
      {visible.map(event => {
        const p = event.payload
        const ids = [...new Set(
          p.new_evidence_ids ?? p.registered_evidence_ids ?? p.existing_evidence_ids
          ?? p.valid_evidence_ids ?? p.items?.map(item => item.evidence_id) ?? [],
        )]
        return <li key={event.seq}>
          <div className="event-meta"><span>#{String(event.seq).padStart(2, '0')} · 第 {event.step} 步</span>
            <time dateTime={event.timestamp}>{event.timestamp.slice(11, 19)} UTC</time>
          </div>
          <h3>{eventLabels[event.event_type]}{p.tool && <code>{p.tool}</code>}
            {p.duration_ms !== undefined && <span className="elapsed">{p.duration_ms.toFixed(1)} ms</span>}
          </h3>
          {p.thought && <p>{p.thought}</p>}
          {p.planned_tools?.length ? <p className="muted">{p.planned_tools.join(' · ')}</p> : null}
          {p.args && <details><summary>调用参数</summary><pre>{JSON.stringify(p.args, null, 2)}</pre></details>}
          {p.ok === false && <p className="error">工具执行失败</p>}
          {p.truncated && <p className="muted">工具结果已裁剪，可打开登记证据查看原始片段。</p>}
          {p.current_top5 && <dl className="rank-event">
            <dt>之前</dt><dd>{p.previous_top5?.join(' → ')}</dd>
            <dt>更新</dt><dd>{p.current_top5.join(' → ')}</dd>
          </dl>}
          {p.stop_reason && <p><strong>{stopLabels[p.stop_reason] ?? p.stop_reason}</strong> {p.stop_detail}</p>}
          {p.error && <p className="error">{p.error}</p>}
          {p.reason && <p>{p.reason}</p>}
          {p.violations?.length ? <ul>{p.violations.map((violation, index) => <li key={index}>{violation}</li>)}</ul> : null}
          {ids.length > 0 && <ul className="event-evidence">{ids.map(id => <li key={id}>
            <EvidenceLinks ids={[id]} open={open} />{summaries.get(id) && <span>{summaries.get(id)}</span>}
          </li>)}</ul>}
        </li>
      })}
    </ol>
    {!visible.length && <p className="muted panel-body">等待调查事件…</p>}
  </section>
}

function ReportPanel({ report, open }: { report?: Report; open: (id: string) => void }) {
  return <section className="card" id="report" aria-labelledby="report-title">
    <div className="section-head"><div><h2 id="report-title">诊断报告</h2><p>定位结论、证据与观测限制</p></div></div>
    {!report ? <p className="muted panel-body">尚无报告。</p> : <div className="panel-body report">
      <div className="verdict"><strong>{stopLabels[report.stop_reason] ?? report.stop_reason}</strong><p>{report.stop_detail}</p></div>
      {report.service_rankings.map(row => <article key={row.service}>
        <h3>{row.service} <small>{row.fault_type} · {row.confidence}</small></h3>
        <p>{row.rationale}</p><EvidenceLinks ids={row.evidence_ids} open={open} />
      </article>)}
      <details open><summary>观测陈述 · {report.observations.length}</summary>
        {report.observations.map((row, index) => <article key={index}>
          <small>{({ supporting: '支持', refuting: '反证', neutral: '中立' } as Record<string, string>)[row.polarity]} {row.service}</small>
          <p>{row.statement}</p><EvidenceLinks ids={row.evidence_ids} open={open} />
        </article>)}
      </details>
      <details><summary>待验证机制与数据覆盖</summary>
        {report.unverified_mechanisms.map((row, index) => <article key={index}><p>{row.mechanism}</p>
          <p className="muted">{row.missing_evidence}</p><EvidenceLinks ids={row.evidence_ids} open={open} />
        </article>)}
        {report.data_coverage_notes.map((note, index) => <p key={index}>{note}</p>)}
      </details>
    </div>}
  </section>
}

function Workspace({ id, onUpdate, remediationEnabled }: {
  id: string
  onUpdate: (run: Run) => void
  remediationEnabled: boolean
}) {
  const [run, setRun] = useState<Run>()
  const [report, setReport] = useState<Report>()
  const [events, setEvents] = useState<InvestigationEvent[]>([])
  const [selectedEvidence, setSelectedEvidence] = useState('')
  const [connection, setConnection] = useState('')
  const [error, setError] = useState('')
  const onUpdateRef = useRef(onUpdate)
  onUpdateRef.current = onUpdate

  useEffect(() => {
    const request = new AbortController()
    const opts = { signal: request.signal }
    const path = runPath(id)
    let stream: EventSource | undefined
    let cursor = 0
    const fail = (error: unknown) => { if (!request.signal.aborted) setError(errorText(error)) }
    const finish = async () => {
      const current = await api<Run>(path, opts)
      if (request.signal.aborted) return
      setRun(current)
      onUpdateRef.current(current)
      if (current.status === 'completed') setReport(await api<Report>(path + '/report', opts))
    }
    const load = async () => {
      const current = await api<Run>(path, opts)
      const history = await api<{ events: InvestigationEvent[] }>(path + '/events', opts)
      if (request.signal.aborted) return
      setRun(current)
      setEvents(history.events)
      cursor = history.events.at(-1)?.seq ?? 0
      if (current.status !== 'running' || ['run_completed', 'run_failed'].includes(history.events.at(-1)?.event_type ?? '')) {
        await finish()
        return
      }
      stream = new EventSource(`/api${path}/events/stream?after_seq=${cursor}`)
      stream.onopen = () => setConnection('SSE 已连接')
      stream.onerror = () => setConnection('SSE 重新连接中…')
      const receive = (message: MessageEvent<string>) => {
        const event = JSON.parse(message.data) as InvestigationEvent
        if (event.seq <= cursor) return
        cursor = event.seq
        setEvents(items => [...items, event])
        if (event.event_type === 'run_completed' || event.event_type === 'run_failed') {
          stream?.close()
          setConnection('')
          void finish().catch(fail)
        }
      }
      for (const kind of eventTypes) stream.addEventListener(kind, receive)
    }
    void load().catch(fail)
    return () => { request.abort(); stream?.close() }
  }, [id])

  if (!run) return <div className="card panel-body" role={error ? 'alert' : 'status'}>{error || '正在读取诊断运行…'}</div>
  return <>
    <section className="case-head">
      <div><div className="case-mode">
        <span className={`badge ${run.mode}`}>{modeLabel(run)}</span>
        <span className={`status ${run.status}`}>{statusLabels[run.status]}</span>
      </div><h1>{run.case_id}</h1><p>{run.model}{run.mode === 'replay' && ' · 开发集案例 · 历史运行'}</p></div>
      <div className="run-stats">
        <div><strong>{run.usage.steps_used}</strong><span>调查轮数</span></div>
        <div><strong>{run.usage.tool_calls_count}</strong><span>工具调用</span></div>
        <div><strong>{run.status === 'running' ? '—' : run.usage.duration_s.toFixed(1) + 's'}</strong><span>运行耗时</span></div>
      </div>
    </section>
    {connection && <p role="status" className="muted connection">{connection}</p>}
    {(error || run.error_message) && <p role="alert" className="error">{error || run.error_message}</p>}
    <div className="overview">
      <Ranking events={events} report={report} />
      <ReportPanel report={report} open={setSelectedEvidence} />
    </div>
    {remediationEnabled && report && <RemediationPanel runId={id} openEvidence={setSelectedEvidence} />}
    <Timeline events={events} open={setSelectedEvidence} />
    {selectedEvidence && <EvidenceDrawer key={selectedEvidence} id={selectedEvidence} runId={id} close={() => setSelectedEvidence('')} />}
  </>
}

function App() {
  const [tab, setTab] = useState<'workbench' | 'eval'>(urlTab)
  const [id, setId] = useState(urlRun)
  const [runs, setRuns] = useState<Run[]>([])
  const [cases, setCases] = useState<{ case_id: string }[]>([])
  const [caseId, setCaseId] = useState('')
  const [liveEnabled, setLiveEnabled] = useState(false)
  const [remediationEnabled, setRemediationEnabled] = useState(false)
  const [starting, setStarting] = useState(false)
  const [initialError, setInitialError] = useState('')
  const [liveError, setLiveError] = useState('')

  function switchTab(next: 'workbench' | 'eval') {
    const url = new URL(window.location.href)
    if (next === 'eval') url.searchParams.set('tab', 'eval')
    else url.searchParams.delete('tab')
    url.hash = ''
    window.history.pushState(null, '', url)
    setTab(next)
  }

  function selectRun(runId: string, replace = false) {
    const url = new URL(window.location.href)
    url.searchParams.set('run', runId)
    if (replace) window.history.replaceState(null, '', url)
    else window.history.pushState(null, '', url)
    setId(runId)
  }

  useEffect(() => {
    const onPop = () => {
      setId(urlRun())
      setTab(urlTab())
    }
    window.addEventListener('popstate', onPop)
    void api<{ runs: Run[] }>('/runs').then(({ runs }) => {
      setRuns(runs)
      if (!urlRun() && runs.length) selectRun(runs[0].run_id, true)
    }).catch(error => setInitialError(errorText(error)))
    void api<{ config: { live_enabled: boolean; remediation_enabled: boolean } }>('/health').then(async ({ config }) => {
      setLiveEnabled(config.live_enabled)
      setRemediationEnabled(config.remediation_enabled)
      if (!config.live_enabled) return
      const result = await api<{ cases: { case_id: string }[] }>('/cases')
      setCases(result.cases)
      setCaseId(result.cases[0]?.case_id ?? '')
    }).catch(error => setLiveError(errorText(error)))
    return () => window.removeEventListener('popstate', onPop)
  }, [])

  function updateRun(current: Run) {
    setRuns(items => items.some(item => item.run_id === current.run_id)
      ? items.map(item => item.run_id === current.run_id ? current : item)
      : [...items, current])
  }

  async function startRun() {
    setStarting(true)
    setLiveError('')
    try {
      const current = await api<Run>('/runs', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ case_id: caseId }),
      })
      updateRun(current)
      selectRun(current.run_id)
    } catch (error) {
      setLiveError(errorText(error))
    } finally {
      setStarting(false)
    }
  }

  return <>
    <header className="topbar">
      <div className="shell nav">
        <div className="brand"><span aria-hidden="true">⌁</span> TrainTicket <small>故障诊断工作台</small></div>
        <div className="nav-right">
          <div className="tab-switch" role="tablist" aria-label="视图切换">
            <button
              type="button"
              role="tab"
              aria-selected={tab === 'workbench'}
              className={tab === 'workbench' ? 'tab-btn active' : 'tab-btn'}
              onClick={() => switchTab('workbench')}
            >诊断工作台</button>
            <button
              type="button"
              role="tab"
              aria-selected={tab === 'eval'}
              className={tab === 'eval' ? 'tab-btn active' : 'tab-btn'}
              onClick={() => switchTab('eval')}
            >评测大盘</button>
          </div>
          {tab === 'workbench' && <nav aria-label="工作台导航">
            <a href="#report">诊断报告</a>
            {remediationEnabled && runs.some(run => run.run_id === id && run.status === 'completed') && <a href="#remediation">应急处置</a>}
            <a href="#timeline">时间线</a>
          </nav>}
        </div>
      </div>
    </header>
    <main className="shell">
      {tab === 'eval' ? <EvalDashboard /> : <>
        <div className="toolbar">
          <label>诊断运行
            <select value={id} onChange={event => selectRun(event.target.value)}>
              {!runs.some(run => run.run_id === id) && <option value={id}>{id || '读取运行列表…'}</option>}
              {runs.map(run => <option value={run.run_id} key={run.run_id}>
                {modeLabel(run)} · {run.mode === 'live' ? run.run_id : run.case_id}
              </option>)}
            </select>
          </label>
          {liveEnabled ? <div className="live-actions">
            <label>开发案例 <select value={caseId} onChange={event => setCaseId(event.target.value)} disabled={!cases.length}>
              {!cases.length && <option value="">暂无开发案例</option>}
              {cases.map(item => <option key={item.case_id}>{item.case_id}</option>)}
            </select></label>
            <button className="primary" disabled={!caseId || starting} onClick={() => void startRun()}>
              {starting ? '正在启动…' : '启动 Live Run'}
            </button>
          </div> : <span className="muted">当前部署提供录制回放</span>}
        </div>
        {initialError && <p role="alert" className="error">{initialError}</p>}
        {liveError && <p role="alert" className="error">{liveError}</p>}
        {id && <Workspace key={id} id={id} onUpdate={updateRun} remediationEnabled={remediationEnabled} />}
      </>}
    </main>
  </>
}

createRoot(document.getElementById('root')!).render(<App />)
