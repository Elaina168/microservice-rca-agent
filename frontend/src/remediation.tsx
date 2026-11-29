import { useEffect, useState } from 'react'
import { api, ApiError, runPath } from './api'
import type { Remediation, RemediationStatus, RunbookChunk } from './api'
import { Drawer, EvidenceLinks } from './drawer'

const statusLabels: Record<RemediationStatus, string> = {
  informational: '仅建议核查',
  awaiting_approval: '待审批',
  succeeded: '模拟执行成功',
  failed: '模拟执行失败',
  rejected: '已驳回',
  unknown_needs_reconcile: '执行结果待人工核对',
}
const retrievalLabels: Record<string, string> = {
  lexical_fallback: '词法回退',
  hybrid: '混合检索',
}
const formatError = (error: unknown) => error instanceof Error ? error.message : String(error)
const remediationPath = (id: string) => '/remediations/' + encodeURIComponent(id)

async function loadPlan(path: string, signal?: AbortSignal) {
  try {
    return await api<Remediation>(path, { signal })
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return null
    throw error
  }
}

function RunbookDrawer({ remediationId, chunkId, close }: {
  remediationId: string
  chunkId: string
  close: () => void
}) {
  const [chunk, setChunk] = useState<RunbookChunk>()
  const [error, setError] = useState('')

  useEffect(() => {
    const request = new AbortController()
    api<RunbookChunk>(`${remediationPath(remediationId)}/runbook/${encodeURIComponent(chunkId)}`, { signal: request.signal })
      .then(setChunk).catch(error => { if (!request.signal.aborted) setError(formatError(error)) })
    return () => request.abort()
  }, [remediationId, chunkId])

  return <Drawer kind="Runbook 条款" title={chunk?.section_title ?? chunkId} closeLabel="关闭 Runbook 条款" close={close}>
    {error && <p role="alert" className="error">{error}</p>}
    {!chunk && !error && <p role="status">正在读取条款…</p>}
    {chunk && <>
      <dl className="facts">
        <div><dt>文档</dt><dd><code>{chunk.doc_id}</code></dd></div>
        <div><dt>条款编号</dt><dd><code>{chunk.chunk_id}</code></dd></div>
        <div><dt>全文分数</dt><dd>{chunk.lexical_score ?? '—'}</dd></div>
        <div><dt>向量相似度</dt><dd>{chunk.vector_score ?? '—'}</dd></div>
        <div><dt>RRF 分数</dt><dd>{chunk.rrf_score ?? '—'}</dd></div>
      </dl>
      <h3>条款原文</h3>
      <p className="runbook-text">{chunk.text}</p>
    </>}
  </Drawer>
}

