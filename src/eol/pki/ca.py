"""A small internal CA: per-unit certificates from CSRs, TLS certificates for mTLS between station
agents and the service, and a record-signing certificate for an Ed25519 key.

The unit's private key never leaves the unit; the service only sees the CSR. Issuing is idempotent
per serial: the same public key gets the same certificate back."""

from __future__ import annotations

import datetime as dt
import hashlib
import ssl
import tempfile
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

PEM = serialization.Encoding.PEM
UNIT_URN = "urn:eol:unit:"


class CsrRejected(Exception):
    pass


def _name(cn: str, org: str = "EOL Line") -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.ORGANIZATION_NAME, org), x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def fingerprint(cert: x509.Certificate) -> str:
    return cert.fingerprint(hashes.SHA256()).hex()


def key_pem(key: ec.EllipticCurvePrivateKey | ed25519.Ed25519PrivateKey) -> bytes:
    return key.private_bytes(PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


@dataclass
class Issued:
    cert: x509.Certificate
    key: ec.EllipticCurvePrivateKey | ed25519.Ed25519PrivateKey | None = None

    @property
    def cert_pem(self) -> bytes:
        return self.cert.public_bytes(PEM)


class CertificateAuthority:
    def __init__(self, key: ec.EllipticCurvePrivateKey, cert: x509.Certificate):
        self.key, self.cert = key, cert

    @classmethod
    def create(cls, cn: str = "EOL Line Root CA", now: dt.datetime | None = None) -> CertificateAuthority:
        now = now or dt.datetime.now(dt.UTC)
        key = ec.generate_private_key(ec.SECP256R1())
        cert = (
            x509.CertificateBuilder()
            .subject_name(_name(cn))
            .issuer_name(_name(cn))
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
            .sign(key, hashes.SHA256())
        )
        return cls(key, cert)

    @property
    def cert_pem(self) -> bytes:
        return self.cert.public_bytes(PEM)

    def _builder(self, subject: x509.Name, public_key, days: int) -> x509.CertificateBuilder:  # type: ignore[no-untyped-def]
        now = dt.datetime.now(dt.UTC)
        return (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(self.cert.subject)
            .public_key(public_key)
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=days))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            # strict verification (Python 3.13 default) wants both key identifiers
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(self.key.public_key()), critical=False)
        )

    def sign_unit_csr(self, serial: str, csr_pem: bytes) -> x509.Certificate:
        csr = x509.load_pem_x509_csr(csr_pem)
        if not csr.is_signature_valid:
            raise CsrRejected("CSR signature invalid")
        cns = csr.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        if not cns or cns[0].value != serial:
            raise CsrRejected("CSR common name does not match the unit serial")
        if not isinstance(csr.public_key(), ec.EllipticCurvePublicKey):
            raise CsrRejected("unit keys must be EC P-256")
        b = self._builder(_name(serial, "EOL Units"), csr.public_key(), days=3 * 365)
        b = b.add_extension(x509.SubjectAlternativeName([x509.UniformResourceIdentifier(UNIT_URN + serial)]), critical=False)
        b = b.add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
        return b.sign(self.key, hashes.SHA256())

    def issue_tls(self, cn: str, server: bool) -> Issued:
        key = ec.generate_private_key(ec.SECP256R1())
        b = self._builder(_name(cn), key.public_key(), days=90)
        if server:
            b = b.add_extension(x509.SubjectAlternativeName([x509.DNSName(cn), x509.DNSName("localhost")]), critical=False)
        b = b.add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH if server else ExtendedKeyUsageOID.CLIENT_AUTH]),
            critical=False,
        )
        return Issued(b.sign(self.key, hashes.SHA256()), key)

    def issue_signer(self, cn: str = "EOL Record Signer") -> Issued:
        key = ed25519.Ed25519PrivateKey.generate()
        b = self._builder(_name(cn), key.public_key(), days=365)
        b = b.add_extension(x509.KeyUsage(True, True, False, False, False, False, False, False, False), critical=True)
        return Issued(b.sign(self.key, hashes.SHA256()), key)

    def verify_issued(self, cert: x509.Certificate) -> None:
        cert.verify_directly_issued_by(self.cert)


def unit_key_and_csr(serial: str) -> tuple[ec.EllipticCurvePrivateKey, bytes]:
    """What a unit does on the bench: make a key pair and a CSR. Used by the unit emulator."""
    key = ec.generate_private_key(ec.SECP256R1())
    csr = x509.CertificateSigningRequestBuilder().subject_name(_name(serial, "EOL Units")).sign(key, hashes.SHA256())
    return key, csr.public_bytes(PEM)


def pubkey_hash(cert_or_csr_pem: bytes) -> str:
    if b"CERTIFICATE REQUEST" in cert_or_csr_pem:
        pk = x509.load_pem_x509_csr(cert_or_csr_pem).public_key()
    else:
        pk = x509.load_pem_x509_certificate(cert_or_csr_pem).public_key()
    der = pk.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return hashlib.sha256(der).hexdigest()


# --- mTLS contexts ---------------------------------------------------------------------------


def _write(tmp: Path, name: str, data: bytes) -> str:
    p = tmp / name
    p.write_bytes(data)
    return str(p)


def materialise(ca: CertificateAuthority, issued: Issued, directory: Path, stem: str) -> tuple[str, str, str]:
    """Write cert, key and CA bundle to files (ssl wants paths). Returns (cert, key, ca)."""
    assert issued.key is not None
    return (
        _write(directory, f"{stem}.crt", issued.cert_pem),
        _write(directory, f"{stem}.key", key_pem(issued.key)),
        _write(directory, "ca.crt", ca.cert_pem),
    )


def client_context(ca: CertificateAuthority, issued: Issued) -> ssl.SSLContext:
    d = Path(tempfile.mkdtemp(prefix="eol-tls-"))
    cert, key, cafile = materialise(ca, issued, d, "client")
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=cafile)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    return ctx
