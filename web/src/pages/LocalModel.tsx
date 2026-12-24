import { desktop } from '../lib/desktop'
import { useRef, useState } from 'react'
import type { ControlPlaneClient, Effort, LocalResult, WatchReceipt } from '../lib/control-plane'

export default function LocalModel({
  client,
  receipts,
  offline,
}: {
  offline: boolean
  client: ControlPlaneClient
  receipts: WatchReceipt[]
}) {
  const password = useRef<HTMLInputElement>(null)
  const key = useRef('')
  const [connection, setConnection] = useState<LocalResult | null>(null)
  const [receiptId, setReceiptId] = useState('')
  const [effort, setEffort] = useState<Effort>('low')
  const [budget, setBudget] = useState('4096')
  const [generation, setGeneration] = useState('512')
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const [result, setResult] = useState<LocalResult | null>(null)
  const selected = receipts.find((r) => r.id === receiptId)
  const context = connection?.context
  const effective = Math.min(Number(budget), context ?? 131072)
  const valid =
    Number.isInteger(+budget) &&
    +budget >= 256 &&
    +budget <= 131072 &&
    Number.isInteger(+generation) &&
    +generation >= 64 &&
    +generation <= 2048 &&
    +generation < effective

  function clearResult() {
    setResult(null)
    setError('')
  }

  function disconnect() {
    key.current = ''
    setConnection(null)
    setReceiptId('')
    clearResult()
  }

  async function submit() {
    clearResult()
    if (!connection && password.current) {
      key.current = password.current.value.trim()
      password.current.value = ''
    }
    if (!desktop && !/^[!-~]{1,512}$/.test(key.current)) {
      key.current = ''
      setError('Enter the local inference key from Unsloth Settings → API.')
      return
    }
    setBusy(connection ? 'Counting tokens and checking the receipt…' : 'Reading loaded model…')
    try {
      const next = await client.localModel(
        key.current,
        connection?.model
          ? {
              receipt_id: receiptId,
              model: connection.model,
              effort: connection.reasoning ? effort : undefined,
              budget: Number(budget),
              generation: Number(generation),
            }
          : undefined,
      )
      if (next.status === 'ready') {
        setConnection(next)
        setReceiptId(receipts.find((row) => row.checks.length)?.id ?? '')
        setEffort('low')
        setBudget(String(Math.max(256, Math.min(4096, next.context ?? 4096))))
        setGeneration('512')
      } else if (
        !connection ||
        next.model !== connection.model ||
        next.phase === 'connection' ||
        /reconnect/i.test(next.message)
      ) {
        disconnect()
      } else {
        setConnection({ ...connection, context: next.context })
      }
      setResult(next)
    } catch {
      disconnect()
      setError('Connection unavailable. Use the loopback console and check the local service.')
    } finally {
      setBusy('')
    }
  }

  return (
    <fieldset className="panel stack" disabled={!!busy}>
      <div className="spread">
        <h2>{connection?.model ?? 'Unsloth · 127.0.0.1:8888'}</h2>
        {connection && <button onClick={disconnect}>Disconnect</button>}
      </div>
      {!connection ? (
        <>
          <p>
            Connect to inspect the loaded model. Only an explicit explanation sends the verdict and Git
            exit codes. {desktop
              ? 'The desktop reads the local key from macOS Keychain.'
              : 'The key stays in memory until you disconnect or leave this page.'}
          </p>
          {!desktop && <label>
            Unsloth API key
            <input
              ref={password}
              type="password"
              autoComplete="off"
              maxLength={512}
              spellCheck={false}
              disabled={offline}
              onKeyDown={(e) => {
                if (e.key === 'Enter') void submit()
              }}
            />
          </label>}
          <div>
            <button className="primary" disabled={offline} onClick={() => void submit()}>
              Connect
            </button>
          </div>
        </>
      ) : (
        <>
          <p>
            Loaded context{' '}
            <strong>{context ? context.toLocaleString() + ' tokens' : 'unavailable'}</strong>. The budget
            limits one request. Resize the model by reloading it in Unsloth.
          </p>
          <label>
            Saved receipt
            <select
              value={selected?.id ?? ''}
              onChange={(e) => {
                setReceiptId(e.target.value)
                clearResult()
              }}
            >
              <option value="">Choose a receipt</option>
              {receipts.map((r) => (
                <option key={r.id} value={r.id} disabled={!r.checks.length}>
                  {r.project_id} · {r.commit?.slice(0, 10) ?? 'No commit'} ·{' '}
                  {new Date(r.created_at).toLocaleString()} · {r.status} · {r.id.slice(0, 8)}
                </option>
              ))}
            </select>
          </label>
          <div className="grid three">
            <label>
              Reasoning effort
              <select
                aria-label="Reasoning effort"
                value={connection.reasoning ? effort : ''}
                disabled={!connection.reasoning}
                onChange={(e) => {
                  setEffort(e.target.value as Effort)
                  clearResult()
                }}
              >
                {connection.reasoning ? (
                  ['low', 'medium', 'high', 'xhigh'].map((level) => <option key={level}>{level}</option>)
                ) : (
                  <option value="">Model default</option>
                )}
              </select>
            </label>
            <label>
              Forge budget (tokens)
              <input
                type="number"
                value={budget}
                min={256}
                max={131072}
                onChange={(e) => {
                  setBudget(e.target.value)
                  clearResult()
                }}
              />
            </label>
            <label>
              Generation cap (tokens)
              <input
                type="number"
                min={64}
                max={2048}
                value={generation}
                onChange={(e) => {
                  setGeneration(e.target.value)
                  clearResult()
                }}
              />
            </label>
          </div>
          <p>
            {valid
              ? context
                ? `Up to ${(effective - Number(generation)).toLocaleString()} prompt tokens after reserving generation, including reasoning.`
                : 'Generation requires a confirmed context and exact prompt count.'
              : 'Use a budget of 256–131,072 and a generation cap of 64–2,048. Leave room for the prompt.'}
          </p>
          <button
            className="primary"
            disabled={offline || !valid || !selected?.checks.length}
            onClick={() => void submit()}
          >
            Explain receipt
          </button>
        </>
      )}
      <div role="status" aria-live="polite">
        {busy ||
          error ||
          (result && (
            <>
              <p>{result.message}</p>
              <p className="notice">
                {result.phase} · {result.status} · {(result.elapsed_ms / 1000).toFixed(2)} s
                {result.input_tokens != null && ` · ${result.input_tokens} prompt tokens`}
                {result.completion_tokens != null && ` · ${result.completion_tokens} generated tokens`}
                {result.finish && ` · finish ${result.finish}`}
              </p>
            </>
          ))}
      </div>
    </fieldset>
  )
}
