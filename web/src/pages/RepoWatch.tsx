import { useState } from 'react'
import { CalendarClock, GitBranch } from 'lucide-react'
import type { ProjectSummary, WatchReceipt } from '../lib/control-plane'
import { api, date, newRequestId, useFeed, useOperation } from '../lib/workspace'
import { Alert, Empty, Heading, Receipt, Status } from '../ui'
import LocalModel from './LocalModel'

const history = () => api.listWatchReceipts()
const schedules = () => api.listWatchSchedules()
const defaultZone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC'

export default function RepoWatch({
  projects,
  model,
  initialProject,
  disabled,
}: {
  projects: ProjectSummary[]
  model: boolean
  initialProject: string
  disabled: boolean
}) {
  const receipts = useFeed(history, 15000)
  const plans = useFeed(schedules, 15000)
  const [project, setProject] = useState(initialProject)
  const [draft, setDraft] = useState<{ time: string; zone: string }>()
  const [message, setMessage] = useState('')
  const [pending, setPending] = useState('')
  const [last, setLast] = useState<WatchReceipt>()
  const [review, setReview] = useState(false)
  const { busy, error, perform } = useOperation()
  const plan = plans.data?.find((p) => p.project_id === project)
  const time = draft?.time ?? plan?.local_time ?? '09:00'
  const zone = draft?.zone ?? plan?.zone ?? defaultZone
  const checkout = projects.find((p) => p.id === project)?.repo_path
  function run() {
    const id = pending || newRequestId()
    setPending(id)
    setLast(undefined)
    void perform(async () => {
      setLast(await api.checkRepo(project, id))
      setPending('')
      setReview(false)
    }, receipts.refresh)
  }
  function schedule(remove = false) {
    setMessage('')
    void perform(async () => {
      if (remove) await api.removeWatchSchedule(project)
      else await api.saveWatchSchedule(project, time, zone.trim())
      setDraft(undefined)
      setMessage(remove ? 'Daily check disabled.' : 'Daily check saved.')
    }, plans.refresh)
  }
  return (
    <>
      <div className="tabs">
        <a href="#watch" aria-current={!model}>
          Repo Watch
        </a>
        <a href="#watch/model" aria-current={model}>
          Local model
        </a>
      </div>
      <Alert>{receipts.error && 'Receipt history unavailable. Displayed records may be stale.'}</Alert>
      {model ? (
        <>
          <Heading title="Local explanation">
            Use Unsloth to highlight a recorded Git check from Repo Watch. This cannot change the
            verdict.
          </Heading>
          <LocalModel
            client={api}
            receipts={receipts.error ? [] : (receipts.data ?? [])}
            offline={disabled}
          />
        </>
      ) : (
        <>
          <Heading title="Repo Watch">
            Run a direct read-only Git check or schedule one daily. This separate workflow never runs
            tests.
          </Heading>
          <section className="panel stack">
            <label>
              Registered project
              <select
                aria-label="Registered project"
                value={project}
                disabled={disabled || busy || !!pending}
                onChange={(e) => {
                  setProject(e.target.value)
                  setDraft(undefined)
                  setMessage('')
                  setReview(false)
                  setLast(undefined)
                }}
              >
                <option value="">Choose a checkout</option>
                {projects
                  .filter((p) => p.repo_path)
                  .map((p) => (
                    <option key={p.id} value={p.id}>
                      {p.name}
                      {plans.data?.some((row) => row.project_id === p.id) ? ' · Daily' : ''}
                    </option>
                  ))}
              </select>
            </label>
            {checkout && <code>{checkout}</code>}
            {review && (
              <p>
                Resolve HEAD and read its root tree once for this checkout. This runs immediately on
                confirmation.
              </p>
            )}
            <div className="row">
              {review ? (
                <>
                  <button className="primary" disabled={!checkout || disabled || busy} onClick={run}>
                    {pending ? 'Retry same check' : 'Run Git check now'}
                  </button>
                  <button
                    disabled={busy}
                    onClick={() => {
                      setReview(false)
                      setPending('')
                    }}
                  >
                    {pending ? 'Stop retrying' : 'Cancel'}
                  </button>
                </>
              ) : (
                <button disabled={!checkout || disabled || busy} onClick={() => setReview(true)}>
                  <GitBranch />
                  Review one-time check
                </button>
              )}
            </div>
            {pending && !busy && (
              <p>Result unconfirmed. A receipt may already exist. Retry uses the same request ID.</p>
            )}
            {last && <Receipt row={last} />}
          </section>
          <Alert>{error}</Alert>
          <fieldset
            className="stack panel"
            disabled={!checkout || disabled || busy || !plans.data || !!plans.error || !!pending}
          >
            <div className="spread">
              <h2 className="row">
                <CalendarClock />
                Daily schedule
              </h2>
              {plan && <Status value={plan.local_time + ' · ' + plan.zone} />}
            </div>
            <p>
              Runs while Forge is available. After downtime, only the latest missed check is eligible and
              marked deferred.
            </p>
            <Alert>{plans.error && 'Daily schedules unavailable.'}</Alert>
            <div className="grid">
              <label>
                Local time
                <input
                  type="time"
                  value={time}
                  onChange={(e) => setDraft({ time: e.target.value, zone })}
                />
              </label>
              <label>
                IANA time zone
                <input value={zone} onChange={(e) => setDraft({ time, zone: e.target.value })} />
              </label>
            </div>
            <div className="row">
              <button className="primary" disabled={!time || !zone.trim()} onClick={() => schedule()}>
                Save daily check
              </button>
              {plan && <button onClick={() => schedule(true)}>Disable daily check</button>}
            </div>
            <p role="status">{message}</p>
          </fieldset>
          <div className="spread">
            <h2>Saved receipts</h2>
            <a href="#watch/model">Explain with Unsloth →</a>
          </div>
          {receipts.data?.map((row) => (
            <details className="panel" key={row.id}>
              <summary>
                {projects.find((p) => p.id === row.project_id)?.name ?? row.project_id} ·{' '}
                {date(row.created_at)} · {row.status}
                {row.deferred ? ' · Deferred' : ''}
              </summary>
              <Receipt row={row} />
            </details>
          ))}
          {!receipts.error && !receipts.data?.length && (
            <Empty>{receipts.data ? 'No Repo Watch receipts yet.' : 'Loading receipts…'}</Empty>
          )}
        </>
      )}
    </>
  )
}
