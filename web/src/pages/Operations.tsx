import { desktop } from '../lib/desktop'
import { useState } from 'react'
import { Activity, ChevronRight, FolderGit2, Plus, ShieldCheck } from 'lucide-react'
import type {
  Approval,
  ProjectSummary,
  RuntimeConfig,
  RuntimeRun,
  RuntimeSystem,
} from '../lib/control-plane'
import {
  api,
  date,
  goalUrl,
  projectUrl,
  taskName,
  taskState,
  type Feed,
  type Goal,
  useOperation,
} from '../lib/workspace'
import { Alert, Empty, Facts, Filter, Heading, Status } from '../ui'
import { Task } from './TaskInbox'

export function Projects({ projects }: { projects: Feed<ProjectSummary[]> }) {
  const [query, setQuery] = useState('')
  const rows = projects.data?.filter((p) =>
    (p.name + ' ' + (p.repo_path ?? '')).toLowerCase().includes(query.trim().toLowerCase()),
  )
  return (
    <>
      <Heading title="Projects">Choose a registered checkout for a goal or a daily Git check.</Heading>
      <Filter label="Search projects" value={query} onChange={setQuery} />
      <section className="grid">
        {rows?.map((p) => (
          <article key={p.id} className="panel stack">
            <h2 className="row">
              <FolderGit2 />
              {p.name}
            </h2>
            <code>{p.repo_path ?? 'No registered checkout'}</code>
            <div className="spread">
              <strong>{p.active_goal ?? 'No runtime goal'}</strong>
              {p.active_goal_status && <Status value={p.active_goal_status} />}
            </div>
            <p>
              {p.goal_count} runtime goals · {p.task_completed} of {p.task_total} tasks complete
            </p>
            {p.task_total > 0 && (
              <progress aria-label="Runtime task progress" value={p.task_completed} max={p.task_total} />
            )}
            {p.repo_path && (
              <div className="row">
                <a className="button primary" href={projectUrl(p.id)}>
                  <Plus size={16} />
                  New goal
                </a>
                <a className="button" href={'#watch?project=' + encodeURIComponent(p.id)}>
                  Repo Watch
                </a>
              </div>
            )}
          </article>
        ))}
      </section>
      {!rows?.length && !projects.error && (
        <Empty>
          {!rows
            ? 'Loading projects…'
            : query
              ? 'No matching projects.'
              : 'No projects found. Register a checkout in the local runtime to use checks.'}
        </Empty>
      )}
    </>
  )
}

type ActivityProps = { goals: Feed<Goal[]>; names: Map<string, string>; disabled: boolean }
export function Approvals({
  goals,
  approvals,
  disabled,
  names,
}: ActivityProps & { approvals: Feed<Approval[]> }) {
  const requests = goals.data?.flatMap((g) =>
    g.tasks.filter((t) => ['pending', 'approved'].includes(t.state)).map((t) => ({ g, t })),
  )
  return (
    <>
      <Heading title="Approvals">
        Review the checkout and exact action. An approved task still needs a separate launch.
      </Heading>
      <Alert>{approvals.error && 'Runtime approvals unavailable. Refresh for current decisions.'}</Alert>
      {requests?.map(({ g, t }) => (
        <section className="stack group" key={t.id}>
          <a className="row" href={goalUrl(g.id) + '?task=' + encodeURIComponent(t.id)}>
            {names.get(g.project_id) ?? g.project_id} / {g.title}
            <ChevronRight size={16} />
          </a>
          <Task task={t} disabled={disabled} refresh={goals.refresh} />
        </section>
      ))}
      {!!approvals.data?.length && <h2>Runtime requests</h2>}
      {approvals.data?.map((a) => (
        <Decision
          key={a.id}
          row={a}
          refresh={approvals.refresh}
          disabled={!!approvals.error || disabled}
        />
      ))}
      {!requests?.length &&
        !approvals.data?.length &&
        !approvals.error &&
        !goals.error &&
        !goals.data?.some((g) => g.unavailable) && (
          <Empty>
            {requests && approvals.data
              ? 'No pending requests or approved tasks awaiting launch.'
              : 'Loading approvals…'}
          </Empty>
        )}
    </>
  )
}

