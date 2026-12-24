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
  const key = 'synthetic-coding-fixture-key'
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
        path: process.env.FORGE_UI_SCREENSHOTS + '/snake-' + label + '.png',
      })
    }
  }
  await page.getByLabel('Goal title').fill(process.env.SNAKE_GOAL)
  await page.getByRole('radio', { name: /Python coding/ }).check()
  await page.getByLabel('Editable Python file').fill('snake.py')
  await page.getByLabel('Loaded Unsloth model ID').fill('fixture/Snake')
  await page.getByLabel('Project', { exact: true }).selectOption('fixture')
  await check('composer')
  await button('Review scope').press('Enter')
  await button('Approve Python coding').waitFor()
  await check('approval')
  await button('Approve Python coding').click()
  await button('Run approved coding task').waitFor()
  await page.reload()
  const keyInput = page.getByLabel('Unsloth key for this run')
  await keyInput.fill('wrong-synthetic-key')
  await button('Check coding readiness').press('Enter')
  await page.getByText(/Unsloth rejected the local key/).waitFor()
  assert(await button('Run approved coding task').isDisabled())
  await keyInput.fill(key)
  await button('Check coding readiness').press('Enter')
  await page.getByText(/Readiness checked/).waitFor()
  await check('ready-mobile')
  await page.setViewportSize({ width: 1440, height: 950 })
  await check('ready-desktop')
  await page.reload()
  await keyInput.waitFor()
  assert.equal(await keyInput.inputValue(), '')
  assert(await button('Run approved coding task').isDisabled())
  await page.setViewportSize({ width: 360, height: 810 })
  await keyInput.fill(key)
  await button('Check coding readiness').press('Enter')
  await page.getByText(/Readiness checked/).waitFor()
  await button('Run approved coding task').click()
  const docker = process.env.FORGE_REAL_DOCKER_TESTS === '1'
  const result = docker
    ? page.getByText('Review patch · snake.py')
    : page.getByText('Isolated candidate or test evidence unavailable')
  await result.waitFor({ timeout: 60000 })
  await page.reload()
  await result.waitFor()
  if (docker) {
    if (process.env.FORGE_EXPECT_SYNTAX_REPAIR === '1') {
      await page.getByText(/Attempt 1 found a Python syntax error/).waitFor()
    }
    const diff = page.getByRole('region', { name: 'Check receipt' }).locator('pre')
    assert.match(await diff.innerText(), /self\.score \+= 1/)
    await diff.focus()
    assert(await diff.evaluate((node) => node === document.activeElement))
  }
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
  assert.deepEqual(errors, [])
  console.log('PASS Chromium → Vite → FastAPI → SQLite → scripted model →', await result.innerText())
} finally {
  await browser.close()
  await vite.close()
}
