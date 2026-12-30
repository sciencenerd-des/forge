/* Actual Vite middleware/proxy regression. No real credential or backend. */
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { createServer } from 'node:http'
import { once } from 'node:events'
import { setTimeout as delay } from 'node:timers/promises'

const token = 'synthetic-proxy-test'
let forwarded = 0
const control = createServer((req, res) => {
  forwarded++
  assert.equal(req.headers.authorization, 'Bearer ' + token)
  res.setHeader('Content-Type', 'application/json')
  res.end(JSON.stringify({ path: req.url }))
})
control.listen(0, '127.0.0.1')
await once(control, 'listening')
const fixturePort = control.address().port
const probe = createServer()
probe.listen(0, '127.0.0.1')
await once(probe, 'listening')
const webPort = probe.address().port
await new Promise(resolve => probe.close(resolve))
const origin = 'http://127.0.0.1:' + webPort
const child = spawn(process.execPath, ['node_modules/vite/bin/vite.js', '--host', '127.0.0.1',
  '--port', String(webPort), '--strictPort'], {
  env: { ...process.env, FORGE_CONTROL_URL: 'http://127.0.0.1:' + fixturePort, FORGE_CONTROL_TOKEN: token },
  stdio: ['ignore', 'ignore', 'inherit'],
})
try {
  let ready = false
  for (let count = 0; count < 100; count++) {
    try { ready = (await fetch(origin + '/')).ok } catch { /* startup */ }
    if (ready) break
    await delay(100)
  }
  assert(ready, 'Vite proxy did not start')
  const foreign = { method: 'POST', headers: { Origin: 'http://example.invalid',
    'Content-Type': 'application/json' }, body: '{}' }
  for (const path of ['/api/inbox/sessions', '/api/%69nbox/sessions',
    '/api/inbox%2Fsessions', '/api/runtime/runs/start', '/api/memory/projects/fixture/export_format', '/api/%6demory/projects/fixture']) {
    assert.equal((await fetch(origin + path, foreign)).status, 403, path)
  }
  assert.equal(forwarded, 0, 'foreign requests must not reach bearer-injected target')
  assert.equal((await fetch(origin + '/api/runtime/projects')).status, 200)
  assert.equal((await fetch(origin + '/api/%69nbox/sessions', {
    method: 'POST', headers: { Origin: origin, 'Content-Type': 'application/json' },
    body: '{}',
  })).status, 200)
  assert.equal(forwarded, 2)
  const id = '00000000-0000-4000-9000-000000000001'
  const path = '/api/inbox/sessions/' + id + '/tasks/' + id
  const launch = { method: 'POST', headers: { Origin: origin, 'X-Forge-Unsloth': 'fixture-only' } }
  for (const suffix of ['/run', '/code?alias', '/code/', '/cancel', '/preflight?alias', '/preflight/']) {
    assert.equal((await fetch(origin + path + suffix, launch)).status, 403)
  }
  assert.equal((await fetch(origin + path + '/code', launch)).status, 200)
  assert.equal((await fetch(origin + path + '/preflight', launch)).status, 200)
  assert.equal((await fetch(origin + path + '/preflight', {
    ...launch, headers: { ...launch.headers, Origin: 'https://example.invalid' },
  })).status, 403)
  const strata = { ...launch, headers: { Origin: origin, 'X-Forge-Strata': 'strata-fixture-only' } }
  assert.equal((await fetch(origin + path + '/preflight', strata)).status, 200)
  assert.equal((await fetch(origin + path + '/preflight?alias', strata)).status, 403)
  assert.equal((await fetch(origin + '/api/repo-watch/local-model', strata)).status, 403)
  assert.equal((await fetch(origin + path + '/code', {
    ...launch, headers: { ...launch.headers, ...strata.headers },
  })).status, 403)
  assert.equal((await fetch(origin + '/api/memory/projects/fixture')).status, 200)
  assert.equal((await fetch(origin + '/api/memory/projects/fixture/export_format', {
    method: 'PUT', headers: { Origin: origin, 'Content-Type': 'application/json' }, body: '{}',
  })).status, 200)
  assert.equal((await fetch(origin + '/api/memory/projects/fixture/export_format?expected_revision=1', {
    method: 'DELETE', headers: { Origin: origin },
  })).status, 200)
  assert.equal((await fetch(origin + '/api/memory/projects/fixture/export_format', {
    method: 'DELETE', headers: { Origin: 'https://example.invalid' },
  })).status, 403)
  assert.equal(forwarded, 8)
  // A noncanonical control target remains blocked even though the original
  // web request is same-origin. The fixture target is still loopback, so
  // this regression cannot send a credential outside the test machine.
  child.kill('SIGTERM')
  await once(child, 'exit')
  const noncanonical = spawn(process.execPath, ['node_modules/vite/bin/vite.js', '--host', '127.0.0.1',
    '--port', String(webPort), '--strictPort'], {
    env: { ...process.env, FORGE_CONTROL_URL: 'http://127.0.0.1:' + fixturePort + '/noncanonical', FORGE_CONTROL_TOKEN: token },
    stdio: ['ignore', 'ignore', 'inherit'],
  })
  try {
    let listening = false
    for (let count = 0; count < 100; count++) {
      try { listening = (await fetch(origin + '/')).ok } catch { /* startup */ }
      if (listening) break
      await delay(100)
    }
    assert(listening)
    assert.equal((await fetch(origin + '/api/memory/projects/fixture')).status, 403)
    assert.equal((await fetch(origin + '/api/%6demory/projects/fixture')).status, 403)
    assert.equal(forwarded, 8)
  } finally {
    if (noncanonical.exitCode === null && noncanonical.signalCode === null) {
      noncanonical.kill('SIGTERM')
      await once(noncanonical, 'exit')
    }
  }
  console.log('PASS Vite proxy local/same-origin memory gate and encoded-path aliases')
} finally {
  if (child.exitCode === null && child.signalCode === null) {
    child.kill('SIGTERM')
    await once(child, 'exit')
  }
  await new Promise(resolve => control.close(resolve))
}
