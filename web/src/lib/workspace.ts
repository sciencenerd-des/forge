import { useCallback, useEffect, useRef, useState } from 'react'
import { ControlPlaneClient, type InboxSession, type InboxTask } from './control-plane'

export const api = new ControlPlaneClient()
export const gitAction = 'repo_watch.check_head.v1'
export const strataAction = 'review.strata_python.v1'
export const strataBatchAction = 'review.strata_python_batch.v1'
export const codingAction = 'sandbox.coding_goal.v1'
export const testAction = 'sandbox.pytest_tests.v1'
export const verificationAction = 'sandbox.verify_strata_batch.v1'
export function newRequestId() {
  if (typeof crypto.randomUUID === 'function') return crypto.randomUUID()
  // Some system WebViews expose getRandomValues without randomUUID on
  // custom app origins. Preserve the standard version and variant bits.
  const bytes = crypto.getRandomValues(new Uint8Array(16))
  bytes[6] = (bytes[6] & 15) | 64
  bytes[8] = (bytes[8] & 63) | 128
  const hex = Array.from(bytes, (value) => value.toString(16).padStart(2, '0')).join('')
  return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join('-')
}
const dateFormatter = new Intl.DateTimeFormat([], { dateStyle: 'medium', timeStyle: 'short' })
export const date = (stamp: string) => {
  const value = new Date(stamp)
  return Number.isNaN(value.getTime()) ? 'Date unavailable' : dateFormatter.format(value)
}
export const taskName = (task: InboxTask) =>
  task.action === gitAction
    ? 'Git check'
    : task.action === testAction
      ? 'Pinned pytest'
      : task.action === codingAction
        ? 'Python coding'
        : task.action === strataAction
          ? 'Strata review'
          : task.action === strataBatchAction
            ? 'Strata batch review'
            : task.action === verificationAction
              ? 'Verify reviewed candidate'
              : 'Unsupported action'
export function taskState(task: InboxTask) {
  return task.receipt?.status ?? (task.state === 'complete' ? 'Receipt unavailable' : task.state)
}
export const goalUrl = (id: string) => '#goals/' + encodeURIComponent(id)
export const projectUrl = (id: string) => '#goals?project=' + encodeURIComponent(id)
export const describeError = (error: unknown) =>
  error instanceof Error ? error.message : 'Request failed'

export type Goal = InboxSession & { tasks: InboxTask[]; unavailable?: boolean }
// The API lists tasks per session. Bound fan-out and retain healthy sessions if one fails.
export async function listGoals() {
  const sessions = await api.listInboxSessions()
  const rows: Goal[] = []
  let index = 0
  async function worker() {
    while (index < sessions.length) {
      const i = index++
      const session = sessions[i]
      try {
        const tasks = await api.listInboxTasks(session.id)
        rows[i] = {
          ...session,
          tasks: tasks.filter((t) => t.session_id === session.id && t.project_id === session.project_id),
        }
      } catch {
        rows[i] = { ...session, tasks: [], unavailable: true }
      }
    }
  }
  await Promise.all(Array.from({ length: Math.min(4, sessions.length) }, worker))
  return rows
}
export interface Feed<T> {
  data?: T
  error?: string
  refresh: () => Promise<void>
}

// Superseded polls must never put an old approval or receipt back on screen.
export function useFeed<T>(read: () => Promise<T>, interval = 0, enabled = true): Feed<T> {
  const [state, setState] = useState<{ data?: T; error?: string }>({})
  const sequence = useRef(0)
  const intervalRef = useRef(interval)
  intervalRef.current = interval
  const hasLoaded = useRef(false)
  const rescheduleRef = useRef<((delay: number) => void) | null>(null)
  const refresh = useCallback(async () => {
    const id = ++sequence.current
    try {
      const data = await read()
      if (id === sequence.current) setState({ data })
    } catch (err) {
      if (id === sequence.current) setState((last) => ({ ...last, error: describeError(err) }))
    }
  }, [read])
  useEffect(() => {
    if (!enabled) return
    const invalidate = () => {
      sequence.current += 1
    }
    let timer: number | undefined
    let active = true
    const schedule = (delay: number) => {
      if (timer !== undefined) window.clearTimeout(timer)
      if (!active || document.hidden) return
      timer = window.setTimeout(poll, delay)
    }
    rescheduleRef.current = schedule
    const poll = async () => {
      if (!active || document.hidden) return
      await refresh()
      hasLoaded.current = true
      if (active && intervalRef.current) schedule(intervalRef.current)
    }
    const onVisibility = () => {
      if (!document.hidden && active) {
        schedule(0)
      } else if (timer !== undefined) {
        window.clearTimeout(timer)
        timer = undefined
      }
    }
    document.addEventListener('visibilitychange', onVisibility)
    schedule(hasLoaded.current && intervalRef.current ? intervalRef.current : 0)
    return () => {
      active = false
      rescheduleRef.current = null
      invalidate()
      document.removeEventListener('visibilitychange', onVisibility)
      if (timer !== undefined) window.clearTimeout(timer)
    }
  }, [refresh, enabled])
  useEffect(() => {
    if (!enabled || !hasLoaded.current || document.hidden || !rescheduleRef.current) return
    if (interval) rescheduleRef.current(interval)
  }, [interval, enabled])
  return { ...state, refresh }
}

export function useOperation() {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const running = useRef(false)
  async function perform(work: () => Promise<void>, refresh?: () => Promise<void>) {
    if (running.current) return
    running.current = true
    setBusy(true)
    setError('')
    try {
      await work()
    } catch (e) {
      setError(describeError(e))
    } finally {
      await refresh?.()
      running.current = false
      setBusy(false)
    }
  }
  return { busy, error, perform }
}
