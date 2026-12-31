import { desktop, desktopRequest } from './desktop'

export interface ControlPlaneRun {
  id: string
  project_id: string
  goal_id: string
  provider_id: string | null
  status: string
  current_node: string
  turn: number
  max_turns: number
  lease_owner: string | null
  lease_expires_at: string | null
  heartbeat_at: string | null
}

export type Effort = 'low' | 'medium' | 'high' | 'xhigh'

export interface ExplanationOptions {
  receipt_id: string
  model: string
  effort?: Effort
  budget: number
  generation: number
}

export interface LocalResult {
  status: 'ready' | 'complete' | 'blocked'
  phase: 'connection' | 'receipt' | 'count' | 'generation' | 'validation'
  message: string
  model: string | null
  context: number | null
  reasoning: boolean
  input_tokens: number | null
  completion_tokens: number | null
  finish: 'stop' | 'length' | 'tool_calls' | 'other' | null
  elapsed_ms: number
}

export interface WatchReceipt {
  id: string
  project_id: string
  created_at: string
  status: 'passed' | 'failed' | 'blocked' | 'review_ready'
  reason: string | null
  commit: string | null
  observed_at?: string
  scheduled_for?: string
  deferred?: boolean
  checks: Array<{ name: string; exit_code: number }>
  syntax_errors?: Array<{ attempt: number; path: string; line: number; column: number }> | null
}

export interface InboxSession {
  id: string
  project_id: string
  title: string
  created_at: string
}

export interface InboxEvent {
  sequence: number
  task_id: string
  kind: 'requested' | 'approved' | 'denied' | 'revoked' | 'claim_committed' | 'completed' | 'cancel_requested' | 'interrupted_resolved'
  occurred_at: string
  scope_digest: string
  receipt_status: WatchReceipt['status'] | null
}

export interface InboxEventPage {
  schema_version: 1
  events: InboxEvent[]
  older_before: number | null
}

export type InboxAction = 'repo_watch.check_head.v1' | 'sandbox.pytest_tests.v1' | 'sandbox.coding_goal.v1' | 'review.strata_python.v1' | 'review.strata_python_batch.v1' | 'sandbox.verify_strata_batch.v1'

export interface CodingPreflight {
  digest: string
  input_tokens: number
  output_reserve: number
  model_context: number
  request_limit: number
}

export interface MemoryReference {
  key: PreferenceKey
  revision: number
}

export interface MemorySelection {
  project_id: string
  preferences: MemoryReference[]
}

export interface CodingOptions {
  model: string
  target?: string
  targets?: string[]
  reasoning: string | null
  endpoint?: string
  memory?: MemorySelection
}

export interface VerificationOptions {
  source_review_id: string
}

export interface VerificationScope {
  action: 'sandbox.verify_strata_batch.v1'
  run_id: string
  expires_at: string
  manifest: {
    review_task_id: string
    session_id: string
    project_id: string
    commit: string
    review_approval_digest: string
    review_receipt_sha256: string
    review_candidate_sha256: string
    review_patch_sha256: string
    baseline_sha256: string
    candidate_sha256: string
    candidate_bytes: number
    targets: string[]
    tests_sha256: string
    contract_sha256: string
    limits: Record<string, number>
  }
  baseline_bytes: number
  image_id: string
  command: string
  runner_sha256: string
  limits: Record<string, number>
}

export interface VerificationResult {
  scope_digest: string
  applied: false
  comparison?: 'failure_to_pass' | 'regression' | 'both_passed' | 'both_failed' | null
  runs: {
    phase: 'baseline' | 'candidate'
    status: 'passed' | 'failed' | 'blocked' | 'timeout' | 'no_tests' | 'test_error' | 'invalid'
    reason: string | null
    exit_code: number | null
    container_id: string | null
    cleanup: 'removed' | 'unconfirmed' | 'not_attempted'
    archive_sha256?: string | null
    isolation_config_verified?: boolean | null
  }[]
}

interface CodingScope extends CodingOptions {
  goal: string
  goal_id: string
  run_id: string
  endpoint: string
  provider?: 'strata'
  dialect?: string
  execution?: 'static_review_only' | 'static_batch_review_only'
  candidate_retention?: 'private_sqlite_candidate_24h_v1'
  memory_project?: string
  memory_refs?: string[]
  memory_policy?: 'explicit_revision_projection_v1'
  candidate_runner_sha256: string
  prompt_sha256: string
}

