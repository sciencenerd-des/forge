import LocalModel from './LocalModel'
import { useEffect, useState } from 'react'
import type { ControlPlaneClient, ProjectSummary, WatchReceipt, WatchSchedule } from '../lib/control-plane'

export default function RepoWatch({ client, projects }: {
  client: ControlPlaneClient
  projects: ProjectSummary[]
}) {
  const [project, setProject] = useState('')
  const [receipts, setReceipts] = useState<WatchReceipt[]>([])
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [plans, setPlans] = useState<WatchSchedule[]>([])
  const [scheduleDraft, setScheduleDraft] = useState<{ localTime: string; zone: string } | null>(null)
  const [defaultZone] = useState(() => Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC')
  const [plansReady, setPlansReady] = useState(false)
  const [scheduleBusy, setScheduleBusy] = useState(false)
  const [scheduleStatus, setScheduleStatus] = useState('')
  const [historyError, setHistoryError] = useState(false)
  const [pending, setPending] = useState<{ project: string; id: string } | null>(null)
  useEffect(() => {
    let active = true
    const refresh = () => {
      void client.listWatchReceipts().then((rows) => {
        if (active) {
          setReceipts((current) => mergeReceipts(current, rows))
          setHistoryError(false)
        }
      }).catch(() => {
        if (active) setHistoryError(true)
      })
    }
    refresh()
    void client.listWatchSchedules().then((rows) => {
      if (active) {
        setPlans(rows)
        setPlansReady(true)
      }
    }).catch(() => {
      if (active) setScheduleStatus('Could not load daily schedules.')
    })
    const timer = window.setInterval(refresh, 15_000)
    return () => { active = false; window.clearInterval(timer) }
  }, [client])

  async function updateSchedule(disable = false) {
    setScheduleBusy(true)
    setScheduleStatus('')
    try {
      if (disable) {
        await client.removeWatchSchedule(project)
        setPlans((rows) => rows.filter((row) => row.project_id !== project))
        setScheduleDraft(null)
        setScheduleStatus('Daily check disabled.')
      } else {
        const row = await client.saveWatchSchedule(project, localTime, zone)
        setPlans((rows) => [...rows.filter((item) => item.project_id !== project), row])
        setScheduleDraft(null)
        setScheduleStatus('Daily check saved.')
      }
    } catch {
      setScheduleStatus('Could not confirm the schedule change. Check the time zone or reopen Tasks.')
    } finally {
      setScheduleBusy(false)
    }
  }

  const activePlan = plans.find((row) => row.project_id === project)
  const localTime = scheduleDraft?.localTime ?? activePlan?.local_time ?? '09:00'
  const zone = scheduleDraft?.zone ?? activePlan?.zone ?? defaultZone

  async function run() {
    const attempt = pending ?? { project, id: crypto.randomUUID() }
    setPending(attempt)
    setBusy(true)
    setError('')
    try {
      const row = await client.checkRepo(attempt.project, attempt.id)
      setReceipts((rows) => mergeReceipts([row], rows))
      setPending(null)
    } catch {
      setError('Could not confirm the check. Retry uses the same request so it will not create a second receipt.')
    } finally {
      setBusy(false)
    }
  }
  return <section aria-label="Repo Watch" className="space-y-4 p-4">
    <p>Read-only Git checks for an existing checkout. This does not run the project test suite.</p>
    <label className="block">Registered project
      <select className="ml-2 rounded border p-2" value={project} disabled={busy || pending !== null || scheduleBusy} onChange={(e) => {
        setProject(e.target.value)
        setScheduleDraft(null)
        setScheduleStatus('')
      }}>
        <option value="">Choose a project</option>
        {projects.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
      </select>
    </label>
    <button className="rounded bg-amber-300 p-2 text-black disabled:opacity-50"
      disabled={!project || busy} onClick={() => void run()}>{busy ? 'Checking…' : pending ? 'Retry check' : 'Run now'}</button>
    {error && <p role="alert">{error}</p>}
    {pending && !busy && <button type="button" className="ml-2 underline" onClick={() => {
      setPending(null)
      setError('The previous request may still have saved a receipt.')
    }}>Stop retrying</button>}
    <fieldset className="space-y-2 border border-slate-600 p-3" disabled={scheduleBusy || !plansReady}>
      <legend>Daily schedule</legend>
      <p>Runs while Forge is available. After downtime, only the latest missed occurrence is eligible and will be labeled deferred.</p>
      {activePlan && <p>Enabled at {activePlan.local_time} ({activePlan.zone})</p>}
      <label className="block">Local time <input className="rounded border p-1" type="time" value={localTime}
        onChange={(e) => setScheduleDraft({ localTime: e.target.value, zone })} required /></label>
      <label className="block">IANA time zone <input className="rounded border p-1" value={zone}
        onChange={(e) => setScheduleDraft({ localTime, zone: e.target.value })} required /></label>
      <button className="rounded border p-2 disabled:opacity-50" disabled={!project || !localTime || !zone.trim()}
        onClick={() => void updateSchedule()}>Save daily check</button>
      {activePlan && <button className="ml-2 underline" onClick={() => void updateSchedule(true)}>Disable daily check</button>}
      {scheduleStatus && <p role="status">{scheduleStatus}</p>}
    </fieldset>
    <LocalModel client={client} receipts={receipts} />
    <h2 className="text-lg font-bold">Saved receipts</h2>
    {historyError && <p role="status">Could not load saved history.</p>}
    {!historyError && receipts.length === 0 && <p>No saved receipts.</p>}
    <ul aria-live="polite" className="space-y-3">
      {receipts.map((row) => <li key={row.id} className="rounded border border-slate-600 p-3">
        <p>{projects.find((item) => item.id === row.project_id)?.name ?? 'Registered project'} · {row.status}
          {' · '}<time dateTime={row.created_at}>{new Date(row.created_at).toLocaleString()}</time></p>
        {row.scheduled_for && <p>Scheduled for {new Date(row.scheduled_for).toLocaleString()}
          {row.deferred ? ' · Deferred' : ''}</p>}
        {row.commit && <code className="break-all">{row.commit}</code>}
        {row.reason && <p>{row.reason}</p>}
        {row.checks.length > 0 && <ul>{row.checks.map((check) => (
          <li key={check.name}>{check.name}: exit {check.exit_code}</li>
        ))}</ul>}
      </li>)}
    </ul>
  </section>
}

function mergeReceipts(preferred: WatchReceipt[], additional: WatchReceipt[]): WatchReceipt[] {
  return Array.from(new Map([...additional, ...preferred].map((row) => [row.id, row])).values())
    .sort((a, b) => b.created_at.localeCompare(a.created_at))
    .slice(0, 100)
}
