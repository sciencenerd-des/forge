const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const { join } = require('node:path')
const { test } = require('node:test')
const vm = require('node:vm')

const source = readFileSync(join(__dirname, 'native-smoke.js'), 'utf8')
const goal = 'Correct the synthetic remaining allowance.'
const id = '12345678-1234-4321-9876-123456789012'
const reloadId = '80936c0e-0b28-4600-9000-000000000001'
const relaunchId = '80936c0e-0b28-4600-9000-000000000002'

async function recover({ reloaded, missing = false, duplicate = false, missingActivity = false }) {
  const state = { refresh: 0, click: 0, signals: [], failures: [] }
  const location = { hash: '', reload() { assert.fail('Unexpected second reload') } }
  const document = { activeElement: null }
  const patch = {
    textContent: 'return requested - used',
    focus() { document.activeElement = this },
    getAttribute() { return 'Review-only patch' },
  }
  const rows = missing ? [] : [{ id, title: goal, project_id: 'fixture' }]
  if (duplicate) rows.push({ id: 'duplicate', title: goal, project_id: 'fixture' })
  if (reloaded) rows.push({ id: reloadId, project_id: 'fixture', title: 'Native smoke confirmed reload' })
  const usage = [
    '306 tokens across the completed review.',
    '612 tokens across the completed review.',
    'Turn 1: 256 input · 50 output · 306 total (reported)',
    'Turn 2: 256 input · 50 output · 306 total (derived)',
  ].map(textContent => ({ textContent }))
  const events = (missingActivity ? ["Receipt saved"] : ["Receipt saved", "Execution claim saved", "Approval recorded", "Scope requested"]).map(textContent => ({ textContent }))
  document.querySelector = selector => {
    if (selector.includes('Refresh workspace')) return { click() { state.refresh++ } }
    if (selector === 'input[type=password]') return null
    if (selector === '[aria-labelledby="activity-heading"]') return { querySelectorAll: () => events }
    assert.fail('Unexpected composer lookup: ' + selector)
  }
  document.querySelectorAll = selector => {
    if (selector === 'section.saved a') {
      assert.equal(location.hash, '#goals')
      assert.equal(state.refresh, 1)
      return [{ textContent: goal, getAttribute: () => '#goals/' + id,
        click() { state.click++; location.hash = '#goals/' + id } }]
    }
    if (selector === 'pre') {
      assert.equal(location.hash, '#goals/' + id)
      return [patch]
    }
    if (selector === '[aria-labelledby="activity-heading"] li') return events
    if (selector === 'p') return [{ textContent: 'Test status is not run' }]
    if (selector.includes('token usage') || selector.includes('token counts')) return usage
    assert.fail('Unexpected DOM lookup: ' + selector)
  }
  document.createElement = () => ({ textContent: '' })
  document.body = { append(node) { state.failures.push(node.textContent) } }
  let statusCalls = 0
  const window = { __TAURI_INTERNALS__: { async invoke(command, args) {
    if (command === 'desktop_status') return { state: statusCalls++ ? 'ready' : 'starting' }
    assert.equal(command, 'desktop_request')
    const { request } = args
    if (request.op === 'sessions') return { status: 200, body: rows }
    if (request.op === 'config') return {
      status: 200, body: { runtime_profile: { kind: 'desktop-only', orjson_available: false } },
    }
    if (request.op === 'create_session') {
      assert.equal(document.activeElement, patch)
      state.signals.push(request.body)
      return { status: 201 }
    }
    assert.fail('Unexpected runtime request: ' + request.op)
  } } }
  const context = { window, location, document, setTimeout: callback => callback(), Date }
  // Neither browser store is guaranteed to persist across native windows.
  // Throw if the smoke driver ever attempts to read or write them.
  for (const name of ['localStorage', 'sessionStorage']) {
    Object.defineProperty(context, name, { get() { throw Error('Unavailable WebView storage') } })
  }
  await vm.runInNewContext(source, context)
  return state
}

test('reload discovers saved goal, opens actual link, and records reload only', async () => {
  const state = await recover({ reloaded: false })
  assert.deepEqual(state.failures, [])
  assert.equal(state.click, 1)
  assert.equal(state.signals.length, 1)
  assert.equal(state.signals[0].id, reloadId)
})

test('relaunch detects the persisted reload checkpoint without WebView storage', async () => {
  const state = await recover({ reloaded: true })
  assert.deepEqual(state.failures, [])
  assert.equal(state.click, 1)
  assert.equal(state.signals.length, 1)
  assert.equal(state.signals[0].id, relaunchId)
})

test('lost goal or duplicate identity fails closed instead of creating a new review', async () => {
  for (const input of [{ reloaded: true, missing: true }, { reloaded: false, duplicate: true }]) {
    const state = await recover(input)
    assert.match(state.failures[0], /identity is missing or ambiguous/)
    assert.equal(state.signals.length, 0)
    assert.equal(state.click, 0)
  }
})


test('relaunch does not signal success when the activity trail is incomplete', async () => {
  const state = await recover({ reloaded: true, missingActivity: true })
  assert.match(state.failures[0], /recorded activity trail/)
  assert.equal(state.signals.length, 0)
})
