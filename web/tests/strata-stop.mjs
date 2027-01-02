import assert from 'node:assert/strict'
import { chromium } from 'playwright-core'
import { createServer } from 'vite'

const provider = process.env.STRATA_FIXTURE_URL
for (const address of [provider, process.env.FORGE_CONTROL_URL])
  assert.match(address ?? '', /^http:\/\/127\.0\.0\.1:\d+$/)
assert.equal(process.env.FORGE_CONTROL_TOKEN, 'fixture-inbox-token')

async function gate(name, release = false) {
  const response = await fetch(provider + (release ? '/release/' : '/wait/') + name, {
    method: release ? 'POST' : 'GET', signal: AbortSignal.timeout(18000),
  })
  assert.equal(response.status, 200, name)
}

const vite = await createServer({ server: { host: '127.0.0.1', port: 0 } })
await vite.listen()
const origin = vite.resolvedUrls.local[0]
const browser = await chromium.launch({ executablePath: process.env.CHROME_BIN ?? '/usr/bin/google-chrome' })
try {
  const page = await browser.newPage({ reducedMotion: 'reduce', viewport: { width: 390, height: 844 } })
  const errors = []
  page.on('pageerror', e => errors.push(e.message))
  await page.route('**/*', route => route.request().url().startsWith(origin) ? route.continue() : route.abort())
  const button = name => page.getByRole('button', { name, exact: true })
  const card = page.getByRole('article', { name: 'Strata batch review', exact: true })
  const stop = button('Stop review')
  const launches = []
  page.on('request', r => {
    if (r.url().endsWith('/code')) launches.push(r.url())
    if (/\/(revoke|cancel)$/.test(r.url()) && r.headers()['x-forge-strata']) errors.push('key on stop')
  })

  async function launch(title) {
    await page.goto(origin)
    await page.getByLabel('Goal title').fill(title)
    await page.getByRole('radio', { name: /Strata batch review/ }).check()
    await page.getByLabel('Strata loopback endpoint').fill(provider)
    await page.getByLabel('Loaded Strata model ID').fill('fixture-batch')
    await page.getByLabel('Project', { exact: true }).selectOption('fixture')
    await page.getByLabel('Editable Python files (one per line)').fill('calc.py\nformat.py')
    await button('Review scope').click()
    await button('Approve Strata batch review').waitFor()
    assert.equal(await button('Run approved review').count(), 0)
    await button('Approve Strata batch review').click()
    await page.getByLabel('Strata key for this run').fill('synthetic-batch-strata-only')
    await button('Check coding readiness').click()
    await page.getByText(/Readiness checked/).waitFor()
    const settled = page.waitForResponse(r => r.url().endsWith('/code'))
    // Preserve an earlier assertion if cleanup closes a still-gated request.
    void settled.catch(() => {})
    await button('Run approved review').click()
    return { settled }
  }

  // Launch repeats counting before committing its claim. The card must remain interruptible.
  const first = await launch('Withdraw before generation')
  await gate('count-2')
  await stop.waitFor({ timeout: 5000 })
  assert(await stop.isEnabled())
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
  await stop.click()
  await card.getByText('revoked', { exact: true }).first().waitFor()
  await gate('count-2', true)
  assert.equal((await first.settled).status(), 409)
  await page.reload()
  await card.getByText('revoked', { exact: true }).first().waitFor()
  assert.equal(await page.getByRole('region', {name:'Check receipt'}).count(), 0)

  // Force the approval to become a claim *between* click and revoke.
  const second = await launch('Race the claim')
  await gate('count-4')
  await page.route('**/revoke', async route => {
    await gate('count-4', true)
    await gate('reply-1')
    await route.continue()
  }, { times: 1 })
  const conflict = page.waitForResponse(r => r.url().endsWith('/revoke'))
  void conflict.catch(() => {})
  await stop.click()
  assert.equal((await conflict).status(), 409)

  async function checkLateReply(run, name) {
    await card.getByText(/Cancellation requested/).waitFor()
    await gate(name, true)
    const row = await (await run.settled).json()
    assert.equal(row.receipt.status, 'blocked')
    assert(!row.receipt.review)
    await page.reload()
    await card.getByText(/Cancellation requested/).waitFor()
    assert.equal(await card.locator('pre').count(), 0)
  }
  await checkLateReply(second, 'reply-1')

  const third = await launch('Discard this reply')
  await gate('reply-2')
  await button('Cancel run').click()
  await checkLateReply(third, 'reply-2')

  const fresh = await launch('Coordinate two files')
  assert.equal((await (await fresh.settled).json()).receipt.status, 'review_ready')
  await page.reload()
  await page.getByText('Review patch · calc.py, format.py').waitFor()
  assert.equal(launches.length, 4)
  assert.equal(new Set(launches).size, 4)
  assert.deepEqual(errors, [])
  console.log('PASS pre-claim revoke, claim race, late reply cancellation, fresh approval after reload')
} finally {
  await browser.close()
  await vite.close()
}
