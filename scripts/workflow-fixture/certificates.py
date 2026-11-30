"""A public, loopback-only test CA. Every test issues a fresh receiver key."""
import hashlib
import ipaddress
from datetime import datetime, timezone
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.x509.oid import NameOID, ExtendedKeyUsageOID

def create(desk, receivers):
    ca_key = ed25519.Ed25519PrivateKey.from_private_bytes(hashlib.sha256(
        b'hirsel workflow showcase public loopback test CA, v1').digest())
    issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'Workflow loopback fixture CA')])
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    end = datetime(2040, 1, 1, tzinfo=timezone.utc)
    base = x509.CertificateBuilder().issuer_name(issuer).not_valid_before(start).not_valid_after(end)
    ca = base.subject_name(issuer).public_key(ca_key.public_key()).serial_number(1).add_extension(
        x509.BasicConstraints(ca=True, path_length=0), critical=True).sign(ca_key, None)
    pem = ca.public_bytes(serialization.Encoding.PEM)
    (desk/'fixture-ca.pem').write_bytes(pem)
    key = ed25519.Ed25519PrivateKey.generate()
    leaf = base.subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'localhost')])).public_key(
        key.public_key()).serial_number(x509.random_serial_number()).add_extension(
        x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]),
        critical=False).add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
                                     critical=False).sign(ca_key, None)
    (receivers/'server.pem').write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    (receivers/'server.key').write_bytes(key.private_bytes(serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return hashlib.sha256(pem).hexdigest()
