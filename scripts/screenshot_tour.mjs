#!/usr/bin/env node
/**
 * Screenshot tour: logs in as the Claudius Banks persona and captures every
 * route at phone (390px) and desktop (1440px) width into artifacts/screens/<route>/.
 *
 * Usage (backend on :8000 and frontend on :5173, database seeded with `make seed-test`):
 *   node scripts/screenshot_tour.mjs                # all routes, both widths
 *   node scripts/screenshot_tour.mjs spending cash  # only these routes
 *   TOUR_BASE=http://localhost:5173 TOUR_THEME=dark node scripts/screenshot_tour.mjs
 *   TOUR_DEMO=1 TOUR_BASE=http://localhost:5176 node scripts/screenshot_tour.mjs   # against a backend with
 *       FINANCE_DEMO_MODE=true: signs in with "Enter the demo", writes to artifacts/screens/demo/
 *   TOUR_VARIANT=connected node scripts/screenshot_tour.mjs settings_apple_card
 *       # writes <route>/<viewport>-<variant>.png (a page in a given state; ACTIONS below can set it up)
 *   TOUR_VARIANT=credit-mark node scripts/screenshot_tour.mjs settings     # a card marked as a credit
 *   TOUR_VARIANT=acquisition node scripts/screenshot_tour.mjs planning     # the acquisition event's editor
 *   CHROMIUM_PATH=/path/to/chromium node scripts/screenshot_tour.mjs       # a browser Playwright can't find itself
 *
 * The variants write to the database (a mark, an event): run them on the seeded Claudius copy, then
 * `make seed-test` again before a full tour.
 *
 * Output:
 *   artifacts/screens/<route>/mobile.png, desktop.png     (ledger evidence)
 *   artifacts/screens/tour-log.json                       (console errors, failed and 4xx/5xx
 *                                                          requests, horizontal overflow per route)
 * Exit code is 1 if login fails or any route fails to load, so CI notices. Console errors and
 * overflow are reported in the log, not fatal, so the tour stays usable while they are fixed.
 *
 * Uses the installed Google Chrome (channel "chrome") when the bundled Chromium is missing;
 * run `pnpm exec playwright install chromium` in frontend/ to use the bundled one instead.
 */
import { createRequire } from 'node:module';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(here, '..');
const require = createRequire(path.join(repoRoot, 'frontend', 'package.json'));
const { chromium, devices } = require('playwright');

const BASE = process.env.TOUR_BASE || 'http://localhost:5173';
const THEME = process.env.TOUR_THEME === 'dark' ? 'dark' : 'light';
const DEMO = process.env.TOUR_DEMO === '1';
const OUT = path.join(repoRoot, 'artifacts', 'screens', ...(DEMO ? ['demo'] : []));
const EMAIL = process.env.TOUR_EMAIL || 'claudius@tallied.dev';
const PASSWORD = process.env.TOUR_PASSWORD || 'demo123';

/** Route name -> path. The name is the folder under artifacts/screens/. */
const ROUTES = {
  login: '/login',
  dashboard: '/',
  recap: '/recap',
  guide: '/guide',
  spending: '/spending',
  income: '/income',
  cash: '/cash',
  rsu: '/rsu',
  retirement: '/retirement',
  property: '/property',
  assets: '/assets',
  planning: '/planning',
  database: '/database',
  developer: '/developer',
  settings: '/settings',
  settings_apple_card: '/settings?tab=apple-card',
};

const VARIANT = (process.env.TOUR_VARIANT || '').replace(/[^a-z0-9-]/gi, '');

