# 0001: Station agents journal locally and never wait on the service

**Context.** A line that stops whenever the central service or the network hiccups loses output.
One that keeps going by dropping results loses evidence. The naive baseline does both.

**Decision.** Each agent writes every job event to a local SQLite journal (WAL, synchronous) before
acting on it elsewhere. A syncer sends events to the service in order, and marks them synced only
after an acknowledgement. Agents run from a plan snapshot. Provisioning while offline journals the CSR
and issues the certificate at sync. The service re-judges from stored evidence and quarantines on
disagreement.

**Consequences.** The line keeps running through outages, and nothing is lost (simulated shifts: 0
line-stop minutes, 0 lost results). A unit's final verdict can arrive minutes later than its physical
release. Pack-out must check the verdict before shipping.
