#!/usr/bin/env python3
"""Exercise real Runner and Store cuts behind the loopback TLS front."""
from pathlib import Path
import base64
import http.client
import json
import os
import subprocess
import tempfile
import threading
import time

from marketplace import Market


class Cuts:
    def __init__(self, scenario):
        self.scenario = scenario
        self.ready = threading.Event()
        self.release = threading.Event()
        self.debit_committed = threading.Event()
        self.allow_credit = threading.Event()
        self.credited = threading.Event()
        self.allow_fee = threading.Event()
        self.credit_lost = False
        self.calls = []
        self.lock = threading.Lock()

    def __call__(self, when, port, path, body):
        command = json.loads(body)['operation']['Participant']
        shard = port - 17701
        phase = command['phase']
        with self.lock:
            self.calls.append((when, path, shard, phase))
        if self.scenario == 'settle':
            if when == 'before' and path == '/receive' and shard == 0 and phase == 'Commit' and not self.release.is_set():
                self.ready.set()
                self.release.wait(10)
                return False
            if when == 'before' and shard == 2 and phase == 'Commit':
                self.debit_committed.set()
                self.allow_credit.wait(10)
            if when == 'before' and shard == 5 and phase == 'Commit':
                self.allow_fee.wait(10)
            if when == 'after' and path == '/receive' and shard == 2 and phase == 'Commit':
                with self.lock:
                    if not self.credit_lost:
                        self.credit_lost = True
                        self.credited.set()
                        return False
        elif path == '/receive' and phase == 'Reserve' and shard == 0:
            if (self.scenario, when) in [('refusal', 'before'), ('deadline', 'after')]:
                self.ready.set()
                self.release.wait(10)
        return True

    def clear(self):
        self.release.set()
        self.allow_credit.set()
        self.allow_fee.set()


def wait_for(probe, timeout=10):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = probe()
        if value:
            return value
        time.sleep(.015)
    raise AssertionError('missing durable cut')


def accounts(m):
    return [[m.merchant(i, '/balance', {'account':a}) for a in range(3)] for i in range(6)]


def participant_proof(m, terms, phase):
    shard = int(base64.b64decode(terms['participant'])[1:])
    credential = (m.root / 'checkout' / f'token-M{shard}').read_text()
    wire = {'operation':{'Participant':{'terms':terms, 'phase':phase}}}
    proof = m.merchant(shard, '/lookup', wire, credential)
    return None if proof == 'NoProof' else proof['Phase']


def observed(m, plan, expected):
    wallets = accounts(m)
    spendable = sum(int(row['available']) for wallet in wallets for row in wallet)
    flight = sum(int(row['pending_debits']) for wallet in wallets for row in wallet)
    for leg in plan['legs']:
        receipt = participant_proof(m, leg, 'Commit')
        if receipt:
            assert receipt['terms'] == leg and receipt['outcome'] == 'Posted'
            flight += int(leg['amount']) * (1 if leg['side'] == 'Debit' else -1)
    assert flight == expected and spendable + flight == 90000, (spendable,flight)
    return [int(wallets[i][a]['available']) for i, a in [(0,0),(2,1),(5,2)]]


def journal_cut(m, plan, committed):
    versions = []
    for shard in range(6):
        connection = http.client.HTTPConnection('127.0.0.1', 17701 + shard, timeout=5)
        try:
            connection.request('GET', '/postings', headers={'Authorization': 'Bearer ' + m.buyers[shard]})
            reply = connection.getresponse()
            assert reply.status == 200, (shard, reply.status)
            snapshot = json.loads(reply.read())
        finally:
            connection.close()
        group, = snapshot['groups']
        assert group['kind'] == 'complete' and snapshot['outcomes'] == []
        rows = group['rows']
        if shard in committed:
            term = next(t for t in plan['legs'] if base64.b64decode(t['participant']) == f'M{shard}'.encode())
            assert rows == [{'slot':'leg_postings', 'table':'leg_postings', 'key':'0', 'present':True,
                             'value':{'terms':term, 'phase':'Commit', 'outcome':'Posted'}}]
        else:
            assert rows == []
        versions.append(int(snapshot['version']))
    return versions


