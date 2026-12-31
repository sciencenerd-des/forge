// Real Vite entry and Chromium. Synthetic, same-origin API only.
import assert from 'node:assert/strict'
import { mkdir } from 'node:fs/promises'
import { chromium } from 'playwright-core'
import { createServer } from 'vite'
import { randomUUID } from 'node:crypto'

process.env.FORGE_CONTROL_TOKEN = 'synthetic'
process.env.FORGE_CONTROL_URL = 'http://127.0.0.1:1'
const server = await createServer({ server: { host: '127.0.0.1', port: 0 } })
await server.listen()
const origin = server.resolvedUrls.local[0]
const screens = process.env.FORGE_UI_SCREENSHOTS
const stamp = '2026-07-10T10:30:00Z'
const checkout = '/fixtures/orbit'
const project = {
  id: 'orbit',
  name: 'Orbit API',
  repo_path: checkout,
  goal_count: 1,
  active_goal: 'Review token rotation',
  active_goal_status: 'blocked',
  task_total: 7,
  task_completed: 4,
}
let runtimeProfile = { kind: 'desktop-only', version: '0.1.0', orjson_available: false }
const profiles = {
  default: {
    base_url: 'http://localhost:11434/v1',
    model: 'fixture-model',
    api_key: '••••',
    auth_mode: 'api_key',
  },
}
const commit = 'e2b9417c'.repeat(5)
const receipt = {
  id: randomUUID(),
  project_id: 'orbit',
  created_at: stamp,
  commit,
  status: 'passed',
  reason: null,
  checks: [
    { name: 'Resolve HEAD commit', exit_code: 0 },
    { name: 'Read pinned root tree', exit_code: 0 },
  ],
}
const sandbox = {
  commit,
  archive_sha256: '3'.repeat(64),
  archive_bytes: 4096,
  image_id: 'sha256:' + 'a'.repeat(64),
  runner_sha256: '2'.repeat(64),
  command: '/usr/bin/python3 -I -B -m pytest -q -c /dev/null -p no:cacheprovider tests',
  limits: { seconds: 30, memory_mb: 512, cpus: 1 },
}
const sessions = []
const tasks = []
function task(session_id, id, action) {
  return {
    id,
    session_id,
    project_id: 'orbit',
    action,
    checkout,
    digest: 'e'.repeat(64),
    state: 'pending',
    created_at: stamp,
    expires_at: '2099-07-10T11:30:00Z',
    sandbox: action === 'sandbox.pytest_tests.v1' ? sandbox : null,
    receipt: null,
  }
}
for (const [title, state, test] of [
  ['Check the release branch', 'pending', false],
  ['Run the parser regression suite', 'passed', true],
  ['Inspect the latest commit', 'approved', false],
  ['Validate the migration tests', 'blocked', true],
]) {
  const s = { id: randomUUID(), project_id: 'orbit', title, created_at: stamp }
  sessions.push(s)
  const t = task(s.id, randomUUID(), test ? 'sandbox.pytest_tests.v1' : 'repo_watch.check_head.v1')
  if (test) {
    t.state = 'complete'
    t.receipt = {
      ...receipt,
      status: state,
      sandbox,
      checks: state === 'passed' ? [{ name: sandbox.command, exit_code: 0 }] : [],
      reason: state === 'blocked' ? 'Image unavailable' : null,
    }
  } else t.state = state
  tasks.push(t)
}
const run = {
  id: 'run-082',
  project_id: 'orbit',
  project_name: 'Orbit API',
  goal_title: 'Review token rotation',
  status: 'complete_unverified',
  current_node: 'evaluator',
  batch: 8,
  pid: null,
  updated_at: stamp,
  active_task: 'Review error responses',
  attempt_count: 2,
  no_progress_count: 1,
  task_total: 7,
  task_completed: 4,
  file_count: 24,
  test_count: 16,
  log_tail: ['Executor completed task', 'Evaluator replay unavailable'],
  model: null,
}
let runtimeRequests = []
let plans = [],
  offline = false,
  stale = false,
  modelState = 'ready',
  rejectTask = false
const writes = [],
  unexpected = []