function Decision({
  row,
  refresh,
  disabled,
}: {
  row: Approval
  refresh: () => Promise<void>
  disabled: boolean
}) {
  const [reason, setReason] = useState('')
  const { busy, error, perform } = useOperation()
  function decide(approved: boolean) {
    void perform(async () => {
      await api.decideApproval(row.id, approved, reason.trim())
    }, refresh)
  }
  return (
    <article className="panel stack">
      <div className="spread">
        <h3 className="row">
          <ShieldCheck />
          {row.action_type}
        </h3>
        <Status value={row.risk + ' risk'} />
      </div>
      <Facts
        rows={{ Run: row.run_id, 'Requested by': row.requested_by, Expires: date(row.expires_at) }}
      />
      <pre>{JSON.stringify(row.action_preview, null, 2)}</pre>
      <label>
        Decision reason
        <input
          value={reason}
          maxLength={2000}
          onChange={(e) => setReason(e.target.value)}
          disabled={busy}
        />
      </label>
      <fieldset className="row" disabled={busy || disabled || !reason.trim()}>
        <button className="primary" onClick={() => decide(true)}>
          Approve runtime action
        </button>
        <button onClick={() => decide(false)}>Deny</button>
      </fieldset>
      <Alert>{error}</Alert>
    </article>
  )
}

export function Runs({ goals, names, runs, disabled }: ActivityProps & { runs: Feed<RuntimeRun[]> }) {
  const tasks = goals.data
    ?.flatMap((g) =>
      g.tasks.map((t) => ({
        g,
        t,
        time: t.completed_at ?? t.claimed_at ?? t.revoked_at ?? t.decided_at ?? t.created_at,
      })),
    )
    .sort((a, b) => b.time.localeCompare(a.time))
  return (
    <>
      <Heading title="Runs & activity">
        Open a task for its approval history, current state and receipt.
      </Heading>
      <section className="list panel">
        {tasks?.map(({ g, t, time }) => (
          <a key={t.id} className="item" href={goalUrl(g.id) + '?task=' + encodeURIComponent(t.id)}>
            <span className="tile">
              <Activity />
            </span>
            <div className="grow">
              <strong>{g.title}</strong>
              <small>
                {names.get(g.project_id) ?? g.project_id} · {taskName(t)} · {t.id.slice(0, 8)}
              </small>
            </div>
            <Status value={taskState(t)} />
            <time>{date(time)}</time>
            <ChevronRight size={16} />
          </a>
        ))}
        {!tasks?.length && (
          <Empty>{!tasks ? 'Task activity unavailable' : 'No task activity yet.'}</Empty>
        )}
      </section>
      <h2>Runtime runs</h2>
      <Alert>{runs.error && 'Run data unavailable. Displayed snapshots may be stale.'}</Alert>
      {runs.data?.map((r) => (
        <Run
          key={r.project_id + '-' + r.id}
          run={r}
          refresh={runs.refresh}
          disabled={disabled || !!runs.error}
        />
      ))}
      {!runs.error && !runs.data?.length && (
        <Empty>{runs.data ? 'No runtime runs.' : 'Loading snapshots…'}</Empty>
      )}
      {!desktop && <LegacyLauncher disabled={disabled || !!runs.error || !runs.data} refresh={runs.refresh} />}
    </>
  )
}

function Run({
  run: r,
  refresh,
  disabled,
}: {
  run: RuntimeRun
  refresh: () => Promise<void>
  disabled: boolean
}) {
  const [query, setQuery] = useState('')
  const [stop, setStop] = useState(false)
  const [message, setMessage] = useState('')
  const { busy, error, perform } = useOperation()
  const lines = r.log_tail.filter((line) => line.toLowerCase().includes(query.trim().toLowerCase()))
  const signal = r.log_tail.findLast((line) => /evaluator|verdict|VARIED|PASS|FAIL/i.test(line))
  return (
    <article className="panel stack">
      <div className="spread">
        <h2>{r.goal_title}</h2>
        <Status value={r.status} />
      </div>
      <p>
        {r.project_name} · {r.id} · {r.updated_at ? date(r.updated_at) : 'No timestamp'}
      </p>
      <div className="metrics">
        {Object.entries({
          Batch: r.batch,
          Tasks: r.task_completed + ' / ' + r.task_total,
          Files: r.file_count,
          Tests: r.test_count,
        }).map(([label, value]) => (
          <div key={label}>
            <small>{label}</small>
            <strong>{value}</strong>
          </div>
        ))}
      </div>
      <Facts
        rows={{
          Stage: r.current_node,
          'Current task': r.active_task,
          Attempts: r.attempt_count + ' · ' + r.no_progress_count + ' without progress',
          Executor: r.model,
          PID: r.pid,
        }}
      />
      {signal && <p>Latest evaluator signal · {signal}</p>}
      <div className="spread">
        <h3>Log tail</h3>
        <Filter label="Search events" value={query} onChange={setQuery} />
      </div>
      <pre>{lines.join('\n') || (query ? 'No matches' : 'No output yet.')}</pre>
      {r.pid != null && (
        <div className="row">
          {stop ? (
            <>
              <p>Signal PID {r.pid} and stop this project’s process group?</p>
              <button
                className="danger"
                disabled={disabled || busy}
                onClick={() =>
                  void perform(async () => {
                    const result = await api.stopRun(r.project_id)
                    setMessage('Stop request · ' + result.status)
                    setStop(false)
                  }, refresh)
                }
              >
                Confirm stop
              </button>
              <button disabled={busy} onClick={() => setStop(false)}>
                Cancel
              </button>
            </>
          ) : (
            <button className="danger" disabled={disabled || busy} onClick={() => setStop(true)}>
              Stop run
            </button>
          )}
        </div>
      )}
      <p role="status">{message}</p>
      <Alert>{error}</Alert>
    </article>
  )
}

