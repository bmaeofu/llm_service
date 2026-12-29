"""Run the internal gateway and LAN administrator in the same process."""

import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from ipaddress import IPv4Address
import os
from pathlib import Path
import signal

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
import uvicorn

from admin import create_admin
from config_store import Store
from service import app


def certificate(private: Path, ip: str):
    address = IPv4Address(ip)
    cert_path = private / "admin.crt"
    key_path = private / "admin.key"
    now = datetime.now(timezone.utc)
    if key_path.exists() and cert_path.exists():
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
        names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        if address in names.get_values_for_type(
            x509.IPAddress
        ) and cert.not_valid_after_utc > now + timedelta(days=14):
            return cert_path, key_path, cert
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, ip)])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(address)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    with os.fdopen(os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
        f.write(key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    cert_path.write_bytes(cert.public_bytes(pem))
    return cert_path, key_path, cert


class Listener(uvicorn.Server):
    # One signal handler shuts down both listeners; neither can own it alone.
    def capture_signals(self):
        return nullcontext()


async def serve(state: Path, private: Path):
    ip = os.environ["LLM_ADMIN_IP"]
    store = Store(state, private)
    app.state.store = store
    admin = create_admin(
        store, ip, os.environ.get("LLM_ADMIN_CIDR", "192.168.178.0/24"), os.environ["LLM_ADMIN_PASSWORD"]
    )
    cert_path, key_path, cert = certificate(private, ip)
    print(f"Admin https://{ip}:10012 SHA-256 {cert.fingerprint(hashes.SHA256()).hex(':').upper()}", flush=True)
    shared = dict(host="0.0.0.0", access_log=False, proxy_headers=False, timeout_graceful_shutdown=15)
    servers = [
        Listener(uvicorn.Config(app, port=8643, **shared)),
        Listener(
            uvicorn.Config(admin, port=8644, ssl_certfile=str(cert_path), ssl_keyfile=str(key_path), **shared)
        ),
    ]

    def stop(*_):
        for server in servers:
            server.should_exit = True

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, stop)
    tasks = [asyncio.create_task(server.serve()) for server in servers]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop()
        await asyncio.gather(*tasks)


if __name__ == "__main__":
    os.umask(0o077)
    asyncio.run(serve(Path("/state"), Path("/private")))
