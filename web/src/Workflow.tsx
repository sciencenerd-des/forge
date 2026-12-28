import { Activity, CircleStop, FileText, ShieldCheck, Target } from 'lucide-react'
import type { InboxTask } from './lib/control-plane'
import './workflow.css'

const stages = [
  { title: 'Goal', icon: Target },
  { title: 'Approval', icon: ShieldCheck },
  { title: 'Run', icon: Activity },
  { title: 'Receipt', icon: FileText },
]

// A request in flight is not a durable launch. Only a saved claim or receipt
// advances the diagram past approval. A blocked receipt can have no process evidence.
function describe(task: InboxTask, codingChecked: boolean) {
  const { state, receipt, recoverable } = task
  switch (state) {
    case 'complete':
      if (!receipt)
        return { current: 3, tone: 'halt', notes: ['Saved', 'Granted', 'Unknown', 'Missing'] }
      if (receipt.status === 'review_ready')
        return { current: 3, tone: 'focus', notes: ['Saved', 'Granted', 'Static only', 'Review ready'] }
      return {
        current: 3,
        tone: receipt.status === 'passed' ? 'pass' : 'halt',
        notes: ['Saved', 'Granted', receipt.checks.length ? 'Recorded' : task.claimed_at ? 'Claimed' : 'Unknown', receipt.status],
      }
    case 'checking':
      return {
        current: 2,
        tone: recoverable ? 'halt' : 'live',
        notes: ['Saved', 'Granted', recoverable ? 'Recoverable' : 'Claimed', 'Waiting'],
      }
    case 'approved': {
      const note = task.sandbox?.coding ? (codingChecked ? 'Checked' : 'Check needed') : 'Ready'
      return { current: 2, tone: 'focus', notes: ['Saved', 'Granted', note, '—'] }
    }
    case 'pending':
      return { current: 1, tone: 'focus', notes: ['Saved', 'Needed', '—', '—'] }
    default:
      return { current: 1, tone: 'halt', notes: ['Saved', state, '—', '—'] }
  }
}

// Each segment connects adjacent icon centers regardless of available width.
// Non-directional motion on the guide never suggests a task ran.
const strands = Array.from({ length: 11 }, (_, i) => {
  const offset = (i - 5) * 3.5
  return `M0 32 C 18 ${32 + offset}, 30 ${63 + offset}, 50 32 S 82 ${32 - offset}, 100 32`
})

export default function Workflow({
  task,
  stale = false,
  codingChecked = false,
}: {
  task?: InboxTask
  stale?: boolean
  codingChecked?: boolean
}) {
  const snapshot = task && describe(task, codingChecked)
  const current = snapshot?.current
  return (
    <ol
      className={task ? 'workflow snapshot' : 'workflow guide'}
      aria-label={task ? 'Saved task workflow' : 'How a goal works'}
      data-state={task?.state}
      data-stale={stale || undefined}
    >
      {stages.map(({ title, icon: Icon }, i) => {
        const here = current === i
        const reached = current !== undefined && i < current
        const Glyph = here && snapshot?.tone === 'halt' ? CircleStop : Icon
        return (
          <li
            key={title}
            aria-current={here ? 'step' : undefined}
            className={here ? snapshot?.tone : reached ? 'prior' : ''}
          >
            {i < 3 && (
              <svg
                className="strands"
                aria-hidden="true"
                viewBox="0 0 100 64"
                preserveAspectRatio="none"
              >
                {task ? <path d="M0 32 H100" /> : strands.map((d) => <path key={d} d={d} />)}
              </svg>
            )}
            <span className="station">
              <svg className="orbit" viewBox="0 0 60 60" aria-hidden="true">
                <circle cx="30" cy="30" r="28" strokeDasharray="1 5" strokeLinecap="round" />
                <circle cx="30" cy="30" r="24" strokeDasharray="39 13 5 19" strokeLinecap="round" />
              </svg>
              <Glyph aria-hidden="true" />
            </span>
            {title}
            {snapshot && <small>{snapshot.notes[i]}</small>}
          </li>
        )
      })}
    </ol>
  )
}
