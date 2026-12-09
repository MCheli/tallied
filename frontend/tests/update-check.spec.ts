import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h } from 'vue'
import { mount } from '@vue/test-utils'

vi.mock('../src/api/client', () => ({ fetchAppShell: vi.fn() }))

import { fetchAppShell } from '../src/api/client'
import { createDirtyTracker, entryScript, hasOpenOverlayOrFocus, mayReloadFor, newerBuild, useUpdateCheck } from '../src/composables/useUpdateCheck'

// UPDATE-CHECK-001: a Home Screen app picks up a new build after a deploy without being swiped closed.
const shell = (src: string) => `<!doctype html><html><head><script type="module" crossorigin src="${src}"></script></head><body><div id="app"></div></body></html>`
const fetchShell = vi.mocked(fetchAppShell)

function memoryStorage() {
  const m = new Map<string, string>()
  return { getItem: (k: string) => m.get(k) ?? null, setItem: (k: string, v: string) => void m.set(k, v) }
}

describe('build compare', () => {
  it('reads the hashed entry script as the build marker', () => {
    const doc = new DOMParser().parseFromString(shell('/assets/index-AAA.js'), 'text/html')
    expect(entryScript(doc)).toBe('/assets/index-AAA.js')
    expect(entryScript(new DOMParser().parseFromString('<script type="module" src="/src/main.ts"></script>', 'text/html'))).toBeNull()
  })

  it('names the live build only when it differs from the loaded one', () => {
    expect(newerBuild('/assets/index-AAA.js', shell('/assets/index-BBB.js'))).toBe('/assets/index-BBB.js')
    expect(newerBuild('/assets/index-AAA.js', shell('/assets/index-AAA.js'))).toBeNull()
  })

  it('ignores a page with no build marker, no answer, or no loaded build', () => {
    expect(newerBuild('/assets/index-AAA.js', '<html><body>Sign in</body></html>')).toBeNull()
    expect(newerBuild('/assets/index-AAA.js', null)).toBeNull()
    expect(newerBuild(null, shell('/assets/index-BBB.js'))).toBeNull()
  })
})

describe('safe to reload', () => {
  afterEach(() => { document.body.innerHTML = '' })

  it('is unsafe with an open dialog or modal layer', () => {
    expect(hasOpenOverlayOrFocus(document)).toBe(false)
    document.body.innerHTML = '<div class="fixed inset-0 z-50"></div>'
    expect(hasOpenOverlayOrFocus(document)).toBe(true)
    document.body.innerHTML = '<div role="dialog"></div>'
    expect(hasOpenOverlayOrFocus(document)).toBe(true)
  })

  it('is unsafe while a text field is focused, not a button', () => {
    document.body.innerHTML = '<input id="amt" type="text"><button id="b">Go</button>'
    ;(document.getElementById('b') as HTMLButtonElement).focus()
    expect(hasOpenOverlayOrFocus(document)).toBe(false)
    ;(document.getElementById('amt') as HTMLInputElement).focus()
    expect(hasOpenOverlayOrFocus(document)).toBe(true)
  })

  it('counts a field the user changed as dirty until it is reverted or gone', () => {
    document.body.innerHTML = '<input id="amt" type="text">'
    const input = document.getElementById('amt') as HTMLInputElement
    input.value = '1200' // a v-model prefill is not the user's edit
    const tracker = createDirtyTracker(document)
    input.dispatchEvent(new FocusEvent('focusin', { bubbles: true }))
    expect(tracker.isDirty()).toBe(false)
    input.value = '1250.00'
    expect(tracker.isDirty()).toBe(true)
    input.value = '1200'
    expect(tracker.isDirty()).toBe(false)
    input.value = '99'
    input.remove()
    expect(tracker.isDirty()).toBe(false)
    tracker.stop()
  })
})

describe('reload-loop guard', () => {
  it('reloads once per build within a minute', () => {
    const s = memoryStorage()
    expect(mayReloadFor('/assets/index-BBB.js', 1_000, s)).toBe(true)
    expect(mayReloadFor('/assets/index-BBB.js', 30_000, s)).toBe(false)
    expect(mayReloadFor('/assets/index-BBB.js', 62_000, s)).toBe(true)
    expect(mayReloadFor('/assets/index-CCC.js', 62_500, s)).toBe(true)
  })

  it('still allows the reload when storage is blocked', () => {
    expect(mayReloadFor('/assets/index-BBB.js', 0, null)).toBe(true)
  })
})

describe('useUpdateCheck', () => {
  let reload: ReturnType<typeof vi.fn>
  beforeEach(() => {
    document.head.innerHTML = '<script type="module" src="/assets/index-AAA.js"></script>'
    document.body.innerHTML = ''
    reload = vi.fn()
    vi.stubGlobal('location', { ...window.location, reload })
    vi.stubGlobal('sessionStorage', memoryStorage())
    fetchShell.mockReset()
  })
  afterEach(() => { vi.unstubAllGlobals(); document.head.innerHTML = '' })

  function host() {
    let api!: ReturnType<typeof useUpdateCheck>
    const wrapper = mount(defineComponent({ setup() { api = useUpdateCheck(); return () => h('div') } }), { attachTo: document.body })
    return { api, wrapper }
  }

  it('reloads at once when a newer build is live and nothing is in progress', async () => {
    fetchShell.mockResolvedValue(shell('/assets/index-BBB.js'))
    const { api, wrapper } = host()
    await api.check()
    expect(reload).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('does nothing for the same build or an unusable answer', async () => {
    fetchShell.mockResolvedValueOnce(shell('/assets/index-AAA.js'))
    const { api, wrapper } = host()
    await api.check()
    expect(reload).not.toHaveBeenCalled()
    expect(api.updateReady.value).toBe(false)
    wrapper.unmount()
  })

  it('checks at most once per 30 seconds', async () => {
    fetchShell.mockResolvedValue(shell('/assets/index-AAA.js'))
    const { api, wrapper } = host()
    await api.check()
    await api.check()
    expect(fetchShell).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('shows the banner while a dialog is open, then reloads once it is closed and the page is visible again', async () => {
    fetchShell.mockResolvedValue(shell('/assets/index-BBB.js'))
    const { api, wrapper } = host()
    const modal = document.createElement('div')
    modal.className = 'fixed inset-0'
    document.body.appendChild(modal)
    await api.check()
    expect(reload).not.toHaveBeenCalled()
    expect(api.updateReady.value).toBe(true)
    modal.remove()
    document.dispatchEvent(new Event('visibilitychange'))
    await Promise.resolve()
    expect(reload).toHaveBeenCalledTimes(1)
    expect(fetchShell).toHaveBeenCalledTimes(1) // the pending build is reused, no second fetch
    wrapper.unmount()
  })
})
