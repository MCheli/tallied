import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { vDemoLock } from '../src/directives/demoLock'
import type { AccountWithBalance } from '../src/types'

const card = (over: Partial<AccountWithBalance> = {}): AccountWithBalance => ({
  id: 'simplefin-VISA', name: 'Rewards Visa', institution: 'Springfield Savings', account_type: 'credit_card',
  display_group: 'Credit Cards', include_in_nw: true, is_active: true, notes: null, source: 'simplefin',
  created_at: null, updated_at: null, current_balance: -120.55, balance_date: '2026-11-01', credit_balance_mark: null, ...over,
})

const api = vi.hoisted(() => ({ getAccounts: vi.fn(), markCardCredit: vi.fn(), clearCardCredit: vi.fn() }))
vi.mock('../src/api/client', () => ({ api }))

async function mountTab() {
  const { default: AccountsTab } = await import('../src/components/settings/AccountsTab.vue')
  const pinia = createPinia()
  setActivePinia(pinia)
  const wrapper = mount(AccountsTab, { global: { plugins: [pinia], directives: { 'demo-lock': vDemoLock } } })
  await flushPromises()
  return wrapper
}

describe('Settings → Accounts: a card credit sent as owed (ACCT-CREDIT-001)', () => {
  beforeEach(() => Object.values(api).forEach(f => f.mockReset()))

  it('offers the mark only on a card shown as owed, and shows the marked credit with an undo', async () => {
    api.getAccounts.mockResolvedValueOnce([card(), card({ id: 'chk', name: 'Checking', account_type: 'cash', current_balance: -5 })])
    api.markCardCredit.mockResolvedValue({})
    api.getAccounts.mockResolvedValueOnce([card({ current_balance: 120.55, credit_balance_mark: 120.55 })])
    const wrapper = await mountTab()
    const marks = wrapper.findAll('[data-testid="mark-credit"]')
    expect(marks).toHaveLength(1)                      // the checking account never gets the control
    await marks[0].trigger('click')
    await flushPromises()
    expect(api.markCardCredit).toHaveBeenCalledWith('simplefin-VISA')
    expect(wrapper.find('[data-testid="credit-mark"]').text()).toContain('credit, as marked')
  })

  it('says so when marking fails instead of showing it as marked', async () => {
    api.getAccounts.mockResolvedValue([card()])
    api.markCardCredit.mockRejectedValue(new Error('The card\'s latest balance is not shown as owed'))
    const wrapper = await mountTab()
    await wrapper.find('[data-testid="mark-credit"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[role="alert"]').text()).toContain('Could not mark the balance as a credit')
    expect(wrapper.find('[data-testid="credit-mark"]').exists()).toBe(false)
  })
})
