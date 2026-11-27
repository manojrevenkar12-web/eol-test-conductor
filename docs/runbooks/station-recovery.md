# Runbook: station agent crashed or service unreachable

**Service unreachable.** Nothing to do on the line: agents keep testing and journal results.
`eol_journal_pending{station}` grows and `eol_central_unavailable_total` counts attempts. Units whose
provisioning was deferred receive certificates at sync and are installed at pack-out. Alert if
pending events are older than 30 minutes.

**Agent crashed.** Restart it (systemd restarts it automatically). On start, it recovers open jobs
from its journal: it rescans the fixture, resumes at the first step without decisive evidence, and
retakes measurements as new attempts. If a different unit is in the fixture, it aborts the job,
which quarantines the unit, so a person decides.

**Conflict errors (409) in the agent log.** The same result key arrived with different content. Do
not delete either copy. Quarantine the unit and open an incident: this is a bug or tampering.

**Verdict mismatch.** `eol_verdict_mismatch_total` counts jobs where the service's judgement from
stored evidence disagreed with the agent's local verdict. The unit is quarantined. Compare the
journal (`events` table) with `/v1/units/{serial}/records`.