const loaded = {
  status: 'ready',
  phase: 'connection',
  model: 'Fixture Muse',
  context: 8192,
  reasoning: true,
  elapsed_ms: 74,
  message: 'Connected. Choose a saved receipt.',
}
async function intercept(route) {
  const req = route.request(),
    url = req.url()
  if (!url.startsWith(origin)) {
    unexpected.push(url)
    return route.abort()
  }
  if (!url.startsWith(origin + 'api/')) return route.continue()
  const path = url.slice(origin.length + 3)
  const method = req.method()
  const body = req.postDataJSON()
  const send = (json, status = 200) => route.fulfill({ json, status })
  if (method !== 'GET') writes.push(path)
  if (offline) return send({}, 503)
  if (path === '/runtime/projects')
    return send([
      project,
      {
        ...project,
        id: 'docs',
        name: 'Atlas Docs',
        repo_path: '/fixtures/atlas',
        active_goal: null,
        active_goal_status: null,
        goal_count: 0,
        task_total: 0,
        task_completed: 0,
      },
    ])
  if (path === '/runtime/system')
    return send({
      control_plane: { status: 'running', pid: 42 },
      gateway: { status: 'stopped' },
      active_pge_runs: 0,
    })
  if (path === '/runtime/runs') return send([run])
  if (path === '/runtime/config')
    return send({
      home: '/fixture',
      workspaces: '/fixture/work',
      database: 'fixture.db',
      default_project: 'orbit',
      roles: { executor: 'fixture-model' },
      runtime_profile: runtimeProfile,
      provider: { kind: 'local', base_url: 'http://localhost:11434/v1', model: 'fixture-model' },
    })
  if (path === '/approvals?status=pending') return send(runtimeRequests)
  if (path === '/approvals/sample/decision') {
    assert.deepEqual(body, { approved: false, actor: 'web-operator', reason: 'Outside scope' })
    runtimeRequests = []
    return send({ status: 'denied' })
  }
  if (path === '/runtime/runs/orbit/stop') {
    run.pid = null
    run.status = 'stopped'
    return send({ status: 'stopped' })
  }
  if (path === '/inbox/sessions') {
    if (method === 'GET') return send(sessions)
    sessions.unshift({ ...body, created_at: stamp })
    return send(sessions[0], 201)
  }
  if (method === 'GET' && /^\/inbox\/sessions\/[^/]+\/events$/.test(path)) {
    const sid = path.split('/')[3]
    const rows = tasks.filter((t) => t.session_id === sid)
    return send({ schema_version: 1, older_before: null, events: rows.slice(0, 1).map((t) => ({
      sequence: 1, task_id: t.id, kind: 'requested', occurred_at: stamp,
      scope_digest: t.digest, receipt_status: null,
    })) })
  }
  if (path.startsWith('/inbox/sessions/')) {
    const [, , , sid, , id, op] = path.split('/')
    if (method === 'GET') return stale ? send({}, 503) : send(tasks.filter((t) => t.session_id === sid))
    if (!id) {
      if (rejectTask) return send({ detail: 'Local image unavailable' }, 409)
      tasks.unshift(task(sid, body.id, body.action))
      return send(tasks[0], 201)
    }
    const t = tasks.find((t) => t.id === id && t.session_id === sid)
    assert.equal(body.digest, t.digest)
    if (op === 'decision') {
      assert.equal(t.state, 'pending')
      t.state = body.approved ? 'approved' : 'denied'
    }
    if (op === 'revoke') {
      assert.equal(t.state, 'approved')
      t.state = 'revoked'
    }
    if (op === 'recover') {
      assert(t.recoverable)
      t.state = 'complete'
      t.receipt = {
        ...receipt,
        sandbox,
        status: 'blocked',
        checks: [],
        reason: 'Interrupted claim',
        cleanup: 'unconfirmed',
      }
    }
    if (op === 'run') {
      assert.equal(t.state, 'approved')
      t.state = 'complete'
      t.receipt = t.sandbox
        ? {
            ...receipt,
            sandbox,
            status: 'blocked',
            checks: [],
            reason: 'Container unavailable',
            cleanup: 'unconfirmed',
          }
        : receipt
    }
    return send(t)
  }
  if (path === '/repo-watch/schedules') return send(plans)
  const requestUrl = new URL(url)
  if (requestUrl.pathname === '/api/repo-watch/projects/orbit/schedule') {
    const current = plans[0]
    const expected = method === 'DELETE' ? requestUrl.searchParams.get('expected_revision') : body.expected_revision
    if (expected !== current?.revision) return send({ detail: 'Schedule changed. Review its current state.' }, 409)
    if (method === 'DELETE') {
      plans = []
      return send({ enabled: false })
    }
    const activity = { state: 'scheduled', next_at: '2027-01-04T03:30:00Z' }
    if (method === 'POST') {
      assert.deepEqual(Object.keys(body).sort(), ['expected_revision', 'paused'])
      assert.equal(typeof body.paused, 'boolean')
      assert.equal(body.paused, !current.paused_at)
      plans = [{ ...current, revision: randomUUID(), paused_at: body.paused ? stamp : null,
        activity: body.paused ? { state: 'paused' } : activity }]
    } else {
      assert.equal(method, 'PUT')
      plans = [{ project_id: 'orbit', ...body, revision: randomUUID(), activity }]
    }
    return send(plans[0])
  }
  if (path === '/repo-watch/projects/orbit/check') return send(receipt)
  if (path === '/repo-watch/receipts') return send([receipt])
  if (path === '/repo-watch/local-model') {
    assert.equal(req.headers()['x-forge-unsloth'], 'synthetic')
    if (modelState === 'error') return send({}, 502)
    if (modelState === 'blocked')
      return send({ ...loaded, status: 'blocked', message: 'Loaded model changed. Reconnect.' })
    if (!body.receipt_id) return send(loaded)
    assert.deepEqual(body, {
      receipt_id: receipt.id,
      model: loaded.model,
      effort: 'high',
      budget: 2048,
      generation: 512,
    })
    return send({
      ...loaded,
      status: 'complete',
      phase: 'validation',
      input_tokens: 120,
      completion_tokens: 14,
      finish: 'stop',
      message: 'Resolve HEAD commit exited 0.',
    })
  }
  if (path === '/providers') return send({ version: 1, profiles })
  if (path === '/providers/default/test') return send({ status: 'auth_error' })
  if (path === '/providers/default') {
    profiles.default = { ...profiles.default, ...body }
    return send(profiles.default)
  }
  unexpected.push(path)
  return send({}, 404)
}

