import { invoke, isTauri } from '@tauri-apps/api/core'

export const desktop = isTauri()

export interface DesktopStatus {
  state: 'ready' | 'stopped' | 'starting' | 'blocked'
  message: string
  config_path: string
}

export const desktopStatus = () => invoke<DesktopStatus>('desktop_status')
export const desktopStart = () => invoke<DesktopStatus>('desktop_start')
export const desktopStop = () => invoke<DesktopStatus>('desktop_stop')

type Provider = 'strata' | 'unsloth'
type BridgeRequest = { op: string } & Record<string, unknown>
const reads = new Map([
  ['/runtime/system', 'system'], ['/runtime/config', 'config'],
  ['/runtime/projects', 'projects'], ['/runtime/runs', 'runs'],
  ['/approvals?status=pending', 'approvals'], ['/inbox/sessions', 'sessions'],
  ['/repo-watch/receipts', 'receipts'], ['/repo-watch/schedules', 'schedules'],
])
const taskActions: Record<string, string> = {
  decision: 'decide', revoke: 'revoke', recover: 'recover',
  run: 'run', preflight: 'preflight', code: 'code', cancel: 'cancel',
}

function operation(path: string, init: RequestInit, provider?: Provider): BridgeRequest {
  const method = init.method ?? 'GET'
  const read = method === 'GET' && reads.get(path)
  if (read) return { op: read }
  const body: unknown = typeof init.body === 'string' ? JSON.parse(init.body) : undefined
  if (method === 'POST' && path === '/inbox/sessions') return { op: 'create_session', body }
  if (method === 'POST' && path === '/repo-watch/local-model') return { op: 'local_model', body }
  const events = /^\/inbox\/sessions\/([^/]+)\/events$/.exec(path)
  if (method === 'GET' && events) return { op: 'events', session: events[1] }
  const task = /^\/inbox\/sessions\/([^/]+)\/tasks(?:\/([^/]+)\/([^/]+))?$/.exec(path)
  if (task) {
    const [, session, id, action] = task
    if (!id && method === 'GET') return { op: 'tasks', session }
    if (!id && method === 'POST') return { op: 'create_task', session, body }
    if (method === 'POST' && Object.hasOwn(taskActions, action))
      return { op: 'task', operation: taskActions[action], session, task: id, body, provider }
  }
  const memory = /^\/memory\/projects\/([a-zA-Z0-9_-]{1,64})(?:\/(export_format|answer_length|code_style|language)(?:\?expected_revision=([1-9][0-9]{0,9}))?)?$/.exec(path)
  if (memory && !provider) {
    const [, project, key, revision] = memory
    if (!key && method === 'GET') return { op: 'preferences', project }
    if (key && !revision && method === 'PUT') return { op: 'save_preference', project, key, body }
    if (key && revision && method === 'DELETE' && Number(revision) <= 2147483646)
      return { op: 'forget_preference', project, key, expected_revision: Number(revision) }
  }
  const remove = /^\/repo-watch\/projects\/([a-zA-Z0-9_-]+)\/schedule\?expected_revision=([a-f0-9-]{36})$/.exec(path)
  if (remove && method === 'DELETE' && !provider)
    return { op: 'remove_schedule', project: remove[1], expected_revision: remove[2] }
  const repo = /^\/repo-watch\/projects\/([a-zA-Z0-9_-]+)\/(schedule|check)$/.exec(path)
  if (repo) {
    const [, project, action] = repo
    if (action === 'schedule' && method === 'PUT') return { op: 'save_schedule', project, body }
    if (action === 'schedule' && method === 'POST' && !provider && body && typeof body === 'object'
      && 'expected_revision' in body && 'paused' in body)
      return { op: 'pause_schedule', project, expected_revision: body.expected_revision, paused: body.paused }
    if (action === 'check' && method === 'POST') return { op: 'check_repo', project, body }
  }
  throw new Error('This operation is unavailable in the desktop console.')
}

export async function desktopRequest<T>(path: string, init: RequestInit = {}, provider?: Provider): Promise<T> {
  let reply: { status: number; body: T & { detail?: unknown } }
  try {
    reply = await invoke('desktop_request', { request: operation(path, init, provider) })
  } catch (error) {
    throw new Error(typeof error === 'string' ? error : 'Desktop control plane unavailable.', { cause: error })
  }
  if (reply.status >= 400) {
    const body = reply.body && typeof reply.body === 'object' ? reply.body : {}
    const detail = (body as { detail?: unknown }).detail
    const message = typeof detail === 'string' && detail ? detail.slice(0, 500) : 'Local runtime rejected the request.'
    throw new Error(`${message} (HTTP ${reply.status})`)
  }
  return reply.body
}
