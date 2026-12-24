import { useEffect, useRef, useState } from 'react'
import {
  ArrowRight,
  Check,
  ChevronRight,
  FlaskConical,
  FolderGit2,
  GitBranch,
  ShieldCheck,
} from 'lucide-react'
import type { InboxAction, InboxTask, ProjectSummary } from '../lib/control-plane'
import {
  api,
  date,
  gitAction,
  goalUrl,
  taskName,
  taskState,
  testAction,
  useOperation,
  type Feed,
  type Goal,
} from '../lib/workspace'
import { Alert, Empty, Facts, Filter, Heading, Receipt, Status } from '../ui'

const actions = [
  {
    id: gitAction,
    name: 'Read-only Git check',
    note: 'Inspect HEAD and the root tree',
    icon: GitBranch,
  },
  { id: testAction, name: 'Pinned pytest', note: 'Test a commit offline in Docker', icon: FlaskConical },
] as const

interface Props {
  goals: Feed<Goal[]>
  goal?: Goal
  detail?: string
  focusTask: string | null
  projects: ProjectSummary[]
  initialProject: string
  disabled: boolean
}

function Contours() {
  return (
    <svg className="contours" aria-hidden="true" viewBox="0 0 420 130" fill="none">
      {Array.from({ length: 31 }, (_, i) => (
        <path
          key={i}
          d={`M0 ${105 - i} C 98 ${130 - i * 2}, 98 ${-46 + 4 * i}, 210 ${63 + i * 1.8} S 330 ${-48 + i * 4.8}, 450 ${23 + i * 2.8}`}
        />
      ))}
    </svg>
  )
}