let browser
try {
  browser = await chromium.launch({ executablePath: process.env.CHROME_BIN || '/usr/bin/google-chrome' })
  const page = await browser.newPage({ reducedMotion: 'reduce', timezoneId: 'UTC', locale: 'en-US' })
  page.setDefaultTimeout(7000)
  page.on('pageerror', (e) => unexpected.push(e.message))
  await page.route('**/*', intercept)
  const button = (name) => page.getByRole('button', { name, exact: true })
  const label = (name) => page.getByLabel(name, { exact: true })
  const show = (text) => page.locator('main').getByText(text, { exact: false }).first().waitFor()
  const open = async (path, text) => {
    await page.goto(origin + '#' + path)
    await show(text)
  }
  const snap = async (name, width) => {
    await page.evaluate(() => document.fonts.ready)
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width, name)
    if (width <= 768) assert(!(await page.locator('.brand').isVisible()))
    if (screens)
      await page.screenshot({ path: screens + '/' + name + '-' + width + '.png', fullPage: false })
  }
  const stage = page.locator('.snapshot').first().locator('[aria-current="step"]')
  async function assertStage(title, note) {
    await stage.getByText(note, { exact: true }).waitFor()
    assert((await stage.textContent()).includes(title))
  }
  if (screens) await mkdir(screens, { recursive: true })
  for (const width of [1440, 768, 360]) {
    await page.setViewportSize({ width, height: width === 360 ? 800 : 900 })
    for (const [path, text] of [
      ['goals', 'Check the release branch'],
      ['projects', 'No runtime goal'],
      ['approvals', 'Approve Git check'],
      ['runs', 'Evaluator replay unavailable'],
      ['watch', 'Daily schedule'],
      ['watch/model', 'Unsloth API key'],
      ['settings', 'Base URL'],
      ['settings/config', 'Storage'],
      ['goals/' + sessions[1].id, 'Test process evidence'],
    ]) {
      await open(path, text)
      assert.equal(
        await page.evaluate(() => document.getAnimations().length),
        0,
        'Reduced motion must suppress transitions and animations',
      )
      await snap(path.startsWith('goals/') ? 'receipt' : path.replace('/', '-'), width)
    }
  }
  await open('settings/config', 'Desktop runtime profile')
  await show('Desktop only')
  await show('Not importable')
  runtimeProfile = { kind: 'full-or-source', version: '0.1.0', orjson_available: true }
  await page.reload()
  await show('Importable (not isolated)')
  await show('This environment does not exclude orjson. Use the isolated desktop-only runtime for local reviews.')
  runtimeProfile = undefined
  await page.reload()
  await show('Storage')
  assert.equal(await page.getByText('Desktop runtime profile', { exact: true }).count(), 0)
  run.updated_at = 'legacy invalid timestamp'
  await open('runs', 'Date unavailable')
  await show('Evaluator replay unavailable')
  run.updated_at = stamp
  // Observe browser animation events, including quick entry effects on fast machines.
  await page.emulateMedia({ reducedMotion: 'no-preference' })
  await page.evaluate(() => {
    window.effects = []
    document.addEventListener('animationstart', (event) => window.effects.push(event.animationName))
  })
  await open('goals', 'What’s your goal?')
  await page.waitForFunction(() =>
    ['surface-in', 'unfurl', 'orbit-in'].every((name) => window.effects.includes(name)),
  )
  assert.equal(await page.locator('.guide [aria-current]').count(), 0)
  await page.waitForFunction(() => document.getAnimations().length === 0)
  await snap('settled', 360)
  await label('Search goals').fill('Empty search fixture')
  await button('Clear search').click()
  await show('Check the release branch')
  await open('goals/' + sessions[3].id, 'Image unavailable')
  await show('Activity history')
  await show('Scope requested')
  await assertStage('Receipt', 'blocked')
  const previous = tasks[3].receipt
  tasks[3].receipt = { ...previous, status: 'failed', checks: [{ name: sandbox.command, exit_code: 1 }] }
  await button('Refresh workspace').click()
  await assertStage('Receipt', 'failed')
  assert.equal(await page.locator('.snapshot .pass').count(), 0)
  tasks[3].receipt = previous
  tasks[0].state = 'expired'
  await open('goals/' + sessions[0].id, 'Check the release branch')
  await button('Refresh workspace').click()
  await assertStage('Approval', 'expired')
  assert.equal(await button('Approve Git check').count(), 0)
  tasks[0].state = 'pending'
  await page.emulateMedia({ reducedMotion: 'reduce' })
  assert.deepEqual(writes, [])
  await page.getByRole('navigation').getByRole('link', { name: 'Goals & tasks' }).press('Enter')
  await show('General coding and diff export')
  await label('Project').selectOption('orbit')
  await label('Goal title').fill('Check a local fixture')
  await label('Goal title').press('Control+Enter')
  await button('Approve Git check').waitFor()
  await assertStage('Approval', 'Needed')
  assert.equal(writes.length, 2)
  await button('Approve Git check').click()
  await assertStage('Run', 'Ready')
  assert.equal(writes.length, 3)
  await button('Revoke approval').click()
  await page.reload()
  await show('revoked')
  await assertStage('Approval', 'revoked')
  assert(!writes.some((p) => p.endsWith('/run')))
  await button('Review scope').click()
  await button('Approve Git check').click()
  await button('Run approved check').click()
  await show('Git metadata only')
  await assertStage('Receipt', 'passed')
  await page.reload()
  await show('Git metadata only')
  assert.equal(writes.filter((p) => p.endsWith('/run')).length, 1)
  await page.getByRole('radio', { name: /Pinned pytest/ }).check()
  rejectTask = true
  await button('Review scope').click()
  await show('Local image unavailable')
  rejectTask = false
  await button('Review scope').click()
  await button('Approve pinned test').click()
  await button('Run approved test').click()
  await show('Container unavailable')
  await show('unconfirmed')
  await button('Review scope').click()
  await button('Deny').click()
  await show('denied')
  await assertStage('Approval', 'denied')
  const interrupted = task(sessions[0].id, randomUUID(), 'sandbox.pytest_tests.v1')
  Object.assign(interrupted, { state: 'checking', recoverable: false, recover_after: stamp })
  tasks.unshift(interrupted)
  await page.reload()
  await show('Claim saved')
  await assertStage('Run', 'Claimed')
  await page.emulateMedia({ reducedMotion: 'no-preference' })
  const orbit = page.locator('.live .orbit')
  await page.waitForFunction(() => document.querySelector('.live .orbit').getAnimations().length > 0)
  assert.equal(await orbit.evaluate((el) => el.getAnimations()[0].effect.getTiming().iterations), 3)
  await page.emulateMedia({ reducedMotion: 'reduce' })
  assert.equal(await orbit.evaluate((el) => el.getAnimations().length), 0)
  await snap('claimed', 360)
  assert(await button('Resolve interrupted claim').isDisabled())
  interrupted.recoverable = true
  await button('Refresh workspace').click()
  await assertStage('Run', 'Recoverable')
  await button('Resolve interrupted claim').click()
  await show('Interrupted claim')
  assert.equal(writes.filter((p) => p.endsWith('/run')).length, 2)
  const interruptedReview = task(sessions[0].id, randomUUID(), 'review.strata_python.v1')
  Object.assign(interruptedReview, {
    state: 'checking', recoverable: false, recover_after: stamp,
    sandbox: {
      ...sandbox, image_id: null,
      coding: {
        run_id: interruptedReview.id, goal_id: interruptedReview.session_id,
        goal: sessions[0].title, provider: 'strata', target: 'fixture.py',
        model: 'fixture-qwen', endpoint: 'http://127.0.0.1:8080/v1',
        candidate_runner_sha256: '2'.repeat(64), prompt_sha256: '3'.repeat(64),
      },
    },
  })
  tasks.unshift(interruptedReview)
  await button('Refresh workspace').click()
  await show('A saved claim does not confirm Strata is still computing after a restart.')
  await show('Cancel prevents patch publication; it may not stop local model computation.')
  assert(await button('Cancel run').isEnabled())
  assert(await button('Resolve interrupted claim').isDisabled())
  tasks.shift()
  await button('Refresh workspace').click()
  stale = true
  await button('Refresh workspace').click()
  await show('Some task histories')
  assert.equal(await button('Approve Git check').count(), 0)
  stale = false
  runtimeRequests = [
    {
      id: 'sample',
      run_id: run.id,
      action_type: 'Fixture request',
      action_preview: { operation: 'fixture' },
      risk: 'high',
      requested_by: 'fixture',
      expires_at: stamp,
    },
  ]
  await open('approvals', 'Approvals')
  await button('Refresh workspace').click()
  await show('Runtime requests')
  assert(await button('Approve runtime action').isDisabled())
  await label('Decision reason').fill('Outside scope')
  await page
    .locator('article')
    .filter({ hasText: 'Fixture request' })
    .getByRole('button', { name: 'Deny' })
    .click()
  await page.getByText('Runtime requests').waitFor({ state: 'hidden' })
  run.pid = 123
  run.status = 'running'
  await open('runs', 'Log tail')
  await button('Stop run').click()
  await button('Cancel').click()
  assert(!writes.includes('/runtime/runs/orbit/stop'))
  await button('Stop run').click()
  await button('Confirm stop').click()
  await show('stopped')
  await page.getByText('Legacy PGE launcher').click()
  await label('Legacy goal').fill('Synthetic legacy draft')
  await button('Review legacy launch').click()
  await button('Cancel').click()
  await open('watch', 'Daily schedule')
  await label('Registered project').selectOption('orbit')
  await label('IANA time zone').fill('Asia/Kolkata')
  await button('Save daily check').click()
  await show('Daily check saved')
  const routine = page.getByRole('article', { name: 'Daily routine: Orbit API' })
  await routine.getByText('No check due yet', { exact: false }).waitFor()
  assert.match(await routine.textContent(), /9:00:00\s*AM/)
  plans[0].activity = {
    state: 'pending', scheduled_for: '2027-01-04T03:30:00Z',
    next_at: '2027-01-05T03:30:00Z', deferred: true,
  }
  await page.reload()
  await show('Execution is unconfirmed')
  assert(!(await routine.textContent()).includes('Git checked'))
  Object.assign(plans[0].activity, {
    state: 'blocked', reason: 'Checkout missing', observed_at: '2027-01-04T04:05:00Z',
    recorded_at: '2027-01-04T04:05:04Z', receipt_id: randomUUID(),
  })
  await page.reload()
  await show('Checkout missing')
  for (const label of ['Deferred', 'blocked', '9:35:00', '9:35:04'])
    assert((await routine.textContent()).includes(label), label)
  assert(!(await routine.textContent()).includes('Git checked'))
  await snap('routine-blocked', 360)
  Object.assign(plans[0].activity, { state: 'passed', reason: null })
  await page.reload()
  await show('Git checked')
  await routine.getByText('Deferred').waitFor()
  await label('Registered project').selectOption('orbit')
  // A newer edit in another window cannot be paused by this stale tab.
  plans[0].revision = randomUUID()
  await button('Pause daily check').click()
  await show('Schedule changed')
  await button('Pause daily check').click()
  await show('Daily check paused')
  await page.reload()
  await routine.getByText('Paused. Missed checks', { exact: false }).waitFor()
  assert(!(await routine.textContent()).includes('Next scheduled'))
  await label('Registered project').selectOption('orbit')
  assert(await label('IANA time zone').isDisabled())
  assert.equal(await label('IANA time zone').inputValue(), 'Asia/Kolkata')
  await snap('routine-paused', 360)
  await button('Resume daily check').click()
  await show('Daily check resumed')
  await routine.getByText('No check due yet', { exact: false }).waitFor()
  await label('IANA time zone').fill('UTC')
  assert(await button('Pause daily check').isDisabled())
  await button('Discard changes').click()
  await button('Disable daily check').click()
  await show('Daily check disabled')
  await routine.waitFor({ state: 'detached' })
  await button('Review one-time check').click()
  await button('Run Git check now').click()
  await show('Git metadata only')
  await open('watch/model', 'Unsloth API key')
  const connect = async () => {
    await label('Unsloth API key').fill('synthetic')
    await button('Connect').click()
  }
  await connect()
  await show('8,192 tokens')
  await label('Reasoning effort').selectOption('high')
  await label('Forge budget (tokens)').fill('256')
  assert(await button('Explain receipt').isDisabled())
  await label('Forge budget (tokens)').fill('2048')
  await button('Explain receipt').click()
  await show('Resolve HEAD commit exited 0.')
  await snap('connected', 360)
  modelState = 'blocked'
  await button('Explain receipt').click()
  await show('Loaded model changed')
  modelState = 'error'
  await connect()
  await show('Connection unavailable')
  assert.equal(await label('Unsloth API key').inputValue(), '')
  await open('settings', 'Base URL')
  assert.equal(await label('Model').inputValue(), 'fixture-model')
  await button('Test connection').click()
  await show('auth error')
  await label('Model').fill('updated')
  assert.equal(await page.getByText('auth error').count(), 0)
  await button('Save profile').click()
  await show('Profile saved')
  await page.reload()
  await show('Base URL')
  assert.equal(await label('Model').inputValue(), 'updated')
  await label('Base URL').fill('http://localhost:9999/v1')
  assert(await button('Test connection').isDisabled())
  offline = true
  await button('Refresh workspace').click()
  await show('Control plane offline')
  // Health polls every 5s. Recovery should not wait 15–30s for the
  // slower projects and goals feeds or require a manual refresh.
  const beforeRecovery = [...writes]
  offline = false
  await page.getByRole('link', { name: 'Local online · Control plane' }).waitFor({ timeout: 10000 })
  await page.getByText('Project list unavailable.', { exact: false }).waitFor({ state: 'hidden', timeout: 3000 })
  await page.getByRole('link', { name: 'Goals & tasks', exact: true }).first().click()
  await page.getByText('Goals unavailable.', { exact: false }).waitFor({ state: 'hidden', timeout: 3000 })
  assert.deepEqual(writes, beforeRecovery)
  assert(!writes.includes('/runtime/runs/start'))
  assert.deepEqual(unexpected, [])
  console.log(
    'PASS bounded and reduced motion, durable workflow states, routes, mobile and tablet layout, keyboard, scoped approvals, revocation, reload, receipts, scheduler, model budgets, stale and offline states',
  )
} finally {
  await browser?.close()
  await server.close()
}