interface CodingReview {
  patch: string
  patch_sha256: string
  candidate_sha256: string
  container_id?: string
  execution?: "not_run"
  syntax?: "compiled"
  input_tokens: number[]
  // Older receipts and the Docker-tested path do not carry this evidence.
  token_usage?: {
    turns: {
      prompt_tokens: number
      completion_tokens: number
      total_tokens: number | null
      total_source: 'reported' | 'derived' | 'unavailable'
    }[]
    total_tokens: number | null
  }
  tools: string[]
}
export interface SandboxScope {
  coding?: CodingScope | null
  verification?: VerificationScope | null
  commit: string
  archive_sha256: string
  archive_bytes: number
  image_id: string | null
  command: string
  runner_sha256: string
  limits: Record<string, number>
}

export interface InboxTask {
  id: string
  session_id: string
  project_id: string
  action: string
  checkout: string
  digest: string
  state: 'pending' | 'approved' | 'denied' | 'revoked' | 'expired' | 'checking' | 'complete'
  created_at: string
  expires_at: string
  decided_at: string | null
  revoked_at: string | null
  completed_at: string | null
  receipt: (WatchReceipt & { review?: CodingReview; verification_result?: VerificationResult; sandbox?: SandboxScope | null; cleanup?: "removed" | "unconfirmed" | "not_attempted" | null }) | null
  sandbox: SandboxScope | null
  claimed_at: string | null
  recover_after: string | null
  recoverable: boolean
}

export interface WatchSchedule {
  revision: string
  paused_at?: string | null
  activity?: {
    state: 'paused' | 'scheduled' | 'pending' | 'passed' | 'failed' | 'blocked' | 'unavailable'
    next_at?: string
    scheduled_for?: string
    observed_at?: string | null
    recorded_at?: string
    deferred?: boolean | null
    receipt_id?: string
    reason?: string | null
  }
  project_id: string
  enabled_since: string
  local_time: string
  zone: string
}

export interface Approval {
  id: string
  run_id: string
  action_type: string
  action_preview: Record<string, unknown>
  risk: 'low' | 'medium' | 'high' | 'critical'
  status: string
  requested_by: string
  expires_at: string
}

export interface RuntimeRun {
  id: string
  project_id: string
  project_name: string
  goal_title: string
  status: string
  current_node: string
  batch: number
  pid: number | null
  updated_at: string | null
  active_task: string | null
  attempt_count: number
  no_progress_count: number
  task_total: number
  task_completed: number
  file_count: number
  test_count: number
  log_tail: string[]
  model: string | null
}

export interface RuntimeSystem {
  control_plane: { status: string; pid: number }
  gateway: { status: string; pid: number | null }
  active_pge_runs: number
}

export interface RuntimeConfig {
  home: string
  workspaces: string
  database: string
  default_project: string
  provider: { base_url: string; model: string; kind: string }
  roles: Record<string, string>
  runtime_profile?: { kind: string; version: string | null; orjson_available: boolean; revision?: string | null; protocol?: number }
}

export interface ProjectSummary {
  id: string
  name: string
  repo_path: string | null
  goal_count: number
  active_goal: string | null
  active_goal_status: string | null
  task_total: number
  task_completed: number
}

export type PreferenceKey = 'export_format' | 'answer_length' | 'code_style' | 'language'
export type PreferenceValue = 'csv' | 'xlsx' | 'json' | 'markdown' | 'concise' | 'balanced' | 'detailed' |
  'readable' | 'minimal' | 'english' | 'bengali' | 'hindi'

export interface ProjectPreference {
  key: PreferenceKey
  value: PreferenceValue | null
  revision: number
  status: 'active' | 'expired' | 'forgotten'
  source: 'manual_owner_selection'
  updated_at: string
  expires_at: string | null
}

export class ControlPlaneClient {
  private readonly baseUrl: string
  private readonly token: string

  constructor(baseUrl = '/api', token = '') {
    this.baseUrl = baseUrl
    this.token = token
  }

  listRuns(): Promise<ControlPlaneRun[]> {
    return this.request('/runs')
  }

  listRuntimeRuns(): Promise<RuntimeRun[]> {
    return this.request('/runtime/runs')
  }

  getRuntimeSystem(): Promise<RuntimeSystem> {
    return this.request('/runtime/system')
  }

  getRuntimeConfig(): Promise<RuntimeConfig> {
    return this.request('/runtime/config')
  }

  listProjects(): Promise<ProjectSummary[]> {
    return this.request('/runtime/projects')
  }

  stopRun(projectId: string): Promise<{ status: string }> {
    return this.request(`/runtime/runs/${encodeURIComponent(projectId)}/stop`, { method: 'POST' })
  }

  startRun(goal: string): Promise<{ status: string; run_id: string; started: boolean; already_running: boolean }> {
    return this.request('/runtime/runs/start', {
      method: 'POST',
      body: JSON.stringify({ goal }),
    })
  }

