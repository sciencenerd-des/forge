import assert from 'node:assert/strict'
import { chromium } from 'playwright-core'
import { createServer } from 'vite'

assert.match(process.env.FORGE_CONTROL_URL ?? '', /^http:\/\/127\.0\.0\.1:\d+$/)
assert.equal(process.env.FORGE_CONTROL_TOKEN, 'fixture-inbox-token')
const vite = await createServer({ server: { host: '127.0.0.1', port: 0 } })
await vite.listen()
const origin = vite.resolvedUrls.local[0]
const browser = await chromium.launch({ executablePath: process.env.CHROME_BIN ?? '/usr/bin/google-chrome' })
try {
  const page = await browser.newPage({ reducedMotion: 'reduce', viewport: { width: 390, height: 844 } })
  const errors = []
  page.on('pageerror', (error) => errors.push(error.message))
  await page.route('**/*', route => route.request().url().startsWith(origin) ? route.continue() : route.abort())
  await page.goto(origin)
  const button = name => page.getByRole('button', { name, exact: true })
  const title = page.getByLabel('Goal title')
  const changes = []
  page.on('request', request => {
    if (request.method() === 'POST' && request.url().includes('/inbox/sessions'))
      changes.push(request.url())
  })
  await title.fill('Round 2.5 to an integer and update the label')
  await page.getByRole('radio', { name: /Strata batch review/ }).check()
  await page.getByLabel('Strata loopback endpoint').fill(process.env.STRATA_FIXTURE_URL)
  await page.getByLabel('Loaded Strata model ID').fill('fixture-batch')
  await page.getByLabel('Project', { exact: true }).selectOption('fixture')
  const paths = page.getByLabel('Editable Python files (one per line)')
  await paths.fill('calc.py\nCALC.py')
  assert(await button('Review scope').isDisabled())
  await paths.fill('format.py\ncalc.py')
  const review = button('Review scope')
  const halfEven = page.getByRole('radio', { name: /Half to even/ })
  const away = page.getByRole('radio', { name: /Half away from zero/ })
  const keep = page.getByRole('radio', { name: 'Keep my wording' })
  assert(await review.isDisabled(), 'resolve the tie rule before creating a scope')
  assert(await button('Save draft').isDisabled())
  await title.press('Control+Enter')
  await away.check()
  assert(await review.isEnabled())
  await page.getByText('Round 2.5 to an integer and update the label — ties away from zero', {exact:true}).waitFor()
  await title.fill('Fix duplicate keys')
  assert(await review.isDisabled())
  await page.getByRole('radio', {name:'Keep first'}).check()
  assert(await review.isEnabled())
  await title.fill('Fix rounding ' + 'x'.repeat(105))
  await halfEven.check()
  assert(await review.isDisabled())
  await page.getByText(/Shorten the goal/).waitFor()
  await keep.check()
  assert(await review.isEnabled())
  // Words describing the bug or its location aren't an answer. Explicit
  // decisions, including our own saved wording, shouldn't prompt again.
  const cases = [
    ['Fix rounding ties', 'round'],
    ['Fix rounding in the floor area report', 'round'],
    ['Fix duplicate keys in the first column', 'duplicates'],
    ['Fix duplicate rows in the error report', 'duplicates'],
    ['Handle duplicate IDs in the last batch', 'duplicates'],
    ['Round half to even', 'ready'],
    ['Use half to even for rounding', 'ready'],
    ['Fix rounding ties — ties to even', 'ready'],
    ['Round 2.5 — ties away from zero', 'ready'],
    ['Use floor for rounding', 'ready'],
    ['Check round-trip conversion', 'ready'],
    ['Reject duplicate keys', 'ready'],
    ['Keep the last occurrence for duplicate IDs', 'ready'],
    ['Fix duplicate rows — keep first occurrence', 'ready'],
    ['Fix duplicate keys — reject duplicates', 'ready'],
    ['Raise an error on duplicate records', 'ready'],
  ]
  const mismatches = []
  for (const [wording, expected] of cases) {
    await title.fill(wording)
    const actual = await halfEven.count() ? 'round'
      : await page.getByRole('radio', { name: 'Keep first', exact: true }).count() ? 'duplicates'
      : 'ready'
    if (actual !== expected || await review.isEnabled() !== (expected === 'ready'))
      mismatches.push({ wording, expected, actual })
  }
  assert.deepEqual(mismatches, [])
  await title.fill('Fix rounding ties')
  await halfEven.check()
  await page.getByRole('radio', { name: /Strata review/ }).check()
  assert(!await halfEven.isChecked())
  await page.getByRole('radio', { name: /Strata batch review/ }).check()
  assert(await review.isDisabled())
  await halfEven.check()
  const clarified = 'Fix rounding ties — ties to even'
  await page.getByText(clarified, {exact:true}).waitFor()
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
  assert.deepEqual(changes, [])
  await review.click()
  await page.getByRole('heading', {name:clarified, exact:true}).waitFor()
  await button('Approve Strata batch review').waitFor()
  await page.getByText('calc.py, format.py', { exact: true }).waitFor()
  await page.getByText(/Eligible source bytes in private local storage for up to 24 hours/).waitFor()
  await button('Approve Strata batch review').click()
  await page.getByLabel('Strata key for this run').fill('synthetic-batch-strata-only')
  await button('Check coding readiness').click()
  await page.getByText(/Readiness checked/).waitFor()
  await button('Run approved review').click()
  await page.getByText('Review patch · calc.py, format.py').waitFor()
  await page.reload()
  await page.getByRole('heading', {name:clarified, exact:true}).waitFor()
  await page.getByText('Review patch · calc.py, format.py').waitFor()
  const receipt = page.getByRole('region', { name: 'Check receipt' })
  await receipt.getByText(/Test status is not run/).waitFor()
  assert.match(await receipt.locator('pre').innerText(), /return 2/)
  assert.match(await receipt.locator('pre').innerText(), /return 'new'/)
  assert(!/test container|passed/i.test(await receipt.innerText()))
  const activity = page.getByRole('region', { name: 'Activity history' })
  await activity.getByText('Receipt saved', { exact: true }).waitFor()
  assert.equal(await activity.getByRole('listitem').count(), 4)
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
  assert.deepEqual(errors, [])
  console.log('PASS clarification before scope and approved two-file review; durable patch and activity survived reload')
} finally {
  await browser.close()
  await vite.close()
}
