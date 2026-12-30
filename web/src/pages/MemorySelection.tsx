import { useCallback, useState } from 'react'
import type { MemoryReference, PreferenceKey } from '../lib/control-plane'
import { api, date, useFeed } from '../lib/workspace'
import { Alert } from '../ui'
import { isActive, reference, useMemoryPreview } from '../lib/memory-preview'

const labels: Record<PreferenceKey, string> = {
  export_format: 'Export format', answer_length: 'Answer length',
  code_style: 'Code style', language: 'Language',
}
export function MemoryPicker({ project, disabled, selected, onSelect }: {
  project: string; disabled: boolean; selected: MemoryReference[]; onSelect: (refs: MemoryReference[]) => void
}) {
  const read = useCallback(() => api.listPreferences(project), [project])
  const feed = useFeed(read)
  const rows = feed.error ? [] : (feed.data ?? []).filter(isActive)
  const stale = !!feed.data && !feed.error && selected.some(ref => !rows.some(row => row.key === ref.key && row.revision === ref.revision))
  return <section className="stack" aria-label="Select project preferences">
    <p>Choose only preferences useful for this review. Nothing is selected automatically. Project: <strong>{project}</strong>.</p>
    <button type="button" disabled={disabled} onClick={() => void feed.refresh()}>Refresh available preferences</button>
    <Alert>{feed.error && 'Private preferences unavailable. Disable memory to create a review without preferences, or refresh.'}</Alert>
    {!feed.data && !feed.error && <p role="status">Loading preferences…</p>}
    {feed.data && !feed.error && !rows.length && <p>No active preferences for this project. <a href="#settings/memory">Manage project memory</a></p>}
    {rows.map(row => <label key={reference(row)} className="row">
      <input type="checkbox" disabled={disabled} checked={selected.some(ref => ref.key === row.key && ref.revision === row.revision)}
        onChange={e => onSelect([...selected.filter(ref => ref.key !== row.key),
          ...(e.target.checked ? [{key: row.key, revision: row.revision}] : [])])} />
      <span>{labels[row.key]}: <strong>{row.value}</strong> <small>Manually selected · revision {row.revision}</small></span>
    </label>)}
    {stale && <Alert>Some selected preferences are no longer current. Clear the selection and choose again.
      <button type="button" disabled={disabled} onClick={() => onSelect([])}>Clear preference selection</button>
    </Alert>}
    <small>The saved approval records references, not values. A changed, expired or forgotten revision requires a fresh scope.</small>
  </section>
}

export function MemoryPreview({ project, refs, preview, active, disabled }: {
  project: string; refs: string[] | undefined; preview: ReturnType<typeof useMemoryPreview>; active: boolean; disabled: boolean
}) {
  const [confirm, setConfirm] = useState(false)
  return <section className="panel stack" aria-label="Approved memory context">
    <h3>Selected project preferences</h3>
    <p>Project: <strong>{project}</strong> · {(refs ?? []).join(', ')}</p>
    {!active ? <p>Only reference history is retained. Current values are not recalled for this record.</p>
      : !preview.ready ? <>
        <Alert>{preview.loading && !preview.error && preview.valid ? 'Checking selected preference revisions…' :
          'Selected memory changed, expired, was forgotten or is unavailable. Request a fresh scope; Forge will not silently substitute another value.'}</Alert>
        <button type="button" disabled={disabled} onClick={() => void preview.refresh()}>Refresh selected preferences</button>
      </> : <>
        <ul className="stack">
          {preview.selected.map(row => row && <li key={reference(row)}>{labels[row.key]}: <strong>{row.value}</strong>
            <small> · Manually selected · revision {row.revision}{row.expires_at ? ' · Expires ' + date(row.expires_at) : ''}</small>
          </li>)}
        </ul>
        <p>These exact revisions are advisory context for the local Strata model, not extra permissions.</p>
      </>}
    {active && <><button type="button" disabled={disabled} onClick={() => setConfirm(!confirm)}>{confirm ? 'Hide privacy details' : 'Privacy details'}</button>
      {confirm && <small>Forgetting prevents future recall. An already-sent request or older model output cannot be retracted. Forge checks the revisions again at readiness and launch.</small>}</>}
  </section>
}
