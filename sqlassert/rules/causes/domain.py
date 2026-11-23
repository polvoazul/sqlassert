"""Why an Enumerated Domain or an exhaustive CASE is not proved: where the
column stops being enumerated, or which source admits a value not listed."""

from __future__ import annotations

from sqlassert import properties as props
from sqlassert.reporting import Step


def explain_domain(property: props.EnumeratedDomain | props.ExhaustiveCase) -> Step | None:
    return None
