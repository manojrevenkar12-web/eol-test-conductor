import pytest

from eol.pki.ca import CertificateAuthority, CsrRejected, unit_key_and_csr
from eol.pki.records import verify_record
from eol.service.webhooks import ErpReceiver, SignatureError, sign, verify


def test_unit_csr_signed_and_chained(pki):
    ca, _ = pki
    key, csr = unit_key_and_csr("FC-2-00042")
    cert = ca.sign_unit_csr("FC-2-00042", csr)
    ca.verify_issued(cert)
    assert cert.public_key().public_numbers() == key.public_key().public_numbers()


def test_csr_for_another_serial_is_refused(pki):
    ca, _ = pki
    _, csr = unit_key_and_csr("FC-2-00001")
    with pytest.raises(CsrRejected, match="does not match"):
        ca.sign_unit_csr("FC-2-00002", csr)


def test_record_signature_and_tamper(pki):
    ca, signer = pki
    rec = signer.sign({"serial": "MA-1-00001", "verdict": "PASSED", "steps": [{"v": 0.09}]})
    assert verify_record(rec, ca.cert)
    rec["body"]["verdict"] = "FAILED"
    assert not verify_record(rec, ca.cert)


def test_record_from_a_foreign_ca_is_refused(pki):
    _, signer = pki
    other = CertificateAuthority.create("Someone else")
    assert not verify_record(signer.sign({"x": 1}), other.cert)


def test_webhook_signature():
    secret, body = b"s3cret", b'{"a":1}'
    h = sign(secret, 1000, body)
    assert verify(secret, h, body, now=1010) == 1000
    with pytest.raises(SignatureError, match="tolerance"):
        verify(secret, h, body, now=2000)
    with pytest.raises(SignatureError, match="mismatch"):
        verify(secret, h, b'{"a":2}', now=1010)
    with pytest.raises(SignatureError, match="malformed"):
        verify(secret, "nonsense", body, now=1010)


def test_receiver_ignores_replays():
    t = [1000.0]
    erp = ErpReceiver(b"k", lambda: t[0])
    body = b'{"event_id":"e1"}'
    h = {"X-EOL-Signature": sign(b"k", 1000, body), "X-EOL-Delivery": "e1"}
    assert erp.handle(h, body) == 200
    assert erp.handle(h, body) == 200
    assert len(erp.events) == 1 and erp.replays == 1
    assert erp.handle({**h, "X-EOL-Signature": sign(b"wrong", 1000, body)}, body) == 401
