# Double-entry payment ledger

One merchant opens with 10,000 minor units in cash, 5,000 in clearing, and zero in reserve. A transfer debits one account and credits another in a single transaction. A request ID belongs to one merchant. Retrying the same payload returns the first receipt, including an overdraft refusal. Reusing the ID with a different payload returns `ConflictingPayload`.

The native Place and the browser simulation both call [the ledger decision function](packages/payment-ledger-core/ledger.hirsel).

## Run the native Place

On Linux or Apple Silicon macOS, run these commands from the checkout with the Hirsel toolchain on your path.

```sh
mkdir -p build ledger-data
hirsel build packages/payment-ledger-place -o build/payment-ledger
(cd ledger-data && exec ../build/payment-ledger)
```

The server listens on a free loopback port and prints it as `listening 127.0.0.1:PORT`. The process working directory holds its Store. Stop it with Ctrl-C and run the last command again to reopen the ledger. The Runner wire endpoint uses an application binding that accepts a 16-byte credential presented as a Bearer token of 32 hex digits. It accepts payment instructions from local clients that can reach it.

The `main.transfer` entry accepts `{request_id, debit, credit, amount}`. Accounts are numbered 0 (cash), 1 (clearing), and 2 (reserve). The first posting has journal ordinal zero. The `main.statement` subscription returns the book balances and posting count as its query value. Its `journal` slot publishes up to eight recent receipts from the journal SeqTable in ascending posting order. The SeqTable retains the complete journal. Generate a client for the built executable with `hirsel sdk ts build/payment-ledger --output build/place-client --set place.n_place=16777216`.

[Place and schema](packages/payment-ledger-place/place.hirsel) · [Server configuration](packages/payment-ledger-place/server.hirsel)

## Run a marketplace split

The [systems harness](packages/systems-harness) drives the marketplace and the
workflow fixture as real processes. For each scenario it provisions a separate
directory for each of six merchant Stores, the checkout and the follower
reconciliation Store. Each merchant has a distinct JWT audience. The harness
terminates TLS for the checkout's outbound routes and forwards to the merchant
writers. Every process listens on the port the system gives it and reports it as
`listening 127.0.0.1:PORT`. The harness passes the ports on, so scenarios can run
side by side. The harness reads `build/harness/root` (the absolute
path of `build/harness`), runs the executables in `build/harness/bin` through the
`hirsel` profile in `build/harness/exec.hdata`, and writes each run under
`build/harness/runs`. Only the owner can open a run directory or read the keys
and tokens in it, which the harness checks through the `find` profile.
[The laws workflow](.github/workflows/laws.yml) shows the setup.

```sh
hirsel test packages/systems-harness --grant Dir --grant "Exec=build/harness/exec.hdata hirsel,find" \
  --grant Clock --grant Random --grant Tasks --grant Net --grant Stderr
```

In a provisioned checkout directory, submit the split with an absolute Unix
millisecond deadline. The buyer credential in the checkout directory survives
restarts. `PORT` is the one the checkout printed.

```sh
payment-ledger buyer PORT submit 41 1000 30 4102444800000
payment-ledger buyer PORT status 41
```

M0 reserves 1,000 cash. M2 reserves headroom for 970 in clearing and M5 for 30
in reserve. The checkout records its decision before sending a commit, and
acknowledges the debit before releasing either credit commit. A committed credit
whose reply was lost can be recovered from the participant's authenticated
`/lookup` endpoint. Merchant `/transfer` and `/balance` use a buyer credential
scoped to the merchant. An authenticated `GET /postings` returns the merchant
Store version and its cross-leg journal rows, including sequence keys and complete
phase receipts. The checkout accepts the provisioned 16-byte buyer credential, presented on the wire as a Bearer token of 32 hex digits.
The original single-writer command and statement remain available when the server starts without a role.

After the writers stop, `payment-ledger audit` in the market directory compares
the six follower positions and rows against direct merchant cuts and the separate
cross-leg posting journals. The result is the number of committed leg postings.
The `market_settle`, `market_refusal` and `market_deadline` laws run it on fresh
Stores after the settle, refusal and deadline fault fixtures.

## Build the browser bundle

```sh
mkdir -p build
hirsel build packages/payment-ledger-core --target wasm32 --frozen -o build/ledger.wasm
hirsel sdk ts packages/payment-ledger-core --target wasm32 --frozen -o build/ledger
node scripts/verify-wasm.mjs
```

Both `hirsel build` and `hirsel sdk ts` emit the `compute_exports` declared in `packages/payment-ledger-core/hirsel.hdata`. Publish the contents of `build/ledger/` together. In a browser module next to the generated files:

```js
import {load} from './index.js'

const {call: {modules: {browser: {entries: browser}}}} = await load(await fetch('./compute.wasm'))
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

Build and verify the workflow engine browser bundle the same way in `build/workflow/`:

```sh
hirsel build packages/workflow-engine-core --target wasm32 --frozen -o build/workflow.wasm
hirsel sdk ts packages/workflow-engine-core --target wasm32 --frozen -o build/workflow
node scripts/verify-workflow.mjs
```

The browser runs the production Fleet move kernel against a deterministic head register. The roster, heartbeat health calculation and route advertisements come from `fleet_kernel@1`. Batching, transport, host loss and storage tiers are simulated. All balances, amounts, request IDs and journal ordinals cross the JavaScript boundary as `bigint`.

## Run the laws

```sh
hirsel test packages/payment-ledger-core
hirsel test packages/payment-ledger-place
```

Use `submit_split` and `step_tick` to advance one participant write or checkout acknowledgement per order. `drop_next_phase_reply` drops the selected reply after the merchant applies it. Read `order_status`, `leg_at` and `money_totals` for the durable cuts. Spendable value plus held debits plus committed outgoing debits minus committed incoming credits stays at 90,000.

The Place law subscribes over a loopback socket, submits a transfer and an overdraft, cancels the running Place, then reopens the same Store and retries the acknowledged payment.
