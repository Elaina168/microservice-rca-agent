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
    throw new Error(message)
  }
  return response.json() as Promise<T>
}

export const runPath = (id: string) => '/runs/' + encodeURIComponent(id)
