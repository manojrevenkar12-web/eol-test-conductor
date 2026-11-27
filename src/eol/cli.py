"""eol: run the service, the emulators, the simulated shifts and the report.

eol serve --mongo mongodb://... --tls-dir certs/      the API over mutual TLS
eol pki init certs/                                   CA, server and one station certificate
eol emulate                                           PLC, instrument, scanner and calibrator emulators
eol shift dev | heldout                               simulated shifts (held-out runs once)
eol report                                            gate, README block, dashboard
eol run                                               shift dev + report
"""

from __future__ import annotations

import argparse
import asyncio
import ssl
import sys
from pathlib import Path


def _pki_init(out: Path) -> None:
    from eol.pki.ca import CertificateAuthority, key_pem, materialise

    out.mkdir(parents=True, exist_ok=True)
    ca = CertificateAuthority.create()
    (out / "ca.key").write_bytes(key_pem(ca.key))
    materialise(ca, ca.issue_tls("localhost", server=True), out, "server")
    materialise(ca, ca.issue_tls("station-1", server=False), out, "station-1")
    signer = ca.issue_signer()
    materialise(ca, signer, out, "signer")
    print(f"wrote CA, server, station-1 and signer material to {out}")


def _serve(mongo: str, tls_dir: Path, host: str, port: int) -> None:
    import uvicorn
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from motor.motor_asyncio import AsyncIOMotorClient

    from eol.api.app import create_app
    from eol.domain.plan import load_catalogue
    from eol.obs.telemetry import configure_logging
    from eol.pki.ca import CertificateAuthority, Issued
    from eol.pki.records import RecordSigner
    from eol.service.core import LineService
    from eol.store.mongo import MongoStore

    configure_logging()
    load = serialization.load_pem_private_key
    ca = CertificateAuthority(
        load((tls_dir / "ca.key").read_bytes(), None),  # type: ignore[arg-type]
        x509.load_pem_x509_certificate((tls_dir / "ca.crt").read_bytes()),
    )
    signer = RecordSigner(
        Issued(
            x509.load_pem_x509_certificate((tls_dir / "signer.crt").read_bytes()),
            load((tls_dir / "signer.key").read_bytes(), None),  # type: ignore[arg-type]
        )
    )
    store = MongoStore(AsyncIOMotorClient(mongo).get_default_database("eol"))
    asyncio.run(store.init())
    import time

    app = create_app(LineService(store, load_catalogue(), ca, signer, time.time))
    uvicorn.run(
        app,
        host=host,
        port=port,
        ssl_certfile=str(tls_dir / "server.crt"),
        ssl_keyfile=str(tls_dir / "server.key"),
        ssl_ca_certs=str(tls_dir / "ca.crt"),
        ssl_cert_reqs=ssl.CERT_REQUIRED,
    )


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="eol")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--mongo", default="mongodb://localhost:27017/eol")
    s.add_argument("--tls-dir", type=Path, default=Path("certs"))
    s.add_argument("--host", default="0.0.0.0")
    s.add_argument("--port", type=int, default=8443)
    k = sub.add_parser("pki")
    k.add_argument("action", choices=["init"])
    k.add_argument("out", type=Path)
    sub.add_parser("emulate")
    sh = sub.add_parser("shift")
    sh.add_argument("which", choices=["dev", "heldout"])
    sub.add_parser("report")
    sub.add_parser("run")
    a = p.parse_args(argv)
    if a.cmd == "serve":
        _serve(a.mongo, a.tls_dir, a.host, a.port)
    elif a.cmd == "pki":
        _pki_init(a.out)
    elif a.cmd == "emulate":
        from sim.emulators import _main

        asyncio.run(_main())
    elif a.cmd == "shift":
        from sim.shift import main as shift_main

        shift_main([a.which])
    elif a.cmd == "report":
        from sim.report import main as report_main

        report_main()
    elif a.cmd == "run":
        from sim.report import main as report_main
        from sim.shift import main as shift_main

        shift_main(["dev"])
        report_main()


if __name__ == "__main__":
    main(sys.argv[1:])