export default function Goals({
  goals,
  goal,
  detail,
  focusTask,
  projects,
  initialProject,
  disabled,
}: Props) {
  const [query, setQuery] = useState('')
  const [project, setProject] = useState(initialProject)
  const [title, setTitle] = useState('')
  const [action, setAction] = useState<InboxAction>(gitAction)
  const [saved, setSaved] = useState<Goal>()
  const operation = useOperation()
  const request = useRef<{ key: string; id: string } | undefined>(undefined)
  const taskRequest = useRef<{ key: string; id: string } | undefined>(undefined)
  const eligible = projects.filter((p) => p.repo_path)
  const selected = goal?.project_id ?? (project || (eligible.length === 1 ? eligible[0].id : ''))
  const checkout = eligible.find((p) => p.id === selected)
  const name = (id: string) => projects.find((p) => p.id === id)?.name ?? id
  const filtered = goals.data?.filter((g) =>
    (g.title + ' ' + name(g.project_id)).toLowerCase().includes(query.trim().toLowerCase()),
  )

  const target = goal?.tasks.find((task) => task.id === focusTask)?.id
  useEffect(() => {
    if (target) document.getElementById('task-' + target)?.focus()
  }, [target])

  function preview(draftOnly = false) {
    const origin = location.hash
    void operation.perform(async () => {
      let session = goal
      if (!session) {
        const key = JSON.stringify([selected, title.trim()])
        if (request.current?.key !== key) request.current = { key, id: crypto.randomUUID() }
        const row = await api.createInboxSession(request.current.id, selected, title.trim())
        session = { ...row, tasks: [] }
        setSaved(session)
      }
      try {
        if (!draftOnly) {
          const key = session.id + action
          if (taskRequest.current?.key !== key) taskRequest.current = { key, id: crypto.randomUUID() }
          await api.createInboxTask(session.id, taskRequest.current.id, action)
          taskRequest.current = undefined
        }
      } finally {
        await goals.refresh()
      }
      if (location.hash === origin) {
        if (!goal) location.hash = goalUrl(session.id)
        else document.querySelector('article.task')?.scrollIntoView({ block: 'start' })
      }
    })
  }
  if (detail && !goal)
    return (
      <Empty>
        {goals.data ? 'Goal unavailable. Open a saved goal from the workspace.' : 'Loading goal…'}
      </Empty>
    )
  const blocked =
    disabled || operation.busy || !checkout || (!goal && !title.trim()) || !!goal?.unavailable
  const composer = (
    <form
      className="panel composer stack"
      onSubmit={(e) => {
        e.preventDefault()
        if (!blocked) preview()
      }}
    >
      {!goal && (
        <textarea
          aria-label="Goal title"
          id="title"
          rows={2}
          maxLength={120}
          disabled={operation.busy}
          value={title}
          placeholder="Describe your goal, e.g. Check the latest parser changes…"
          onChange={(e) => setTitle(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter') {
              e.preventDefault()
              if (e.ctrlKey || e.metaKey) e.currentTarget.form?.requestSubmit()
            }
          }}
        />
      )}
      <fieldset className="choices" disabled={operation.busy}>
        <legend className="sr-only">Choose a task</legend>
        {actions.map(({ id, name, note, icon: Icon }) => (
          <label key={id}>
            <span className="tile">
              <Icon />
            </span>
            <span>
              <strong>{name}</strong>
              <small>{note}</small>
            </span>
            <input
              type="radio"
              name="action"
              value={id}
              checked={action === id}
              onChange={() => setAction(id)}
            />
          </label>
        ))}
      </fieldset>
      <div className="spread controls">
        {goal ? (
          <span className="row">
            <FolderGit2 />
            {name(goal.project_id)}
          </span>
        ) : (
          <label className="project-select">
            <FolderGit2 />
            <select
              aria-label="Project"
              value={selected}
              disabled={operation.busy}
              onChange={(e) => setProject(e.target.value)}
            >
              <option value="">Select project</option>
              {eligible.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name}
                </option>
              ))}
            </select>
          </label>
        )}
        <div className="row">
          {!goal && (
            <button type="button" className="plain" disabled={blocked} onClick={() => preview(true)}>
              Save draft
            </button>
          )}
          <button className="primary" disabled={blocked}>
            {operation.busy ? 'Saving…' : 'Review scope'} <ArrowRight />
          </button>
        </div>
      </div>
      {(!eligible.length || (selected && !checkout)) && (
        <p>
          A registered checkout is required. <a href="#projects">View projects</a>
        </p>
      )}
      {action === testAction && (
        <p>
          Review prepares a pinned source archive and checks the local image. Tests require separate
          approval and launch.
        </p>
      )}
      <Alert>
        {operation.error && (
          <>
            {operation.error} {saved && <a href={goalUrl(saved.id)}>Open saved goal</a>}
          </>
        )}
      </Alert>
    </form>
  )

  if (goal)
    return (
      <>
        <div>
          <a href="#goals">← All goals</a>
        </div>
        <Heading title={goal.title}>
          {name(goal.project_id)} · Saved {date(goal.created_at)}
        </Heading>
        {goal.tasks.length > 0 && (
          <div className="stack">
            {goal.tasks.map((task) => (
              <Task key={task.id} task={task} disabled={disabled} refresh={goals.refresh} />
            ))}
          </div>
        )}
        <h2>{goal.tasks.length ? 'Add another task' : 'Choose a task'}</h2>
        {composer}
      </>
    )
  return (
    <>
      <header className="hero">
        <Contours />
        <h1>What’s your goal?</h1>
        <p>Name a goal and choose a local check. You’ll approve it before it runs.</p>
      </header>
      {composer}
      <p className="hint">
        <ShieldCheck size={16} />
        Goals organize checks. General coding and diff export aren’t available here.
      </p>
      <section className="stack saved">
        <div className="spread">
          <h2>Saved goals</h2>
          <Filter label="Search goals" value={query} onChange={setQuery} />
        </div>
        <div className="panel list">
          {filtered?.map((g) => {
            const task = g.tasks[0]
            return (
              <a href={goalUrl(g.id)} key={g.id} className="item">
                <span className={'tile ' + (task?.sandbox ? 'blue' : '')}>
                  {task?.sandbox ? <FlaskConical /> : task ? <GitBranch /> : <FolderGit2 />}
                </span>
                <div className="grow">
                  <strong>{g.title}</strong>
                  <small>
                    {name(g.project_id)} · {task ? taskName(task) : 'No tasks'}
                  </small>
                </div>
                <Status value={g.unavailable ? 'Unavailable' : task ? taskState(task) : 'Draft'} />
                <time>{date(task?.completed_at ?? task?.created_at ?? g.created_at)}</time>
                <ChevronRight size={16} />
              </a>
            )
          })}
          {!filtered?.length && (
            <Empty>
              {!filtered
                ? goals.error
                  ? 'History unavailable'
                  : 'Loading goals…'
                : query
                  ? 'No goals match your search.'
                  : 'Save a goal to return to its tasks and receipts here.'}
            </Empty>
          )}
        </div>
      </section>
    </>
  )
}

