import { useEffect, useState } from 'react'
import type { ControlPlaneClient, ProjectSummary, WatchReceipt } from '../lib/control-plane'

export default function RepoWatch({ client, projects }: {
  client: ControlPlaneClient
  projects: ProjectSummary[]
}) {
  const [project, setProject] = useState('')
  const [receipts, setReceipts] = useState<WatchReceipt[]>([])
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [historyError, setHistoryError] = useState(false)
  const [pending, setPending] = useState<{ project: string; id: string } | null>(null)
  useEffect(() => {
    let canceled = false
    void client.listWatchReceipts().then((rows) => {
      if (!canceled) setReceipts((current) => mergeReceipts(current, rows))
    }).catch(() => {
      if (!canceled) setHistoryError(true)
    })
    return () => { canceled = true }
  }, [client])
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
      <select className="ml-2 rounded border p-2" value={project} disabled={busy || pending !== null} onChange={(e) => setProject(e.target.value)}>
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
    <h2 className="text-lg font-bold">Saved receipts</h2>
    {historyError && <p role="status">Could not load saved history.</p>}
    {!historyError && receipts.length === 0 && <p>No saved receipts.</p>}
    <ul aria-live="polite" className="space-y-3">
      {receipts.map((row) => <li key={row.id} className="rounded border border-slate-600 p-3">
        <p>{projects.find((item) => item.id === row.project_id)?.name ?? 'Registered project'} · {row.status}
          {' · '}<time dateTime={row.created_at}>{new Date(row.created_at).toLocaleString()}</time></p>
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
