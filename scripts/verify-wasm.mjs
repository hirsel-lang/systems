import assert from 'node:assert/strict'
import {readFile} from 'node:fs/promises'
import {webcrypto} from 'node:crypto'
import {load} from '../build/ledger/index.js'

const bytes = await readFile(new URL('../build/ledger/compute.wasm', import.meta.url))
assert.deepEqual(WebAssembly.Module.imports(await WebAssembly.compile(bytes)), [])
const {call} = await load(bytes, {crypto: webcrypto})
const budget = {bytes: 4194304n, steps: 10000000n}
function run(name, ...args) {
    const outcome = call.modules.browser.entries[name](...args, budget)
    assert.equal(outcome.tag, 'Returned', JSON.stringify(outcome, (_, v) =>
        typeof v === 'bigint' ? String(v) : v))
    return outcome.value
}

const orders = new Set()
let state = run('init_world', 0)
const overview = () => run('overview', state)
const merchant = i => run('merchant', state, i)
const merchants = () => Array.from({length: overview().merchants}, (_, i) => merchant(i))
const lastEvent = () => run('packet_at', state, overview().packets - 1).event.tag
const lastReply = () => run('last_reply', state)
assert.deepEqual(overview(), {tick: 0n, host_a: true, host_b: true, host_c: true, merchants: 6, packets: 0})
function audit() {
    assert.equal(run('conservation', state), true)
    const wallets = merchants()
    let spendable = 0n, held = 0n, outgoing = 0n, incoming = 0n
    for (const m of wallets) {
        for (const amount of [m.cash, m.clearing, m.reserve]) {
            assert.ok(amount >= 0n)
            spendable += amount
        }
        if (!orders.size) assert.equal(m.cash + m.clearing + m.reserve, 15000n)
    }
    for (const id of orders) {
        for (let i = 0; i < 3; i++) {
            const leg = run('leg_at', state, id, i)
            const debit = leg.terms.side.tag === 'Debit'
            const phase = leg.participant_state?.value?.tag
            if (phase === 'Prepared' && debit) held += leg.terms.amount
            if (phase === 'Committed') {
                if (debit) outgoing += leg.terms.amount
                else incoming += leg.terms.amount
            }
            assert.equal(leg.journal_posts, phase === 'Committed' ? 1n : 0n)
        }
    }
    const in_flight = held + outgoing - incoming
    assert.equal(spendable + in_flight, 90000n)
    assert.deepEqual(run('money_totals', state), {spendable, held, outgoing, incoming, in_flight})
}
function act(name, ...args) {
    state = run(name, state, ...args)
    audit()
}
audit()
act('submit_transfer', 40n, 0, 0, 1, 75n)
act('drop_reply_and_retry', 41n, 0, 0, 2, 250n)
const {cash, clearing, reserve, posted} = merchant(0)
assert.deepEqual([cash, clearing, reserve, posted], [9675n, 5075n, 250n, 2n])
const events = Array.from({length: overview().packets}, (_, i) => run('packet_at', state, i).event.tag)
assert.ok(events.includes('ReplyLost'))
assert.equal(events.at(-1), 'Replayed')
const original = lastReply()
assert.deepEqual(original.value.outcome, {tag: 'Posted', value: 1n})
act('move_shard', 0, 1)
act('move_shard', 0, 0)
act('send_stale_write', 0, 0, 1n, 50n)
assert.equal(lastEvent(), 'Fenced')
assert.equal(merchant(0).posted, 2n)
act('kill_host', 0)
assert.equal(overview().host_a, false)
assert.ok(merchants().every(m => m.host !== 0))
assert.equal(merchant(0).epoch, 4n)
act('spill_cold_tier', 0)
assert.equal(merchant(0).nvme, 1n)
act('spill_cold_tier', 0)
assert.equal(merchant(0).remote, 1n)
act('submit_transfer', 41n, 0, 0, 2, 250n)
assert.deepEqual(lastReply(), original)
assert.equal(lastEvent(), 'Replayed')
act('burst_transfers', 18)
assert.equal(merchants().reduce((sum, m) => sum + m.posted, 0n), 20n)
assert.ok(merchants().every(m => m.pending === 3n && m.active))
act('step_tick')
assert.ok(merchants().every(m => m.memory === 1n && m.pending === 0n))
act('step_tick')
act('step_tick')
assert.ok(merchants().every(m => !m.active))
function fresh(gross, expires) {
    orders.clear()
    state = run('init_world', 0)
    audit()
    orders.add(41n)
    act('submit_split', 41n, 0, 2, 5, gross, 30n, expires)
}
const status = () => run('order_status', state, 41n)
const leg = i => run('leg_at', state, 41n, i)
const balances = () => [merchant(0).cash, merchant(2).clearing, merchant(5).reserve]
function until(condition) {
    for (let i = 0; i < 40 && !condition(); i++) act('step_tick')
    assert.ok(condition(), 'order did not reach the expected cut')
}
const native = process.argv[2] ? JSON.parse(await readFile(process.argv[2], 'utf8')) : null
function wire(value) {
    if (value instanceof Uint8Array) return Buffer.from(value).toString('base64')
    if (typeof value === 'bigint') return String(value)
    if (value?.tag === 'None') return null
    if (value?.tag === 'Some') return wire(value.value)
    if (value?.tag) return 'value' in value ? {[value.tag]:wire(value.value)} : value.tag
    if (value && typeof value === 'object')
        return Object.fromEntries(Object.entries(value).map(([key, v]) => [key,wire(v)]))
    return value
}
function compareNative(name) {
    if (!native) return
    const cut = native[name]
    const state = status()
    assert.deepEqual(wire(state.decision), cut.decision)
    assert.deepEqual(balances().map(Number), cut.balances)
    let postings = 0n
    for (let i = 0; i < 3; i++) {
        const view = leg(i)
        const terms = wire(view.terms)
        // Both protocols bind the exact original deadline. Native time is Unix ms,
        // while the browser fixture uses explicit ticks.
        assert.equal(view.terms.expires_at, state.expires_at)
        assert.equal(cut.plan.legs[i].expires_at, cut.plan.expires_at)
        terms.expires_at = cut.plan.expires_at
        assert.deepEqual(terms, cut.plan.legs[i])
        for (const [j, proof] of [view.reserve_receipt, view.terminal_receipt].entries()) {
            const receipt = wire(proof)
            assert.equal(receipt.terms.expires_at, String(state.expires_at))
            receipt.terms.expires_at = cut.plan.expires_at
            assert.deepEqual(receipt, cut.receipts[i][j])
        }
        postings += view.journal_posts
    }
    assert.equal(postings, BigInt(cut.journal_posts))
}
fresh(1000n, 50n)
until(() => merchant(0).cash === 9000n)
assert.deepEqual(balances(), [9000n, 5000n, 0n])
assert.ok([0, 1, 2].every(i => leg(i).participant_state.value.tag === 'Prepared'))
act('submit_transfer', 42n, 0, 0, 2, 9001n)
assert.deepEqual(lastReply().value.outcome, {tag:'Declined', value:{tag:'InsufficientFunds'}})
until(() => status().decision.tag === 'CommitDecided')
const old = status()
act('kill_host', old.host)
assert.notEqual(status().host, old.host)
assert.equal(status().epoch, old.epoch + 1n)
act('drop_next_phase_reply', 41n, 1, {tag:'Commit'})
until(() => merchant(2).clearing === 5970n)
assert.equal(leg(1).acknowledged.terminal_receipt.tag, 'None')
assert.equal(run('money_totals', state).in_flight, 30n)
until(() => status().complete)
assert.deepEqual(balances(), [9000n, 5970n, 30n])
const settled = status()
act('submit_split', 41n, 0, 2, 5, 1000n, 30n, 50n)
assert.deepEqual(status(), settled)
compareNative('settle')
fresh(10001n, 50n)
until(() => status().complete)
assert.deepEqual(status().decision, {tag:'AbortDecided', value:{tag:'Refused'}})
assert.deepEqual(balances(), [10000n, 5000n, 0n])
compareNative('refusal')
fresh(1000n, 6n)
until(() => merchant(0).cash === 9000n)
until(() => status().complete)
assert.deepEqual(status().decision, {tag:'AbortDecided', value:{tag:'Deadline'}})
assert.deepEqual(balances(), [10000n, 5000n, 0n])
compareNative('deadline')
console.log('19 Wasm entries, 20 local postings, split failover, lost credit reply, refusal and deadline refund passed.')
