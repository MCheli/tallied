<script setup lang="ts">
/**
 * Settings → Apple Card: the WalletFeed connection (backend services/wallet_feed.py, FEED-WALLET-*).
 * Built for the iPhone, where the owner sets WalletFeed up: one column, large tap targets, Copy buttons.
 * The Authorization value exists only in the connect / replace-key answer and is kept in memory here.
 */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { api } from '../../api/client'
import { useFormatters } from '../../composables/useFormatters'
import InfoTooltip from '../common/InfoTooltip.vue'
import type { WalletFeedAccount, WalletFeedStatus } from '../../types'

const REFRESH_MS = 10_000

const { date, number, currency } = useFormatters()

const status = ref<WalletFeedStatus | null>(null)
const authorization = ref('')
const loadError = ref('')
const message = ref('')
const isError = ref(false)
const busy = ref(false)
const copied = ref('')
const confirming = ref<'' | 'key' | 'disconnect'>('')
const secret = ref('')
const choice = ref<Record<string, string>>({})
let timer: ReturnType<typeof setInterval> | null = null

function describe(e: unknown): string {
  return e instanceof Error ? e.message : String(e)
}

function say(text: string, error = false) {
  message.value = text
  isError.value = error
}

function when(iso: string | null): string {
  if (!iso) return 'Not yet'
  const d = new Date(iso.endsWith('Z') || iso.includes('+') ? iso : `${iso}Z`)
  if (Number.isNaN(d.getTime())) return 'Not yet'
  return d.toLocaleString('en-US', { month: 'short', day: 'numeric', year: 'numeric', hour: 'numeric', minute: '2-digit' })
}

async function load(quiet = false) {
  try {
    status.value = await api.walletFeed.status()
    loadError.value = ''
  } catch (e) {
    if (!quiet || !status.value) loadError.value = 'Could not load the Apple Card connection: ' + describe(e)
  }
}

function keep(res: WalletFeedStatus) {
  if (res.authorization) authorization.value = res.authorization
  const { authorization: _hidden, ...rest } = res
  status.value = rest
}

async function run(action: () => Promise<WalletFeedStatus>, done: string) {
  busy.value = true
  say('')
  try {
    keep(await action())
    say(done)
  } catch (e) {
    say(describe(e), true)
  } finally {
    busy.value = false
    confirming.value = ''
  }
}

const createConnection = () => run(api.walletFeed.connect, 'Connection created. Copy the two values below into WalletFeed.')
const replaceKey = () => run(api.walletFeed.replaceKey, 'New Authorization value made. The old one no longer works: paste the new one into WalletFeed.')
async function disconnect() {
  await run(api.walletFeed.disconnect, 'Disconnected. Tallied no longer accepts events from WalletFeed; what it received stays.')
  authorization.value = ''
}
const saveSecret = async () => {
  await run(() => api.walletFeed.setSigningSecret(secret.value.trim() || null),
    secret.value.trim() ? 'Signing secret saved. Every event must now carry a valid signature.' : 'Signing secret removed.')
  secret.value = ''
}

async function copy(text: string, which: string) {
  copied.value = ''
  try {
    await navigator.clipboard.writeText(text)
    copied.value = which
  } catch {
    say('Copy did not work in this browser; press and hold the text to copy it.', true)
  }
}

function handlingLabel(a: WalletFeedAccount): string {
  if (a.handling === 'existing') return `Feeds ${a.local_account_name || a.local_account_id}`
  if (a.handling === 'new') return `Feeds its own account, ${a.local_account_name || a.name}`
  if (a.handling === 'ignored') return 'Ignored: not added to Tallied'
  return 'Not added to Tallied yet'
}

async function setHandling(a: WalletFeedAccount) {
  const value = choice.value[a.id]
  if (!value) return
  const [handling, local] = value.startsWith('existing:') ? ['existing', value.slice('existing:'.length)] : [value, null]
  await run(() => api.walletFeed.setHandling(a.id, handling as 'existing' | 'new' | 'ignored', local),
    handling === 'ignored' ? `${a.name} is ignored.` : `${a.name} is added; its transactions received so far are in Tallied.`)
  delete choice.value[a.id]
}

