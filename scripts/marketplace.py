#!/usr/bin/env python3
"""Launch six loopback merchant writers, the checkout and their TLS front ends."""
import argparse
import base64
import datetime
import http.client
import http.server
import ipaddress
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import ssl
import subprocess
import threading
import time

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
from cryptography.x509.oid import NameOID


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def provision(root):
    root.mkdir(exist_ok=True, parents=True)
    checkout = root / 'checkout'
    checkout.mkdir(exist_ok=True)
    (root / 'reconciliation').mkdir(exist_ok=True)
    # A new operator session gets fresh TLS and token-signing keys. Stores keep logical identities.
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'payment-ledger loopback')])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]), False)
            .sign(key, hashes.SHA256()))
    (root / 'tls.pem').write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (root / 'tls.key').write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                   serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    signing = ed25519.Ed25519PrivateKey.generate()
    public = signing.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    jwks = json.dumps({'keys':[{'kty':'OKP', 'crv':'Ed25519', 'kid':'session',
                               'alg':'EdDSA', 'x':b64(public)}]})
    if not (checkout / 'buyer.key').exists():
        (checkout / 'buyer.key').write_bytes(secrets.token_bytes(16))
    buyers = []
    for i in range(6):
        merchant = root / f'M{i}'
        merchant.mkdir(exist_ok=True)
        (merchant / 'public.jwks').write_text(jwks)
        for sub in ['buyer', 'checkout']:
            header = b64(b'{"alg":"EdDSA","kid":"session"}')
            claims = b64(json.dumps({'iss':'payment-ledger','aud':f'M{i}', 'sub':sub,
                                     'exp':int(time.time()) + 3500}).encode())
            message = f'{header}.{claims}'
            token = f'{message}.{b64(signing.sign(message.encode()))}'
            if sub == 'buyer':
                buyers.append(token)
            else:
                (checkout / f'token-M{i}').write_text(token)
    return buyers


class Front(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class Forward(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        body = self.rfile.read(int(self.headers['Content-Length']))
        port = self.server.server_port - 100
        if not self.server.gate('before', port, self.path, body):
            self.close_connection = True
            return
        peer = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        try:
            peer.request('POST', self.path, body=body, headers=dict(self.headers))
            reply = peer.getresponse()
            contents = reply.read()
            if reply.status == 200 and not self.server.gate('after', port, self.path, body):
                self.close_connection = True
                return
            self.send_response(reply.status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Connection', 'close')
            self.send_header('Content-Length', str(len(contents)))
            self.end_headers()
            self.wfile.write(contents)
        except (ConnectionError, OSError, http.client.HTTPException):
            self.close_connection = True
        finally:
            peer.close()

    def log_message(self, *_):
        pass


class Market:
    def __init__(self, root, binary, gate=lambda *args: True):
        self.root = root.resolve()
        self.binary = binary.resolve()
        # The launcher supplies the image's declared host services and supervises it.
        self.launch = [os.environ.get('HIRSEL', 'hirsel'), 'launcher', 'run', str(self.binary), '--']
        self.gate = gate
        self.children = {}
        self.fronts = []

    def start(self):
        self.buyers = provision(self.root)
        self.env = {**os.environ, 'SSL_CERT_FILE':str(self.root / 'tls.pem')}
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(self.root / 'tls.pem', self.root / 'tls.key')
        for i in range(6):
            front = Front(('127.0.0.1', 17801+i), Forward)
            front.gate = self.gate
            front.socket = ctx.wrap_socket(front.socket, server_side=True)
            threading.Thread(target=front.serve_forever, daemon=True).start()
            self.fronts.append(front)
            self.start_writer(f'M{i}', 17701+i)
        self.start_writer('checkout', 17707)

    def start_writer(self, name, port):
        dir_ = self.root / name
        log = dir_ / 'service.log'
        with log.open('ab') as output:
            p = subprocess.Popen([*self.launch, name], cwd=dir_, env=self.env,
                                 stdout=output, stderr=output)
        self.children[name] = p
        until = time.monotonic() + 12
        while time.monotonic() < until:
            if p.poll() is not None:
                raise RuntimeError(f'{name} exited {p.returncode}: {log.read_text()[-2000:]}')
            try:
                with socket.create_connection(('127.0.0.1', port), timeout=.2):
                    return
            except OSError:
                time.sleep(.05)
        raise RuntimeError(f'{name} did not listen: {log.read_text()[-2000:]}')

    def stop_writer(self, name, crash=False):
        p = self.children[name]
        if p.poll() is None:
            # Signal the image the launcher started, never a process found any other way.
            images = [int(pid) for pid in subprocess.run(['ps', '-o', 'pid=', '--ppid', str(p.pid)],
                      capture_output=True, text=True).stdout.split()
                      if Path(f'/proc/{pid}/exe').resolve() == self.binary]
            if len(images) != 1:
                raise RuntimeError(f'unexpected processes for {name}: {images}')
            os.kill(images[0], signal.SIGKILL if crash else signal.SIGTERM)
        code = p.wait(timeout=10)
        del self.children[name]
        if code != (128 + signal.SIGKILL if crash else 0):
            raise RuntimeError(f'{name} exit {code}: {(self.root/name/"service.log").read_text()[-2000:]}')

    def close(self):
        errors = []
        for name in list(reversed(self.children)):
            try:
                self.stop_writer(name)
            except Exception as e:
                errors.append(str(e))
        for front in self.fronts:
            front.shutdown()
            front.server_close()
        if errors:
            raise RuntimeError('\n'.join(errors))

    def buyer(self, *args):
        p = subprocess.run([*self.launch, 'buyer', *map(str,args)], cwd=self.root / 'checkout',
                           env=self.env, capture_output=True, text=True, timeout=10)
        if p.returncode:
            raise RuntimeError(f'buyer {args}: exit {p.returncode}, {p.stderr}')
        return json.loads(p.stderr)

    def merchant(self, i, path, data, token=None, expected_status=200):
        peer = http.client.HTTPConnection('127.0.0.1', 17701+i, timeout=5)
        try:
            peer.request('POST', path, json.dumps(data), {
                'Content-Type':'application/json', 'Authorization':'Bearer '+(self.buyers[i] if token is None else token),
                'Idempotency-Key':'"'+secrets.token_hex(16)+'"'})
            reply = peer.getresponse()
            body = reply.read()
            if reply.status != expected_status:
                raise RuntimeError(f'M{i} {path}: {reply.status} {body!r}')
            return json.loads(body) if body else None
        finally:
            peer.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    parser.add_argument('--binary', type=Path, default=Path(__file__).resolve().parents[1]/'build/payment-ledger')
    args = parser.parse_args()
    os.umask(0o077)
    market = Market(args.directory, args.binary)
    stopped = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stopped.set())
    try:
        market.start()
        print('Checkout ready on 127.0.0.1:17707', flush=True)
        stopped.wait()
    finally:
        market.close()
