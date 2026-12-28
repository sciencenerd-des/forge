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
        <p>Set the absolute path of a trusted Forge Python installation and register checkouts in</p>
        <code>{status?.config_path || 'runtime.json'}</code>
        <p>For models, use Keychain Access to add a generic password with account <code>forge</code>.
          Use <code>io.forgepge.desktop.strata</code> or <code>io.forgepge.desktop.unsloth</code> as its name.</p>
      </details>
      <Alert>{error || feed.error}</Alert>
    </section>
  )
}
