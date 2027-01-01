import { desktop } from '../lib/desktop'
import { useEffect, useMemo, useRef, useState } from 'react'
import {
  ArrowRight,
  ChevronRight,
  CodeXml,
  FlaskConical,
  FolderGit2,
  GitBranch,
  ShieldCheck,
} from 'lucide-react'
import type { CodingOptions, CodingPreflight, InboxAction, InboxTask, MemoryReference, ProjectSummary } from '../lib/control-plane'
import {
  api,
  codingAction,
  date,
  gitAction,
  goalUrl,
  newRequestId,
  strataAction,
  strataBatchAction,
  taskName,
  taskState,
  testAction,
  verificationAction,
  useOperation,
  type Feed,
  type Goal,
} from '../lib/workspace'
import { reviewSetups, type ReviewSetup } from '../lib/review-setups'
import Workflow from '../Workflow'
import ActivityTimeline from './ActivityTimeline'
import { MemoryPicker, MemoryPreview } from './MemorySelection'
import { useMemoryPreview } from '../lib/memory-preview'
import { Alert, Empty, Facts, Filter, Heading, Receipt, Status } from '../ui'

const defaultEndpoint = 'http://127.0.0.1:8080/v1'
const actions = [
  {
    id: gitAction,
    name: 'Read-only Git check',
    note: 'Inspect HEAD and the root tree',
    icon: GitBranch,
  },
  { id: testAction, name: 'Pinned pytest', note: 'Test a commit offline in Docker', icon: FlaskConical },
  { id: codingAction, name: 'Python coding', note: 'Unsloth with Docker tests', icon: CodeXml },
  { id: strataAction, name: 'Strata review', note: 'Static patch without Docker', icon: ShieldCheck },
  { id: strataBatchAction, name: 'Strata batch review', note: 'Two or three approved Python files', icon: ShieldCheck },
  { id: verificationAction, name: 'Verify reviewed candidate', note: 'Compare baseline and candidate offline', icon: FlaskConical },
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
  const [model, setModel] = useState('')
  const [sourceReview, setSourceReview] = useState('')
  const [clock, setClock] = useState(() => Date.now())
  const [modulePath, setModulePath] = useState('')
  const [effort, setEffort] = useState('low')
  const [useMemory, setUseMemory] = useState(false)
  const [memoryRefs, setMemoryRefs] = useState<MemoryReference[]>([])
  const [strataEndpoint, setStrataEndpoint] = useState(defaultEndpoint)
  const [copiedFrom, setCopiedFrom] = useState<string>()
  const setupDetails = useRef<HTMLDetailsElement>(null)
  const batchReview = action === strataBatchAction
  const staticReview = action === strataAction || batchReview
  const verification = action === verificationAction
  useEffect(() => {
    if (!verification || !goal) return
    const timer = window.setInterval(() => setClock(Date.now()), 30000)
    return () => window.clearInterval(timer)
  }, [verification, goal])
  const paths = modulePath.split(/\r?\n/).map((path) => path.trim()).filter(Boolean)
  const validPaths = paths.length >= 2 && paths.length <= 3 && paths.every((path) => path.length <= 150 && path.endsWith(".py")) && new Set(paths.map((path) => path.toLowerCase())).size === paths.length
  const muse = /^unsloth\/Muse-Glimmer-1\.5-30B-GGUF(:|$)/.test(model.trim())
  const options: CodingOptions | undefined =
    action === codingAction || staticReview
      ? {
          model: model.trim(),
          ...(batchReview ? { targets: paths } : { target: modulePath.trim() }),
          reasoning: !staticReview && muse ? effort : null,
          ...(staticReview ? { endpoint: strataEndpoint.trim() } : {}),
        }
      : undefined
  const [saved, setSaved] = useState<Goal>()
  const operation = useOperation()
  const request = useRef<{ key: string; id: string } | undefined>(undefined)
  const taskRequest = useRef<{ key: string; id: string } | undefined>(undefined)
  const eligible = projects.filter((p) => p.repo_path)
  const selected = goal?.project_id ?? (project || (eligible.length === 1 ? eligible[0].id : ''))
  const checkout = eligible.find((p) => p.id === selected)
  const root = checkout?.repo_path
  const setups = !goal && root && goals.data && !goals.error
    ? reviewSetups(goals.data, selected, root) : []
  const changedCheckout = !!copiedFrom && copiedFrom !== checkout?.repo_path
  function loadSetup(setup: ReviewSetup) {
    if (!checkout?.repo_path || operation.busy || disabled || goals.error) return
    setProject(checkout.id)
    setCopiedFrom(checkout.repo_path)
    setAction(setup.action)
    setModel(setup.model)
    setModulePath(setup.files)
    setStrataEndpoint(setup.endpoint)
    resetMemory()
    if (setupDetails.current) setupDetails.current.open = false
    document.getElementById('title')?.focus()
  }
  function clearSetup() {
    if (!copiedFrom) return
    setCopiedFrom(undefined)
    setModel('')
    setModulePath('')
    setStrataEndpoint(defaultEndpoint)
    resetMemory()
  }
  const explicitMemory = batchReview && useMemory && memoryRefs.length > 0
    ? { project_id: selected, preferences: memoryRefs } : undefined
  function resetMemory() {
    setUseMemory(false)
    setMemoryRefs([])
  }
  // Retention is not guaranteed merely by the review receipt. Only present
  // plausible scoped reviews; the backend rechecks actual payload and expiry.
  const sources = useMemo(() => (goal?.tasks ?? []).filter(task => {
    const targets = task.sandbox?.coding?.targets
    return (
      task.action === strataBatchAction && task.session_id === goal?.id &&
      task.project_id === goal?.project_id && task.state === 'complete' &&
      task.receipt?.status === 'review_ready' &&
      task.sandbox?.coding?.candidate_retention === 'private_sqlite_candidate_24h_v1' &&
      Array.isArray(targets) && targets.length >= 2 && targets.length <= 3 &&
      targets.every(p =>
        /^[a-z][a-z0-9_]{0,39}\.py$/.test(p) &&
        !['conftest.py', 'pytest.py', 'sitecustomize.py', 'usercustomize.py'].includes(p)) &&
      clock + 180_000 < Date.parse(task.completed_at ?? '') + 24 * 60 * 60 * 1000
    )
  }), [goal, clock])
  const sourceSelected = sources.some(task => task.id === sourceReview)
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
        if (request.current?.key !== key) request.current = { key, id: newRequestId() }
        const row = await api.createInboxSession(request.current.id, selected, title.trim())
        session = { ...row, tasks: [] }
        setSaved(session)
      }
      try {
        if (!draftOnly) {
          const taskOptions = verification ? { source_review_id: sourceReview }
            : explicitMemory ? { ...options!, memory: explicitMemory } : options
          const key = JSON.stringify([session.id, action, taskOptions])
          if (taskRequest.current?.key !== key) taskRequest.current = { key, id: newRequestId() }
          await api.createInboxTask(session.id, taskRequest.current.id, action, taskOptions)
          taskRequest.current = undefined
          resetMemory()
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
    disabled || operation.busy || changedCheckout || !checkout || (!goal && !title.trim()) || !!goal?.unavailable
    || (verification && (!goal || !sourceSelected))
    || (batchReview && useMemory && memoryRefs.length === 0)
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
      {setups.length > 0 && (
        <details className="review-setups" ref={setupDetails}>
          <summary>Reuse a Strata setup · {checkout?.name}</summary>
          <p>Replace the review fields with files, model and local address from a previous static review.
            Keep your new goal. No patch, preferences, key or approval carries over.</p>
          {setups.map(({ setup, completed, id }) => (
            <div key={id} className="spread">
              <div>
                <strong>{setup.files.split('\n').join(', ')}</strong>
                <small>{setup.model} · {setup.endpoint}</small>
                <small>Reviewed {date(completed)} · Not a test result</small>
              </div>
              <button type="button" disabled={disabled || operation.busy}
                aria-label={'Use setup for ' + setup.files.split('\n').join(', ') + ' with ' + setup.model + ' at ' + setup.endpoint}
                onClick={() => loadSetup(setup)}>Use setup</button>
            </div>
          ))}
        </details>
      )}
      {copiedFrom && (
        <div className="spread">
          <p role="status">{changedCheckout
            ? 'The checkout changed. Clear the copied setup before continuing.'
            : 'Setup copied. Review scope pins the current commit for fresh approval. Save draft keeps only the goal.'}</p>
          <button type="button" disabled={operation.busy} onClick={clearSetup}>Clear setup</button>
        </div>
      )}
      <fieldset className="choices" disabled={operation.busy}>
        <legend className="sr-only">Choose a task</legend>
        {actions.filter(({ id }) => id !== verificationAction || !!goal).map(({ id, name, note, icon: Icon }) => (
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
              onChange={() => { clearSetup(); setAction(id); resetMemory() }}
            />
          </label>
        ))}
      </fieldset>
      {verification && (
        <div className="stack">
          <p>Select a retained batch review in this goal. Forge prepares a separate approved test scope
            with committed independent tests and a local Docker image. No model or API key is needed.</p>
          <label>
            Source review
            <select value={sourceSelected ? sourceReview : ''} disabled={operation.busy} required
              onChange={e => setSourceReview(e.target.value)}>
              <option value="">Select a reviewed candidate</option>
              {sources.map(task => <option key={task.id} value={task.id}>
                {task.sandbox?.coding?.targets?.join(', ')} · {date(task.completed_at ?? '')}
              </option>)}
            </select>
          </label>
          {!sources.length && <p>No recent eligible batch review in this goal. Run a new batch review first.</p>}
          <p>Availability, exact source and expiry are checked by the runtime. Nothing runs until you separately approve and launch.</p>
        </div>
      )}
      {options && (
        <div className="stack">
          <p>
            {batchReview
              ? 'Choose two or three committed Python files. Forge accepts the coordinated static patch only if every edit is valid and all scoped files compile. Tests and project code are not run.'
              : staticReview
              ? 'Choose an existing committed Python file. Strata proposes one edit, and Forge checks its syntax for review. Project code and tests stay unexecuted.'
              : 'Use a small synthetic project with one editable module, optional SPEC.md, and committed tests/test_*.py. The model can create the module if it is missing.'}
          </p>
          {staticReview && (
            <label>
              Strata loopback endpoint
              <input
                value={strataEndpoint}
                required
                maxLength={64}
                autoComplete="off"
                disabled={operation.busy}
                onChange={(e) => setStrataEndpoint(e.target.value)}
              />
            </label>
          )}
          {batchReview ? (
            <label>
              Editable Python files (one per line)
              <textarea value={modulePath} required rows={3} maxLength={452}
                placeholder={'first.py\nsecond.py'} disabled={operation.busy}
                onChange={(e) => setModulePath(e.target.value)} />
            </label>
          ) : (
            <label>
              Editable Python file
              <input
                value={modulePath}
                required
                maxLength={staticReview ? 150 : 43}
                placeholder="example.py"
                disabled={operation.busy}
                onChange={(e) => setModulePath(e.target.value)}
              />
            </label>
          )}
          <label>
            Loaded {staticReview ? 'Strata' : 'Unsloth'} model ID
            <input
              value={model}
              required
              maxLength={512}
              autoComplete="off"
              placeholder="Exact loaded model ID"
              disabled={operation.busy}
              onChange={(e) => setModel(e.target.value)}
            />
          </label>
          {!staticReview && muse && (
            <label>
              Reasoning effort
              <select
                value={effort}
                onChange={(e) => setEffort(e.target.value)}
                disabled={operation.busy}
              >
                {['low', 'medium', 'high', 'xhigh'].map((value) => (
                  <option key={value}>{value}</option>
                ))}
              </select>
            </label>
          )}
          {batchReview && checkout && (
            <div className="stack">
              <label className="row"><input type="checkbox" checked={useMemory} disabled={operation.busy || disabled}
                onChange={e => { setUseMemory(e.target.checked); setMemoryRefs([]) }} />
                Use project preferences (optional)</label>
              {useMemory && <MemoryPicker key={selected} project={selected} disabled={operation.busy || disabled}
                selected={memoryRefs} onSelect={setMemoryRefs} />}
            </div>
          )}
          {staticReview ? (
            <p>The endpoint must require a Strata API key and support exact counts for text chat.</p>
          ) : (
            <p>
              Requires local Docker and a loaded model with exact token counts.{' '}
              <a href="#watch/model">Check local model</a>
            </p>
          )}
        </div>
      )}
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
              onChange={(e) => { clearSetup(); setProject(e.target.value); resetMemory() }}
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
          <button
            className="primary"
            disabled={blocked || (!!options && (!options.model || (batchReview ? !validPaths : !options.target)))}
          >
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
        <ActivityTimeline key={goal.id} goal={goal} />
        <h2>{goal.tasks.length ? 'Add another task' : 'Choose a task'}</h2>
        {composer}
      </>
    )
  return (
    <>
      <header className="hero">
        <div>
          <h1>What’s your goal?</h1>
          <p>Choose a task. You’ll review its scope and approve it before it runs.</p>
        </div>
        <Workflow />
      </header>
      {composer}
      <p className="hint">
        <ShieldCheck size={16} />
        Strata supports single-file and bounded batch review. General coding and diff export aren’t available
        here.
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
                  {task?.sandbox?.coding ? (
                    <CodeXml />
                  ) : task?.sandbox ? (
                    <FlaskConical />
                  ) : task ? (
                    <GitBranch />
                  ) : (
                    <FolderGit2 />
                  )}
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
              {!filtered ? (
                goals.error ? (
                  'History unavailable'
                ) : (
                  'Loading goals…'
                )
              ) : query ? (
                <>
                  No matching goals. <button onClick={() => setQuery('')}>Clear search</button>
                </>
              ) : (
                <>
                  Save your first goal to return to its tasks and receipts here.{' '}
                  <a href="#projects">Browse projects →</a>
                </>
              )}
            </Empty>
          )}
        </div>
      </section>
    </>
  )
}