/** Steps run on a route before its capture, by "<route>:<variant>". */
const ACTIONS = {
  // The Authorization value is on screen only right after it is made: make one (or a new one).
  'settings_apple_card:connected': async (pg) => {
    const create = pg.getByRole('button', { name: 'Create connection' });
    if (await create.count()) {
      await create.click();
    } else {
      await pg.getByRole('button', { name: 'Replace key' }).click();
      await pg.getByRole('button', { name: 'Make a new key' }).click();
    }
    await pg.waitForSelector('[data-testid="apple-card-authorization"]', { timeout: 10000 });
  },
  // Settings, Accounts: one card marked as a credit (with its undo), the other still offering the mark.
  'settings:credit-mark': async (pg) => {
    if (!(await pg.locator('[data-testid="credit-mark"]').count())) await pg.locator('[data-testid="mark-credit"]').first().click();
    await pg.waitForSelector('[data-testid="credit-mark"]', { timeout: 10000 });
  },
  // Planning: an "Employer acquired" event at a fixed deal price, taxed gain and close month, editor open.
  'planning:acquisition': async (pg) => {
    const row = () => pg.locator('li', { hasText: 'Employer acquired' }).first();
    if (!(await row().count())) {
      await pg.locator('#add-event').selectOption({ label: 'Employer acquired' });
      await pg.getByRole('button', { name: 'Add', exact: true }).click();
      await pg.getByText('Added “Employer acquired”.').waitFor({ timeout: 15000 }); // adding opens the editor
      await settle(pg);
    } else {
      await row().getByRole('button', { name: 'Edit' }).click();
    }
    const values = {
      'Deal price a share': '480',
      'Cost basis of the shares held': '52000',
      'Tax on the gain': '0.24',
      'Close year': String(new Date().getFullYear() + 1),
      'Close month': '9',
    };
    for (const [label, value] of Object.entries(values)) await row().getByLabel(label).fill(value);
    await row().getByRole('button', { name: 'Save event' }).click();
    await pg.getByText('Saved “Employer acquired”.').waitFor({ timeout: 15000 });
    await settle(pg);
    await row().getByRole('button', { name: 'Edit' }).click();
    // The rest of the page re-runs its simulations after a save; capture it finished.
    await pg.waitForFunction(() => !['still computing', 'Working out what would need', 'Running…']
      .some((t) => document.body.innerText.includes(t)), null, { timeout: 240000, polling: 1000 });
    await row().getByRole('button', { name: 'Save event' }).scrollIntoViewIfNeeded();
  },
};

const VIEWPORTS = {
  mobile: {
    viewport: { width: 390, height: 844 },
    deviceScaleFactor: 1,
    isMobile: true,
    hasTouch: true,
    userAgent: devices['iPhone 13'].userAgent,
  },
  desktop: { viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 },
};

// The app shell is a fixed-height flex column with a scrolling <main>; relax it so
// a full-page screenshot captures the whole page instead of one viewport.
const FULLPAGE_CSS = `
  .h-screen, .h-dvh { height: auto !important; min-height: 100vh !important; }
  main.overflow-y-auto { overflow-y: visible !important; overflow-x: hidden !important; min-width: 0 !important; }
`;