const historyText = computed(() => {
  const h = status.value?.history
  if (!h || (!h.pages && !h.done)) return 'Not started'
  if (h.done) return `Finished ${when(h.done_at)} (${h.pages} page${h.pages === 1 ? '' : 's'})`
  return `In progress: ${h.pages} page${h.pages === 1 ? '' : 's'} so far`
})

const leftovers = computed(() => {
  const list = (status.value?.accounts ?? []).map(a => a.leftovers).filter(l => l != null)
  if (!status.value?.history.done || list.length === 0) return null
  return { count: list.reduce((s, l) => s + l!.count, 0), amount: list.reduce((s, l) => s + l!.amount, 0) }
})

const waiting = computed(() => (status.value?.accounts ?? []).filter(a => a.handling === 'undecided'))

onMounted(async () => {
  await load()
  timer = setInterval(() => {
    if (status.value?.connected && document.visibilityState === 'visible') load(true)
  }, REFRESH_MS)
})
onBeforeUnmount(() => {
  if (timer) clearInterval(timer)
})

const card = 'bg-white dark:bg-gray-900 rounded-xl border border-gray-200 dark:border-gray-800 p-4 sm:p-5'
const primary = 'w-full sm:w-auto px-4 py-3 sm:py-2 text-sm font-medium bg-indigo-600 text-white rounded-lg hover:bg-indigo-700 disabled:opacity-50'
const secondary = 'px-4 py-3 sm:py-2 text-sm font-medium rounded-lg border border-gray-300 dark:border-gray-700 text-gray-800 dark:text-gray-200 hover:bg-gray-50 dark:hover:bg-gray-800 disabled:opacity-50'
const valueBox = 'block w-full px-3 py-2 font-mono text-xs break-all select-all rounded-lg bg-gray-50 dark:bg-gray-800 border border-gray-200 dark:border-gray-700 text-gray-900 dark:text-white'
</script>

