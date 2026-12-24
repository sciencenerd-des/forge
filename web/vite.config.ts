import { defineConfig } from 'vite'
import { existsSync, readFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { join } from 'node:path'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'

const controlUrl = process.env.FORGE_CONTROL_URL ?? 'http://127.0.0.1:8787'
const localHost = /^(127\.0\.0\.1|localhost|\[::1\])(:[0-9]{1,5})?$/

const uuid = '[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}'
const codingKeyRoute = new RegExp('^/api/inbox/sessions/' + uuid + '/tasks/' + uuid + '/(?:code|preflight)$')

export default defineConfig({
  plugins: [react(), tailwindcss(), {
    name: 'local-receipt-boundary',
    configureServer(server) {
      // Check the original peer before the proxy replaces Host and injects its bearer.
      server.middlewares.use((req, res, next) => {
        // The dev proxy injects an installation bearer, so validate every
        // matching incoming /api path before proxy rewriting/ASGI decoding.
        // Encoded and ambiguous aliases must not bypass the inbox boundary.
        if (req.url?.startsWith('/api')) {
          const host = req.headers.host ?? ''
          const origin = req.headers.origin
          const sameOrigin = ['http://'+host, 'https://'+host].includes(origin ?? '')
          if (!['127.0.0.1', '::1', '::ffff:127.0.0.1'].includes(req.socket.remoteAddress ?? '')
            || !localHost.test(host)
            || (!['GET', 'HEAD'].includes(req.method ?? '') && !sameOrigin)
            || (origin !== undefined && !sameOrigin)) {
            res.writeHead(403).end()
            return
          }
          const rawPath = req.url.split('?')[0]
          const ambiguous = rawPath.includes('%') || rawPath.includes('\\') || rawPath.includes('//')
            || rawPath.split('/').some(part => part === '.' || part === '..')
          if (rawPath.startsWith('/api/inbox/') || ambiguous) {
            const target = new URL(controlUrl)
            if (!['http:', 'https:'].includes(target.protocol) || !localHost.test(target.host)
              || target.username || target.password || target.pathname !== '/' || target.search || target.hash) {
              res.writeHead(403).end()
              return
            }
          }
        }
        const unsloth = req.headersDistinct['x-forge-unsloth'] ?? []
        const strata = req.headersDistinct['x-forge-strata'] ?? []
        if (!unsloth.length && !strata.length) return next()
        const host = req.headers.host ?? ''
        const target = new URL(controlUrl)
        const keyRoute = codingKeyRoute.test(req.url ?? '')
          || (unsloth.length === 1 && req.url === '/api/repo-watch/local-model')
        if (!keyRoute || unsloth.length + strata.length !== 1 || req.method !== 'POST'
          || !['127.0.0.1', '::1', '::ffff:127.0.0.1'].includes(req.socket.remoteAddress ?? '')
          || !localHost.test(host) || !['http://'+host, 'https://'+host].includes(req.headers.origin ?? '')
          || !['http:', 'https:'].includes(target.protocol) || !localHost.test(target.host)
          || target.username || target.password || target.pathname !== '/' || target.search || target.hash) {
          res.writeHead(403).end()
          return
        }
        next()
      })
    },
  }],
  server: {
    proxy: {
      '/api': {
        target: controlUrl,
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/api/, ''),
        headers: {
          Authorization: `Bearer ${process.env.FORGE_CONTROL_TOKEN || readTokenFile()}`,
        },
      },
    },
  },
})

function readTokenFile(): string {
  const home = process.env.FORGE_HOME || join(homedir(), '.forge')
  const path = join(home, 'control-token')
  return existsSync(path) ? readFileSync(path, 'utf8').trim() : ''
}
