import assert from 'node:assert/strict'
import {readFile, writeFile, readdir} from 'node:fs/promises'
import {createHash} from 'node:crypto'
import {load} from '../build/workflow/index.js'

const wasm = await readFile(new URL('../build/workflow/compute.wasm', import.meta.url))
assert.deepEqual(wasm, await readFile(new URL('../build/workflow.wasm', import.meta.url)))
assert.deepEqual(WebAssembly.Module.imports(new WebAssembly.Module(wasm)), [])
const {call: {modules: {browser: {entries: browser}}}} = await load(wasm)
const limits = {bytes: 8388608n, steps: 100000000n}
const called = new Set()
const checkpoints = new Map()
function checkpoint(name, view, facts) {
    if (!checkpoints.has(name)) checkpoints.set(name, {checkpoint: name, inspection: view, facts})
}
const json = value => JSON.stringify(value, (_,v) => typeof v === 'bigint' ? Number(v) :
    v instanceof Uint8Array ? Buffer.from(v).toString('hex') : v)

function invoke(name, ...args) {
    called.add(name)
    const result = browser[name](...args, limits)
    assert.equal(result.tag, 'Returned', JSON.stringify(result.tag === 'Returned' ? null : result,
        (_,v) => typeof v === 'bigint' ? String(v) : v))
    return result.value
}
let cuts = 0
function inspect(state) {
    const a = invoke('audit', state)
    const v = invoke('stage_view', state)
    assert.equal(a.first_failure.tag, 'None')
    for (const field of ['zero_duplicate_effects', 'quota_conservation', 'monotone_partner_versions', 'no_lost_obligations']) {
        assert.equal(a[field], true, field)
    }
    assert.equal(a.checked_cut, v.tick)
    assert.equal(a.admission_count, BigInt(v.jobs.length))
    assert.equal(a.held_terms, v.quota.held)
    assert.equal(a.active_terms, v.quota.active)
    assert.equal(v.quota.free + v.quota.held + v.quota.active, 3n)
    for (const j of v.jobs) assert.ok(j.psp_charges <= 1n)
    cuts++
    return v
}
function run(fault) {
    let state = invoke('init_world')
    let view = inspect(state)
    function apply(name, ...args) {
        state = invoke(name, state, ...args)
        view = inspect(state)
    }
    if (fault) apply(fault)
    let peak = false, prepared = false, doubt = false, stale = false, redriven = false
    let deadKey
    for (let step = 0; step < 260; step++) {
        const tick = view.tick
        const first = view.jobs[0], job = first?.job
        if (view.quota.held === 1n && view.quota.free === 2n) prepared = true
        if (view.quota.active === 3n && view.jobs.filter(j => j.status === 'Queued').length === 3 &&
            view.jobs.filter(j => j.psp_charges === 1n).length === 3) peak = true
        if (peak && fault === 'burst_six') checkpoint(fault, view, {active: view.quota.active,
            queued: view.jobs.filter(j => j.status === 'Queued').length, admissions: view.jobs.length})
        if (job?.hold.tag === 'Some' && job.hold.value.tag === 'InDoubt') {
            assert.equal(job.journal.tag, 'Started')
            assert.equal(first.provider_receipt.tag, 'Some')
            assert.equal(job.terminal_outcome.tag, 'None')
            assert.equal(view.quota.active, 1n)
            if (fault === 'crash_psp') checkpoint(fault, view, {active: view.quota.active, hold: job.hold.value.tag,
                sends: job.sends, effects: first.psp_charges})
            doubt = true
        }
        if (fault === 'deliver_stale_webhook' && job?.partner.sink.value?.version === 2n &&
            job.partner.delayed.tag === 'Some' && job.partner.ack.tag === 'None' && !stale) {
            apply('deliver_stale_webhook')
            apply('step_tick')
            assert.equal(view.jobs[0].job.partner.disposition.tag, 'Stale')
            assert.equal(view.jobs[0].job.partner.sink.value.value, 'Charged')
            assert.equal(view.jobs[0].job.partner.last_attempt.value.version, 1n)
            checkpoint(fault, view, {delayed: view.jobs[0].job.partner.last_attempt.value.version,
                sink: view.jobs[0].job.partner.sink.value.version})
            stale = true
        } else if (fault === 'poison_analytics' && first?.status === 'Completed with DLQ' && !redriven) {
            const target = job.targets[2]
            assert.equal(target.sends, 3n)
            assert.equal(job.targets[0].sends, 1n)
            assert.equal(job.targets[1].sends, 2n)
            checkpoint(fault, view, {attempts: target.attempts, warehouse_sends: job.targets[0].sends})
            deadKey = target.receiver_key
            apply('redrive_analytics', target.generation)
            apply('redrive_analytics', target.generation)
            redriven = true
        } else apply('step_tick')
        if (view.tick === tick) break
    }
    assert.equal(prepared, true)
    const {job, status} = view.jobs[0]
    if (fault === 'change_payload_on_replay') {
        assert.equal(status, 'Held')
        assert.equal(job.hold.value.tag, 'Request')
        const [, , expected, actual] = job.hold.value.values
        checkpoint(fault, view, {expected: Buffer.from(expected).toString('hex'), actual: Buffer.from(actual).toString('hex'), sends: job.sends})
        assert.equal(job.terminal_outcome.tag, 'None')
        assert.equal(job.sends, 1n)
        assert.equal(view.quota.active, 1n)
    } else {
        assert.ok(view.jobs.every(j => j.status === 'Completed'))
        assert.equal(view.quota.free, 3n)
        assert.equal(job.partner.sink.value.value, 'Shipped')
    }
    if (fault === 'crash_psp') {
        assert.ok(doubt)
        assert.equal(job.lookups, 1n)
        assert.equal(job.sends, 1n)
        assert.deepEqual(job.charge_receipt.value, view.jobs[0].provider_receipt.value)
    }
    if (fault === 'burst_six') { assert.ok(peak); assert.equal(view.jobs.length, 6) }
    if (fault === 'deliver_stale_webhook') assert.ok(stale)
    if (fault === 'poison_analytics') {
        assert.ok(redriven)
        assert.equal(job.targets[0].sends, 1n)
        assert.equal(job.targets[2].sends, 4n)
        assert.equal(job.targets[2].applies, 1n)
        assert.deepEqual(job.targets[2].receiver_key, deadKey)
        checkpoint('redrive_analytics', view, {same_key: true, analytics_sends: job.targets[2].sends, warehouse_sends: job.targets[0].sends})
    }
    console.log(fault || 'happy', 'tick', String(view.tick), status)
}
for (const fault of [null, 'crash_psp', 'poison_analytics', 'deliver_stale_webhook', 'burst_six', 'change_payload_on_replay']) run(fault)
assert.deepEqual([...called].sort(), Object.keys(browser).sort())
console.log(process.version, called.size, 'exports;', cuts, 'checked states;', wasm.length, 'bytes;',
    createHash('sha256').update(wasm).digest('hex'), '0 imports')

assert.equal(checkpoints.size, 6)
await writeFile(new URL('../build/workflow-traces.jsonl', import.meta.url), [...checkpoints.values()].map(json).join('\n') + '\n')
if (process.argv[2]) {
    const native = new Map()
    for (const scenario of await readdir(process.argv[2], {withFileTypes: true})) {
        if (!scenario.isDirectory()) continue
        const trace = await readFile(process.argv[2] + '/' + scenario.name + '/trace.jsonl', 'utf8')
        for (const line of trace.trim().split('\n')) {
            const {checkpoint, facts} = JSON.parse(line)
            native.set(checkpoint, facts)
        }
    }
    for (const [name, {facts}] of checkpoints) assert.deepEqual(JSON.parse(json(facts)), native.get(name), name)
    console.log('Matched all six native checkpoints, including both complete Runner request digests')
}
