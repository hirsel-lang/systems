# Double-entry payment ledger

One merchant opens with 10,000 minor units in cash, 5,000 in clearing, and zero in reserve. A transfer debits one account and credits another in a single transaction. A request ID belongs to one merchant. Retrying the same payload returns the first receipt, including an overdraft refusal. Reusing the ID with a different payload returns `ConflictingPayload`.

The native Place and the browser simulation both call [the ledger decision function](packages/payment-ledger-core/ledger.hirsel). Use the Hirsel toolchain revision in [HIRSEL-PIN](HIRSEL-PIN).

## Run the native Place

On Linux or Apple Silicon macOS, run these commands from the checkout with the pinned toolchain on your path.

```sh
mkdir -p build ledger-data
hirsel build packages/payment-ledger-place -o build/payment-ledger
(cd ledger-data && exec ../build/payment-ledger)
```

The server listens on `127.0.0.1:17700`. The process working directory holds its Store. Stop it with Ctrl-C and run the last command again to reopen the ledger. The Runner wire endpoint uses an application binding that accepts a 16-byte credential. It accepts payment instructions from local clients that can reach it.

The `main.transfer` entry accepts `{request_id, debit, credit, amount}`. Accounts are numbered 0 (cash), 1 (clearing), and 2 (reserve). The first posting has journal ordinal zero. The `main.statement` subscription returns the book balances and posting count as its query value. Its `journal` slot publishes up to eight recent receipts from the journal SeqTable in ascending posting order. The SeqTable retains the complete journal. Generate a client for the built executable with `hirsel sdk ts build/payment-ledger --output build/place-client --set place.n_place=16777216`.

[Place and schema](packages/payment-ledger-place/place.hirsel) · [Server configuration](packages/payment-ledger-place/server.hirsel)

## Build the browser bundle

```sh
scripts/build-wasm
node scripts/verify-wasm.mjs
```

The script runs both `hirsel build` and `hirsel sdk ts` with target `wasm32-unknown-unknown`. It compares their Wasm bytes. Publish the contents of `build/ledger/` together. In a browser module next to the generated files:

```js
import {load} from './index.js'

const {call: {browser}} = await load(await fetch('./compute.wasm'))
const budget = {bytes: 4194304n, steps: 10000000n}
const returned = outcome => {
    if (outcome.tag !== 'Returned') throw new Error(outcome.tag)
    return outcome.value
}
let state = returned(browser.init_world(0, budget))
state = returned(browser.drop_reply_and_retry(state, 41n, 0, 0, 2, 250n, budget))
const merchant = returned(browser.merchant(state, 0, budget))
// merchant.cash === 9750n, merchant.reserve === 250n, merchant.posted === 1n
```

Six merchant Places share three simulated hosts. Each action returns new state bytes. Use `overview`, `merchant`, `last_reply`, and `packet_at` to draw the state. Packet endpoints 0–2 identify hosts and 3 identifies the client. A tick flushes each pending batch into a memory segment. Two spill actions move its receipts through local NVMe to remote storage. An idle merchant packs after three ticks. Moving a Place changes its epoch, including when it returns to an earlier host.

The browser models placement, batching, failover and tier movement in memory. The native executable runs one disk-backed merchant Place. All balances, amounts, request IDs and journal ordinals cross the JavaScript boundary as `bigint`.

## Run the laws

```sh
hirsel test packages/payment-ledger-core
hirsel test packages/payment-ledger-place
```

The Place law subscribes over a loopback socket, submits a transfer and an overdraft, cancels the running Place, then reopens the same Store and retries the acknowledged payment.
