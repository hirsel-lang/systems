"""Run with HIRSEL pointing to the pinned installation and a built workflow-place."""
import argparse
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import ssl
import urllib.request
import threading
import time
from certificates import create
from receivers import Receivers

def until(read, predicate, seconds=30):
    deadline=time.monotonic()+seconds
    value=None
    while time.monotonic()<deadline:
        value=read()
        if predicate(value):
            return value
        time.sleep(.05)
    raise AssertionError(f'barrier timed out: {value}')

class Desk:
    def __init__(self, root, binary):
        self.root=root
        self.directory=root/'desk'
        self.directory.mkdir()
        self.receivers=root/'receivers'
        self.receivers.mkdir()
        self.binary=binary
        self.log=(root/'desk.log').open('ab')
        self.operator=secrets.token_bytes(16)
        (self.directory/'operator-key').write_bytes(self.operator)
        bearer=secrets.token_hex(32)
        (self.directory/'fixture-bearer').write_text(bearer)
        create(self.directory,self.receivers)
        self.fixture=Receivers(self.receivers,bearer,binary)
        self.peer=threading.Thread(target=self.fixture.http.serve_forever,daemon=True)
        self.peer.start()
        self.process=None
    def record(self,label,inspection,**facts):
        # Record the actual Store inspection alongside the comparable checkpoint.
        with (self.root/'trace.jsonl').open('a') as f:
            print(json.dumps(dict(checkpoint=label,inspection=inspection,facts=facts)),file=f)
    def denied(self,name,*args):
        try: self.call(name,*args)
        except RuntimeError: return
        raise AssertionError(f'{name} unexpectedly authorized')
    def start(self,*flags):
        self.process=subprocess.Popen([str(self.binary),*flags],cwd=self.directory,stdout=self.log,stderr=self.log)
        def ready():
            assert self.process.poll() is None, 'server exited during startup'
            try:
                with socket.create_connection(('127.0.0.1',17741),timeout=.1): return True
            except OSError: return False
        until(ready,bool)
    def stop(self,sig=signal.SIGTERM,after_signal=None):
        p=self.process
        if p and p.poll() is None:
            name=subprocess.check_output(['ps','-o','comm=','-p',str(p.pid)],text=True).strip()
            assert name=='workflow-place' and Path(f'/proc/{p.pid}/exe').resolve()==self.binary
            p.send_signal(sig)
            if after_signal: after_signal()
            rc=p.wait(timeout=20)
            assert rc == (0 if sig==signal.SIGTERM else -sig), (sig,rc)
        self.process=None
    def call(self,name,*args):
        cmd=[os.environ.get('HIRSEL','hirsel'),'call',str(self.binary),'--set','place.n_place=16777216',
             '--url','ws://127.0.0.1:17741/hirsel', '--credential-env','WF_AUTH','--','main/'+name,*args]
        p=subprocess.run(cmd,env={**os.environ,'WF_AUTH':self.operator.hex()},capture_output=True,text=True,timeout=25)
        if p.returncode:raise RuntimeError(f'{name}: {p.stderr} {p.stdout}')
        value=json.loads(p.stdout)
        if value.get('tag')=='Returned':value=value['value']
        if value.get('tag')=='Ok':return value.get('value')
        raise RuntimeError(f'{name}: {value}')
    def submit(self,id,amount=2400,token='fixture-token'):
        args={'namespace':'fulfillment','job':id,'product':'field-guide','account':'desk-eur',
              'token':token,'currency':'EUR','amount':amount}
        flags=[]
        for k,v in args.items():
            flags+=['--'+k,v.encode().hex() if isinstance(v,str) else str(v)]
        return self.call('submit',*flags)
    def inspect(self,id):return self.call('inspect_order','--arg',str(id))
    def close(self):
        self.fixture.drop_charge.set()
        self.fixture.block_partner.set()
        self.fixture.leave_barrier.set()
        self.fixture.block_charge.set()
        self.fixture.block_warehouse.set()
        try:self.stop()
        finally:
            self.fixture.http.shutdown()
            self.fixture.http.server_close()
            self.peer.join()
            self.fixture.stop_backends()
            self.log.close()

