import { useEffect, useRef, useState } from 'react'
import type { ControlPlaneClient, InboxAction, InboxSession, InboxTask, ProjectSummary } from '../lib/control-plane'

export default function TaskInbox({ client, projects }: { client: ControlPlaneClient; projects: ProjectSummary[] }) {
  const [sessions, setSessions] = useState<InboxSession[]>([])
  const [selected, setSelected] = useState('')
  const [tasks, setTasks] = useState<InboxTask[]>([])
  const [project, setProject] = useState('')
  const [title, setTitle] = useState('')
  const [busy, setBusy] = useState(false)
  const [runningId, setRunningId] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const sessionRequest = useRef<{ id: string; project: string; title: string } | null>(null)
  const taskRequest = useRef<{ id: string; session: string; action: InboxAction } | null>(null)
  const current = sessions.find(s => s.id === selected)

  useEffect(() => {
    let alive = true
    client.listInboxSessions().then(rows => {
      if (!alive) return
      setSessions(rows)
      setLoading(rows.length > 0)
      setSelected(previous => previous || rows[0]?.id || '')
    }).catch(e => { if (alive) setError(String(e)) })
    return () => { alive = false }
  }, [client])

  useEffect(() => {
    let alive = true
    if (selected) client.listInboxTasks(selected).then(rows => {
      if (alive) { setTasks(rows); setLoading(false) }
    }).catch(e => { if (alive) { setError(String(e)); setLoading(false) } })
    return () => { alive = false }
  }, [client, selected])

  const checking = tasks.some(task => task.state === 'checking')
  useEffect(() => {
    if (!selected || !checking || busy) return
    let alive = true
    const interval = window.setInterval(() => {
      client.listInboxTasks(selected).then(rows => { if (alive) setTasks(rows) }).catch(() => { /* manual refresh remains available */ })
    }, 3000)
    return () => { alive = false; window.clearInterval(interval) }
  }, [client, selected, checking, busy])

  async function perform(work: () => Promise<void>) {
    setBusy(true)
    setError('')
    try { await work() } catch (e) { setError(String(e)) } finally { setBusy(false) }
  }

  function changeSession(id: string) {
    setTasks([])
    setLoading(Boolean(id))
    setSelected(id)
  }

  async function createSession() {
    if (!project || !title.trim()) return
    await perform(async () => {
      const prior = sessionRequest.current
      const request = prior?.project === project && prior.title === title.trim() ? prior :
        { id: crypto.randomUUID(), project, title: title.trim() }
      sessionRequest.current = request
      const created = await client.createInboxSession(request.id, project, request.title)
      sessionRequest.current = null
      setTitle('')
      setSessions(rows => [created, ...rows.filter(row => row.id !== created.id)])
      changeSession(created.id)
    })
  }

  async function requestCheck(action: InboxAction) {
    await perform(async () => {
      const request = taskRequest.current?.session === selected && taskRequest.current.action === action ? taskRequest.current :
        { id: crypto.randomUUID(), session: selected, action }
      taskRequest.current = request
      const created = await client.createInboxTask(selected, request.id, action)
      taskRequest.current = null
      setTasks(rows => [created, ...rows.filter(row => row.id !== created.id)])
    })
  }

  async function transition(task: InboxTask, action: 'approve' | 'deny' | 'run' | 'revoke' | 'recover') {
    if (action === 'run' && task.sandbox) setRunningId(task.id)
    await perform(async () => {
      const changed = action === 'run' ? await client.runInboxTask(task.session_id, task.id, task.digest) :
        action === 'recover' ? await client.recoverInboxTask(task.session_id, task.id, task.digest) :
        action === 'revoke' ? await client.revokeInboxTask(task.session_id, task.id, task.digest) :
        await client.decideInboxTask(task.session_id, task.id, task.digest, action === 'approve')
      setTasks(rows => rows.map(row => row.id === changed.id ? changed : row))
    })
    setRunningId(null)
  }

  return <section className="panel rounded-xl p-5 mb-5" aria-labelledby="inbox-heading">
    <div className="mb-4">
      <h2 id="inbox-heading" className="text-xl font-semibold text-slate-100">Session inbox</h2>
      <p className="text-sm text-slate-400">Save work for later. Approve a fixed local Git check or an offline, commit-pinned pytest run in Docker. No model, PGE worker, network, host shell fallback or background schedule.</p>
    </div>
    {error && <p role="alert" className="text-sm text-red-400 mb-3">{error}</p>}
    <form className="flex flex-wrap items-end gap-3 mb-4" onSubmit={e => { e.preventDefault(); void createSession() }}>
      <label className="text-sm text-slate-300">Project
        <select aria-label="Session project" className="block bg-slate-900 border border-slate-700 rounded p-2" value={project} onChange={e => setProject(e.target.value)} disabled={busy}>
          <option value="">Select registered checkout</option>
          {projects.filter(p => p.repo_path).map(p => <option key={p.id} value={p.id}>{p.name}</option>)}
        </select>
      </label>
      <label className="text-sm text-slate-300">Session title
        <input aria-label="Session title" className="block bg-slate-900 border border-slate-700 rounded p-2" value={title} maxLength={120} onChange={e => setTitle(e.target.value)} disabled={busy} />
      </label>
      <button disabled={busy || !project || !title.trim()} className="bg-blue-700 rounded px-4 py-2 disabled:opacity-50" type="submit">Create session</button>
    </form>
    <div className="flex flex-wrap items-end gap-3 mb-4">
      <label className="text-sm text-slate-300">Reopen saved session
        <select aria-label="Saved session" value={selected} onChange={e => changeSession(e.target.value)} disabled={busy} className="block bg-slate-900 border border-slate-700 rounded p-2">
          <option value="">Select session</option>
          {sessions.map(s => <option key={s.id} value={s.id}>{s.title}</option>)}
        </select>
      </label>
      <button disabled={busy || loading || !current} className="bg-slate-700 rounded px-4 py-2 disabled:opacity-50" onClick={() => void requestCheck('repo_watch.check_head.v1')}>Request read-only check</button>
      <button disabled={busy || loading || !current} className="bg-slate-700 rounded px-4 py-2 disabled:opacity-50" onClick={() => void requestCheck('sandbox.pytest_tests.v1')}>Request pinned sandbox test</button>
      <button disabled={busy || loading || !current} className="border border-slate-700 rounded px-4 py-2 disabled:opacity-50" onClick={() => void perform(async () => setTasks(await client.listInboxTasks(selected)))}>Refresh inbox</button>
    </div>
    {current && <p className="text-xs text-slate-400 mb-3">Project scope: {current.project_id}</p>}
    {current && loading && <p role="status" className="text-sm text-slate-400">Loading saved tasks…</p>}
    {current && !loading && !tasks.length && <p className="text-sm text-slate-400">No tasks yet. Request a check when ready.</p>}
    <div className="space-y-3">
      {tasks.filter(task => task.session_id === selected).map(task => <article key={task.id} className="border border-slate-700 rounded p-3" aria-label={'Inbox task ' + task.id}>
        <div className="flex flex-wrap justify-between gap-2">
          <h3 className="font-medium">{task.sandbox ? "Offline pytest: pinned source" : "Check HEAD commit and pinned root tree"}</h3>
          <span className="font-mono text-sm uppercase text-blue-300">{task.state}</span>
        </div>
        <p className="text-xs break-all text-slate-400">Checkout: {task.checkout}</p>
        <p className="text-xs break-all text-slate-400">Action: {task.action} · Project: {task.project_id}</p>
        <p className="text-xs break-all text-slate-400">Scope digest: {task.digest}</p>
        <p className="text-xs text-slate-400">Approval expires: {new Date(task.expires_at).toLocaleString()}. {task.sandbox ? "Committed archive and image pinned at request." : "HEAD is resolved at execution."}</p>
        {task.sandbox && <div className="mt-2 rounded bg-slate-900 p-2 text-xs break-all text-slate-300">
          <p>Pinned commit: {task.sandbox.commit}</p>
          <p>Archive SHA-256: {task.sandbox.archive_sha256} ({task.sandbox.archive_bytes} bytes)</p>
          <p>Local image: {task.sandbox.image_id}</p>
          <p>Command: {task.sandbox.command}</p>
          <p>Runner SHA-256: {task.sandbox.runner_sha256}</p>
          <p>30s · 512 MB · 1 CPU · No network · No host mounts or export</p>
        </div>}
        {task.decided_at && <p className="text-xs text-slate-400">Decision recorded: {new Date(task.decided_at).toLocaleString()}</p>}
        {task.revoked_at && <p className="text-xs text-slate-400">Approval revoked: {new Date(task.revoked_at).toLocaleString()}</p>}
        <div className="flex gap-2 mt-2">
          {task.state === 'pending' && <>
            <button className="bg-blue-700 px-3 py-1 rounded disabled:opacity-50" disabled={busy} onClick={() => void transition(task, 'approve')}>{task.sandbox ? "Approve this pinned test" : "Approve this read-only check"}</button>
            <button className="border border-slate-600 px-3 py-1 rounded disabled:opacity-50" disabled={busy} onClick={() => void transition(task, 'deny')}>Deny</button>
          </>}
          {task.state === 'approved' && <>
            <button className="bg-emerald-700 px-3 py-1 rounded disabled:opacity-50" disabled={busy} onClick={() => void transition(task, 'run')}>{task.sandbox ? "Run approved test" : "Run approved check"}</button>
            <button className="border border-slate-600 px-3 py-1 rounded disabled:opacity-50" disabled={busy} onClick={() => void transition(task, 'revoke')}>Revoke approval</button>
          </>}
        </div>
        {runningId === task.id && <p role="status" className="mt-2 text-sm text-slate-300">Run requested; awaiting the saved receipt.</p>}
        {task.state === "checking" && <div className="mt-2 text-sm text-slate-300">
          <p>Claim saved; execution result pending. Refresh to see the receipt. Do not rerun this claim.</p>
          {task.recover_after && <><p>Interrupted-claim recovery available after {new Date(task.recover_after).toLocaleString()}.</p><button disabled={busy || !task.recoverable} className="border rounded px-3 py-1 disabled:opacity-50" onClick={() => void transition(task, "recover")}>Resolve interrupted claim</button></>}
        </div>}
        {task.receipt && <section className="mt-3 text-sm" aria-label="Check receipt">
          <p className="font-semibold">Receipt: {task.receipt.status}</p>
          <p className="font-mono text-xs break-all">Commit: {task.receipt.commit ?? 'unavailable'}</p>
          {task.receipt.reason && <p>{task.receipt.reason}</p>}
          {task.receipt.cleanup && <p>Container cleanup: {task.receipt.cleanup}. Removal is best effort; no automatic rerun.</p>}
          <ul>{task.receipt.checks.map(check => <li key={check.name}>{check.name}: exit {check.exit_code}</li>)}</ul>
          <p className="text-xs text-slate-400">Receipt ID: {task.receipt.id} · {new Date(task.receipt.created_at).toLocaleString()}</p>
          <p className="text-xs text-slate-400">{task.sandbox ? "Test process receipt only; not independent PGE verification." : "Git metadata only; no project tests were run."}</p>
        </section>}
      </article>)}
    </div>
  </section>
}