  async localModel(key: string, options?: ExplanationOptions): Promise<LocalResult> {
    if (desktop) return desktopRequest('/repo-watch/local-model', {
      method: 'POST', body: JSON.stringify(options ?? {}),
    })
    if (this.baseUrl !== '/api' || !['localhost', '127.0.0.1', '[::1]'].includes(location.hostname)) {
      throw new Error('Local console required')
    }
    return this.request('/repo-watch/local-model', {
      method: 'POST', headers: { 'X-Forge-Unsloth': key }, body: JSON.stringify(options ?? {}),
      redirect: 'error', cache: 'no-store', mode: 'same-origin', signal: AbortSignal.timeout(125000),
    })
  }

  private preferencePath(project: string, key?: PreferenceKey): string {
    if (!/^[a-zA-Z0-9_-]{1,64}$/.test(project) || (!desktop &&
      (this.baseUrl !== '/api' || !['localhost', '127.0.0.1', '[::1]'].includes(location.hostname)))) {
      throw new Error('Private registered local project required.')
    }
    return '/memory/projects/' + project + (key ? '/' + key : '')
  }

  listPreferences(project: string): Promise<ProjectPreference[]> {
    return this.request(this.preferencePath(project))
  }

  savePreference(project: string, key: PreferenceKey, value: PreferenceValue, expectedRevision: number, days: number | null): Promise<ProjectPreference> {
    return this.request(this.preferencePath(project, key), {
      method: 'PUT', body: JSON.stringify({ value, expected_revision: expectedRevision, expires_in_days: days }),
    })
  }

  forgetPreference(project: string, key: PreferenceKey, expectedRevision: number): Promise<ProjectPreference> {
    return this.request(this.preferencePath(project, key) + '?expected_revision=' + expectedRevision, { method: 'DELETE' })
  }

  listWatchSchedules(): Promise<WatchSchedule[]> {
    return this.request('/repo-watch/schedules')
  }

  saveWatchSchedule(projectId: string, localTime: string, zone: string, revision?: string): Promise<WatchSchedule> {
    return this.request(`/repo-watch/projects/${encodeURIComponent(projectId)}/schedule`, {
      method: 'PUT', body: JSON.stringify({ local_time: localTime, zone, expected_revision: revision }),
    })
  }

  pauseWatchSchedule(plan: WatchSchedule, paused: boolean): Promise<WatchSchedule> {
    return this.request(`/repo-watch/projects/${encodeURIComponent(plan.project_id)}/schedule`, {
      method: 'POST', body: JSON.stringify({ expected_revision: plan.revision, paused }),
    })
  }

  removeWatchSchedule(plan: WatchSchedule): Promise<{ enabled: false }> {
    return this.request(`/repo-watch/projects/${encodeURIComponent(plan.project_id)}/schedule?expected_revision=${encodeURIComponent(plan.revision)}`, {
      method: 'DELETE',
    })
  }

  listWatchReceipts(): Promise<WatchReceipt[]> {
    return this.request('/repo-watch/receipts')
  }

  checkRepo(projectId: string, occurrenceId: string): Promise<WatchReceipt> {
    return this.request(`/repo-watch/projects/${encodeURIComponent(projectId)}/check`, {
      method: 'POST',
      body: JSON.stringify({ occurrence_id: occurrenceId }),
    })
  }

  listApprovals(status?: string): Promise<Approval[]> {
    const query = status ? `?status=${encodeURIComponent(status)}` : ''
    return this.request(`/approvals${query}`)
  }

  decideApproval(id: string, approved: boolean, reason: string): Promise<Approval> {
    return this.request(`/approvals/${encodeURIComponent(id)}/decision`, {
      method: 'POST',
      body: JSON.stringify({ actor: 'web-operator', approved, reason }),
    })
  }

  listInboxSessions(): Promise<InboxSession[]> {
    return this.request('/inbox/sessions')
  }

  createInboxSession(id: string, projectId: string, title: string): Promise<InboxSession> {
    return this.request('/inbox/sessions', { method: 'POST', body: JSON.stringify({ id, project_id: projectId, title }) })
  }

  listInboxTasks(sessionId: string): Promise<InboxTask[]> {
    return this.request(`/inbox/sessions/${encodeURIComponent(sessionId)}/tasks`)
  }

  listInboxEvents(sessionId: string): Promise<InboxEventPage> {
    return this.request(`/inbox/sessions/${encodeURIComponent(sessionId)}/events`)
  }

  createInboxTask(sessionId: string, id: string, action: InboxAction, options?: CodingOptions | VerificationOptions): Promise<InboxTask> {
    return this.request(`/inbox/sessions/${encodeURIComponent(sessionId)}/tasks`, { method: 'POST', body: JSON.stringify({ id, action, ...options }) })
  }

