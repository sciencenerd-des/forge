import { useCallback, useState } from 'react'
import { desktopStart, desktopStatus, desktopStop } from '../lib/desktop'
import { describeError, useFeed } from '../lib/workspace'
import { Alert, Status } from '../ui'

export default function DesktopRuntime() {
  const [pollMs, setPollMs] = useState(1500)
  const readStatus = useCallback(async () => {
    const next = await desktopStatus()
    setPollMs(next.state === 'starting' ? 1500 : 5000)
    return next
  }, [])
  const feed = useFeed(readStatus, pollMs)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const status = feed.data
  async function change(start: boolean) {
    setBusy(true)
    setError('')
    try {
      await (start ? desktopStart() : desktopStop())
      await feed.refresh()
    } catch (error) {
      setError(describeError(error))
    } finally {
      setBusy(false)
    }
  }
  return (
    <section className="panel stack" aria-label="Desktop runtime">
      <div className="spread">
        <h2>Desktop runtime</h2>
        <Status value={status?.state ?? 'starting'} />
      </div>
      <p role="status">{status?.message ?? 'Checking the owned local runtime…'}</p>
      <div className="row">
        <button disabled={busy || !status || status.state === 'starting' || status.state === 'ready'}
          onClick={() => void change(true)}>Start local runtime</button>
        <button disabled={busy || status?.state !== 'ready'}
          onClick={() => void change(false)}>Stop local runtime</button>
      </div>
      <details open={status?.state === 'blocked' || undefined}>
        <summary>Runtime setup</summary>
        <ol aria-label="Runtime recovery steps">
          <li>
            <strong>Configuration</strong>
            <p>Use a regular, owner-writable runtime.json with the absolute path of a trusted
              Forge Python installation and registered absolute checkout paths.</p>
            <code>{status?.config_path || 'runtime.json'}</code>
          </li>
          <li>
            <strong>Isolated Python import</strong>
            <p>If the import fails, install the same Forge revision and its dependencies into
              that exact Python environment. A checkout-only import or user-site installation is not enough.</p>
            <code>{'"<configured Python>" -I -B -c \'import forge_pge.control_plane.desktop\''}</code>
            <p>The import check does not prove that the protected runtime is ready.</p>
          </li>
          <li>
            <strong>Protected runtime</strong>
            <p>If startup fails after the import succeeds, check runtime.json project entries and
              the app’s private state directory. Do not delete saved state. After fixing the configuration,
              select Start local runtime in this window.</p>
          </li>
          <li>
            <strong>Local model readiness</strong>
            <p>Only after the runtime is ready, check the exact loaded model and endpoint from
              your approved task. Use Keychain Access for credentials, with account <code>forge</code> and
              name <code>io.forgepge.desktop.strata</code> or <code>io.forgepge.desktop.unsloth</code>.
              Python recovery never requires a model key.</p>
          </li>
        </ol>
      </details>
      <Alert>{error || feed.error}</Alert>
    </section>
  )
}
