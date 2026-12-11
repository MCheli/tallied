import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { vDemoLock } from '../src/directives/demoLock'
import type { ForwardingEmail } from '../src/types'

const pending: ForwardingEmail = {
  id: 7, email: 'claudius@example.test', is_active: true, status: 'pending', verified_at: null,
  verification_expires_at: '2026-12-18T12:00:00', created_at: '2026-12-11T12:00:00',
}
const verified: ForwardingEmail = {
  id: 3, email: 'banks@example.test', is_active: true, status: 'verified', verified_at: '2026-12-01T09:00:00',
  verification_expires_at: null, created_at: '2026-11-30T09:00:00',
}

const email = vi.hoisted(() => ({
  forwardingAddresses: vi.fn(),
  addForwardingAddress: vi.fn(),
  newVerificationCode: vi.fn(),
  removeForwardingAddress: vi.fn(),
  receipts: vi.fn(),
}))
vi.mock('../src/api/client', () => ({ api: { email } }))

async function mountTab() {
  const { default: EmailTab } = await import('../src/components/settings/EmailTab.vue')
  const pinia = createPinia()
  setActivePinia(pinia)
  const wrapper = mount(EmailTab, { global: { plugins: [pinia], directives: { 'demo-lock': vDemoLock } } })
  await flushPromises()
  return wrapper
}

describe('Settings → Email Receipts forwarding verification (FEED-003)', () => {
  beforeEach(() => {
    Object.values(email).forEach(f => f.mockReset())
    email.receipts.mockResolvedValue([])
  })

  it('shows each address with its status, and the one-time code right after registering', async () => {
    email.forwardingAddresses.mockResolvedValueOnce([verified])
    const wrapper = await mountTab()
    expect(wrapper.text()).toContain('Verified')
    expect(wrapper.find('[data-testid="verification-code"]').exists()).toBe(false)

    email.addForwardingAddress.mockResolvedValue({ ...pending, verification_code: 'TALLIED-ABCD-EF23' })
    email.forwardingAddresses.mockResolvedValue([verified, pending])
    await wrapper.get('input[type="email"]').setValue('claudius@example.test')
    await wrapper.findAll('button').find(b => b.text() === 'Add')!.trigger('click')
    await flushPromises()

    expect(email.addForwardingAddress).toHaveBeenCalledWith('claudius@example.test')
    expect(wrapper.get('[data-testid="verification-code"]').text()).toBe('TALLIED-ABCD-EF23')
    expect(wrapper.text()).toContain('Pending')
    expect(wrapper.text()).toContain('from claudius@example.test')
  })

  it('after a reload a pending address offers a new code instead of the hidden one', async () => {
    email.forwardingAddresses.mockResolvedValue([pending])
    const wrapper = await mountTab()
    expect(wrapper.find('[data-testid="verification-code"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('shown only when issued')

    email.newVerificationCode.mockResolvedValue({ ...pending, verification_code: 'TALLIED-WXYZ-2345' })
    await wrapper.findAll('button').find(b => b.text() === 'Get a new code')!.trigger('click')
    await flushPromises()
    expect(email.newVerificationCode).toHaveBeenCalledWith(7)
    expect(wrapper.get('[data-testid="verification-code"]').text()).toBe('TALLIED-WXYZ-2345')
  })
})