  decideInboxTask(sessionId: string, taskId: string, digest: string, approved: boolean): Promise<InboxTask> {
    return this.request(`/inbox/sessions/${encodeURIComponent(sessionId)}/tasks/${encodeURIComponent(taskId)}/decision`,
      { method: 'POST', body: JSON.stringify({ digest, approved }) })
  }

  revokeInboxTask(sessionId: string, taskId: string, digest: string): Promise<InboxTask> {
    return this.request(`/inbox/sessions/${encodeURIComponent(sessionId)}/tasks/${encodeURIComponent(taskId)}/revoke`,
      { method: 'POST', body: JSON.stringify({ digest }) })
  }

  recoverInboxTask(sessionId: string, taskId: string, digest: string): Promise<InboxTask> {
    return this.request(`/inbox/sessions/${encodeURIComponent(sessionId)}/tasks/${encodeURIComponent(taskId)}/recover`,
      { method: 'POST', body: JSON.stringify({ digest }) })
  }

  runInboxTask(sessionId: string, taskId: string, digest: string): Promise<InboxTask> {
    return this.request(`/inbox/sessions/${encodeURIComponent(sessionId)}/tasks/${encodeURIComponent(taskId)}/run`,
      { method: 'POST', body: JSON.stringify({ digest }) })
  }

  checkCoding(session: string, task: string, digest: string, key: string, provider: 'unsloth' | 'strata' = 'unsloth'): Promise<CodingPreflight> {
    return this.codingRequest<CodingPreflight>(session, task, digest, key, provider, 'preflight', 40000)
  }

  runCoding(session: string, task: string, digest: string, key: string, provider: 'unsloth' | 'strata' = 'unsloth'): Promise<InboxTask> {
    return this.codingRequest<InboxTask>(session, task, digest, key, provider, 'code', 370000)
  }

  private async codingRequest<T>(
    session: string, task: string, digest: string, key: string,
    provider: 'unsloth' | 'strata', action: 'preflight' | 'code', timeout: number,
  ): Promise<T> {
    if (desktop) return desktopRequest(
      '/inbox/sessions/' + encodeURIComponent(session) + '/tasks/' + encodeURIComponent(task) + '/' + action,
      { method: 'POST', body: JSON.stringify({ digest }) }, provider,
    )
    if (this.baseUrl !== '/api' || !['localhost', '127.0.0.1', '[::1]'].includes(location.hostname)) {
      throw new Error('Local console required')
    }
    const path = '/inbox/sessions/' + encodeURIComponent(session) + '/tasks/' + encodeURIComponent(task)
    return this.request(path + '/' + action, {
      method: 'POST', headers: { [provider === 'strata' ? 'X-Forge-Strata' : 'X-Forge-Unsloth']: key }, body: JSON.stringify({ digest }),
      redirect: 'error', mode: 'same-origin', signal: AbortSignal.timeout(timeout),
    })
  }

  cancelCoding(session: string, task: string, digest: string): Promise<InboxTask> {
    return this.request("/inbox/sessions/" + encodeURIComponent(session) + "/tasks/" + encodeURIComponent(task) + '/cancel',
      { method: 'POST', body: JSON.stringify({ digest }) })
  }

  private async request<T>(path: string, init: RequestInit = {}): Promise<T> {
    if (desktop) return desktopRequest<T>(path, init)
    const isPost = (init.method ?? 'GET').toUpperCase() === 'POST'
    const timeoutMs = path.endsWith('/code')
      ? 370000
      : path.endsWith('/preflight')
        ? 40000
        : path.endsWith('/run')
          ? 200000
          : path.includes('/local-model')
            || (isPost && (path.endsWith('/tasks') || path.endsWith('/check') || path === '/runtime/runs/start'))
          ? 125000
          : 15000
    const timeout = AbortSignal.timeout(timeoutMs)
    const signal = init.signal ? AbortSignal.any([timeout, init.signal]) : timeout
    const response = await fetch(`${this.baseUrl}${path}`, {
      ...init,
      redirect: 'error',
      cache: 'no-store',
      signal,
      headers: {
        ...(this.token ? { Authorization: `Bearer ${this.token}` } : {}),
        'Content-Type': 'application/json',
        ...init.headers,
      },
    })
    if (!response.ok) {
      const body = await response.json().catch(() => ({}))
      const detail = body && typeof body === 'object' ? (body as { detail?: unknown }).detail : undefined
      const message = typeof detail === 'string' && detail ? detail.slice(0, 500) : 'Request rejected'
      throw new Error(`${message} (HTTP ${response.status})`)
    }
    return response.json() as Promise<T>
  }
}
