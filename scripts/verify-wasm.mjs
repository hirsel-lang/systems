import assert from 'node:assert/strict'
import {readFile} from 'node:fs/promises'
import {webcrypto} from 'node:crypto'
import {load} from '../build/ledger/index.js'

const bytes = await readFile(new URL('../build/ledger/compute.wasm', import.meta.url))
assert.deepEqual(WebAssembly.Module.imports(await WebAssembly.compile(bytes)), [])
const {call} = await load(bytes, {crypto: webcrypto})
const budget = {bytes: 4194304n, steps: 10000000n}
function run(name, ...args) {
    const outcome = call.browser[name](...args, budget)
    assert.equal(outcome.tag, 'Returned', JSON.stringify(outcome, (_, v) =>
        typeof v === 'bigint' ? String(v) : v))
    return outcome.value
}

let state = run('init_world', 0)
const overview = () => run('overview', state)
const merchant = i => run('merchant', state, i)
const merchants = () => Array.from({length: overview().merchants}, (_, i) => merchant(i))
const lastEvent = () => run('packet_at', state, overview().packets - 1).event.tag
const lastReply = () => run('last_reply', state)
assert.deepEqual(overview(), {tick: 0n, host_a: true, host_b: true, host_c: true, merchants: 6, packets: 0})
const act = (name, ...args) => {
    state = run(name, state, ...args)
    assert.equal(run('conservation', state), true)
    for (const m of merchants()) assert.equal(m.cash + m.clearing + m.reserve, 15000n)
}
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
console.log('14 Wasm entries passed. 20 postings, 6 merchants, 90,000 minor units.')
