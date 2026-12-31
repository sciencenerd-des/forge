import { useEffect, useEffectEvent, useMemo, useRef, useState } from 'react'
import { desktop } from './lib/desktop'
import DesktopRuntime from './pages/DesktopRuntime'
import {
  Activity,
  CalendarClock,
  ChevronRight,
  FolderGit2,
  House,
  Monitor,
  Plus,
  RefreshCw,
  Settings2,
  ShieldCheck,
  SquareTerminal,
  Cpu,
} from 'lucide-react'
import { api, goalUrl, listGoals, useFeed } from './lib/workspace'
import { Alert } from './ui'
import Goals from './pages/TaskInbox'
import RepoWatch from './pages/RepoWatch'
import Settings from './pages/Settings'
import ProjectMemory from './pages/ProjectMemory'
import { Approvals, Projects, Runs, Config } from './pages/Operations'
import './App.css'

const pages = [
  { id: 'goals', label: 'Goals & tasks', short: 'Goals', icon: House },
  { id: 'projects', label: 'Projects', short: 'Projects', icon: FolderGit2 },
  { id: 'approvals', label: 'Approvals', short: 'Approvals', icon: ShieldCheck },
  { id: 'runs', label: 'Runs & activity', short: 'Runs', icon: Activity },
  { id: 'watch', label: 'Repo Watch', short: 'Watch', icon: CalendarClock },
  { id: 'settings', label: 'Settings', short: 'Settings', icon: Settings2 },
]
const getSystem = () => api.getRuntimeSystem()
const getProjects = () => api.listProjects()
const getApprovals = () => api.listApprovals('pending')
const getRuns = () => api.listRuntimeRuns()
const getConfig = () => api.getRuntimeConfig()

