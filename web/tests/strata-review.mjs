// Started by the disposable FastAPI/SQLite fixture in test_inbox.py.
import assert from 'node:assert/strict'
import { mkdir } from 'node:fs/promises'
import { chromium } from 'playwright-core'
import { createServer } from 'vite'

assert.match(process.env.FORGE_CONTROL_URL ?? '', /^http:\/\/127\.0\.0\.1:\d+$/)
assert.equal(process.env.FORGE_CONTROL_TOKEN, 'fixture-inbox-token')
const vite = await createServer({ server: { host: '127.0.0.1', port: 0 } })
await vite.listen()
const origin = vite.resolvedUrls.local[0]
const browser = await chromium.launch({
  executablePath: process.env.CHROME_BIN ?? '/usr/bin/google-chrome',
})
try {
  const page = await browser.newPage({ reducedMotion: 'reduce', viewport: { width: 360, height: 810 } })
  const errors = []
  page.on('pageerror', (error) => errors.push(error.message))
  await page.route('**/*', (route) =>
    route.request().url().startsWith(origin) ? route.continue() : route.abort(),
  )
  await page.goto(origin)
  const button = (name) => page.getByRole('button', { name, exact: true })
  const key = 'ephemeral-strata-fixture-only'
  async function check(label) {
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), label)
    if (process.env.FORGE_AXE) {
      if (!(await page.evaluate(() => Boolean(window.axe))))
        await page.addScriptTag({ path: process.env.FORGE_AXE })
      const issues = await page.evaluate(async () =>
        (
          await window.axe.run({
            runOnly: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa'],
          })
        ).violations.map((issue) => [issue.id, issue.nodes.map((node) => node.target)]),
      )
      assert.deepEqual(issues, [], label + ' accessibility')
    }
    if (process.env.FORGE_UI_SCREENSHOTS) {
      await mkdir(process.env.FORGE_UI_SCREENSHOTS, { recursive: true })
      await page.evaluate(() => window.scrollTo(0, 0))
      await page.screenshot({
        fullPage: true,
        path: process.env.FORGE_UI_SCREENSHOTS + '/strata-' + label + '.png',
      })
    }
  }
  await page
    .getByLabel('Goal title')
    .fill('Correct the remaining allowance in the synthetic accounting example.')
  await page.getByRole('radio', { name: /Strata review/ }).check()
  await page.getByLabel('Strata loopback endpoint').fill(process.env.STRATA_FIXTURE_URL)
  await page.getByLabel('Editable Python file').fill('src/accounting_demo.py')
  await page.getByLabel('Loaded Strata model ID').fill('fixture-qwen4-35b-a3b')
  await page.getByLabel('Project', { exact: true }).selectOption('fixture')
  await button('Review scope').click()
  await button('Approve Strata review').waitFor()
  await check('approval')
  await button('Approve Strata review').click()
  const keyInput = page.getByLabel('Strata key for this run')
  await keyInput.fill('wrong-fixture-key')
  await button('Check coding readiness').click()
  await page.getByText(/Strata rejected the local key/).waitFor()
  assert(await button('Run approved review').isDisabled())
  await keyInput.fill(key)
  await button('Check coding readiness').click()
  await page.getByText(/Readiness checked/).waitFor()
  await check('ready')
  await button('Run approved review').click()
  const result = page.getByText('Review patch · src/accounting_demo.py')
  await result.waitFor()
  await page.reload()
  await result.waitFor()
  await page.getByText(/Test status is not run/).waitFor()
  const activity = page.getByRole('region', { name: 'Activity history' })
  await activity.getByText('Receipt saved', { exact: true }).waitFor()
  assert.equal(await activity.getByRole('listitem').count(), 4)
  await activity.getByText('Execution claim saved', { exact: true }).waitFor()
  await activity.getByText('Approval recorded', { exact: true }).waitFor()
  await activity.getByText('Scope requested', { exact: true }).waitFor()
  const receipt = page.getByRole('region', { name: 'Check receipt' })
  assert.match(await receipt.locator('pre').innerText(), /return requested - used/)
  const usage = receipt.getByRole('region', { name: 'Review token usage' })
  await usage.getByText('306 tokens across the completed review.').waitFor()
  assert.match(await usage.innerText(), /Turn 1: 256 input · 50 output · 306 total \(derived\)/)
  assert(!/passed|test container/i.test(await receipt.innerText()))
  await check('receipt-mobile')
  await page.setViewportSize({ width: 1440, height: 950 })
  await check('receipt-desktop')
  assert(
    !(await page.evaluate(
      (secret) =>
        [
          document.body.innerText,
          JSON.stringify(localStorage),
          JSON.stringify(sessionStorage),
          location.href,
        ].some((text) => text.includes(secret)),
      key,
    )),
  )
  const original = await result.innerText()
  await page.goto(origin + '?fresh=1#goals')
  await page.getByText(/Reuse a Strata setup/).click()
  await page.getByRole('button', { name: /Use setup for src\/accounting_demo.py/ }).click()
  assert.equal(await page.getByLabel('Goal title').inputValue(), '')
  assert.equal(await page.getByLabel('Editable Python file').inputValue(), 'src/accounting_demo.py')
  assert(await button('Review scope').isDisabled())
  await page.getByRole('radio', { name: /Python coding/ }).check()
  assert.equal(await page.getByLabel('Editable Python file').inputValue(), '')
  assert.equal(await page.getByLabel('Loaded Unsloth model ID').inputValue(), '')
  assert.deepEqual(errors, [])
  console.log('PASS Chromium → Vite → FastAPI → SQLite → scripted Strata →', original)
} finally {
  await browser.close()
  await vite.close()
}