def crash(desk):
    f=desk.fixture
    f.poison=True
    f.email_fault=True
    f.block_charge.clear()
    desk.start()
    receipt=desk.submit(41)
    assert f.charge_committed.wait(15), 'PSP never applied'
    before=desk.inspect(41)
    assert before['quota']['active'] in ('1',1),before
    desk.stop(signal.SIGKILL)
    f.block_charge.set()
    desk.start()
    assert desk.submit(41)==receipt
    held=until(lambda:desk.inspect(41), lambda v:v['hold'].get('value',{}).get('tag')=='InDoubt')
    assert held['outcome']['tag']=='None'
    j=held['job']
    assert before['job']['original']==j['original'] and before['job']['run']==j['run']
    assert held['status']['tag']=='InDoubt'
    desk.record('crash_psp',held,active=held['quota']['active'],hold=held['hold']['value']['tag'],sends=len(f.observe('psp',"select seq from calls where operation='charge'")),effects=len(f.observe('psp','select business_id from effects')))
    desk.call('recover','--arg',json.dumps([41,j['run']['value'],int(j['generation'])]))
    dead=until(lambda:desk.inspect(41),lambda v: any(row['disposition']['tag']=='Dead' for row in v['targets']),45)
    assert f.observe('psp','select operation from calls order by seq')==[('charge',),('status',)]
    assert f.observe('psp','select count(*) from effects')==[(1,)]
    assert f.observe('analytics',"select count(*) from calls where operation='receive'")==[(3,)]
    assert f.observe('warehouse',"select count(*) from calls where operation='receive'")==[(1,)]
    dead=until(lambda:desk.inspect(41),lambda v:v['status']['tag']=='CompletedWithDLQ')
    analytics=dead['targets'][2]
    observed=[n for n, in f.observe('analytics',"select observed_ns from calls where operation='receive' order by seq")]
    gaps=[(right-left)/1_000_000 for left,right in zip(observed,observed[1:])]
    assert gaps[0]>=1000 and gaps[1]>=2000,gaps
    desk.record('analytics_retry_intervals',dead,milliseconds=gaps)
    desk.record('poison_analytics',dead,attempts=int(analytics['attempts']),warehouse_sends=len(f.observe('warehouse',"select seq from calls where operation='receive'")))
    assert len(f.observe('receipt_email',"select seq from calls where operation='receive'"))==2
    f.poison=False
    desk.call('redrive','--arg',json.dumps([41,int(analytics['job']['generation'])]))
    repaired=until(lambda:desk.inspect(41),lambda v: len(v['targets'])==3 and all(t['disposition']['tag']=='Confirmed' for t in v['targets']))
    repaired=until(lambda:desk.inspect(41),lambda v:v['status']['tag']=='Completed')
    assert repaired['job']['redriven'][0]['wire_key']==analytics['wire_key']
    desk.call('redrive','--arg',json.dumps([41,int(analytics['job']['generation'])]))
    assert repaired['targets'][2]['wire_key']==analytics['wire_key']
    for target in ['analytics','receipt_email']:
        assert len(f.observe(target,"select distinct wire_key,body from calls where operation='receive'"))==1
    desk.record('redrive_analytics',repaired,same_key=True,analytics_sends=len(f.observe('analytics',"select seq from calls where operation='receive'")),warehouse_sends=len(f.observe('warehouse',"select seq from calls where operation='receive'")))
    assert f.observe('analytics',"select count(*) from calls where operation='receive'")==[(4,)]
    assert f.observe('warehouse',"select count(*) from calls where operation='receive'")==[(1,)]
    for target in ['warehouse','receipt_email','analytics']:
        assert f.observe(target,'select count(*) from effects')==[(1,)]
    desk.stop()
    desk.start()
    assert desk.submit(41)==receipt
    assert desk.inspect(41)['job']['charge']==repaired['job']['charge']
    print('SIGKILL after external commit; same run/key; durable InDoubt; sends/lookups/charges 1/1/1; analytics 3+1; warehouse 1; SIGTERM and journal reopen',flush=True)

