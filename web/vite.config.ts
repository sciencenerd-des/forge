import { defineConfig } from 'vite'
import { existsSync, readFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { join } from 'node:path'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'

const controlUrl = process.env.FORGE_CONTROL_URL ?? 'http://127.0.0.1:8787'
const localHost = /^(127\.0\.0\.1|localhost|\[::1\])(:[0-9]{1,5})?$/

export default defineConfig({
  plugins: [react(), tailwindcss(), {
    name: 'local-receipt-boundary',
    configureServer(server) {
      // Check the original peer before the proxy replaces Host and injects its bearer.
      server.middlewares.use((req, res, next) => {
        const inbox = req.url?.startsWith('/api/inbox/')
        if (inbox) {
          const host = req.headers.host ?? ''
          const target = new URL(controlUrl)
          if (!['127.0.0.1', '::1', '::ffff:127.0.0.1'].includes(req.socket.remoteAddress ?? '')
            || !localHost.test(host)
            || (req.method !== 'GET' && !['http://'+host, 'https://'+host].includes(req.headers.origin ?? ''))
            || (req.headers.origin !== undefined && !['http://'+host, 'https://'+host].includes(req.headers.origin))
            || !['http:', 'https:'].includes(target.protocol) || !localHost.test(target.host)
            || target.username || target.password || target.pathname !== '/' || target.search || target.hash) {
            res.writeHead(403).end()
            return
          }
        }
        if (!req.headers['x-forge-unsloth']) return next()
        const host = req.headers.host ?? ''
        const target = new URL(controlUrl)
        if (req.url !== '/api/repo-watch/local-model' || req.method !== 'POST'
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
