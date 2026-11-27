# 0002: Idempotency keys and single-document atomic writes in MongoDB

**Decision.** Results are keyed by (job_id, step_id, attempt) under a unique index. A repeated key
with the same content is ignored; a repeated key with different content is a Conflict. Units and jobs
are updated by `find_one_and_update` with a version check (compare-and-set). The outbox is claimed
with a lease. No multi-document transactions are needed, so the service runs as plain replicas.

**Consequences.** Duplicate deliveries, retried syncs and crash recovery cannot create duplicate or
silently changed evidence (property test: any order, any duplicates, same judgement). Writers that
lose a race re-read and decide again.
