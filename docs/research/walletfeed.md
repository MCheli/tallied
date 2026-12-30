# WalletFeed (Apple Card from the iPhone)

Researched 2026-12-30 from WalletFeed's own pages: the webhook contract
(https://walletfeed.app/docs/webhooks/, format version 2, WalletFeed 1.2, updated 2026-11-16) and the setup guide
(https://walletfeed.app/guides/apple-card-to-webhook/). Built in `backend/app/services/wallet_feed.py`,
`backend/app/api/wallet_feed.py` and Settings → Apple Card. Ledger: FEED-WALLET-001..005.

## Why

SimpleFIN keeps an Apple Card signed in for about three days and then only sees closed statements, so most Apple
Card purchases were missing from spending. WalletFeed is an iPhone app (WalletFeed Pro, iOS 26, US only) that reads
Apple Card, Apple Cash and Savings through Apple's FinanceKit and POSTs each change to a URL. It replaces the Apple
Card part of SimpleFIN only; every other bank stays on SimpleFIN.

## What WalletFeed sends (and how Tallied treats it)

- One event per POST, JSON, `User-Agent: WalletFeed-Webhooks/2`, headers `webhook-id`, `webhook-timestamp`,
  `webhook-signature` (Standard Webhooks), `WalletFeed-Event`, and `Authorization` exactly as typed in WalletFeed.
- Body: `id` (`evt_` + 32 hex), `type`, `version` (2), `timestamp` (UTC, ms), `livemode` (false for Send Test and
  sample data), `data`. Tallied answers 400 to a body without version 2.
- Events: `transaction.created/updated/deleted/backfilled` (switches on by default), `balance.updated`,
  `account.updated/added/removed` (off by default). History (`backfilled`, `source: history`) comes newest first in
  pages of at most 100, last page `has_more: false` (may be empty); more than 25 changes in one send come as
  `source: catch_up` pages. History has no deletions.
- Amounts are signed (money out and owed balances negative), which is Tallied's convention; `type` is FinanceKit's
  TransactionType (adjustment, atm, billPayment, check, deposit, directDebit, directDeposit, dividend, fee, interest,
  loan, pointOfSale, refund, standingOrder, transfer, unknown, withdrawal; checked against Apple's documentation).
  A positive card transaction that is not refund/adjustment/fee/interest is a card payment.
- `status` pending/posted; the id stays the same when a charge posts. A declined charge comes as `deleted` with
  `reason: rejected`; a posted charge Wallet reissues comes as `deleted` (`removed`) plus `created` under a new id.
- `balance.updated`: `booked` and `available` each with `as_of`; apply only if not older than what is stored;
  null keeps the stored value. Tallied uses `booked` (the posted balance; an Apple Card balance owed is negative).
- Delivery: 2xx accepted; 429 and 5xx retried 3 times (about 1, 2, 4 s), history honours `Retry-After`; any other
  code or no answer in 30 s is kept and resent on the next send; the first refused event stops later events of its
  kind. **410 switches the destination off** (Tallied never answers 410). Send order across types is not reliable.

## What the contract adds to the original design

- **Signature.** Every request is signed (HMAC-SHA256 over `id.timestamp.body` with the `whsec_` secret from
  WalletFeed's Share Signing Secret, 5-minute tolerance), and the docs tell servers to check it. The bearer token
  alone authenticates; the signature check is optional in Settings (the secret is stored encrypted) because it
  needs one more copy-paste on the phone.
- **Account events are off by default**, so Tallied learns Wallet accounts from transactions and balances too and
  needs none of the Accounts switches except Balances.
- **Send Test uses a sample account** (`00000000-…-0001`, "Sample Card") with `livemode: false`; it never creates
  anything.

## Not verified

- No real iPhone or Wallet: everything was tested with events built from the documented examples
  (`backend/tests/walletfeed_samples.py`). Which FinanceKit `type` Apple uses for a card payment is not documented;
  Tallied treats every positive non-refund card transaction as a payment.
- How long WalletFeed's background sends really keep up when the app is not opened (the docs say iOS starts it
  about an hour after a change); the 14-day silence warning covers it stopping.