function LegacyLauncher({ disabled, refresh }: { disabled: boolean; refresh: () => Promise<void> }) {
  const [goal, setGoal] = useState('')
  const [review, setReview] = useState(false)
  const [message, setMessage] = useState('')
  const { busy, error, perform } = useOperation()
  return (
    <details className="panel">
      <summary>Legacy PGE launcher</summary>
      <div className="stack">
        <p>
          Separate legacy runtime. This can create a goal on the default project, start a detached
          worker, call configured providers and modify files. It does not use task approvals, guarantee a
          specific goal binding or export a diff.
        </p>
        <label>
          Legacy goal
          <textarea
            maxLength={500}
            disabled={busy || review}
            value={goal}
            onChange={(e) => {
              setGoal(e.target.value)
              setMessage('')
            }}
          />
        </label>
        <div className="row">
          {!review ? (
            <button
              disabled={disabled || busy || goal.trim().length < 3}
              onClick={() => setReview(true)}
            >
              Review legacy launch
            </button>
          ) : (
            <>
              <button
                className="danger"
                disabled={disabled || busy}
                onClick={() =>
                  void perform(async () => {
                    setReview(false)
                    setMessage('Launch requested. Check runtime runs before retrying.')
                    const result = await api.startRun(goal.trim())
                    setMessage(
                      (result.already_running
                        ? 'Already running'
                        : result.started
                          ? 'Started'
                          : 'Launch unconfirmed') +
                        ' · ' +
                        result.run_id,
                    )
                    setGoal('')
                  }, refresh)
                }
              >
                Start legacy PGE
              </button>
              <button onClick={() => setReview(false)}>Cancel</button>
            </>
          )}
        </div>
        <p role="status">{message}</p>
        <Alert>{error}</Alert>
      </div>
    </details>
  )
}

export function Config({
  system,
  config,
}: {
  system: Feed<RuntimeSystem>
  config: Feed<RuntimeConfig>
}) {
  const s = system.data
  const c = config.data
  return (
    <>
      <Heading title="Runtime config">
        Read-only health and resolved settings from this installation.
      </Heading>
      {s && (
        <section className="panel stack">
          <h2>Local services</h2>
          <Facts
            rows={{
              'Control plane': s.control_plane.status + ' · PID ' + s.control_plane.pid,
              Gateway: s.gateway.status + (s.gateway.pid ? ' · PID ' + s.gateway.pid : ''),
              'Active PGE runs': s.active_pge_runs,
            }}
          />
        </section>
      )}
      <Alert>{config.error && 'Configuration unavailable. Displayed values may be stale.'}</Alert>
      {c?.runtime_profile && (
        <section className="panel stack" aria-label="Desktop runtime dependency profile">
          <h2>Desktop runtime profile</h2>
          <Facts rows={{
            Profile: c.runtime_profile.kind === 'desktop-only'
              ? 'Desktop only'
              : c.runtime_profile.kind === 'full-or-source'
                ? 'Full Forge or source checkout'
                : 'Unknown profile',
            Version: c.runtime_profile.version ?? 'Unpackaged source',
            Revision: c.runtime_profile.revision ?? 'Unpaired runtime',
            Protocol: c.runtime_profile.protocol ?? 'Unknown',
            orjson: c.runtime_profile.orjson_available ? 'Importable (not isolated)' : 'Not importable',
          }} />
          <Alert>{(c.runtime_profile.orjson_available || c.runtime_profile.kind !== 'desktop-only') && (
            c.runtime_profile.orjson_available
              ? 'This environment does not exclude orjson. Use the isolated desktop-only runtime for local reviews.'
              : 'This environment is not the isolated desktop-only runtime. Use the isolated desktop-only runtime for local reviews.'
          )}</Alert>
        </section>
      )}
      {c && (
        <div className="grid">
          <section className="panel stack">
            <h2>Executor provider</h2>
            <Facts
              rows={{
                Backend: c.provider.kind,
                'Base URL': c.provider.base_url,
                Model: c.provider.model,
              }}
            />
            <h3>Role routing</h3>
            <Facts rows={c.roles} />
          </section>
          <section className="panel stack">
            <h2>Storage</h2>
            <Facts
              rows={{
                Home: c.home,
                Workspaces: c.workspaces,
                Database: c.database,
                'Default project': c.default_project,
              }}
            />
          </section>
        </div>
      )}
    </>
  )
}
