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
  useEffect(() => {
    let canceled = false
    void client.listWatchReceipts().then((rows) => {
      if (!canceled) setReceipts(rows)
    }).catch(() => {
      if (!canceled) setError('Could not load saved receipts.')
    })
    return () => { canceled = true }
  }, [client])
  async function run() {
    setBusy(true)
    setError('')
    try {
      const row = await client.checkRepo(project, crypto.randomUUID())
      setReceipts((rows) => [row, ...rows.filter((item) => item.id !== row.id)].slice(0, 100))
    } catch {
      setError('Could not confirm the check. Reopen Tasks to look for a saved receipt.')
    } finally {
      setBusy(false)
    }
  }
  return <section aria-label="Repo Watch" className="space-y-4 p-4">
    <p>Read-only Git checks for an existing checkout. This does not run the project test suite.</p>
    <label className="block">Registered project
      <select className="ml-2 rounded border p-2" value={project} onChange={(e) => setProject(e.target.value)}>
        <option value="">Choose a project</option>
        {projects.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
      </select>
    </label>
    <button className="rounded bg-amber-300 p-2 text-black disabled:opacity-50"
      disabled={!project || busy} onClick={() => void run()}>{busy ? 'Checking…' : 'Run now'}</button>
    {error && <p role="alert">{error}</p>}
    <h2 className="text-lg font-bold">Saved receipts</h2>
    {receipts.length === 0 && <p>No saved receipts.</p>}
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
