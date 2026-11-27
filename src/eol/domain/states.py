"""State machines for units and jobs. Every transition goes through `advance`, which refuses
anything not in the table, so a bug cannot move a unit from FAILED to PASSED by accident."""

from __future__ import annotations

from enum import StrEnum


class UnitState(StrEnum):
    REGISTERED = "REGISTERED"
    IN_TEST = "IN_TEST"
    PASSED = "PASSED"
    FAILED = "FAILED"
    QUARANTINED = "QUARANTINED"  # evidence incomplete or conflicting: a person decides


class JobState(StrEnum):
    RUNNING = "RUNNING"
    INTERRUPTED = "INTERRUPTED"  # the agent or the service went down mid-job
    COMPLETED = "COMPLETED"
    ABORTED = "ABORTED"


UNIT_TRANSITIONS: dict[UnitState, set[UnitState]] = {
    UnitState.REGISTERED: {UnitState.IN_TEST, UnitState.QUARANTINED},
    UnitState.IN_TEST: {UnitState.IN_TEST, UnitState.PASSED, UnitState.FAILED, UnitState.QUARANTINED},
    UnitState.FAILED: {UnitState.IN_TEST},  # rework and retest
    UnitState.QUARANTINED: {UnitState.IN_TEST, UnitState.FAILED},
    UnitState.PASSED: set(),  # terminal: a passed unit is never re-judged
}

JOB_TRANSITIONS: dict[JobState, set[JobState]] = {
    JobState.RUNNING: {JobState.RUNNING, JobState.INTERRUPTED, JobState.COMPLETED, JobState.ABORTED},
    JobState.INTERRUPTED: {JobState.RUNNING, JobState.ABORTED},
    JobState.COMPLETED: set(),
    JobState.ABORTED: set(),
}


class IllegalTransition(Exception):
    pass


def advance[S: StrEnum](table: dict[S, set[S]], current: S, target: S) -> S:
    if target not in table[current]:
        raise IllegalTransition(f"{current} -> {target}")
    return target