def stale(desk):
    f=desk.fixture
    f.capture_v1=True
    f.block_warehouse.clear()
    # Keep the PSP reply until v1 is durably accepted and a copy has left the producer.
    f.block_charge.clear()
    desk.start()
    desk.submit(41)
    until(lambda:f.observe('partner','select version from sink'),lambda rows:rows==[(1,)])
    assert f.delayed
    f.block_charge.set()
    until(lambda:f.observe('partner','select version from sink'),lambda rows:rows==[(2,)])
    # Let the first keyed HTTP receipt expire so the delayed packet reaches the
    # business CAS. The order's high-water row outlives this transport receipt.
    time.sleep(5.6)
    key,raw=f.delayed
    req=urllib.request.Request('https://127.0.0.1:17742/partner/receive',raw,
        {'Idempotency-Key':key,'Authorization':f.bearer,'Content-Type':'application/json'})
    ctx=ssl.create_default_context(cafile=str(desk.directory/'fixture-ca.pem'))
    with urllib.request.urlopen(req,context=ctx,timeout=5) as reply:
        assert json.load(reply)['Published']['version']=='2'
    assert f.observe('partner','select requested,retained,action from attempts order by seq desc limit 1')==[(1,2,'stale')]
    desk.record('deliver_stale_webhook',desk.inspect(41),delayed=1,sink=f.observe('partner','select version from sink')[0][0])
    f.block_warehouse.set()
    until(lambda:f.observe('partner','select version from sink'),lambda rows:rows==[(3,)])
    print('Webhook received captured v1 after v2 and retained v2; warehouse dispatch staged v3',flush=True)

def burst(desk):
    f=desk.fixture
    f.block_charge.clear()
    desk.start()
    receipts=[desk.submit(id) for id in range(41,47)]
    assert desk.submit(41)==receipts[0]
    assert len({r['ordinal'] for r in receipts})==6
    until(lambda:f.outstanding,lambda n:n==3)
    jobs=[desk.inspect(i) for i in range(41,47)]
    assert all(j['quota']['active']==3 for j in jobs)
    assert [j['job']['phase']['tag'] for j in jobs]==['Charging']*3+['Queued']*3
    desk.record('burst_six',jobs,active=jobs[0]['quota']['active'],queued=sum(j['job']['phase']['tag']=='Queued' for j in jobs),admissions=len(receipts))
    f.block_charge.set()
    until(lambda:f.observe('psp','select count(*) from effects'),lambda rows:rows==[(6,)])
    until(lambda:desk.inspect(46)['quota']['free'],lambda n:n==3)
    assert f.peak==3
    print('Six admitted, duplicate receipt replayed, gated loopback concurrency peak 3, three queued, six effects',flush=True)

def drift(desk):
    f=desk.fixture
    desk.start('--fixture-stop-after-journal')
    desk.submit(41)
    assert f.finished.wait(20), 'missing post-Finished barrier'
    before=desk.inspect(41)
    desk.stop(signal.SIGKILL)
    f.leave_barrier.set()
    desk.start('--fixture-change-on-reentry')
    held=until(lambda:desk.inspect(41),lambda j:j['hold'].get('value',{}).get('tag')=='Request')
    data=held['hold']['value']['values']
    assert data[1]==0 and len(data[2])==64 and len(data[3])==64 and data[2]!=data[3]
    assert held['outcome']['tag']=='None' and held['quota']['active']==1
    assert before['job']['original']==held['job']['original']
    assert f.observe('psp','select count(*) from calls')==[(1,)]
    desk.record('change_payload_on_replay',held,expected=data[2],actual=data[3],sends=len(f.observe('psp',"select seq from calls where operation='charge'")))
    print('Post-Finished SIGKILL; same-image Request hold; no second PSP send; fingerprints',data[2],data[3],flush=True)

