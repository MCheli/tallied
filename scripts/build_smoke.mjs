#!/usr/bin/env node
// Production-bundle smoke test: serve frontend/dist exactly as production does and
// fail if the app throws while loading. The dev server and the tour run unbundled
// modules, so chunk-ordering bugs (circular chunks, "x is not a function" at load)
// only show up here. Run: make build-smoke   (builds first) or node scripts/build_smoke.mjs
import { spawn } from 'node:child_process'
import { existsSync, readFileSync } from 'node:fs'
import net from 'node:net'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium, devices } from '../frontend/node_modules/playwright/index.mjs'

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', 'frontend')
const dist = path.join(root, 'dist')
if (!existsSync(path.join(dist, 'index.html'))) {
  console.error(`build-smoke: ${dist}/index.html missing; run "pnpm run build" in frontend first`)
  process.exit(2)
}
// A free port each run, so two checkouts (e.g. an agent worktree) can run the gate at once
// without one silently testing the other's bundle.
const PORT = await new Promise((resolve, reject) => {
  const srv = net.createServer()
  srv.unref()
  srv.on('error', reject)
  srv.listen(0, '127.0.0.1', () => { const { port } = srv.address(); srv.close(() => resolve(port)) })
})
const ROUTES = ['/', '/login']
// The Content-Security-Policy the backend sends (backend/app/content_security_policy.txt): every page below is
// served with it, and any violation fails the gate, so a bundle change that needs a looser policy shows up here.
const CSP = readFileSync(path.resolve(root, '..', 'backend', 'app', 'content_security_policy.txt'), 'utf8')
  .split('\n').map(l => l.trim()).filter(l => l && !l.startsWith('#')).join('; ')

// Hard stop: a hung browser or server must fail the gate, never hang CI.
const watchdog = setTimeout(() => { console.error('build-smoke: timed out after 120s'); stopPreview(); process.exit(1) }, 120000)
watchdog.unref()

// Run vite directly (no npx wrapper) in its own process group so the whole tree can be killed.
const viteBin = path.join(root, 'node_modules', 'vite', 'bin', 'vite.js')
const preview = spawn(process.execPath, [viteBin, 'preview', '--outDir', dist, '--port', String(PORT), '--strictPort'], { cwd: root, stdio: ['ignore', 'pipe', 'pipe'], detached: process.platform !== 'win32' })
let previewLog = ''
preview.stdout.on('data', d => { previewLog += d })
preview.stderr.on('data', d => { previewLog += d })
function stopPreview() {
  try { if (process.platform !== 'win32') process.kill(-preview.pid, 'SIGTERM'); else preview.kill() } catch {}
}
const deadline = Date.now() + 20000
let up = false
while (Date.now() < deadline) {
  try { const r = await fetch(`http://localhost:${PORT}/`); if (r.ok) { up = true; break } } catch {}
  await new Promise(r => setTimeout(r, 250))
}
if (!up) { console.error('build-smoke: preview server did not start on port ' + PORT + '\n' + previewLog.slice(-2000)); stopPreview(); process.exit(1) }

