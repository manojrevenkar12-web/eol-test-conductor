"""Logs, metrics and traces. JSON logs via structlog, Prometheus metrics, OpenTelemetry spans for
jobs and steps (exporter configured by the deployment; in tests an in-memory exporter)."""

from __future__ import annotations

import logging

import structlog
from opentelemetry import trace
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

registry = CollectorRegistry()


class _Metrics:
    def __init__(self) -> None:
        self.steps = Counter("eol_steps_total", "step attempts", ["kind", "outcome"], registry=registry)
        self.step_seconds = Histogram("eol_step_seconds", "step duration", ["kind"], registry=registry)
        self.results_stored = Counter("eol_results_stored_total", "results stored", registry=registry)
        self.results_duplicate = Counter("eol_results_duplicate_total", "duplicate deliveries ignored", registry=registry)
        self.misattribution_blocked = Counter(
            "eol_misattribution_blocked_total", "results refused for the wrong unit", registry=registry
        )
        self.verdict_mismatch = Counter("eol_verdict_mismatch_total", "agent and service disagreed", registry=registry)
        self.units_judged = Counter("eol_units_judged_total", "units judged", ["verdict"], registry=registry)
        self.certs_issued = Counter("eol_certs_issued_total", "unit certificates issued", registry=registry)
        self.journal_pending = Gauge("eol_journal_pending", "events not yet synced", ["station"], registry=registry)
        self.central_unavailable = Counter(
            "eol_central_unavailable_total", "calls that found the service down", ["station"], registry=registry
        )
        self.recoveries = Counter("eol_recoveries_total", "jobs resumed from the journal", ["station"], registry=registry)


metrics = _Metrics()
tracer = trace.get_tracer("eol")


def configure_logging(level: int = logging.INFO) -> None:
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
    )


log = structlog.get_logger("eol")