export function RemediationPanel({ runId, openEvidence }: { runId: string; openEvidence: (id: string) => void }) {
  const [plan, setPlan] = useState<Remediation | null>()
  const [busy, setBusy] = useState(false)
  const [query, setQuery] = useState('')
  const [comment, setComment] = useState('')
  const [error, setError] = useState('')
  const [chunkId, setChunkId] = useState('')
  const path = runPath(runId) + '/remediation'

  useEffect(() => {
    const request = new AbortController()
    loadPlan(path, request.signal).then(setPlan).catch(error => {
      if (!request.signal.aborted) setError(formatError(error))
    })
    return () => request.abort()
  }, [path])

  async function update(action: 'refresh' | 'generate' | boolean) {
    setBusy(true)
    setError('')
    try {
      if (action === 'refresh') {
        setPlan(await loadPlan(path))
      } else if (action === 'generate') {
        const focus = query.trim()
        setPlan(await api<Remediation>(path, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(focus ? { query: focus } : {}),
        }))
      } else if (plan?.status === 'awaiting_approval') {
        const url = remediationPath(plan.remediation_id) + '/decision'
        setPlan(await api<Remediation>(url, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            approved: action,
            comment: comment.trim(),
            plan_version: plan.plan_version,
            plan_sha256: plan.plan_sha256,
          }),
        }))
        setComment('')
      }
    } catch (error) {
      setError(formatError(error))
    } finally {
      setBusy(false)
    }
  }

  return <section className="card" id="remediation" aria-labelledby="remediation-title">
    <div className="section-head">
      <div><h2 id="remediation-title">应急处置</h2><p>核对诊断证据与 Runbook 条款</p></div>
      {(plan || error) && <button type="button" className="secondary" disabled={busy} onClick={() => void update('refresh')}>刷新状态</button>}
    </div>
    <div className="panel-body remediation-body">
      {error && <p role="alert" className="error">{error}</p>}
      {plan === undefined && !error && <p role="status">正在读取处置记录…</p>}
      {plan === null && <form className="plan-query" onSubmit={event => { event.preventDefault(); void update('generate') }}>
        <label>补充核查重点 <input value={query} disabled={busy} onChange={event => setQuery(event.target.value)} placeholder="可选，默认使用最可能的故障服务" /></label>
        <button className="primary" disabled={busy}>{busy ? '正在生成…' : '生成处置建议'}</button>
      </form>}
      {plan && <>
        <div className="plan-labels" aria-live="polite">
          <span className={`status ${plan.status}`}>{statusLabels[plan.status]}</span>
          <span className="badge retrieval-mode" title={plan.retrieval_mode}>{retrievalLabels[plan.retrieval_mode] ?? plan.retrieval_mode}</span>
        </div>
        <dl className="facts">
          <div><dt>目标服务</dt><dd><code>{plan.target_service}</code></dd></div>
          <div><dt>方案版本</dt><dd>v{plan.plan_version}</dd></div>
          <div><dt>方案 SHA-256</dt><dd><code>{plan.plan_sha256}</code></dd></div>
          {plan.action_type && <div><dt>处置类型</dt><dd><code>{plan.action_type}</code></dd></div>}
        </dl>
        {plan.recommendations.length > 0 && <ul className="recommendations">
          {plan.recommendations.map(({ text, evidence_ids, chunk_id }, index) => <li key={`${chunk_id}-${index}`}>
            <p>{text}</p>
            <div className="recommendation-refs">
              <EvidenceLinks ids={evidence_ids} open={openEvidence} />
              <button type="button" className="evidence-link runbook-link" onClick={() => setChunkId(chunk_id)}>{chunk_id} ↗</button>
            </div>
          </li>)}
        </ul>}
        {plan.action_type && Object.keys(plan.canonical_params).length > 0 && <details open={plan.status === 'awaiting_approval'}>
          <summary>处置参数</summary><pre>{JSON.stringify(plan.canonical_params, null, 2)}</pre>
        </details>}
        {plan.status === 'awaiting_approval' && <div className="approval-card">
          <h3>人工审批</h3>
          <label>审批备注 <textarea value={comment} disabled={busy} onChange={event => setComment(event.target.value)} rows={2} /></label>
          <div className="approval-actions">
            <button type="button" className="primary" disabled={busy} onClick={() => void update(true)}>批准执行（Dry-Run）</button>
            <button type="button" className="secondary" disabled={busy} onClick={() => void update(false)}>驳回</button>
          </div>
        </div>}
        {(plan.ledger || plan.decision) && <div className="approval-card">
          <h3>审批与台账</h3>
          {plan.decision && <p>{plan.decision.approved ? '已批准模拟执行' : '已驳回'}{plan.decision.comment && <> · <span>{plan.decision.comment}</span></>}</p>}
          {plan.ledger && <dl className="facts">
            <div><dt>台账状态</dt><dd>{statusLabels[plan.ledger.status as RemediationStatus] ?? plan.ledger.status}</dd></div>
            <div><dt>动作指纹</dt><dd><code>{plan.ledger.action_fingerprint}</code></dd></div>
          </dl>}
          {plan.status === 'unknown_needs_reconcile' && <p>请核对台账与执行记录，再决定如何处理。</p>}
        </div>}
        {plan.audit.length > 0 && <details className="remediation-audit">
          <summary>审计记录 · {plan.audit.length} 条</summary>
          <ol>{plan.audit.map(({ event, detail, at }, index) => <li key={`${at}-${index}`}>
            <time dateTime={at}>{new Date(at).toLocaleString()}</time>
            <code>{event}</code>
            <span>{detail}</span>
          </li>)}</ol>
        </details>}
      </>}
    </div>
    {plan && chunkId && <RunbookDrawer key={chunkId} remediationId={plan.remediation_id} chunkId={chunkId} close={() => setChunkId('')} />}
  </section>
}
