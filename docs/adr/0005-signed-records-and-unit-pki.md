# 0005: Unit certificates from CSRs; Ed25519-signed test records

**Decision.** Units generate their own EC P-256 key pairs and send only a CSR whose CN must equal the
serial. The line CA issues the certificate; issuing is idempotent per (serial, public key), and a
second key for the same serial is refused. Each judgement produces a canonical-JSON record signed by
an Ed25519 key whose certificate the CA issued. Agents and the service use mutual TLS. Certificates
carry key identifiers, so Python 3.13's strict verification passes without relaxing it.

**Consequences.** Anyone holding the CA certificate can verify a unit's test history offline. In
production, the CA key and the signing key belong in an HSM.