type Transition = 'approve' | 'deny' | 'revoke' | 'run' | 'recover'
export function Task({
  task,
  disabled,
  refresh,
}: {
  task: InboxTask
  disabled: boolean
  refresh: () => Promise<void>
}) {
  const { busy, error, perform } = useOperation()
  const [pending, setPending] = useState<Transition>()
  const { session_id, id, digest, sandbox, state, receipt } = task
  const supported =
    ((task.action === gitAction && !sandbox) || (task.action === testAction && !!sandbox)) &&
    (!receipt || !!receipt.sandbox === !!sandbox)
  const active = state === 'pending' || state === 'approved'
  const step =
    state === 'pending' ? 1 : state === 'approved' ? 2 : state === 'checking' ? 3 : receipt ? 4 : -1
  function change(action: Transition) {
    setPending(action)
    void perform(async () => {
      if (action === 'run') await api.runInboxTask(session_id, id, digest)
      else if (action === 'revoke') await api.revokeInboxTask(session_id, id, digest)
      else if (action === 'recover') await api.recoverInboxTask(session_id, id, digest)
      else await api.decideInboxTask(session_id, id, digest, action === 'approve')
    }, refresh)
  }
  const scope = (
    <Facts
      rows={{
        Checkout: task.checkout,
        ...(sandbox
          ? {
              'Pinned commit': sandbox.commit,
              Command: sandbox.command,
              'Local image': sandbox.image_id,
              'Archive SHA-256': sandbox.archive_sha256 + ' · ' + sandbox.archive_bytes + ' bytes',
              'Runner SHA-256': sandbox.runner_sha256,
              Limits: Object.entries(sandbox.limits)
                .map(([k, v]) => k + ' ' + v)
                .join(' · '),
            }
          : {}),
        Action: task.action,
        Project: task.project_id,
        'Scope digest': digest,
        'Approval expiry': date(task.expires_at),
        ...(task.decided_at ? { Decision: date(task.decided_at) } : {}),
        ...(task.revoked_at ? { Revoked: date(task.revoked_at) } : {}),
        ...(task.claimed_at ? { Claimed: date(task.claimed_at) } : {}),
      }}
    />
  )
  return (
    <article id={'task-' + id} tabIndex={-1} className="task panel stack" aria-label={taskName(task)}>
      <div className="spread">
        <h2 className="row">
          {sandbox ? <FlaskConical /> : <GitBranch />}
          {taskName(task)}
        </h2>
        <Status value={taskState(task)} />
      </div>
      {supported && step > 0 && (
        <ol className="steps">
          {['Scope', 'Approve', 'Launch', 'Activity', 'Receipt'].map((label, i) => (
            <li
              key={label}
              aria-current={step === i ? 'step' : undefined}
              className={step > i ? 'done' : ''}
            >
              <span>{step > i ? <Check size={13} /> : i + 1}</span>
              {label}
            </li>
          ))}
        </ol>
      )}
      {state === 'expired' && <p>This approval expired. Request a fresh scope to continue.</p>}
      {!supported ? (
        <Alert>Unsupported action or missing scope. Launch unavailable.</Alert>
      ) : (
        <>
          {active && (
            <p>
              {sandbox
                ? 'One offline Docker run of committed code. No network, host mounts or export.'
                : 'Resolve HEAD at execution and read its root tree once. No file changes, tests or model calls.'}
            </p>
          )}
          {receipt && <Receipt row={receipt} />}
          {active ? (
            scope
          ) : (
            <details>
              <summary>Scope and decision history</summary>
              {scope}
            </details>
          )}
          {state === 'checking' && (
            <p role="status">Claim saved. Waiting for a receipt. Do not rerun this task.</p>
          )}
          {state === 'checking' && task.recover_after && (
            <p>
              Interrupted claims can be resolved after {date(task.recover_after)}. Recovery records a
              blocked result.
            </p>
          )}
          <div className="row">
            {state === 'pending' && (
              <>
                <button
                  className="primary"
                  disabled={busy || disabled}
                  onClick={() => change('approve')}
                >
                  Approve {sandbox ? 'pinned test' : 'Git check'}
                </button>
                <button disabled={busy || disabled} onClick={() => change('deny')}>
                  Deny
                </button>
              </>
            )}
            {state === 'approved' && (
              <>
                <button className="primary" disabled={busy || disabled} onClick={() => change('run')}>
                  Run approved {sandbox ? 'test' : 'check'}
                </button>
                <button disabled={busy || disabled} onClick={() => change('revoke')}>
                  Revoke approval
                </button>
              </>
            )}
            {state === 'checking' && task.recover_after && (
              <button disabled={busy || disabled || !task.recoverable} onClick={() => change('recover')}>
                Resolve interrupted claim
              </button>
            )}
          </div>
          {busy && state !== 'checking' && !receipt && (
            <p role="status">
              {pending === 'run' ? 'Run requested. Waiting for saved receipt…' : 'Updating task…'}
            </p>
          )}
          <Alert>{error}</Alert>
        </>
      )}
    </article>
  )
}
