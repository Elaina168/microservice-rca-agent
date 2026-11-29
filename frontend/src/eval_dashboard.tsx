import { useEffect, useState } from 'react'
import { api } from './api'
import type { EvalSummary } from './api'

const pct = (value: number) => `${(value * 100).toFixed(1)}%`
const pairLabels: Record<string, string> = {
  our_agent_vs_baro: '本项目 Agent vs BARO',
  our_agent_vs_oneshot: '本项目 Agent vs 单次摘要',
  our_agent_vs_official_react: '本项目 Agent vs 官方参考 ReAct',
  ablation_with_edges_vs_without_edges: '完整路线 B vs 禁用调用边消融',
}
const ragLabels: Record<string, string> = {
  lexical_only: '纯词法 (PG FTS)',
  vector_only: '纯向量 (pgvector)',
  hybrid_rrf: '双路 Hybrid RRF',
  hybrid_rrf_rerank: 'Hybrid RRF + 精排',
}

export function EvalDashboard() {
  const [summary, setSummary] = useState<EvalSummary>()
  const [error, setError] = useState('')

  useEffect(() => {
    const request = new AbortController()
    api<EvalSummary>('/eval/summary', { signal: request.signal })
      .then(setSummary)
      .catch(err => {
        if (!request.signal.aborted) setError(err instanceof Error ? err.message : String(err))
      })
    return () => request.abort()
  }, [])

  if (error) return <div className="card panel-body error" role="alert">读取评测大盘失败：{error}</div>
  if (!summary) return <div className="card panel-body" role="status">正在加载离线冻结评测归档…</div>

  const { phase2_benchmark: p2, evidence_quality: eq, rag_ablation: rag } = summary
  const ourAgent = p2.methods.find(item => item.method === 'our_agent')
  const ourCit = p2.strict_citations.find(item => item.method === 'our_agent')
  const hybridRag = rag.configs.find(item => item.config === rag.default_strategy_decision)
  const b1 = eq.phase4_batch1_dev_audit

  return <div className="eval-dashboard">
    <section className="case-head">
      <div>
        <div className="case-mode">
          <span className="badge replay">只读冻结归档</span>
          <span className="status completed">零在线调用 · 真实实验数据</span>
        </div>
        <h1>离线评测大盘</h1>
        <p>{p2.frozen_note}</p>
      </div>
      <div className="run-stats">
        <div>
          <strong>{ourAgent ? `${ourAgent.ac1_hits}/${ourAgent.n_cases}` : '—'}</strong>
          <span>盲测 AC@1</span>
        </div>
        <div>
          <strong>{ourCit ? `${ourCit.unique_verified}/${ourCit.unique_total}` : '—'}</strong>
          <span>严格引用回查</span>
        </div>
        <div>
          <strong>{hybridRag ? hybridRag.mrr_at_5.toFixed(4) : '—'}</strong>
          <span>Runbook MRR@5</span>
        </div>
      </div>
    </section>

    <section className="card eval-section" aria-labelledby="p2-table-title">
      <div className="section-head">
        <div>
          <h2 id="p2-table-title">Phase 2 · 18 案盲态留出集 5 路方法对比</h2>
          <p>统一单案 Bubblewrap 只读沙箱与四维硬预算；原始留出集成绩冻结不回改</p>
        </div>
      </div>
      <div className="table-scroll">
        <table>
          <thead>
            <tr>
              <th>方法</th>
              <th>AC@1</th>
              <th>AC@3</th>
              <th>AC@5</th>
              <th>Avg@5</th>
              <th>均值 / P95 耗时</th>
              <th>均值 Token</th>
              <th>单案费用</th>
              <th>均值工具调用</th>
            </tr>
          </thead>
          <tbody>
            {p2.methods.map(row => (
              <tr key={row.method} className={row.method === 'our_agent' ? 'eval-highlight' : undefined}>
                <td><strong>{row.label}</strong></td>
                <td>{row.ac1_hits}/{row.n_cases} ({pct(row.ac1_rate)})</td>
                <td>{row.ac3_hits}/{row.n_cases} ({pct(row.ac3_rate)})</td>
                <td>{row.ac5_hits}/{row.n_cases} ({pct(row.ac5_rate)})</td>
                <td>{row.avg5.toFixed(4)}</td>
                <td>{row.wall_time_mean_s.toFixed(2)}s / {row.wall_time_p95_s.toFixed(2)}s</td>
                <td>{Math.round(row.tokens_mean).toLocaleString()}</td>
                <td>${row.cost_mean_usd.toFixed(6)}</td>
                <td>{row.tool_calls_mean.toFixed(2)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className="panel-body eval-subgrid">
        <div>
          <h3>配对排名比较（18 案）</h3>
          <ul className="eval-list">
            {p2.paired_comparisons.map(item => (
              <li key={item.comparison}>
                <span>{pairLabels[item.comparison] ?? item.comparison}</span>
                <code>改善 {item.n_improved} · 持平 {item.n_tied} · 退步 {item.n_degraded}</code>
              </li>
            ))}
          </ul>
        </div>
        <div>
          <h3>严格自动引用回查</h3>
          <ul className="eval-list">
            {p2.strict_citations.map(item => (
              <li key={item.method}>
                <span>{item.label}</span>
                <code>
                  唯一证据 {item.unique_verified}/{item.unique_total} ({pct(item.unique_rate)}) · 陈述引用 {item.claim_refs_verified}/{item.claim_refs_total}
                </code>
              </li>
            ))}
          </ul>
        </div>
      </div>
    </section>

    <section className="eval-grid">
      <div className="card eval-section" aria-labelledby="audit-p2-title">
        <div className="section-head">
          <div>
            <h2 id="audit-p2-title">Phase 2 留出集人工复核（冻结基线）</h2>
            <p>预选 {eq.phase2_holdout_audit.n_cases} 案逐条核对陈述与原始遥测证据</p>
          </div>
        </div>
        <div className="panel-body">
          <div className="audit-kpi">
            <strong>{eq.phase2_holdout_audit.supported_total} / {eq.phase2_holdout_audit.reviewed_total}</strong>
            <span className="delta up">{pct(eq.phase2_holdout_audit.support_rate)} 支持</span>
            <span className="muted">争议 {eq.phase2_holdout_audit.disputed_total} 条</span>
          </div>
          <p className="muted">{eq.phase2_holdout_audit.protocol}</p>
        </div>
      </div>

      <div className="card eval-section" aria-labelledby="audit-b1-title">
        <div className="section-head">
          <div>
            <h2 id="audit-b1-title">Phase 4 Batch 1 证据质量加固对照</h2>
            <p>未参与改动开发的 3 案开发集独立盲态复核（基线提交 <code>{b1.baseline_commit}</code>）</p>
          </div>
        </div>
        <div className="panel-body">
          <div className="audit-kpi">
            <strong>{b1.before.supported_total}/{b1.before.reviewed_total} → {b1.after.supported_total}/{b1.after.reviewed_total}</strong>
            <span className="delta up">+{ (b1.delta_support_rate * 100).toFixed(2) }pp</span>
            <span className="muted">{pct(b1.before.support_rate)} → {pct(b1.after.support_rate)}</span>
          </div>
          <div className="table-scroll">
            <table>
              <thead>
                <tr><th>开发集案例</th><th>加固前支持率</th><th>加固后支持率</th></tr>
              </thead>
              <tbody>
                {b1.sample_case_ids.map(caseId => {
                  const pre = b1.before.per_case.find(item => item.case_id === caseId)
                  const post = b1.after.per_case.find(item => item.case_id === caseId)
                  return (
                    <tr key={caseId}>
                      <td><code>{caseId}</code></td>
                      <td>{pre ? `${pre.supported}/${pre.reviewed} (${pct(pre.supported / pre.reviewed)})` : '—'}</td>
                      <td>{post ? `${post.supported}/${post.reviewed} (${pct(post.supported / post.reviewed)})` : '—'}</td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </section>

    <section className="card eval-section" aria-labelledby="rag-table-title">
      <div className="section-head">
        <div>
          <h2 id="rag-table-title">Phase 4 Batch 3 · Runbook 28+8 四路检索消融</h2>
          <p>
            真实 PostgreSQL 16 + pgvector · 向量模型 <code>{rag.embedding_model}</code>（{rag.answerable_total} 道可回答 + {rag.out_of_scope_total} 道超范围拒答）。Recall 为逐题相关条款找回比例的平均值。
          </p>
        </div>
      </div>
      <div className="table-scroll">
        <table>
          <thead>
            <tr>
              <th>检索策略</th>
              <th>Recall@3</th>
              <th>Recall@5</th>
              <th>MRR@5</th>
              <th>可答误拒</th>
              <th>超范围拒答</th>
              <th>均值 / P95 延迟</th>
            </tr>
          </thead>
          <tbody>
            {rag.configs.map(row => (
              <tr key={row.config} className={row.config === rag.default_strategy_decision ? 'eval-highlight' : undefined}>
                <td>
                  <strong>{ragLabels[row.config] ?? row.config}</strong>
                  {row.config === rag.default_strategy_decision && <span className="badge live eval-tag">默认线上</span>}
                  <div className="muted eval-desc">{row.description}</div>
                </td>
                <td>{pct(row.recall_at_3)}</td>
                <td>{pct(row.recall_at_5)}</td>
                <td><strong>{row.mrr_at_5.toFixed(4)}</strong></td>
                <td>{row.false_refusals}/{row.answerable_total}</td>
                <td>{row.true_refusals}/{row.out_of_scope_total} ({pct(row.true_refusal_rate)})</td>
                <td>{row.latency_mean_ms.toFixed(2)}ms / {row.latency_p95_ms.toFixed(2)}ms</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className="panel-body">
        <div className="verdict">
          <strong>实验选型结论（{rag.default_strategy_decision}）</strong>
          <p>{rag.decision_rationale}</p>
          <p className="muted">
            补充观察：纯向量检索在 8 道超范围题上实现 8/8 拒答，而纯词法受通用运维词重合影响为 0/8，双路 Hybrid RRF 为 5/8；精排超时自动降级（<code>rerank_degraded=true</code>）已通过测试验证。
          </p>
        </div>
      </div>
    </section>
  </div>
}