type Transition = 'approve' | 'deny' | 'revoke' | 'check' | 'run' | 'recover'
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
  const [readiness, setReadiness] = useState<CodingPreflight>()
  const [pending, setPending] = useState<Transition>()
  const { session_id, id, digest, sandbox, state, receipt } = task
  const coding = sandbox?.coding
  const verification = task.action === verificationAction
  const verificationScope = sandbox?.verification
  const manifest = verificationScope?.manifest
  const batchReview = task.action === strataBatchAction
  const staticReview = task.action === strataAction || batchReview
  const provider = staticReview ? 'strata' : 'unsloth'
  const providerName = staticReview ? 'Strata' : 'Unsloth'
  const secret = useRef<HTMLInputElement>(null)
  const cancellation = useOperation()
  const supported =
    ((task.action === gitAction && !sandbox) ||
      (task.action === testAction && !!sandbox && !coding && !verificationScope) ||
      (verification && !!verificationScope && !coding && verificationScope.action === verificationAction &&
        verificationScope.run_id === id && manifest?.session_id === session_id &&
        manifest?.project_id === task.project_id && manifest.review_task_id !== id &&
        verificationScope.expires_at === task.expires_at && verificationScope.image_id === sandbox?.image_id &&
        manifest.commit === sandbox?.commit && manifest.baseline_sha256 === sandbox?.archive_sha256 &&
        verificationScope.runner_sha256 === sandbox?.runner_sha256) ||
      ((task.action === codingAction || staticReview) &&
        coding?.run_id === id &&
        coding.goal_id === session_id &&
        (staticReview ? coding.provider === 'strata' && !sandbox?.image_id : !coding.provider) &&
        (batchReview ? coding.execution === 'static_batch_review_only' && Array.isArray(coding.targets) && coding.targets.length >= 2 && coding.targets.length <= 3 : !!coding.target))) &&
    (!receipt || !!receipt.sandbox === !!sandbox)
  const active = state === 'pending' || state === 'approved'
  const memoryPreview = useMemoryPreview(coding?.memory_project ?? '', coding?.memory_refs, coding?.memory_policy, active && batchReview, task.project_id)
  const memoryAllowed = !memoryPreview.linked || (batchReview && coding?.memory_project === task.project_id && memoryPreview.ready)
  const ready = state === 'approved' && readiness?.digest === digest
  function change(action: Transition) {
    setPending(action)
    void perform(async () => {
      if (['approve', 'check', 'run'].includes(action) && !memoryAllowed)
        throw new Error('Selected preferences are unavailable or stale. Request a fresh scope.')
      if (action === 'check') {
        setReadiness(undefined)
        const key = secret.current?.value ?? ''
        if (!key && !desktop) {
          secret.current?.focus()
          throw new Error('Enter the local ' + providerName + ' key to check readiness.')
        }
        setReadiness(await api.checkCoding(session_id, id, digest, key, provider))
      } else if (action === 'run' && coding) {
        if (!ready) throw new Error('Check coding readiness before launch.')
        setReadiness(undefined)
        const key = secret.current?.value ?? ''
        if (!key && !desktop) {
          throw new Error('Enter the local key for this launch.')
        }
        if (secret.current) secret.current.value = ''
        await api.runCoding(session_id, id, digest, key, provider)
      } else if (action === 'run') await api.runInboxTask(session_id, id, digest)
      else if (action === 'revoke') await api.revokeInboxTask(session_id, id, digest)
      else if (action === 'recover') await api.recoverInboxTask(session_id, id, digest)
      else await api.decideInboxTask(session_id, id, digest, action === 'approve')
    }, refresh)
  }
  const scope = (
    <Facts
      rows={{
        ...(coding
          ? {
              Goal: coding.goal,
              [batchReview ? 'Only editable files' : 'Only editable file']: batchReview ? coding.targets?.join(', ') : coding.target,
              Provider: providerName,
              'Local model': coding.model,
              Reasoning: coding.reasoning ?? 'Model default',
              Endpoint: coding.endpoint,
              ...(batchReview ? {
                'Candidate retention': coding.candidate_retention === 'private_sqlite_candidate_24h_v1'
                  ? 'Eligible source bytes in private local storage for up to 24 hours; testing needs separate approval.'
                  : 'Review only; no private candidate retention.',
              } : {}),
              [staticReview ? 'Review contract SHA-256' : 'Candidate runner SHA-256']:
                coding.candidate_runner_sha256,
              'Prompt SHA-256': coding.prompt_sha256,
              'Goal ID': coding.goal_id,
              'Run ID': coding.run_id,
            }
          : {}),
        ...(verification && manifest ? {
          'Source review ID': manifest.review_task_id,
          'Reviewed files': manifest.targets.join(', '),
          'Original review approval SHA-256': manifest.review_approval_digest,
          'Original review receipt SHA-256': manifest.review_receipt_sha256,
          'Original reviewed candidate SHA-256': manifest.review_candidate_sha256,
          'Independent tests SHA-256': manifest.tests_sha256,
          'Full candidate SHA-256': manifest.candidate_sha256 + ' · ' + manifest.candidate_bytes + ' bytes',
        } : {}),
        Checkout: task.checkout,
        ...(sandbox
          ? {
              'Pinned commit': sandbox.commit,
              Command: sandbox.command,
              ...(sandbox.image_id ? { 'Local image': sandbox.image_id } : {}),
              'Archive SHA-256': sandbox.archive_sha256 + ' · ' + sandbox.archive_bytes + ' bytes',
              ...(staticReview ? {} : { 'Runner SHA-256': sandbox.runner_sha256 }),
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
          {coding ? <CodeXml /> : sandbox ? <FlaskConical /> : <GitBranch />}
          {taskName(task)}
        </h2>
        <span aria-live="polite">
          <Status value={taskState(task)} />
        </span>
      </div>
      {supported && <Workflow task={task} stale={disabled} codingChecked={ready && !disabled} />}
      {state === 'expired' && <p>This approval expired. Request a fresh scope to continue.</p>}
      {!supported ? (
        <Alert>Unsupported action or missing scope. Launch unavailable.</Alert>
      ) : (
        <>
          {active && (
            <p>
              {verification
                ? 'Compare the exact committed baseline and reviewed candidate in two fresh offline Docker containers. Independent committed tests stay unchanged. No model call, API key, host execution or automatic application.'
                : batchReview
                ? 'Strata receives the goal and only the approved pinned files. Every proposed edit must pass; no partial patch or test result is published.'
                : staticReview
                ? 'Strata receives the goal and one pinned file. Forge returns a static patch for you to review and test.'
                : coding
                  ? 'The local model can read the committed exercise and change one Python module. Forge runs up to two offline test attempts. The resulting patch is for review.'
                  : sandbox
                    ? 'One offline Docker run of committed code. No network, host mounts or export.'
                    : 'Resolve HEAD at execution and read its root tree once. No file changes, tests or model calls.'}
            </p>
          )}
          {batchReview && memoryPreview.linked && <MemoryPreview project={coding?.memory_project ?? ''}
            refs={coding?.memory_refs} preview={memoryPreview} active={active} disabled={busy || disabled} />}
          {receipt && <Receipt row={receipt} />}
          {state === 'pending' || (state === 'approved' && !coding) ? (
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
          {state === 'checking' && staticReview && (
            <p>
              A saved claim does not confirm Strata is still computing after a restart.
              Cancel prevents patch publication; it may not stop local model computation.
            </p>
          )}
          {state === 'checking' && task.recover_after && (
            <p>
              Interrupted claims can be resolved after {date(task.recover_after)}. Recovery records a
              blocked result.
            </p>
          )}
          {state === 'approved' && coding && desktop && (
            <p>The desktop reads the {providerName} key from macOS Keychain.</p>
          )}
          {state === 'approved' && coding && !desktop && (
            <label>
              {providerName} key for this run
              <input
                ref={secret}
                type="password"
                autoComplete="off"
                maxLength={512}
                onChange={() => setReadiness(undefined)}
                disabled={busy || disabled}
              />
            </label>
          )}
          {state === 'approved' && coding && (
            <div role="status">
              {ready && readiness ? (
                <p>
                  Readiness checked. The first prompt uses{' '}
                  <strong>{readiness.input_tokens.toLocaleString()}</strong> tokens with{' '}
                  <strong>{readiness.output_reserve.toLocaleString()}</strong> reserved for output. The
                  effective request limit is <strong>{readiness.request_limit.toLocaleString()}</strong>{' '}
                  tokens (model context {readiness.model_context.toLocaleString()}). Forge checks again
                  at launch.
                </p>
              ) : (
                <p>
                  {staticReview
                    ? 'Check Strata authentication, the loaded model, and the first prompt budget before launch.'
                    : 'Check the local sandbox, loaded model, and first prompt budget before launch.'}
                </p>
              )}
            </div>
          )}
          <div className="row">
            {state === 'pending' && (
              <>
                <button
                  className="primary"
                  disabled={busy || disabled || !memoryAllowed}
                  onClick={() => change('approve')}
                >
                  Approve{' '}
                  {verification
                    ? 'candidate verification'
                    : batchReview
                    ? 'Strata batch review'
                    : staticReview
                    ? 'Strata review'
                    : coding
                      ? 'Python coding'
                      : sandbox
                        ? 'pinned test'
                        : 'Git check'}
                </button>
                <button disabled={busy || disabled} onClick={() => change('deny')}>
                  Deny
                </button>
              </>
            )}
            {state === 'approved' && (
              <>
                {coding && (
                  <button
                    className={ready ? undefined : 'primary'}
                    disabled={busy || disabled || !memoryAllowed}
                    onClick={() => change('check')}
                  >
                    Check coding readiness
                  </button>
                )}
                <button
                  className={coding && !ready ? undefined : 'primary'}
                  disabled={busy || disabled || !memoryAllowed || (!!coding && !ready)}
                  onClick={() => change('run')}
                >
                  Run approved{' '}
                  {verification ? 'verification' : staticReview ? 'review' : coding ? 'coding task' : sandbox ? 'test' : 'check'}
                </button>
                <button disabled={busy || disabled} onClick={() => change('revoke')}>
                  Revoke approval
                </button>
              </>
            )}
            {state === 'checking' && (coding || verification) && !task.recoverable && (
              <button
                disabled={cancellation.busy || disabled}
                onClick={() =>
                  void cancellation.perform(async () => {
                    await api.cancelCoding(session_id, id, digest)
                  }, refresh)
                }
              >
                Cancel run
              </button>
            )}
            {state === 'checking' && task.recover_after && (
              <button disabled={busy || disabled || !task.recoverable} onClick={() => change('recover')}>
                Resolve interrupted claim
              </button>
            )}
          </div>
          {busy && state !== 'checking' && !receipt && (
            <p role="status">
              {pending === 'check'
                ? 'Checking readiness and counting the first prompt…'
                : pending === 'run'
                  ? 'Run requested. Waiting for saved receipt…'
                  : 'Updating task…'}
            </p>
          )}
          <Alert>{error || cancellation.error}</Alert>
        </>
      )}
    </article>
  )
}