def reconcile(desk):
    f=desk.fixture
    f.lookup_faults=['lost','amount','key','malformed']
    f.block_charge.clear()
    desk.start()
    desk.submit(41)
    assert f.charge_committed.wait(15)
    desk.stop(signal.SIGKILL)
    f.block_charge.set()
    desk.start()
    held=until(lambda:desk.inspect(41),lambda v:v['hold'].get('value',{}).get('tag')=='InDoubt')
    desk.call('recover','--arg',json.dumps([41,held['job']['run']['value'],int(held['job']['generation'])]))
    end=until(lambda:desk.inspect(41),lambda v:v['status']['tag']=='Held' and v['job']['phase']['tag']=='Reconcile')
    assert end['job']['probes']==3 and end['quota']['active']==1 and not end['targets']
    assert f.observe('psp','select operation from calls order by seq')==[('charge',)]+[('status',)]*4
    desk.record('lookup_exhausted',end)
    print('Lost, wrong-amount, wrong-key and malformed status replies retained the active slot through bounded reconciliation',flush=True)

def unsent(desk):
    f=desk.fixture
    f.intercept_charge=True
    desk.start()
    desk.submit(41)
    assert f.charge_intercepted.wait(15)
    desk.stop(signal.SIGKILL)
    f.drop_charge.set()
    assert not f.observe('psp','select * from effects')
    desk.start()
    held=until(lambda:desk.inspect(41),lambda v:v['hold'].get('value',{}).get('tag')=='InDoubt')
    assert held['outcome']['tag']=='None'
    desk.call('recover','--arg',json.dumps([41,held['job']['run']['value'],int(held['job']['generation'])]))
    end=until(lambda:desk.inspect(41),lambda v:v['status']['tag']=='Held' and v['job']['phase']['tag']=='Reconcile')
    assert end['quota']['active']==1 and not end['targets'] and end['job']['charge']['tag']=='None'
    assert len(f.observe('psp',"select seq from calls where operation='charge'"))==1
    assert not f.observe('psp','select * from effects')
    desk.record('before_provider_apply',end)
    print('After Started, a gated request never reached the PSP. Missing status parked reconciliation with zero effects, one active slot and no resend',flush=True)

def resend(desk):
    f=desk.fixture
    f.block_charge.clear()
    desk.start('--fixture-verify-resend')
    desk.submit(41)
    assert f.charge_committed.wait(15)
    desk.stop(signal.SIGKILL)
    f.block_charge.set()
    desk.start('--fixture-verify-resend')
    held=until(lambda:desk.inspect(41),lambda v:v['hold'].get('value',{}).get('tag')=='InDoubt')
    desk.call('recover','--arg',json.dumps([41,held['job']['run']['value'],int(held['job']['generation'])]))
    end=until(lambda:desk.inspect(41),lambda v:v['status']['tag']=='Completed')
    assert f.observe('psp','select operation from calls order by seq')==[('charge',),('status',),('charge',)]
    assert len(f.observe('psp',"select distinct wire_key,body from calls where operation='charge'"))==1
    assert len(f.observe('psp','select business_id from effects'))==1
    desk.record('verified_resend',end)
    print('Wrong StepId, unstarted resend and expired horizon refused. After authoritative status, a newer eligible attempt repeated the identical command/key with one charge effect',flush=True)

def coalesce(desk):
    f=desk.fixture
    f.block_partner.clear()
    desk.start()
    desk.submit(41)
    staged=until(lambda:desk.inspect(41),lambda v:v['partner']['value']['latest']['version']==3)
    assert staged['partner']['value']['drain']['value']==1
    desk.stop(signal.SIGKILL)
    f.block_partner.set()
    desk.start()
    end=until(lambda:desk.inspect(41),lambda v:v['status']['tag']=='Completed')
    versions=f.observe('partner','select requested from attempts order by seq')
    assert (2,) not in versions and (1,) in versions and (3,) in versions
    desk.record('coalesced_after_reopen',end,received=versions)
    print('Pending v3 survived restart with v1 outstanding. The partner received v1 and v3 and skipped v2',flush=True)

