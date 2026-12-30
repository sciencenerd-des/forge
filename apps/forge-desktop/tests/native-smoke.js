// Inserted only into the disposable CI smoke bundle. The downloadable bundle
// is built from the normal frontend and does not contain this test driver.
(async () => {
  const goal = 'Correct the synthetic remaining allowance.'
  const expected = 'return requested - used'
  const invoke = (...args) => window.__TAURI_INTERNALS__.invoke(...args)
  const deadline = Date.now() + 120000
  async function wait(get) {
    while (Date.now() < deadline) {
      const value = await get()
      if (value) return value
      await new Promise((resolve) => setTimeout(resolve, 75))
    }
    throw new Error('Native smoke timed out')
  }
  const text = (selector, value) => [...document.querySelectorAll(selector)]
    .find((node) => node.textContent.trim().includes(value) && !node.disabled)
  const button = (label) => wait(() => [...document.querySelectorAll('button')]
    .find((node) => node.textContent.trim() === label && !node.disabled))
  async function fill(selector, value, event = 'input') {
    const node = await wait(() => document.querySelector(selector))
    Object.getOwnPropertyDescriptor(Object.getPrototypeOf(node), 'value').set.call(node, value)
    node.dispatchEvent(new Event(event, { bubbles: true }))
  }
  async function signal(title) {
    const result = await invoke('desktop_request', { request: {
      op: 'create_session', body: { id: '80936c0e-0b28-4600-9000-' + (title.includes('relaunch') ? '000000000002' : '000000000001'),
      project_id: 'fixture', title },
    } })
    if (result.status !== 201) throw new Error('Cannot save native smoke checkpoint')
  }
  async function checkProfile() {
    const result = await invoke('desktop_request', { request: { op: 'config' } })
    const profile = result.body?.runtime_profile
    if (result.status !== 200 || profile?.kind !== 'desktop-only' || profile.orjson_available !== false) {
      throw new Error('Native smoke did not use the isolated desktop-only runtime')
    }
  }
  async function checkUsage() {
    await wait(() => text('[aria-label="Review token usage"] p', '306 tokens across the completed review.'))
    await wait(() => text('[aria-label="Per-turn token counts"] li', 'Turn 1: 256 input · 50 output · 306 total (reported)'))
  }
  // WebKit storage belongs to a WebView, not the durable Forge goal store.
  // On a fresh window or reload, find the original goal through the protected
  // bridge and use the rendered Saved goals list, not a browser storage flag.
  const startup = await wait(async () => {
    const status = await invoke('desktop_status')
    if (status.state === 'blocked') return { sessions: [] }
    if (status.state !== 'ready') return null
    let result
    try {
      result = await invoke('desktop_request', { request: { op: 'sessions' } })
    } catch {
      return null // The supervisor may briefly be locked during startup.
    }
    if (result.status !== 200 || !Array.isArray(result.body)) {
      throw new Error('Cannot read saved native smoke sessions')
    }
    return { sessions: result.body }
  })
  const saved = startup.sessions.filter(row => row.project_id === 'fixture' && row.title === goal)
  const reloaded = startup.sessions.some(row => row.id === '80936c0e-0b28-4600-9000-000000000001')
  if (saved.length > 1 || (reloaded && saved.length !== 1)) {
    throw new Error('Native smoke goal identity is missing or ambiguous')
  }
  if (saved.length === 1) {
    location.hash = '#goals'
    const refresh = await wait(() => document.querySelector('button[aria-label="Refresh workspace"]:not(:disabled)'))
    refresh.click()
    const url = '#goals/' + encodeURIComponent(saved[0].id)
    const link = await wait(() => [...document.querySelectorAll('section.saved a')]
      .find(node => node.getAttribute('href') === url && node.textContent.includes(goal)))
    link.click()
    const patch = await wait(() => text('pre', expected))
    patch.focus()
    if (document.activeElement !== patch || patch.getAttribute('aria-label') !== 'Review-only patch') {
      throw new Error('Review patch is not keyboard focusable and labelled')
    }
    await wait(() => text('p', 'Test status is not run'))
    await checkUsage()
    const activity = await wait(() => document.querySelector('[aria-labelledby="activity-heading"]'))
    await wait(() => text('[aria-labelledby="activity-heading"] li', 'Receipt saved'))
    if (activity.querySelectorAll('li').length !== 4 ||
        !text('[aria-labelledby="activity-heading"] li', 'Execution claim saved') ||
        !text('[aria-labelledby="activity-heading"] li', 'Approval recorded')) {
      throw new Error('Native relaunch did not render the recorded activity trail')
    }
    await checkProfile()
    if (document.querySelector('input[type=password]')) throw new Error('Credential field in desktop webview')
    await signal(!reloaded ?
      'Native smoke confirmed reload after first-run recovery' : 'Native smoke confirmed relaunch')
    return
  }
  // The runner initially provides a bad interpreter path, then repairs only
  // its disposable config. Assert the actual WebView guidance before Start.
  location.hash = '#settings'
  await wait(() => text('[aria-label="Desktop runtime"] p', 'absolute, existing'))
  const checklist = await wait(() => document.querySelector('ol[aria-label="Runtime recovery steps"]'))
  if (!['Configuration', 'Isolated Python import', 'Protected runtime', 'Local model readiness']
      .every(label => text('ol[aria-label="Runtime recovery steps"] strong', label))) {
    throw new Error('Missing first-run recovery steps')
  }
  if (!checklist.textContent.includes('Python recovery never requires a model key')) {
    throw new Error('Recovery instructions improperly conflate Python and model authentication')
  }
  let recovered = false
  let clickedStart = false
  while (Date.now() < deadline) {
    const status = await invoke('desktop_status')
    if (status.state === 'ready') { recovered = true; break }
    if (status.state === 'blocked') {
      const start = [...document.querySelectorAll('button')].find(node =>
        node.textContent.trim() === 'Start local runtime' && !node.disabled)
      if (start) { clickedStart = true; start.click() }
    }
    await new Promise(resolve => setTimeout(resolve, 250))
  }
  if (!recovered || !clickedStart) throw new Error('Runtime did not recover through Start in the same window')
  await checkProfile()
  location.hash = '#goals?new'
  // Native configuration produces the registered project without web fixtures.
  await wait(() => document.querySelector('[aria-label=Project] option[value=fixture]'))
  await fill('#title', goal)
  const choice = await wait(() => document.querySelector('input[value="review.strata_python.v1"]'))
  choice.click()
  await fill('input[value="http://127.0.0.1:8080/v1"]', 'http://127.0.0.1:18991/v1')
  await fill('input[placeholder="example.py"]', 'accounting.py')
  await fill('input[placeholder="Exact loaded model ID"]', 'fixture-desktop-qwen')
  await fill('select[aria-label=Project]', 'fixture', 'change')
  ;(await button('Review scope')).click()
  ;(await button('Approve Strata review')).click()
  if (document.querySelector('input[type=password]')) throw new Error('Credential field in desktop webview')
  ;(await button('Check coding readiness')).click()
  await wait(() => text('p', 'Readiness checked'))
  ;(await button('Run approved review')).click()
  await wait(() => text('pre', expected))
  await wait(() => text('p', 'Test status is not run'))
  await checkUsage()
  location.reload()
})().catch((error) => {
  const message = document.createElement('p')
  message.textContent = 'Native smoke failure · ' + String(error)
  document.body.append(message)
})
