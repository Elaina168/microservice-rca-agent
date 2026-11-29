export const eventTypes = [
  'run_started', 'baseline_initialized', 'step_planned', 'tool_called',
  'tool_validation_error', 'duplicate_call_intercepted', 'evidence_registered',
  'ranking_updated', 'citation_intercepted', 'budget_triggered', 'run_completed', 'run_failed',
] as const

export type Run = {
  run_id: string
  case_id: string
  mode: 'replay' | 'live'
  status: 'running' | 'completed' | 'failed'
  model: string
  error_message: string | null
  usage: { steps_used: number; tool_calls_count: number; duration_s: number }
}

export type InvestigationEvent = {
  seq: number
  step: number
  timestamp: string
  event_type: typeof eventTypes[number]
  payload: {
    thought?: string
    planned_tools?: string[]
    tool?: string
    args?: Record<string, unknown>
    ok?: boolean
    duration_ms?: number
    truncated?: boolean
    registered_evidence_ids?: string[]
    new_evidence_ids?: string[]
    existing_evidence_ids?: string[]
    valid_evidence_ids?: string[]
    items?: { evidence_id: string; summary: string }[]
    baseline_top_services?: string[]
    previous_top5?: string[]
    current_top5?: string[]
    stop_reason?: string
    stop_detail?: string
    error?: string
    reason?: string
    violations?: string[]
  }
}

export type Citations = { evidence_ids: string[] }
export type Report = {
  stop_reason: string
  stop_detail: string
  rank_changes: {
    service: string; baseline_rank: number | null; final_rank: number
    delta: number | null; direction: 'up' | 'down' | 'unchanged' | 'new'
  }[]
  service_rankings: (Citations & {
    service: string; rationale: string; fault_type: string; confidence: string
  })[]
  observations: (Citations & { statement: string; polarity: string; service: string | null })[]
  unverified_mechanisms: (Citations & { mechanism: string; missing_evidence: string })[]
  data_coverage_notes: string[]
}

export type RawEvidence = {
  raw_file: string
  records: Record<string, unknown>[]
  window_stats: Record<string, unknown>
  note: string | null
  evidence: {
    summary: string
    locator: { modality: string; zero_match: boolean }
    time_window: { start: number; end: number; inject_time: number | null }
  }
}

export type RemediationStatus = 'informational' | 'awaiting_approval' | 'succeeded' | 'failed' | 'rejected' | 'unknown_needs_reconcile'

export type Remediation = {
  remediation_id: string
  run_id: string
  status: RemediationStatus
  retrieval_mode: string
  plan_version: number
  plan_sha256: string
  target_service: string
  action_type: string | null
  canonical_params: Record<string, unknown>
  recommendations: (Citations & { text: string; chunk_id: string })[]
  ledger: { status: string; action_fingerprint: string } | null
  audit: { event: string; detail: string; at: string }[]
  decision: { approved: boolean; comment: string } | null
}

export type RunbookChunk = {
  chunk_id: string
  doc_id: string
  section_title: string
  text: string
  lexical_score: number | null
  vector_score: number | null
  rrf_score: number | null
}

export type EvalSummary = {
  phase2_benchmark: {
    split: string
    n_cases: number
    frozen_note: string
    methods: {
      method: string
      label: string
      n_cases: number
      ac1_hits: number
      ac1_rate: number
      ac3_hits: number
      ac3_rate: number
      ac5_hits: number
      ac5_rate: number
      avg5: number
      wall_time_mean_s: number
      wall_time_p95_s: number
      tokens_mean: number
      cost_mean_usd: number
      tool_calls_mean: number
      steps_mean: number
      stop_reasons: Record<string, number>
    }[]
    paired_comparisons: {
      comparison: string
      n_improved: number
      n_tied: number
      n_degraded: number
    }[]
    strict_citations: {
      method: string
      label: string
      n_cases: number
      unique_verified: number
      unique_total: number
      unique_rate: number
      claim_refs_verified: number
      claim_refs_total: number
      claim_refs_rate: number
    }[]
  }
  evidence_quality: {
    phase2_holdout_audit: {
      n_cases: number
      reviewed_total: number
      supported_total: number
      disputed_total: number
      support_rate: number
      protocol: string
    }
    phase4_batch1_dev_audit: {
      baseline_commit: string
      sample_case_ids: string[]
      before: {
        n_cases: number
        reviewed_total: number
        supported_total: number
        disputed_total: number
        support_rate: number
        per_case: { case_id: string; reviewed: number; supported: number; disputed: number }[]
      }
      after: {
        n_cases: number
        reviewed_total: number
        supported_total: number
        disputed_total: number
        support_rate: number
        per_case: { case_id: string; reviewed: number; supported: number; disputed: number }[]
      }
      delta_support_rate: number
    }
  }
  rag_ablation: {
    dataset_version: string
    embedding_model: string
    embedding_revision: string
    answerable_total: number
    out_of_scope_total: number
    rerank_degradation_verified: boolean
    default_strategy_decision: string
    decision_rationale: string
    configs: {
      config: string
      description: string
      answerable_total: number
      recall_at_3: number
      recall_at_5: number
      mrr_at_5: number
      false_refusals: number
      false_refusal_rate: number
      out_of_scope_total: number
      true_refusals: number
      true_refusal_rate: number
      latency_mean_ms: number
      latency_p95_ms: number
    }[]
  }
}

export class ApiError extends Error {
  constructor(readonly status: number, message: string) {
    super(message)
  }
}

export async function api<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch('/api' + path, init)
  if (!response.ok) {
    let message = `请求失败（${response.status}）`
    try {
      const body = await response.json()
      if (typeof body?.detail === 'string') message = body.detail
    } catch (error) {
      if (!(error instanceof SyntaxError)) throw error
    }
    throw new ApiError(response.status, message)
  }
  return response.json() as Promise<T>
}

export const runPath = (id: string) => '/runs/' + encodeURIComponent(id)
