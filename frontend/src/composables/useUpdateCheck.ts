import { onBeforeUnmount, onMounted, ref } from 'vue'
import { fetchAppShell } from '../api/client'

/**
 * A Home Screen web app resumes where it left off instead of reloading, so a deploy can go unseen
 * for days. When the app comes back (visible, pageshow, focus) and every 5 minutes while visible,
 * fetch index.html and compare its hashed entry script with the one this page loaded. On a new
 * build: reload at once if nothing is in progress; otherwise show a banner and reload the next time
 * the page becomes visible with nothing in progress. No service worker.
 */

const MIN_GAP_MS = 30_000
const POLL_MS = 5 * 60_000
const LOOP_GUARD_MS = 60_000
const GUARD_KEY = 'tallied-update-reload'

/** The build marker: the hashed entry script index.html loads. Null for a page without one (dev server, an error page). */
export function entryScript(doc: Document): string | null {
  const el = doc.querySelector('script[type="module"][src*="/assets/"]')
  return el ? el.getAttribute('src') : null
}

/** The build named by a fetched index.html, if it differs from the loaded one. */
export function newerBuild(loaded: string | null, html: string | null): string | null {
  if (!loaded || !html) return null
  const live = entryScript(new DOMParser().parseFromString(html, 'text/html'))
  return live && live !== loaded ? live : null
}

type Field = HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement

function fieldValue(el: Field): string {
  if (el instanceof HTMLInputElement && (el.type === 'checkbox' || el.type === 'radio')) return String(el.checked)
  return el.value
}

function isTextEntry(el: Element | null): boolean {
  if (!el) return false
  if (el instanceof HTMLTextAreaElement || el instanceof HTMLSelectElement) return true
  if (el instanceof HTMLInputElement) return !['button', 'submit', 'reset', 'checkbox', 'radio', 'range', 'color', 'file', 'image', 'hidden'].includes(el.type)
  return (el as HTMLElement).isContentEditable === true
}

/**
 * Fields the user has changed since they first focused them. Vue's v-model sets .value without an
 * attribute, so defaultValue cannot tell a prefilled field from a typed one; this tracks what the
 * user actually did. A field that is gone (dialog closed, page left) or back to its first value is clean.
 */
export function createDirtyTracker(root: Document = document) {
  const initial = new Map<Field, string>()
  function remember(e: Event) {
    const el = e.target
    if ((el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement || el instanceof HTMLSelectElement) && !initial.has(el)) {
      initial.set(el, fieldValue(el))
    }
  }
  root.addEventListener('focusin', remember, true)
  // A checkbox or select can change without focus on some platforms; record it before the change lands.
  root.addEventListener('pointerdown', remember, true)
  return {
    isDirty(): boolean {
      for (const [el, value] of initial) {
        if (!el.isConnected) initial.delete(el)
        else if (fieldValue(el) !== value) return true
      }
      return false
    },
    stop() {
      root.removeEventListener('focusin', remember, true)
      root.removeEventListener('pointerdown', remember, true)
    },
  }
}

/**
 * Something on screen the user could lose: an open dialog, sheet or drawer, a focused text field,
 * or any client-side callback route (none today; Google's is server-side) whose one-time parameters a reload would replay.
 */
export function hasOpenOverlayOrFocus(doc: Document): boolean {
  if (/callback/i.test(doc.location?.pathname ?? '')) return true
  if (isTextEntry(doc.activeElement)) return true
  // Every Tallied modal, sheet and the mobile drawer backdrop is a full-screen fixed layer.
  return !!doc.querySelector('[role="dialog"], [aria-modal="true"], dialog[open], .fixed.inset-0, [data-update-busy]')
}

/** The reload-loop guard: never reload twice for the same build within a minute. */
export function mayReloadFor(build: string, now: number, storage: Pick<Storage, 'getItem' | 'setItem'> | null): boolean {
  try {
    const prev = JSON.parse(storage?.getItem(GUARD_KEY) || 'null') as { build?: string; at?: number } | null
    if (prev?.build === build && typeof prev.at === 'number' && now - prev.at < LOOP_GUARD_MS) return false
    storage?.setItem(GUARD_KEY, JSON.stringify({ build, at: now }))
  } catch { /* storage blocked: the 30 s check gap still bounds it */ }
  return true
}

function sessionStore(): Storage | null {
  try { return window.sessionStorage } catch { return null }
}

export function useUpdateCheck() {
  const updateReady = ref(false)
  const loaded = entryScript(document)
  let pending: string | null = null
  let last = 0
  let printing = false
  let timer: ReturnType<typeof setInterval> | undefined
  let dirty: ReturnType<typeof createDirtyTracker> | undefined

  const safe = () => !printing && !dirty?.isDirty() && !hasOpenOverlayOrFocus(document)

  function reloadNow(build: string) {
    if (mayReloadFor(build, Date.now(), sessionStore())) window.location.reload()
    else updateReady.value = true
  }

  async function check() {
    if (document.visibilityState !== 'visible') return
    if (pending) {
      if (safe()) reloadNow(pending)
      return
    }
    if (!loaded || Date.now() - last < MIN_GAP_MS) return
    last = Date.now()
    const build = newerBuild(loaded, await fetchAppShell())
    if (!build) return
    pending = build
    if (safe()) reloadNow(build)
    else updateReady.value = true
  }

  const onCheck = () => { void check() }
  // The first pageshow is this very load; only a page restored from the back/forward cache is stale.
  const onPageShow = (e: PageTransitionEvent) => { if (e.persisted) void check() }
  const onBeforePrint = () => { printing = true }
  const onAfterPrint = () => { printing = false }

  onMounted(() => {
    dirty = createDirtyTracker()
    document.addEventListener('visibilitychange', onCheck)
    window.addEventListener('pageshow', onPageShow)
    window.addEventListener('focus', onCheck)
    window.addEventListener('beforeprint', onBeforePrint)
    window.addEventListener('afterprint', onAfterPrint)
    timer = setInterval(onCheck, POLL_MS)
  })
  onBeforeUnmount(() => {
    dirty?.stop()
    document.removeEventListener('visibilitychange', onCheck)
    window.removeEventListener('pageshow', onPageShow)
    window.removeEventListener('focus', onCheck)
    window.removeEventListener('beforeprint', onBeforePrint)
    window.removeEventListener('afterprint', onAfterPrint)
    clearInterval(timer)
  })
  return { updateReady, reload: () => window.location.reload(), check }
}
