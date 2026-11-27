"""Signed test records: canonical JSON signed with the line's Ed25519 key; the signer's certificate
is issued by the line CA, so a record can be checked by anyone holding the CA certificate."""

from __future__ import annotations

import base64
from typing import Any

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric import ed25519

from eol.domain.records import canonical
from eol.pki.ca import PEM, CertificateAuthority, Issued, fingerprint


class RecordSigner:
    def __init__(self, issued: Issued):
        assert isinstance(issued.key, ed25519.Ed25519PrivateKey)
        self._key = issued.key
        self.cert = issued.cert
        self.key_id = fingerprint(issued.cert)[:16]

    def sign(self, body: dict[str, Any]) -> dict[str, Any]:
        sig = self._key.sign(canonical(body))
        return {
            "body": body,
            "signature": base64.b64encode(sig).decode(),
            "key_id": self.key_id,
            "signer_cert": self.cert.public_bytes(PEM).decode(),
        }


def verify_record(record: dict[str, Any], ca_cert: x509.Certificate) -> bool:
    try:
        signer = x509.load_pem_x509_certificate(record["signer_cert"].encode())
        signer.verify_directly_issued_by(ca_cert)
        pk = signer.public_key()
        assert isinstance(pk, ed25519.Ed25519PublicKey)
        pk.verify(base64.b64decode(record["signature"]), canonical(record["body"]))
        return True
    except (InvalidSignature, ValueError, KeyError, AssertionError, TypeError):
        return False


def new_line_pki() -> tuple[CertificateAuthority, RecordSigner]:
    ca = CertificateAuthority.create()
    return ca, RecordSigner(ca.issue_signer())
