"""Why Referential Coverage (and so a Foreign Key) is not proved: where the
referencing columns lose it on the way down to a table."""

from __future__ import annotations

from sqlassert import properties as props
from sqlassert.reporting import Step


def explain_coverage(property: props.ReferentialCoverage) -> Step | None:
    return None


def at_least_one(join) -> tuple[Step, ...]:
    return ()