const selected = process.argv.slice(2);
const routes = Object.entries(ROUTES).filter(([name]) => selected.length === 0 || selected.includes(name));
if (routes.length === 0) {
  console.error(`no such route(s): ${selected.join(', ')}. Known: ${Object.keys(ROUTES).join(', ')}`);
  process.exit(2);
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const log = {};
let failures = 0;

function track(page, key) {
  log[key] = { consoleErrors: [], failedRequests: [], badResponses: [], overflow: [] };
  page.on('console', (m) => { if (m.type() === 'error') log[key].consoleErrors.push(m.text().slice(0, 300)); });
  page.on('pageerror', (e) => log[key].consoleErrors.push('pageerror: ' + String(e).slice(0, 300)));
  page.on('requestfailed', (r) => log[key].failedRequests.push(`${r.method()} ${r.url()} :: ${r.failure()?.errorText}`));
  page.on('response', (r) => { if (r.status() >= 400) log[key].badResponses.push(`${r.status()} ${r.request().method()} ${r.url()}`); });
}

async function settle(page) {
  try { await page.waitForLoadState('networkidle', { timeout: 15000 }); } catch { /* charts keep polling; move on */ }
  await sleep(1200);
}

async function capture(page, file) {
  await page.addStyleTag({ content: FULLPAGE_CSS }).catch(() => {});
  await sleep(400);
  fs.mkdirSync(path.dirname(file), { recursive: true });
  await page.screenshot({ path: file, fullPage: true });
}

async function launch() {
  if (process.env.CHROMIUM_PATH) return chromium.launch({ executablePath: process.env.CHROMIUM_PATH });
  try { return await chromium.launch(); } catch { return chromium.launch({ channel: 'chrome' }); }
}

const browser = await launch();
for (const [vpName, vp] of Object.entries(VIEWPORTS)) {
  const ctx = await browser.newContext({ ...vp, colorScheme: THEME });
  const page = await ctx.newPage();
  const loginKey = `login/${vpName}`;
  track(page, loginKey);

  if (routes.some(([name]) => name === 'login')) {
    // Where a failed Google callback lands (backend/app/api/auth.py _sign_in_failed).
    await page.goto(`${BASE}/login?error=google`, { waitUntil: 'domcontentloaded' });
    await settle(page);
    await capture(page, path.join(OUT, 'login', `error-${vpName}.png`));
  }
  await page.goto(`${BASE}/login`, { waitUntil: 'domcontentloaded' });
  await settle(page);
  if (routes.some(([name]) => name === 'login')) await capture(page, path.join(OUT, 'login', `${vpName}.png`));

  if (DEMO) {
    await page.click('[data-testid="enter-demo"]');
  } else {
    await page.fill('input[type="email"]', EMAIL);
    await page.fill('input[type="password"]', PASSWORD);
    await page.click('button[type="submit"]');
  }
  try {
    await page.waitForURL((u) => !u.pathname.startsWith('/login'), { timeout: 15000 });
  } catch {
    log[loginKey].error = `login did not navigate away from /login (still at ${page.url()})`;
    console.error(`[${vpName}] ${log[loginKey].error}`);
    failures++;
    await page.close();
    await ctx.close();
    continue;
  }
  await page.close();

  for (const [name, route] of routes) {
    if (name === 'login') continue;
    const key = `${name}/${vpName}`;
    const pg = await ctx.newPage();
    track(pg, key);
    try {
      await pg.goto(`${BASE}${route}`, { waitUntil: 'domcontentloaded', timeout: 20000 });
      await settle(pg);
      log[key].finalUrl = pg.url();
      if (new URL(pg.url()).pathname !== route.split('?')[0]) {
        log[key].error = `redirected to ${pg.url()}`;
        failures++;
      }
      // Elements wider than the viewport, except those inside a horizontal scroll
      // container that itself fits (tables and code may scroll inside their own box).
      log[key].overflow = await pg.evaluate(() => {
        const vw = document.documentElement.clientWidth;
        const scrollsX = (el) => /auto|scroll/.test(getComputedStyle(el).overflowX);
        const insideFittingScroller = (el) => {
          for (let p = el.parentElement; p && p.tagName !== 'MAIN'; p = p.parentElement) {
            if (scrollsX(p) && p.getBoundingClientRect().right <= vw + 2) return true;
          }
          return false;
        };
        const out = [];
        for (const el of document.querySelectorAll('main *')) {
          const r = el.getBoundingClientRect();
          if (r.right > vw + 2 && r.width > 0 && !insideFittingScroller(el)) {
            out.push(`${el.tagName.toLowerCase()}.${String(el.className).split(' ').slice(0, 3).join('.')} right=${Math.round(r.right)}`);
            if (out.length >= 5) break;
          }
        }
        return out;
      });
      log[key].pageScrollWidth = await pg.evaluate(() => {
        const m = document.querySelector('main');
        return { main: m ? m.scrollWidth : null, viewport: document.documentElement.clientWidth };
      });
      const action = ACTIONS[`${name}:${VARIANT}`];
      if (action) {
        await action(pg);
        await settle(pg);
      }
      await capture(pg, path.join(OUT, name, `${vpName}${VARIANT ? `-${VARIANT}` : ''}.png`));
      console.log(`${key}: ok${log[key].overflow.length ? ` (overflow: ${log[key].overflow.length})` : ''}${log[key].consoleErrors.length ? ` (console errors: ${log[key].consoleErrors.length})` : ''}`);
    } catch (e) {
      log[key].error = String(e).slice(0, 300);
      failures++;
      console.error(`${key}: FAILED ${log[key].error}`);
    } finally {
      await pg.close();
    }
  }
  await ctx.close();
}
await browser.close();

fs.mkdirSync(OUT, { recursive: true });
// A run of some routes updates their entries and keeps the others (the log covers every route).
const logFile = path.join(OUT, 'tour-log.json');
let previous = {};
if (selected.length && fs.existsSync(logFile)) {
  try { previous = JSON.parse(fs.readFileSync(logFile, 'utf8')).routes || {}; } catch { previous = {}; }
}
fs.writeFileSync(logFile, JSON.stringify({ capturedAt: new Date().toISOString(), base: BASE, theme: THEME, routes: { ...previous, ...log } }, null, 2));
console.log(`tour: ${Object.keys(log).length} captures, ${failures} failure(s); log at artifacts/screens/tour-log.json`);
process.exit(failures ? 1 : 0);
