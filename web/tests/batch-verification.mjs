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
  const requests = []
  page.on('pageerror', e => errors.push(e.message))
  page.on('request', r => { if (r.method() === 'POST') requests.push({ url: r.url(), headers: r.headers() }) })
  await page.route('**/*', route => route.request().url().startsWith(origin) ? route.continue() : route.abort())
  await page.goto(origin + '#goals/' + process.env.FORGE_TEST_SESSION)
  const button = name => page.getByRole('button', { name, exact: true })
  await page.getByText('Review patch · calc.py, format.py').waitFor()
  await page.getByRole('radio', { name: /Verify reviewed candidate/ }).check()
  assert(await button('Review scope').isDisabled())
  await page.getByLabel('Source review').selectOption(process.env.FORGE_SOURCE_REVIEW)
  assert.equal(await page.getByLabel(/model ID|key for this run/).count(), 0)
  await button('Review scope').click()
  await button('Approve candidate verification').waitFor()
  const card = page.getByRole('article', { name: 'Verify reviewed candidate' })
  await card.getByText('Independent tests SHA-256', { exact: true }).waitFor()
  assert.equal(requests.filter(r => r.url.endsWith('/run')).length, 0)
  await button('Approve candidate verification').click()
  await button('Run approved verification').waitFor()
  assert.equal(requests.filter(r => r.url.endsWith('/run')).length, 0)
  await button('Run approved verification').click()
  await page.getByText('Baseline failed; candidate passed.', { exact: true }).waitFor({ timeout: 220000 })
  await page.reload()
  const evidence = page.getByRole('region', { name: 'Independent test comparison' })
  await evidence.getByText('Baseline failed; candidate passed.', { exact: true }).waitFor()
  await evidence.getByText('Committed baseline', { exact: true }).waitFor()
  await evidence.getByText('Reviewed candidate', { exact: true }).waitFor()
  assert.equal(await evidence.getByText('Verified', { exact: true }).count(), 2)
  assert.equal(await evidence.getByText('removed', { exact: true }).count(), 2)
  assert.equal(await page.getByLabel(/key for this run/).count(), 0)
  assert.equal(requests.filter(r => r.url.endsWith('/run')).length, 1)
  for (const { url, headers } of requests) {
    assert(!url.endsWith('/code') && !url.endsWith('/preflight'))
    assert(!headers['x-forge-strata'] && !headers['x-forge-unsloth'])
  }
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
  assert.deepEqual(errors, [])
  console.log('PASS explicit browser approval, independent real test comparison, no model key, durable result after reload')
} finally {
  await browser.close()
  await vite.close()
}
