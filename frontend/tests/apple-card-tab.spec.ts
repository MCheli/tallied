import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { vDemoLock } from '../src/directives/demoLock'
import type { WalletFeedStatus } from '../src/types'

const empty: WalletFeedStatus = {
  connected: false, url: 'https://money.example.test/api/v1/wallet-feed/events', created_at: null, key_replaced_at: null,
  signing_secret_set: false, last_test_at: null, last_event_at: null,
  history: { pages: 0, last_page_at: null, done: false, done_at: null },
  transactions: 0, purchases: 0, oldest: null, newest: null, matched: 0, accounts: [], importable_accounts: [],
}
const connected: WalletFeedStatus = { ...empty, connected: true, created_at: '2026-12-30T12:00:00' }
const done: WalletFeedStatus = {
  ...connected, last_test_at: '2026-12-30T12:01:00', last_event_at: '2026-12-30T12:05:00',
  history: { pages: 7, last_page_at: '2026-12-30T12:04:00', done: true, done_at: '2026-12-30T12:04:00' },
  transactions: 640, purchases: 612, oldest: '2025-01-02', newest: '2026-12-29', matched: 118,
  accounts: [
    { id: 'CARD', name: 'Apple Card', institution: 'Apple', account_type: 'liability', handling: 'existing', handling_set_by: 'auto',
      local_account_id: 'simplefin-ACT-APPLE', local_account_name: 'Apple Card', transactions: 640,
      simplefin_switched_off: ['Apple Card'], removed: false, leftovers: { count: 2, amount: -31.5, from: '2025-01-02', to: '2026-12-29' },
      card_matches: [] },
    { id: 'CASH', name: 'Apple Cash', institution: 'Apple', account_type: 'asset', handling: 'undecided', handling_set_by: null,
      local_account_id: null, local_account_name: null, transactions: 3, simplefin_switched_off: [], removed: false,
      leftovers: null, card_matches: [] },
  ],
  importable_accounts: [{ id: 'cb-checking', name: 'Checking (...4521)', institution: 'Springfield Savings', account_type: 'cash' }],
}

const walletFeed = vi.hoisted(() => ({
  status: vi.fn(), connect: vi.fn(), replaceKey: vi.fn(), setSigningSecret: vi.fn(), setHandling: vi.fn(), disconnect: vi.fn(),
}))
vi.mock('../src/api/client', () => ({ api: { walletFeed } }))

async function mountTab() {
  const { default: AppleCardTab } = await import('../src/components/settings/AppleCardTab.vue')
  const pinia = createPinia()
  setActivePinia(pinia)
  const wrapper = mount(AppleCardTab, { global: { plugins: [pinia], directives: { 'demo-lock': vDemoLock } } })
  await flushPromises()
  return wrapper
}

const button = (w: Awaited<ReturnType<typeof mountTab>>, text: string) => w.findAll('button').find(b => b.text() === text)!

describe('Settings → Apple Card (FEED-WALLET-004)', () => {
  beforeEach(() => {
    Object.values(walletFeed).forEach(f => f.mockReset())
  })
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('starts with a true empty state, then shows the URL and the Authorization once, with Copy buttons', async () => {
    walletFeed.status.mockResolvedValue(empty)
    const wrapper = await mountTab()
    expect(wrapper.find('[data-testid="apple-card-empty"]').text()).toContain('No WalletFeed connection yet')

    const writeText = vi.fn().mockResolvedValue(undefined)
    vi.stubGlobal('navigator', { clipboard: { writeText } })
    walletFeed.connect.mockResolvedValue({ ...connected, authorization: 'Bearer abc123' })
    await button(wrapper, 'Create connection').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-testid="apple-card-url"]').text()).toBe(empty.url)
    expect(wrapper.get('[data-testid="apple-card-authorization"]').text()).toBe('Bearer abc123')
    expect(wrapper.text()).toContain('Shown only now')
    expect(wrapper.text()).toContain('turn Balances on')
    await button(wrapper, 'Copy Authorization').trigger('click')
    await flushPromises()
    expect(writeText).toHaveBeenCalledWith('Bearer abc123')
    expect(button(wrapper, 'Copied')).toBeTruthy()
  })

  it('says so when copying fails instead of claiming it worked', async () => {
    walletFeed.status.mockResolvedValue(empty)
    const wrapper = await mountTab()
    vi.stubGlobal('navigator', { clipboard: { writeText: vi.fn().mockRejectedValue(new Error('denied')) } })
    walletFeed.connect.mockResolvedValue({ ...connected, authorization: 'Bearer abc123' })
    await button(wrapper, 'Create connection').trigger('click')
    await flushPromises()
    await button(wrapper, 'Copy URL').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('Copy did not work')
    expect(wrapper.findAll('button').some(b => b.text() === 'Copied')).toBe(false)
  })

  it('a failed connect shows the error, not a success message', async () => {
    walletFeed.status.mockResolvedValue(empty)
    const wrapper = await mountTab()
    walletFeed.connect.mockRejectedValue(new Error('WalletFeed is already connected'))
    await button(wrapper, 'Create connection').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="apple-card-message"]').text()).toContain('already connected')
    expect(wrapper.find('[data-testid="apple-card-authorization"]').exists()).toBe(false)
  })

  it('shows what arrived, the history, matches and leftovers, and the Wallet accounts with their handling', async () => {
    walletFeed.status.mockResolvedValue(done)
    const wrapper = await mountTab()
    expect(wrapper.get('[data-testid="apple-card-purchases"]').text()).toBe('612')
    expect(wrapper.get('[data-testid="apple-card-history"]').text()).toContain('Finished')
    expect(wrapper.get('[data-testid="apple-card-matched"]').text()).toBe('118')
    expect(wrapper.get('[data-testid="apple-card-leftovers"]').text()).toContain('2 SimpleFIN rows')
    expect(wrapper.get('[data-testid="wallet-account-CARD"]').text()).toContain('Feeds Apple Card')
    expect(wrapper.get('[data-testid="wallet-account-CARD"]').text()).toContain('SimpleFIN is switched off for Apple Card')
    expect(wrapper.get('[data-testid="wallet-account-CASH"]').text()).toContain('Not added to Tallied yet')
    expect(wrapper.text()).not.toContain('Bearer')

    walletFeed.setHandling.mockResolvedValue({ ...done, accounts: [done.accounts[0], { ...done.accounts[1], handling: 'new' }] })
    const select = wrapper.get('[data-testid="wallet-account-CASH"] select')
    expect((select.element as HTMLSelectElement).value).toBe('')  // shows "Choose…"
    await select.setValue('new')
    await wrapper.get('[data-testid="wallet-account-CASH"]').findAll('button').find(b => b.text() === 'Save')!.trigger('click')
    await flushPromises()
    expect(walletFeed.setHandling).toHaveBeenCalledWith('CASH', 'new', null)
  })

  it('replacing the key asks first, then shows the new value', async () => {
    walletFeed.status.mockResolvedValue(connected)
    const wrapper = await mountTab()
    await button(wrapper, 'Replace key').trigger('click')
    expect(walletFeed.replaceKey).not.toHaveBeenCalled()
    walletFeed.replaceKey.mockResolvedValue({ ...connected, authorization: 'Bearer new456' })
    await button(wrapper, 'Make a new key').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="apple-card-authorization"]').text()).toBe('Bearer new456')
  })
})
