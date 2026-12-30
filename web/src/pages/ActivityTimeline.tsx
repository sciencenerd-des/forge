import { useCallback, useMemo } from 'react'
import { api, date, taskName, useFeed, type Goal } from '../lib/workspace'
import { Status } from '../ui'
import type { InboxEvent } from '../lib/control-plane'

const labels: Record<InboxEvent['kind'], string> = {
  requested: 'Scope requested',
  approved: 'Approval recorded',
  denied: 'Approval denied',
  revoked: 'Approval revoked',
  claim_committed: 'Execution claim saved',
  completed: 'Receipt saved',
  cancel_requested: 'Cancellation recorded',
  interrupted_resolved: 'Interrupted claim resolved',
}

export default function ActivityTimeline({ goal }: { goal: Goal }) {
  const read = useCallback(() => api.listInboxEvents(goal.id), [goal.id])
  const { data, error, refresh } = useFeed(read, 5000)
  const byId = useMemo(
    () => new Map(goal.tasks.map((task) => [task.id, task])),
    [goal.tasks],
  )
  // Older runtimes and old tasks may have no journal. Never invent events
  // from the current state or mistake a claim for a completed operation.
  const compatible = data?.schema_version === 1 && Array.isArray(data.events)
  const events = compatible ? data.events : []
  const unavailable = Boolean(error) || (Boolean(data) && !compatible)
  return (
    <section className="panel stack" aria-labelledby="activity-heading">
      <div className="spread">
        <h2 id="activity-heading">Activity history</h2>
        <button type="button" className="plain" onClick={() => void refresh()}>Refresh activity</button>
      </div>
      <p>Recorded transitions only. Earlier activity may not have been journaled.</p>
      {unavailable ? <p role="status">Activity unavailable. Saved tasks are shown above.</p> : null}
      {!unavailable && !data ? <p>Loading activity…</p> : null}
      {!unavailable && data && !events.length ? <p>No recorded events for this goal.</p> : null}
      {events.length > 0 && (
        <ol className="list" aria-label="Recorded task events">
          {events.map((event) => {
            const task = byId.get(event.task_id)
            return (
              <li key={event.sequence} className="item spread">
                <div>
                  <strong>{labels[event.kind] ?? 'Recorded transition'}</strong>
                  <p>{task ? taskName(task) : 'Task'} · {date(event.occurred_at)}</p>
                </div>
                {event.receipt_status && <Status value={event.receipt_status} />}
              </li>
            )
          })}
        </ol>
      )}
      {compatible && data.older_before != null && <p>Showing the latest 100 recorded events.</p>}
    </section>
  )
}
