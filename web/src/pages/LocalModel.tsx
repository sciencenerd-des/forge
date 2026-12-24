import { useRef, useState } from 'react'
import type { ControlPlaneClient, Effort, LocalResult, WatchReceipt } from '../lib/control-plane'

const field = 'mt-1 block min-h-10 w-full min-w-0 border-2 border-black bg-[#f2eadb] px-2 text-base text-black'

export default function LocalModel({ client, receipts }: {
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
  const selected = receipts.find(r => r.id === receiptId)
  const context = connection?.context
  const effective = Math.min(Number(budget), context ?? 131072)
  const valid = Number.isInteger(+budget) && +budget >= 256 && +budget <= 131072
    && Number.isInteger(+generation) && +generation >= 64 && +generation <= 2048
    && +generation < effective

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
    if (!/^[!-~]{1,512}$/.test(key.current)) {
      key.current = ''
      setError('Enter the local inference key from Unsloth Settings → API.')
      return
    }
    setBusy(connection ? 'Counting tokens and checking the receipt…' : 'Reading loaded model…')
    try {
      const next = await client.localModel(key.current, connection?.model ? {
        receipt_id: receiptId, model: connection.model,
        effort: connection.reasoning ? effort : undefined,
        budget: Number(budget), generation: Number(generation),
      } : undefined)
      if (next.status === 'ready') {
        setConnection(next)
        setReceiptId(receipts.find(row => row.checks.length)?.id ?? '')
        setEffort('low')
        setBudget(String(Math.max(256, Math.min(4096, next.context ?? 4096))))
        setGeneration('512')
      } else if (!connection || next.model !== connection.model || next.phase === 'connection') {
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

  return <fieldset className="space-y-3 border-2 border-black bg-[#f2eadb] p-4 text-black shadow-[4px_4px_0_black]" disabled={!!busy}>
    <legend className="border-2 border-black bg-[#59d39b] px-2 py-1 font-bold">Local explanation</legend>
    <div className="flex flex-wrap items-center justify-between gap-2">
      <strong className="break-all">{connection?.model ?? 'Unsloth · 127.0.0.1:8888'}</strong>
      {connection && <button className="underline" onClick={disconnect}>Disconnect</button>}
    </div>
    {!connection ? <>
      <p className="text-sm">Optional. Only an explicit explanation sends the verdict and Git exit codes. The key stays in memory until you disconnect or leave Tasks.</p>
      <div className="flex flex-wrap items-end gap-3">
        <label className="min-w-0 flex-1 text-sm font-bold">Unsloth API key
          <input ref={password} type="password" autoComplete="off" maxLength={512} spellCheck={false}
            className={field} onKeyDown={e => { if (e.key === 'Enter') void submit() }} />
        </label>
        <button className="control-button min-h-10" onClick={() => void submit()}>Connect</button>
      </div>
    </> : <>
      <p className="text-sm">Loaded context <strong>{context ? context.toLocaleString() + ' tokens' : 'unavailable'}</strong>. The Forge budget limits one request. Resizing the model requires reloading it in Unsloth.</p>
      <label className="block text-sm font-bold">Saved receipt
        <select className={field} value={selected?.id ?? ''} onChange={e => { setReceiptId(e.target.value); clearResult() }}>
          <option value="">Choose a receipt</option>
          {receipts.map(r => <option key={r.id} value={r.id} disabled={!r.checks.length}>
            {r.commit?.slice(0, 10) ?? 'No commit'} · {new Date(r.created_at).toLocaleString()} · {r.status} · {r.id.slice(0, 8)}
          </option>)}
        </select>
      </label>
      <div className="grid gap-3 text-sm font-bold sm:grid-cols-3">
        <label>Reasoning effort
          <select className={field} value={connection.reasoning ? effort : ''} disabled={!connection.reasoning}
            onChange={e => { setEffort(e.target.value as Effort); clearResult() }}>
            {connection.reasoning ? ['low', 'medium', 'high', 'xhigh'].map(level => <option key={level}>{level}</option>)
              : <option value="">Model default</option>}
          </select>
        </label>
        <label>Forge budget (tokens)
          <input className={field} type="number" value={budget} min={256} max={131072}
            onChange={e => { setBudget(e.target.value); clearResult() }} />
        </label>
        <label>Generation cap (tokens)
          <input className={field} type="number" min={64} max={2048} value={generation}
            onChange={e => { setGeneration(e.target.value); clearResult() }} />
        </label>
      </div>
      <p className="text-sm">{valid
        ? (context ? `Up to ${(effective - Number(generation)).toLocaleString()} prompt tokens after reserving generation, including reasoning.` : 'Generation requires a confirmed context and exact prompt count.')
        : 'Use a budget of 256–131,072 and a generation cap of 64–2,048. Leave room for the prompt.'}</p>
      <button className="control-button" disabled={!valid || !selected?.checks.length}
        onClick={() => void submit()}>Explain receipt</button>
    </>}
    <div role="status" aria-live="polite" className="text-sm">
      {busy || error || (result && <>
        <p className="font-bold">{result.message}</p>
        <p className="mt-1 font-mono text-xs">{result.phase} · {result.status} · {(result.elapsed_ms / 1000).toFixed(2)} s
          {result.input_tokens != null && ` · ${result.input_tokens} prompt tokens`}
          {result.completion_tokens != null && ` · ${result.completion_tokens} generated tokens`}
          {result.finish && ` · finish ${result.finish}`}</p>
      </>)}
    </div>
  </fieldset>
}