const launch = async () => {
  // CHROMIUM_PATH: a browser Playwright can't find itself (an agent pod's Chromium), as in the screenshot tour
  if (process.env.CHROMIUM_PATH) return chromium.launch({ executablePath: process.env.CHROMIUM_PATH, headless: true })
  try { return await chromium.launch({ channel: 'chrome', headless: true }) } catch (e) { return chromium.launch({ headless: true }) }
}
const browser = await launch()
const failures = []
try {
  for (const route of ROUTES) {
    const page = await browser.newPage()
    const errors = []
    page.on('pageerror', e => errors.push(`uncaught: ${e.message}`))
    page.on('console', m => {
      const text = m.text()
      if (/Content Security Policy/i.test(text)) errors.push(`CSP: ${text.slice(0, 200)}`)
      else if (m.type() === 'error' && !/Failed to load resource|net::ERR|fetch/i.test(text)) errors.push(`console.error: ${text.slice(0, 200)}`)
    })
    await page.addInitScript(() => {
      window.__csp = []
      document.addEventListener('securitypolicyviolation', e => window.__csp.push(`${e.violatedDirective} ${e.blockedURI}`))
    })
    await page.route('**/*', async r => {
      if (r.request().resourceType() !== 'document') return r.continue()
      const res = await r.fetch()
      await r.fulfill({ response: res, headers: { ...res.headers(), 'content-security-policy': CSP } })
    })
    await page.goto(`http://localhost:${PORT}${route}`, { waitUntil: 'load', timeout: 20000 }).catch(e => errors.push(`navigation: ${e.message}`))
    await page.waitForTimeout(1500)
    const rendered = await page.evaluate(() => (document.querySelector('#app')?.innerHTML || '').trim().length > 0)
    if (!rendered) errors.push('#app rendered nothing')
    const violations = await page.evaluate(() => window.__csp || [])
    for (const v of violations) errors.push(`CSP violation: ${v}`)
    if (errors.length) failures.push(`${route}: ${errors.join(' | ')}`)
    else console.log(`build-smoke: ${route} ok (under the production CSP)`)
    await page.close()
  }
  // UPDATE-CHECK-001: a Home Screen app resumed after a deploy reloads into the new build, unless the user
  // has typed something, in which case it offers a banner and reloads once the field is back to clean.
  const base = `http://localhost:${PORT}`
  const update = []
  try {
    const { defaultBrowserType: _webkit, ...iphone } = devices['iPhone 13']  // its viewport, touch and UA, in Chrome
    const ctx = await browser.newContext(iphone)
    const page = await ctx.newPage()
    let loads = 0
    page.on('load', () => { loads++ })
    // No backend here: a dev-mode sign-in config gives the login page its email field to type into.
    await page.route('**/api/v1/auth/config', route => route.fulfill({ json: { dev_mode: true, google_sso: false, demo: false } }))
    await page.goto(`${base}/login`, { waitUntil: 'load' })
    await page.waitForSelector('input[type="email"]', { timeout: 10000 })
    const loaded = await page.evaluate(() => document.querySelector('script[type="module"][src*="/assets/"]')?.getAttribute('src'))
    if (!loaded) update.push('no hashed entry script in the built index.html')
    // A newer build goes live: the shell fetched by the check names another entry script; navigations get the real page.
    await page.route(`${base}/`, async route => {
      if (route.request().resourceType() !== 'fetch') return route.continue()
      const html = await (await route.fetch()).text()
      await route.fulfill({ status: 200, contentType: 'text/html', body: html.replace(loaded, '/assets/index-NEWBUILD.js') })
    })
    const resume = () => page.evaluate(() => { document.activeElement?.blur(); document.dispatchEvent(new Event('visibilitychange')) })
    // 1) Typed into a field: banner, no reload.
    await page.fill('input[type="email"]', 'claudius@tallied.dev')
    const before = loads
    await resume()
    await page.waitForSelector('[data-testid="update-banner"]', { timeout: 5000 }).catch(() => update.push('dirty form: no update banner'))
    if (loads !== before) update.push('dirty form: reloaded and lost the typing')
    // Ledger evidence for the banner (opt-in, so a normal run leaves the committed screenshot alone).
    if (process.env.BUILD_SMOKE_SCREENS) {
      await page.screenshot({ path: path.resolve(root, '..', 'artifacts/screens/update-check/mobile.png') })
    }
    // 2) Field back to how it was: the next resume reloads.
    await page.fill('input[type="email"]', '')
    await Promise.all([page.waitForEvent('load', { timeout: 5000 }).catch(() => update.push('clean page: no reload')), resume()])
    await ctx.close()
  } catch (e) {
    update.push(e.message)
  }
  if (update.length) failures.push(`update check: ${update.join(' | ')}`)
  else console.log('build-smoke: update check ok (banner while typing, reload when clean, iPhone viewport)')

  // Home Screen web app: the built site serves the manifest and every icon it names.
  const homeScreen = []
  try {
    const res = await fetch(`${base}/manifest.webmanifest`)
    const manifest = res.ok ? await res.json() : null
    if (!manifest) homeScreen.push(`/manifest.webmanifest: HTTP ${res.status}`)
    const srcs = [...(manifest?.icons ?? []).map(i => i.src), '/apple-touch-icon.png']
    for (const src of srcs) {
      const r = await fetch(base + src)
      const type = r.headers.get('content-type') || ''
      if (!r.ok || !type.startsWith('image/png')) homeScreen.push(`${src}: HTTP ${r.status} ${type}`)
    }
  } catch (e) {
    homeScreen.push(`manifest: ${e.message}`)
  }
  if (homeScreen.length) failures.push(`home screen: ${homeScreen.join(' | ')}`)
  else console.log('build-smoke: manifest and icons ok')
} finally {
  await browser.close()
  stopPreview()
}
if (failures.length) {
  console.error('build-smoke FAILED (production bundle throws on load):')
  for (const f of failures) console.error('  ' + f)
  if (previewLog.trim()) console.error('preview server output:\n' + previewLog.slice(-2000))
  process.exit(1)
}
console.log('build-smoke: production bundle loads cleanly')
process.exit(0)
