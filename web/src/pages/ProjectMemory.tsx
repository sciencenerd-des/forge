import { useCallback, useState } from 'react'
import type { PreferenceKey, PreferenceValue, ProjectPreference, ProjectSummary } from '../lib/control-plane'
import { api, date, useFeed, useOperation } from '../lib/workspace'
import { Alert, Heading } from '../ui'

const categories: { key: PreferenceKey; label: string; options: PreferenceValue[] }[] = [
  { key: 'export_format', label: 'Export format', options: ['csv', 'xlsx', 'json', 'markdown'] },
  { key: 'answer_length', label: 'Answer length', options: ['concise', 'balanced', 'detailed'] },
  { key: 'code_style', label: 'Code style', options: ['readable', 'minimal'] },
  { key: 'language', label: 'Language', options: ['english', 'bengali', 'hindi'] },
]

export default function ProjectMemory({ projects, disabled }: { projects: ProjectSummary[]; disabled: boolean }) {
  const [selected, setSelected] = useState('')
  const registered = projects.filter(p => p.repo_path && /^[a-zA-Z0-9_-]{1,64}$/.test(p.id))
  const project = registered.find(p => p.id === selected)
  return <>
    <Heading title="Project memory">Save your preferences deliberately. Nothing is captured automatically or shared across projects.</Heading>
    <section className="panel stack">
      <p>Private local storage. Strata batch reviews can use only preferences you explicitly select and approve for that task. Memory never grants permission to perform actions.</p>
      <label>Memory project
        <select value={project?.id ?? ''} onChange={e => setSelected(e.target.value)} disabled={disabled}>
          <option value="">Choose a registered project</option>
          {registered.map(p => <option value={p.id} key={p.id}>{p.name}</option>)}
        </select>
      </label>
      <small>Forgetting clears the stored active value and leaves a revision marker to block stale writes. It does not erase historical backups or unrelated receipts.</small>
    </section>
    {project && <Preferences key={project.id} project={project.id} disabled={disabled} />}
  </>
}

function Preferences({ project, disabled }: { project: string; disabled: boolean }) {
  const read = useCallback(() => api.listPreferences(project), [project])
  const feed = useFeed(read)
  const [busy, setBusy] = useState(false)
  return <section className="stack" aria-label="Saved project preferences">
    <div className="spread">
      <h2>Preferences</h2>
      <button disabled={busy || disabled} onClick={() => void feed.refresh()}>Refresh memory</button>
    </div>
    <Alert>{feed.error && 'Private memory unavailable. Refresh when the local runtime is ready.'}</Alert>
    {feed.data && !feed.error ? categories.map(category => {
      const row = feed.data?.find(p => p.key === category.key)
      return <PreferenceEditor key={category.key + ':' + (row?.revision ?? 0)} project={project}
        category={category} row={row} disabled={disabled || busy} onBusy={setBusy} refresh={feed.refresh} />
    }) : !feed.error && <p role="status">Loading memory…</p>}
  </section>
}

function PreferenceEditor({ project, category, row, disabled, onBusy, refresh }: {
  project: string; category: typeof categories[number]; row?: ProjectPreference
  disabled: boolean; onBusy: (value: boolean) => void; refresh: () => Promise<void>
}) {
  const [value, setValue] = useState<PreferenceValue | ''>('')
  const [expiry, setExpiry] = useState('')
  const [confirm, setConfirm] = useState(false)
  const { busy, error, perform } = useOperation()
  const revision = row?.revision ?? 0
  const action = (forget: boolean) => {
    if (disabled || busy || (forget ? !confirm : !value)) return
    onBusy(true)
    void perform(async () => {
      if (forget) await api.forgetPreference(project, category.key, revision)
      else if (value) await api.savePreference(project, category.key, value, revision, expiry ? Number(expiry) : null)
      await refresh()
    }).finally(() => onBusy(false))
  }
  return <article className="panel stack" aria-label={category.label}>
    <div className="spread">
      <h3>{category.label}</h3>
      <span>{row?.status === 'active' ? 'Active' : row?.status === 'expired' ? 'Expired' : row?.status === 'forgotten' ? 'Forgotten' : 'Not saved'}</span>
    </div>
    <p>{row?.status === 'active' ? 'Saved: ' + row.value : 'No active value'}</p>
    {row && <small>Manually selected · revision {revision} · Updated {date(row.updated_at)}{row.expires_at ? ' · Expires ' + date(row.expires_at) : ''}</small>}
    <form className="stack" onSubmit={e => { e.preventDefault(); action(false) }}>
      <fieldset disabled={disabled || busy || confirm} className="stack">
        <div className="grid">
          <label>New value
            <select value={value} onChange={e => setValue(e.target.value as PreferenceValue | '')}>
              <option value="">Choose value</option>
              {category.options.map(option => <option key={option} value={option}>{option}</option>)}
            </select>
          </label>
          <label>Expiry
            <select value={expiry} onChange={e => setExpiry(e.target.value)}>
              <option value="">No expiry</option>
              {[1, 7, 30, 90, 365].map(days => <option key={days} value={days}>{days} days</option>)}
            </select>
          </label>
        </div>
        <button className="primary" disabled={!value}>Save preference</button>
      </fieldset>
    </form>
    {row && row.status !== 'forgotten' && (confirm ? <div className="stack">
      <p>Forget this saved preference? Future recall will not use this revision.</p>
      <div className="row">
        <button disabled={disabled || busy} onClick={() => action(true)}>Confirm forget</button>
        <button disabled={disabled || busy} onClick={() => setConfirm(false)}>Cancel</button>
      </div>
    </div> : <button disabled={disabled || busy} onClick={() => setConfirm(true)}>Forget preference</button>)}
    <Alert>{error && <>{error} <button disabled={disabled || busy} onClick={() => void refresh()}>Reload saved value</button></>}</Alert>
  </article>
}