def run(root, binary, scenario):
    cuts = Cuts(scenario)
    m = Market(root, binary, cuts)
    try:
        m.start()
        # Each run gets its own Stores. M0 can afford the success fixture only.
        gross = 10001 if scenario == 'refusal' else 1000
        expiry = int(time.time()*1000) + (2300 if scenario == 'deadline' else 60000)
        if scenario == 'settle':
            with tempfile.TemporaryDirectory(dir=root) as other:
                (Path(other) / 'buyer.key').write_bytes(os.urandom(16))
                attempt = subprocess.run([*m.launch, 'buyer', 'submit', '99', '1000', '30', str(expiry)],
                                         cwd=other, env=m.env, capture_output=True, timeout=10)
                assert attempt.returncode != 0, 'unprovisioned buyer admitted'
        versions = {}
        plan = m.buyer('submit', 41, gross, 30, expiry)
        assert [x['amount'] for x in plan['legs']] == list(map(str, (gross,gross-30,30)))
        assert [base64.b64decode(x['participant']) for x in plan['legs']] == [b'M0',b'M2',b'M5']
        assert cuts.ready.wait(8), (m.buyer('status',41), cuts.calls)
        # The same signed token cannot authorize another merchant or a different logical target.
        terms = plan['legs'][0]
        wire = {'operation':{'Participant':{'terms':terms,'phase':'Reserve'}}}
        m.merchant(2, '/lookup', wire, (root/'checkout'/'token-M0').read_text(), 401)
        m.merchant(2, '/lookup', wire, (root/'checkout'/'token-M2').read_text(), 401)
        if scenario == 'settle':
            assert m.buyer('status',41)['decision'] == 'CommitDecided'
            assert observed(m, plan, 1000) == [9000,5000,0]
            for shard, account, key, amount in [(0,0,'pending_debits',1000),(2,1,'pending_credits',970),(5,2,'pending_credits',30)]:
                assert int(m.merchant(shard,'/balance',{'account':account})[key]) == amount
            versions['prepared'] = journal_cut(m, plan, set())
            transfer = m.merchant(0,'/transfer',{'request_id':'42','debit':0,'credit':2,'amount':'9001'})
            assert transfer['outcome'] == {'Declined':'InsufficientFunds'}, transfer
            m.stop_writer('checkout', crash=True)
            cuts.release.set()
            m.start_writer('checkout', 17707)
            assert cuts.debit_committed.wait(10), (m.buyer('status',41), cuts.calls)
            assert observed(m, plan, 1000) == [9000,5000,0]
            versions['debit committed'] = journal_cut(m, plan, {0})
            cuts.allow_credit.set()
            assert cuts.credited.wait(10), (m.buyer('status',41), cuts.calls)
            assert observed(m, plan, 30) == [9000,5970,0]
            versions['M2 applied'] = journal_cut(m, plan, {0,2})
            cuts.allow_fee.set()
        elif scenario == 'refusal':
            for shard, account, amount in [(2,1,9971),(5,2,30)]:
                wait_for(lambda: int(m.merchant(shard,'/balance',{'account':account})['pending_credits']) == amount)
            cuts.release.set()
        else:
            wait_for(lambda: m.merchant(0,'/balance',{'account':0})['pending_debits'] == '1000')
            wait_for(lambda: m.buyer('status',41)['decision'] == {'AbortDecided':'Deadline'}, timeout=8)
            cuts.release.set()

        def terminal():
            s = m.buyer('status',41)
            return s if all(leg['terminal_receipt'] is not None for leg in s['progress']) else None
        status = wait_for(terminal)
        assert m.buyer('submit',41,gross,30,expiry) == plan
        assert m.buyer('status',41) == status
        assert status['plan'] == plan
        for i, leg in enumerate(status['progress']):
            receipt = leg['terminal_receipt']
            assert receipt['terms'] == plan['legs'][i]
            if scenario == 'settle':
                assert leg['reserve_receipt']['outcome'] == 'Held'
                assert receipt['phase'] == 'Commit' and receipt['outcome'] == 'Posted'
            else:
                reason = 'Refused' if scenario == 'refusal' else 'Deadline'
                assert receipt['phase'] == {'Void':reason} and receipt['outcome'] == {'Released':reason}
        receipts = []
        for i, terms in enumerate(plan['legs']):
            final = status['progress'][i]['terminal_receipt']
            confirmed = participant_proof(m, terms, final['phase'])
            assert confirmed == final
            prepared = participant_proof(m, terms, 'Reserve')
            receipts.append([prepared, confirmed])
        if scenario == 'deadline':
            credential = (root/'checkout'/'token-M0').read_text()
            replay = m.merchant(0, '/receive', wire, credential)
            assert replay['Phase'] == receipts[0][0]
            late_commit = {'operation':{'Participant':{'terms':plan['legs'][0], 'phase':'Commit'}}}
            m.merchant(0, '/receive', late_commit, credential, 409)
        for wallet in accounts(m):
            for balance in wallet:
                assert balance['pending_debits'] == balance['pending_credits'] == '0'
        versions['terminal'] = journal_cut(m, plan, {0,2,5} if scenario == 'settle' else set())
        print(f'{scenario} /postings Store versions (M0..M5): {versions}', flush=True)
        balances = observed(m, plan, 0)
        assert balances == ([9000,5970,30] if scenario == 'settle' else [10000,5000,0])
    finally:
        cuts.clear()
        m.close()
    audit = subprocess.run([*m.launch,'audit'], cwd=root, env=m.env, capture_output=True, text=True, timeout=30)
    assert audit.returncode == 0, audit.stderr
    assert int(json.loads(audit.stderr)) == (3 if scenario == 'settle' else 0)
    print(f'{scenario}: six synchronized follower positions, {json.loads(audit.stderr)} journal postings, 90000 units', flush=True)
    return {'plan':plan,'decision':status['decision'],'receipts':receipts,'balances':balances,
            'journal_posts':int(json.loads(audit.stderr))}


if __name__ == '__main__':
    os.umask(0o077)
    build = Path(__file__).resolve().parents[1] / 'build'
    summaries = {}
    for case in ['settle','refusal','deadline']:
        with tempfile.TemporaryDirectory(dir=build, prefix='market-law-') as directory:
            summaries[case] = run(Path(directory), build/'payment-ledger', case)
    with tempfile.NamedTemporaryFile('w', dir=build) as cut:
        json.dump(summaries, cut)
        cut.flush()
        subprocess.run(['node', Path(__file__).with_name('verify-wasm.mjs'), cut.name], check=True)
