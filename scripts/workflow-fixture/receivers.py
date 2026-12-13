"""Loopback fault proxy. Hirsel owns the effects. SQLite records observed traffic."""
import base64
import hmac
import json
import http.client
import secrets
import os
from pathlib import Path
import subprocess
import signal
import socket
import time
import sqlite3
import ssl
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

NAMES = ('psp', 'warehouse', 'receipt_email', 'analytics', 'partner')

def launch(binary, *args):
    """The launcher supplies the image's declared host services and supervises it."""
    return [os.environ.get('HIRSEL', 'hirsel'), 'launcher', 'run', str(binary), '--', *args]

def signal_image(proc, binary, sig):
    """Signal the image the launcher `proc` started, never a process found any other way."""
    images = [int(pid) for pid in subprocess.run(['ps', '-o', 'pid=', '--ppid', str(proc.pid)],
              capture_output=True, text=True).stdout.split()
              if Path(f'/proc/{pid}/exe').resolve() == Path(binary).resolve()]
    assert len(images) == 1, images
    os.kill(images[0], sig)

def exit_code(sig):
    """The launcher's exit status after its image ends on `sig`."""
    return 0 if sig == signal.SIGTERM else 128 + sig

class Receivers:
    def __init__(self, directory, bearer, binary):
        self.backends = {}
        self.binary = binary
        self.directory = directory
        self.bearer = 'Bearer ' + bearer
        self.intercept_charge = False
        self.charge_intercepted = threading.Event()
        self.drop_charge = threading.Event()
        self.block_charge = threading.Event()
        self.block_charge.set()
        self.block_warehouse = threading.Event()
        self.block_warehouse.set()
        self.charge_committed = threading.Event()
        self.finished = threading.Event()
        self.leave_barrier = threading.Event()
        self.lookup_faults = []
        self.block_partner = threading.Event()
        self.block_partner.set()
        self.poison = False
        self.email_fault = False
        self.email_unreadable = False
        self.capture_v1 = False
        self.delayed = None
        self.guard = threading.Lock()
        self.outstanding = 0
        self.peak = 0
        for name in NAMES:
            with self.store(name) as db:
                db.executescript('''
                    CREATE TABLE IF NOT EXISTS calls (seq INTEGER PRIMARY KEY, operation, wire_key, body, observed_ns INTEGER);
                    CREATE TABLE IF NOT EXISTS effects (business_id TEXT PRIMARY KEY, wire_key, content, receipt);
                    CREATE TABLE IF NOT EXISTS sink (id TEXT PRIMARY KEY, version INTEGER, publication);
                    CREATE TABLE IF NOT EXISTS attempts (seq INTEGER PRIMARY KEY, requested INTEGER, retained INTEGER, action);
                ''')
        for port,name in enumerate(NAMES,17743):
            data = directory / name
            data.mkdir()
            token = secrets.token_hex(32)
            (data/'fixture-bearer').write_text(token)
            log = (data/'server.log').open('ab')
            proc = subprocess.Popen(launch(binary,'--fixture-receiver='+name),cwd=data,stdout=log,stderr=log)
            self.backends[name] = (port,token,proc,log)
            for _ in range(200):
                if proc.poll() is not None:
                    self.stop_backends()
                    raise RuntimeError(f'{name} exited: {(data/"server.log").read_text()}')
                try:
                    with socket.create_connection(('127.0.0.1',port),timeout=.1):break
                except OSError:time.sleep(.03)
            else:
                self.stop_backends()
                raise RuntimeError(f'{name} did not listen')
        fixture = self
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                if not hmac.compare_digest(self.headers.get('Authorization',''), fixture.bearer):
                    self.send_error(403)
                    return
                parts = self.path.split('/')
                if len(parts) != 3 or parts[1] not in (*NAMES,'fixture'):
                    self.send_error(404)
                    return
                body = self.rfile.read(int(self.headers['Content-Length']))
                code, reply = fixture.receive(parts[1], parts[2], self.headers['Idempotency-Key'], body)
                data = json.dumps(reply,separators=(',',':')).encode()
                self.send_response(code)
                self.send_header('Content-Type','application/json')
                self.send_header('Content-Length',str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except (OSError,ssl.SSLError):
                    pass
            def log_message(self,*_):
                pass
        self.http = ThreadingHTTPServer(('127.0.0.1',17742), Handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(directory/'server.pem',directory/'server.key')
        self.http.socket = ctx.wrap_socket(self.http.socket,server_side=True)

    @contextmanager
    def store(self, name):
        db = sqlite3.connect(self.directory / (name+'.db'), timeout=10)
        try:
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        finally:
            db.close()

    def observe(self,name,sql):
        with self.store(name) as db:
            return db.execute(sql).fetchall()

    def stop_backends(self):
        for _,_,p,log in self.backends.values():
            if p.poll() is None:
                signal_image(p,self.binary,signal.SIGTERM)
                assert p.wait(timeout=15)==0
            log.close()

    def forward(self,name,op,key,raw):
        port,token,_,_=self.backends[name]
        conn=http.client.HTTPConnection('127.0.0.1',port,timeout=8)
        try:
            conn.request('POST','/'+op,raw,headers={'Idempotency-Key':key,
                'Authorization':'Bearer '+token,'Content-Type':'application/json'})
            response=conn.getresponse()
            raw_response=response.read()
            try:reply=json.loads(raw_response)
            except ValueError:reply=None
            return response.status,reply
        finally:conn.close()

    def receive(self,name,op,key,raw):
        body = json.loads(raw)
        if (name,op)==('fixture','finished'):
            assert 'Receipt' in body
            self.finished.set()
            self.leave_barrier.wait(25)
            return 200,{}
        with self.store(name) as db:
            db.execute('INSERT INTO calls(operation,wire_key,body,observed_ns) VALUES(?,?,?,?)',(op,key,raw,time.monotonic_ns()))
        if name=='psp' and op=='charge' and self.intercept_charge:
            self.charge_intercepted.set()
            self.drop_charge.wait(25)
            return 503,None
        if name == 'partner':
            item=body['operation']['Publish']
            if op == 'receive' and item['version']=='1' and self.capture_v1:
                with self.guard:
                    if self.delayed is None:
                        self.delayed=(key,bytes(raw))
            reply=self.publish(item,op,key,raw)
            if op=='receive' and item['version']=='1': self.block_partner.wait(25)
            return reply
        if name == 'warehouse' and op == 'receive':
            if not self.block_warehouse.wait(25):
                return 503, None
        with self.store(name) as db:
            if name=='psp':
                t=body['terms']
                business = json.dumps([t['namespace'],t['job']])
                content = json.dumps(body,sort_keys=True)
                receipt = {'terms': t,'key': body['original'],'approved':base64.b64decode(t['token']) != b'decline'}
                lookup = op=='status'
            else:
                n=body['operation']['Notify']
                if base64.b64decode(n['target']).decode()!=name:
                    return 409,None
                business=json.dumps([n['producer'],n['message'],n['target']])
                content=json.dumps(n,sort_keys=True)
                receipt={'Delivered':n}
                lookup=op=='lookup'
            if name=='analytics' and self.poison and not lookup:
                return 503,{'reason':'analytics is unavailable before application'}
            if name=="receipt_email" and lookup and self.email_unreadable:
                self.email_unreadable=False
                return 503,None
            code,reply=self.forward(name,op,key,raw)
            if name=='psp' and lookup and code==200 and self.lookup_faults:
                fault=self.lookup_faults.pop(0)
                if fault=='lost': return 503,None
                if fault=='malformed': return 200,{'unexpected':True}
                if fault=='amount': reply['terms']['amount']='2401'
                if fault=='key': reply['key']='ZGlmZmVyZW50'
            if code!=200 or lookup:
                return code,reply
            if reply!=receipt:
                raise AssertionError((name,op,receipt,reply))
            db.execute('INSERT OR IGNORE INTO effects VALUES(?,?,?,?)',(business,key,content,json.dumps(reply)))
        if name=='receipt_email' and self.email_fault:
            self.email_fault=False
            self.email_unreadable=True
            return 503,None
        if name=='psp':
            with self.guard:
                self.outstanding+=1
                self.peak=max(self.peak,self.outstanding)
            self.charge_committed.set()
            self.block_charge.wait(25)
            with self.guard:
                self.outstanding-=1
        return 200,receipt

    def publish(self,item,op,key,raw):
        code,reply=self.forward('partner',op,key,raw)
        if code!=200 or op=='lookup':
            return code,reply
        stored=reply['Published']
        ident=json.dumps([item['writer'],item['key']])
        requested,retained=int(item['version']),int(stored['version'])
        with self.store('partner') as db:
            old=db.execute('select version from sink where id=?',(ident,)).fetchone()
            action='stale' if requested<retained else 'replay' if old and old[0]==retained else 'applied'
            db.execute('INSERT OR REPLACE INTO sink VALUES(?,?,?)',(ident,retained,json.dumps(stored)))
            db.execute('INSERT INTO attempts(requested,retained,action) VALUES(?,?,?)',(requested,retained,action))
        return code,reply
