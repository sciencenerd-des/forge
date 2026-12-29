import { useState } from 'react'
import { Save, Server } from 'lucide-react'
import { ProviderClient, type ProviderProfile, type ProviderTestResult } from '../lib/providers'
import { useFeed, useOperation } from '../lib/workspace'
import { Alert, Heading, Status } from '../ui'

const roles = ['default', 'planner', 'executor', 'auditor', 'evaluator', 'steward', 'general']
const presets = {
  'LM Studio': 'http://localhost:1234/v1',
  Ollama: 'http://localhost:11434/v1',
  vLLM: 'http://localhost:8000/v1',
}
const client = new ProviderClient()
const profiles = () => client.list()

export default function Settings({ disabled }: { disabled: boolean }) {
  const feed = useFeed(profiles)
  const [role, setRole] = useState('default')
  return (
    <>
      <Heading title="Provider profiles">
        Manage locally saved connections by role. Test lists advertised models without running inference.
      </Heading>
      <Alert>
        {feed.error && (
          <>
            Provider profiles unavailable. <button onClick={feed.refresh}>Retry</button>
          </>
        )}
      </Alert>
      {feed.data && !feed.error ? (
        <Provider
          key={role}
          disabled={disabled}
          role={role}
          select={setRole}
          initial={feed.data.profiles[role]}
          refresh={feed.refresh}
        />
      ) : (
        !feed.error && <p>Loading profiles…</p>
      )}
      <p>
        Check <a href="#settings/config">runtime config</a> for resolved routing. For receipt
        explanations, use <a href="#watch/model">local Unsloth</a>.
      </p>
    </>
  )
}

function Provider({
  initial,
  role,
  select,
  disabled,
  refresh,
}: {
  initial?: ProviderProfile
  role: string
  select: (role: string) => void
  disabled: boolean
  refresh: () => Promise<void>
}) {
  const [base, setBase] = useState(initial?.base_url ?? presets['LM Studio'])
  const [model, setModel] = useState(initial?.model ?? 'auto')
  const [key, setKey] = useState('')
  const [mode, setMode] = useState(initial?.auth_mode ?? 'api_key')
  const [result, setResult] = useState<ProviderTestResult>()
  const [saved, setSaved] = useState(false)
  const { busy, error, perform } = useOperation()
  const changedHost = !!initial?.api_key && base.trim() !== initial.base_url && !key
  const blocked = !/^https?:\/\//.test(base.trim()) || !model.trim() || changedHost
  function reset() {
    setResult(undefined)
    setSaved(false)
  }
  function submit(save: boolean) {
    reset()
    const profile = {
      base_url: base.trim(),
      model: model.trim(),
      auth_mode: mode,
      ...(key ? { api_key: key } : {}),
    }
    void perform(async () => {
      if (save) {
        await client.update(role, profile)
        setKey('')
        await refresh()
        setSaved(true)
      } else setResult(await client.test(role, profile))
    })
  }
  return (
    <fieldset disabled={disabled || busy} className="panel stack" onChange={reset}>
      <div className="spread">
        <h2 className="row">
          <Server />
          Connection
        </h2>
        <select aria-label="Provider role" value={role} onChange={(e) => select(e.target.value)}>
          {roles.map((r) => (
            <option key={r}>{r}</option>
          ))}
        </select>
      </div>
      <div className="row">
        {Object.entries(presets).map(([name, url]) => (
          <button
            key={name}
            onClick={() => {
              reset()
              setBase(url)
              setMode(name === 'Ollama' ? 'none' : 'api_key')
            }}
          >
            {name}
          </button>
        ))}
      </div>
      <div className="grid">
        <label>
          Base URL
          <input value={base} onChange={(e) => setBase(e.target.value)} />
        </label>
        <label>
          Model
          <input value={model} onChange={(e) => setModel(e.target.value)} />
        </label>
      </div>
      <label>
        API key
        <input
          type="password"
          autoComplete="new-password"
          value={key}
          placeholder={initial?.api_key ? 'Saved key · leave blank to keep' : 'Optional'}
          onChange={(e) => setKey(e.target.value)}
        />
      </label>
      {changedHost && (
        <p>Enter a new key before changing the endpoint. A blank key would forward the saved key.</p>
      )}
      <p>Test sends the supplied or saved key to the endpoint above. Only test a trusted URL.</p>
      <div className="row">
        <button disabled={blocked} onClick={() => submit(false)}>
          Test connection
        </button>
        <button disabled={blocked} className="primary" onClick={() => submit(true)}>
          <Save />
          Save profile
        </button>
      </div>
      <div role="status">
        {busy
          ? 'Working…'
          : saved
            ? 'Profile saved.'
            : result && (
                <>
                  <Status value={result.status} /> {result.models?.join(', ') || result.message}
                </>
              )}
      </div>
      <Alert>{error}</Alert>
    </fieldset>
  )
}