export default function App() {
  const [hash, setHash] = useState(location.hash)
  const [path, query] = hash.slice(1).split('?')
  const [view, detail] = path.split('/')
  const page = pages.find((p) => p.id === view) ?? pages[0]
  const params = new URLSearchParams(query)
  const project = params.get('project') ?? ''
  const system = useFeed(getSystem, 5000)
  const projects = useFeed(getProjects, 15000)
  const config = useFeed(getConfig, 30000)
  const runs = useFeed(getRuns, page.id === 'runs' ? 2000 : 15000)
  const approvals = useFeed(getApprovals, 10000)
  const goals = useFeed(
    listGoals,
    (detail && page.id === 'goals') || page.id === 'approvals' || page.id === 'runs' ? 5000 : 30000,
  )
  const [updating, setUpdating] = useState(false)
  const count = useMemo(
    () =>
      (approvals.data?.length ?? 0) +
      (goals.data?.reduce(
        (sum, g) => sum + g.tasks.reduce((n, t) => n + (t.state === 'pending' ? 1 : 0), 0),
        0,
      ) ?? 0),
    [approvals.data, goals.data],
  )
  const partial = goals.data?.some((g) => g.unavailable)
  const health = system.error ? 'offline' : (system.data?.control_plane.status ?? 'connecting')
  const offline = !!system.error
  // The native host can become ready between the initial reads and
  // the slower 15–30s polls. On recovery, retry reads, never actions.
  const wasOffline = useRef(false)
  const refreshAfterRecovery = useEffectEvent(() => {
    for (const feed of [projects, config, runs, approvals, goals]) {
      void feed.refresh()
    }
  })
  useEffect(() => {
    if (wasOffline.current && health === 'running') refreshAfterRecovery()
    if (offline || health === 'running') wasOffline.current = offline
  }, [offline, health])
  const stale = offline || !!goals.error || !goals.data
  const showApprovalCount = !stale && !partial && !approvals.error && count > 0
  const current = goals.data?.find((g) => g.id === detail)
  const names = useMemo(
    () => new Map(projects.data?.map((p) => [p.id, p.name])),
    [projects.data],
  )
  const showingGoals = ['goals', 'approvals', 'runs'].includes(page.id)

  useEffect(() => {
    function navigate() {
      setHash(location.hash)
      window.scrollTo(0, 0)
      document.getElementById('main')?.focus({ preventScroll: true })
    }
    window.addEventListener('hashchange', navigate)
    return () => window.removeEventListener('hashchange', navigate)
  }, [])
  useEffect(() => {
    document.title = page.label + ' · Forge'
    if (hash === '#goals?new') document.getElementById('title')?.focus()
  }, [page, hash])
  async function refresh() {
    setUpdating(true)
    await Promise.all([system, projects, config, runs, approvals, goals].map((feed) => feed.refresh()))
    setUpdating(false)
  }
  return (
    <div className="shell" data-stale={stale || !!runs.error || undefined}>
      <a
        href="#main"
        className="skip"
        onClick={(e) => {
          e.preventDefault()
          document.getElementById('main')?.focus()
        }}
      >
        Skip to content
      </a>
      <aside className="rail">
        <a href="#goals" className="brand">
          <img alt="" src="/favicon.svg" />
          Forge
        </a>
        <a
          className="button primary new"
          href="#goals?new"
          onClick={() => {
            if (hash === '#goals?new') document.getElementById('title')?.focus()
          }}
        >
          <Plus />
          New goal
        </a>
        <nav aria-label="Primary">
          {pages.map(({ label, short, icon: Icon, id }) => (
            <a
              key={id}
              href={'#' + id}
              aria-label={id === 'approvals' && showApprovalCount ? undefined : label}
              aria-current={page.id === id ? 'page' : undefined}
            >
              <Icon />
              <span className="long">{label}</span>
              <span className="short">{short}</span>
              {id === 'approvals' && showApprovalCount && (
                <b>{count}</b>
              )}
            </a>
          ))}
        </nav>
        <section className="recent">
          <h3>Recent goals</h3>
          {goals.data?.slice(0, 5).map((goal) => (
            <a
              key={goal.id}
              href={goalUrl(goal.id)}
              title={goal.title}
              aria-current={goal.id === detail ? 'location' : undefined}
            >
              <SquareTerminal size={15} />
              <span>{goal.title}</span>
            </a>
          ))}
          {!goals.data?.length && (
            <p>{goals.error ? 'History unavailable' : 'Saved goals appear here.'}</p>
          )}
        </section>
        <footer>
          <a href="#watch/model">
            <Cpu />
            Local model
          </a>
          <a href="#settings/config">
            <Monitor />
            Runtime config
          </a>
        </footer>
      </aside>
      <div className="workspace">
        <header className="bar">
          <div className="row">
            <a href="#goals" className="root">
              <img alt="" src="/favicon.svg" />
              Workspace
            </a>
            <ChevronRight size={14} />
            <a href={'#' + page.id}>{page.label}</a>
          </div>
          <div className="row">
            <a
              className={'health ' + health}
              href="#settings/config"
              aria-label={health === 'running' ? 'Local online · Control plane' : 'Control plane ' + health}
            >
              <i />
              {health === 'running' ? 'Local online' : health}
            </a>
            <button
              className="icon"
              aria-label="Refresh workspace"
              onClick={refresh}
              disabled={updating}
            >
              <RefreshCw size={16} />
            </button>
          </div>
        </header>
        <main id="main" tabIndex={-1} className="stack">
          {desktop && (offline || page.id === 'settings') && <DesktopRuntime />}
          <Alert>
            {offline && (desktop
              ? 'Local runtime offline. Saved data may be stale.'
              : 'Control plane offline. Saved data may be stale. Check forge serve and refresh.')}
          </Alert>
          {!offline && (
            <>
              <Alert>
                {showingGoals &&
                  goals.error &&
                  'Goals unavailable. Any saved data shown may be stale. Refresh before continuing.'}
              </Alert>
              <Alert>
                {showingGoals &&
                  partial &&
                  'Some task histories are unavailable. Refresh to check for missing actions.'}
              </Alert>
              <Alert>
                {projects.error && 'Project list unavailable. Refresh before choosing a checkout.'}
              </Alert>
            </>
          )}
          {page.id === 'goals' && (
            <Goals
              key={hash}
              goals={goals}
              goal={current}
              detail={detail}
              projects={projects.data ?? []}
              focusTask={params.get('task')}
              initialProject={project}
              disabled={stale || !!projects.error}
            />
          )}
          {page.id === 'projects' && <Projects projects={projects} />}
          {page.id === 'approvals' && (
            <Approvals goals={goals} approvals={approvals} disabled={stale} names={names} />
          )}
          {page.id === 'runs' && <Runs goals={goals} runs={runs} disabled={offline} names={names} />}
          {page.id === 'watch' && (
            <RepoWatch
              key={hash}
              model={detail === 'model'}
              projects={projects.data ?? []}
              initialProject={project}
              disabled={offline || !!projects.error}
            />
          )}
          {page.id === 'settings' && (
            <>
              <div className="tabs">
                {!desktop && <a href="#settings" aria-current={!detail}>Providers</a>}
                <a href="#settings/config" aria-current={detail === 'config' || (desktop && !detail)}>Runtime config</a>
                <a href="#settings/memory" aria-current={detail === 'memory'}>Project memory</a>
              </div>
              {detail === 'memory' ? (
                <ProjectMemory projects={projects.data ?? []} disabled={offline || !!projects.error} />
              ) : detail === 'config' || desktop ? (
                <Config system={system} config={config} />
              ) : (
                <Settings disabled={offline} />
              )}
            </>
          )}
        </main>
      </div>
    </div>
  )
}