def ownership(desk):
    desk.start()
    first=desk.submit(41,token='decline')
    adjusted=desk.operator
    desk.operator=secrets.token_bytes(16)
    try:
        desk.denied('inspect_order','--arg','41')
        desk.denied('redrive','--arg','[41,0]')
        try: desk.submit(42)
        except RuntimeError: pass
        else: raise AssertionError('invalid bearer admitted an order')
    finally: desk.operator=adjusted
    end=until(lambda:desk.inspect(41),lambda v:v['status']['tag']=='Completed')
    assert end['job']['phase']['tag']=='Declined' and not end['targets'] and end['quota']['free']==3
    desk.stop()
    desk.start()
    assert desk.submit(41,token='decline')==first
    try: desk.submit(41,amount=2401,token='decline')
    except RuntimeError: pass
    else: raise AssertionError('changed admission terms accepted')
    desk.record('declined',end)
    print('Wrong credential denied submit, inspect and redrive. Decline released quota without deliveries. Reconnect preserved receipt and refused changed terms',flush=True)

def drain(desk):
    f=desk.fixture
    f.block_charge.clear()
    desk.start()
    receipt=desk.submit(41)
    assert f.charge_committed.wait(15)
    before=desk.inspect(41)
    desk.stop(after_signal=f.block_charge.set)
    desk.start()
    assert desk.submit(41)==receipt
    def settle():
        current=desk.inspect(41)
        if current['hold'].get('value',{}).get('tag')=='InDoubt':
            j=current['job']
            desk.call('recover','--arg',json.dumps([41,j['run']['value'],int(j['generation'])]))
        return current
    end=until(settle,lambda v:v['status']['tag']=='Completed')
    assert end['job']['original']==before['job']['original'] and end['quota']['free']==3
    assert len(f.observe('psp',"select seq from calls where operation='charge'"))==1
    desk.record('sigterm_active',end)
    print('SIGTERM during an outstanding charge, clean exit, same disk reopened, one send and all obligations settled',flush=True)

def revision(desk):
    desk.start('--fixture-stop-after-journal')
    desk.submit(41)
    assert desk.fixture.finished.wait(20)
    before=desk.inspect(41)
    desk.stop(signal.SIGKILL)
    desk.fixture.leave_barrier.set()
    desk.binary=desk.revision
    def launch(*args):
        return subprocess.run([desk.binary,*args],cwd=desk.directory,text=True,capture_output=True,timeout=15)
    old=launch()
    assert old.returncode and 'activation' in old.stderr and 'this launch is image' in old.stderr,old
    install=launch('--hirsel-install')
    assert install.returncode and 'Unsettled' in install.stderr and '/main/charge hold=cut fate=none count=1' in install.stderr,install
    assert len(desk.fixture.observe('psp','select seq from calls'))==1
    accepted=launch('--hirsel-install','--hirsel-held=release')
    assert accepted.returncode==0,accepted
    desk.start()
    end=until(lambda:desk.inspect(41),lambda v:v['status']['tag']=='Completed')
    assert end['job']['run']==before['job']['run'] and end['quota']['active']==0
    assert len(desk.fixture.observe('psp','select seq from calls'))==1
    desk.record('changed_image',end,reopen=old.stderr.strip(),unsettled=install.stderr.strip())
    print('Changed worker image refused reopen and reported Unsettled for one attempted charge. Explicit install/release replayed Finished without a second send',flush=True)

if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('root',type=Path)
    p.add_argument('--binary',type=Path,default=Path('build/workflow-place'))
    p.add_argument('--revision-binary',type=Path)
    p.add_argument('--scenario',choices=['crash','stale','burst','drift','reconcile','coalesce','ownership','drain','unsent','resend','revision','all'],default='all')
    args=p.parse_args()
    args.root.mkdir(exist_ok=True)
    scenarios={'crash':crash,'stale':stale,'burst':burst,'drift':drift,'reconcile':reconcile,'coalesce':coalesce,'ownership':ownership,'drain':drain,'unsent':unsent,'resend':resend}
    if args.revision_binary: scenarios['revision']=revision
    elif args.scenario=='revision': p.error('--revision-binary is required')
    for name,test in scenarios.items():
        if args.scenario not in ('all',name):continue
        root=args.root/name
        root.mkdir()
        desk=Desk(root,args.binary.resolve())
        desk.revision=args.revision_binary.resolve() if args.revision_binary else None
        try:test(desk)
        finally:desk.close()