<template>
  <div class="min-w-0 space-y-4 max-w-2xl" data-testid="apple-card-tab">
    <div :class="card">
      <div class="flex items-center gap-1.5 mb-1">
        <h3 class="text-sm font-semibold text-gray-900 dark:text-white">Apple Card from your iPhone</h3>
        <InfoTooltip text="WalletFeed is an iPhone app that reads Apple Card (and Apple Cash and Savings) in Wallet and sends each change to Tallied. It replaces SimpleFIN for Apple Card only, because SimpleFIN cannot keep Apple Card signed in. Tallied accepts an event only with the Authorization value made here, and saves it before answering, so WalletFeed sends it again if anything fails." />
      </div>
      <p class="text-sm text-gray-600 dark:text-gray-400">
        WalletFeed sends Apple Card purchases from the iPhone straight to Tallied, so they are not missing from spending.
        Your other banks stay on SimpleFIN.
      </p>
    </div>

    <div v-if="loadError" class="text-sm text-red-600 dark:text-red-400">{{ loadError }}</div>
    <div v-if="message" class="text-sm" :class="isError ? 'text-red-600 dark:text-red-400' : 'text-green-700 dark:text-green-400'" data-testid="apple-card-message">{{ message }}</div>

    <!-- Empty state: no connection -->
    <div v-if="status && !status.connected" :class="card" data-testid="apple-card-empty">
      <h3 class="text-sm font-semibold text-gray-900 dark:text-white mb-1">Not connected</h3>
      <p class="text-sm text-gray-600 dark:text-gray-400 mb-3">
        No WalletFeed connection yet. Creating one gives you a web address and an Authorization value to paste into WalletFeed.
        You need WalletFeed Pro on the iPhone.
      </p>
      <p v-if="status.transactions" class="text-xs text-gray-500 dark:text-gray-400 mb-3">
        {{ number(status.transactions) }} transactions from an earlier connection are still in Tallied.
      </p>
      <button v-demo-lock :class="primary" :disabled="busy" @click="createConnection">Create connection</button>
    </div>

    <template v-else-if="status">
      <!-- The two values for WalletFeed -->
      <div :class="card" data-testid="apple-card-setup">
        <h3 class="text-sm font-semibold text-gray-900 dark:text-white mb-2">In WalletFeed</h3>
        <ol class="text-sm text-gray-700 dark:text-gray-300 list-decimal pl-5 space-y-1 mb-4">
          <li>Open WalletFeed, tap <b>Destinations</b>, then <b>+</b>, then <b>Webhook</b>.</li>
          <li>Paste the <b>webhook URL</b> into the field that shows https://example.com/hook.</li>
          <li>Paste the <b>Authorization</b> value into <b>Authorization (Optional)</b>.</li>
          <li>Under <b>Transactions</b>, leave all four on (New, Changed, Removed, History).</li>
          <li>Under <b>Accounts</b>, turn <b>Balances</b> on.</li>
          <li>Tap <b>Send Test</b> (Tallied shows "Test received" below), then <b>Add</b> and <b>Send</b>.</li>
        </ol>

        <label class="block text-xs font-medium text-gray-500 dark:text-gray-400 mb-1">Webhook URL</label>
        <code :class="valueBox" data-testid="apple-card-url">{{ status.url }}</code>
        <button :class="[secondary, 'mt-2 w-full sm:w-auto']" @click="copy(status.url, 'url')">{{ copied === 'url' ? 'Copied' : 'Copy URL' }}</button>

        <label class="block text-xs font-medium text-gray-500 dark:text-gray-400 mt-4 mb-1">Authorization</label>
        <template v-if="authorization">
          <code :class="valueBox" data-testid="apple-card-authorization">{{ authorization }}</code>
          <button :class="[secondary, 'mt-2 w-full sm:w-auto']" @click="copy(authorization, 'auth')">{{ copied === 'auth' ? 'Copied' : 'Copy Authorization' }}</button>
          <p class="text-xs text-gray-500 dark:text-gray-400 mt-2">
            Shown only now: Tallied keeps no copy it could show again. You can replace it any time with <b>Replace key</b> below
            and paste the new one into WalletFeed.
          </p>
        </template>
        <p v-else class="text-sm text-gray-600 dark:text-gray-400">
          Shown only when it is made. If WalletFeed no longer has it, tap <b>Replace key</b> below and paste the new one.
        </p>
      </div>

      <!-- Live status -->
      <div :class="card" data-testid="apple-card-status">
        <div class="flex items-center gap-1.5 mb-3">
          <h3 class="text-sm font-semibold text-gray-900 dark:text-white">What Tallied has received</h3>
          <InfoTooltip text="Refreshes every 10 seconds. Test received: the last Send Test (sample data, changes nothing). Last update: the last real event of any kind. Purchases: Wallet transactions with a negative amount, all Wallet accounts. Matched to existing rows: rows SimpleFIN (or a receipt) had already added that a WalletFeed transaction took over instead of adding a second one. Left over: SimpleFIN rows inside the dates the history covers that nothing took over; they stay and are counted, so check them." />
        </div>
        <dl class="grid grid-cols-[auto_1fr] gap-x-4 gap-y-2 text-sm">
          <dt class="text-gray-500 dark:text-gray-400">Test received</dt>
          <dd class="text-gray-900 dark:text-white" data-testid="apple-card-test">{{ when(status.last_test_at) }}</dd>
          <dt class="text-gray-500 dark:text-gray-400">Last update</dt>
          <dd class="text-gray-900 dark:text-white" data-testid="apple-card-last">{{ when(status.last_event_at) }}</dd>
          <dt class="text-gray-500 dark:text-gray-400">Purchases received</dt>
          <dd class="text-gray-900 dark:text-white" data-testid="apple-card-purchases">{{ number(status.purchases) }}</dd>
          <dt class="text-gray-500 dark:text-gray-400">Dates</dt>
          <dd class="text-gray-900 dark:text-white">{{ status.oldest ? `${date(status.oldest)} to ${date(status.newest)}` : 'None yet' }}</dd>
          <dt class="text-gray-500 dark:text-gray-400">History</dt>
          <dd class="text-gray-900 dark:text-white" data-testid="apple-card-history">{{ historyText }}</dd>
          <dt class="text-gray-500 dark:text-gray-400">Matched to existing rows</dt>
          <dd class="text-gray-900 dark:text-white" data-testid="apple-card-matched">{{ number(status.matched) }}</dd>
          <dt class="text-gray-500 dark:text-gray-400">Left over</dt>
          <dd class="text-gray-900 dark:text-white" data-testid="apple-card-leftovers">
            <template v-if="leftovers">{{ leftovers.count === 0 ? 'None' : `${number(leftovers.count)} SimpleFIN rows (${currency(leftovers.amount)}) not matched; they were kept` }}</template>
            <template v-else>Shown when the history has finished</template>
          </dd>
        </dl>
      </div>

      <!-- Wallet accounts -->
      <div :class="card" data-testid="apple-card-accounts">
        <div class="flex items-center gap-1.5 mb-1">
          <h3 class="text-sm font-semibold text-gray-900 dark:text-white">Wallet accounts</h3>
          <InfoTooltip text="Every account WalletFeed has mentioned. Apple Card takes over the one card account whose name or institution contains its name, so its history continues, and SimpleFIN is switched off for that account; with no such account Tallied makes one. Apple Cash and Savings are only added when you choose so here; what WalletFeed has already sent for them is kept and added then." />
        </div>
        <p v-if="status.accounts.length === 0" class="text-sm text-gray-500 dark:text-gray-400">
          None yet. They appear after WalletFeed's first real send (Send Test uses a sample card and adds nothing).
        </p>
        <ul v-else class="divide-y divide-gray-100 dark:divide-gray-800">
          <li v-for="a in status.accounts" :key="a.id" class="py-3 first:pt-1 space-y-1" :data-testid="`wallet-account-${a.id}`">
            <div class="flex flex-wrap items-baseline justify-between gap-x-3">
              <span class="text-sm font-medium text-gray-900 dark:text-white">{{ a.name }}</span>
              <span class="text-xs text-gray-500 dark:text-gray-400">{{ number(a.transactions) }} transaction{{ a.transactions === 1 ? '' : 's' }}{{ a.removed ? ' · no longer sent' : '' }}</span>
            </div>
            <p class="text-sm" :class="a.handling === 'undecided' ? 'text-amber-700 dark:text-amber-400' : 'text-gray-600 dark:text-gray-400'">{{ handlingLabel(a) }}</p>
            <p v-if="a.simplefin_switched_off.length" class="text-xs text-gray-500 dark:text-gray-400">SimpleFIN is switched off for {{ a.simplefin_switched_off.join(', ') }}.</p>
            <p v-if="a.leftovers && a.leftovers.count" class="text-xs text-amber-700 dark:text-amber-400">
              {{ number(a.leftovers.count) }} older SimpleFIN rows between {{ date(a.leftovers.from) }} and {{ date(a.leftovers.to) }} were not matched and were kept.
            </p>
            <div v-if="a.handling === 'undecided' || a.handling === 'ignored'" class="flex flex-col sm:flex-row gap-2 pt-1">
              <select :value="choice[a.id] ?? ''" @change="choice[a.id] = ($event.target as HTMLSelectElement).value" :aria-label="`What to do with ${a.name}`"
                class="w-full sm:w-auto px-3 py-3 sm:py-2 text-sm rounded-lg border border-gray-300 dark:border-gray-700 bg-white dark:bg-gray-800 text-gray-900 dark:text-white">
                <option value="" disabled>Choose…</option>
                <option value="new">Add as a new account</option>
                <option v-for="acc in status.importable_accounts" :key="acc.id" :value="`existing:${acc.id}`">Feeds {{ acc.name }}</option>
                <option v-if="a.handling !== 'ignored'" value="ignored">Ignore</option>
              </select>
              <button v-demo-lock :class="primary" :disabled="busy || !choice[a.id]" @click="setHandling(a)">Save</button>
            </div>
            <div v-else-if="a.handling === 'existing' || a.handling === 'new'" class="pt-1">
              <button v-demo-lock class="text-xs font-medium text-gray-600 dark:text-gray-300 hover:underline" :disabled="busy"
                @click="choice[a.id] = 'ignored'; setHandling(a)">Stop adding (ignore)</button>
            </div>
          </li>
        </ul>
        <p v-if="waiting.length" class="text-xs text-gray-500 dark:text-gray-400 mt-2">
          Adding an account brings in what WalletFeed already sent. If something is missing afterwards, tap
          <b>Send History</b> in WalletFeed's destination.
        </p>
      </div>

      <!-- Optional signature -->
      <div :class="card">
        <div class="flex items-center gap-1.5 mb-1">
          <h3 class="text-sm font-semibold text-gray-900 dark:text-white">Signature check (optional)</h3>
          <InfoTooltip text="WalletFeed also signs every event with a secret that only the iPhone and Tallied know (Standard Webhooks). With the secret saved here, Tallied refuses an event whose signature does not match, or that is more than 5 minutes old. The secret is stored encrypted." />
        </div>
        <p class="text-sm text-gray-600 dark:text-gray-400 mb-2">
          {{ status.signing_secret_set ? 'On: every event must carry a valid signature.' : 'Off. In WalletFeed, tap Share Signing Secret, Copy, and paste it here.' }}
        </p>
        <div class="flex flex-col sm:flex-row gap-2">
          <input v-model="secret" type="password" autocomplete="off" autocapitalize="off" spellcheck="false" placeholder="whsec_…"
            class="flex-1 min-w-0 px-3 py-3 sm:py-2 text-sm rounded-lg border border-gray-300 dark:border-gray-700 bg-white dark:bg-gray-800 text-gray-900 dark:text-white" />
          <button v-demo-lock :class="primary" :disabled="busy || !secret.trim()" @click="saveSecret">Save secret</button>
          <button v-if="status.signing_secret_set" v-demo-lock :class="secondary" :disabled="busy" @click="secret = ''; saveSecret()">Remove</button>
        </div>
      </div>

      <!-- Replace key / disconnect -->
      <div :class="card" data-testid="apple-card-actions">
        <h3 class="text-sm font-semibold text-gray-900 dark:text-white mb-2">Key and connection</h3>
        <div v-if="confirming === 'key'" class="space-y-2">
          <p class="text-sm text-gray-700 dark:text-gray-300">The current Authorization value stops working at once, until you paste the new one into WalletFeed.</p>
          <div class="flex flex-col sm:flex-row gap-2">
            <button v-demo-lock :class="primary" :disabled="busy" @click="replaceKey">Make a new key</button>
            <button :class="secondary" @click="confirming = ''">Cancel</button>
          </div>
        </div>
        <div v-else-if="confirming === 'disconnect'" class="space-y-2">
          <p class="text-sm text-gray-700 dark:text-gray-300">Tallied will refuse WalletFeed's events. What it received stays; SimpleFIN stays off for Apple Card until you switch it on in the SimpleFIN tab.</p>
          <div class="flex flex-col sm:flex-row gap-2">
            <button v-demo-lock class="px-4 py-3 sm:py-2 text-sm font-medium bg-red-600 text-white rounded-lg hover:bg-red-700 disabled:opacity-50" :disabled="busy" @click="disconnect">Disconnect</button>
            <button :class="secondary" @click="confirming = ''">Cancel</button>
          </div>
        </div>
        <div v-else class="flex flex-col sm:flex-row gap-2">
          <button v-demo-lock :class="secondary" :disabled="busy" @click="confirming = 'key'">Replace key</button>
          <button v-demo-lock class="px-4 py-3 sm:py-2 text-sm font-medium rounded-lg text-red-600 dark:text-red-400 border border-red-200 dark:border-red-900 hover:bg-red-50 dark:hover:bg-red-950/30 disabled:opacity-50" :disabled="busy" @click="confirming = 'disconnect'">Disconnect</button>
        </div>
      </div>
    </template>
  </div>
</template>
