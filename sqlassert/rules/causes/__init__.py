"""Why an assertion is UNKNOWN: the relations its Property passes through,
down to the Causes that lose it (CONTEXT.md, Cause).

One walk per question an assertion asks, each reading the analyses its proof
ran, so none changes an outcome: `unique` (a Unique Set, and what joins and
DETERMINES ask of one), `joins` (Join Cardinality and Exactly One Joins),
`nulls` (non-null columns and elements), `coverage` (Referential Coverage,
Foreign Keys), `domain` (Enumerated Domains, exhaustive CASEs).
"""

from __future__ import annotations

from sqlassert import properties as props
from sqlassert.reporting import Step


def explain(property: props.Property) -> Step | None:
    """Why `property` is not proved, down to its Causes; None when no walk
    finds one, so the caller falls back to the proof. Runs inside an analysis
    session."""
    from sqlassert.rules.causes import coverage, domain, joins, nulls, unique

    match property:
        case props.NonNullUniqueSet(columns=columns):
            return unique.explain_unique_set(columns, non_null=True)
        case props.UniqueSet(columns=columns):
            return unique.explain_unique_set(columns, non_null=False)
        case props.FunctionalDependency(determinant=determinant, dependent=dependent):
            return unique.explain_dependency(determinant, dependent)
        case props.ManyToOneJoin() | props.OneToManyJoin() | props.OneToOneJoin() | props.UniqueJoin() | props.ExactlyOneJoin():
            return joins.explain_join(property)
        case props.NonNullColumns(columns=columns):
            return nulls.explain_non_null(columns)
        case props.NonNullElements(columns=columns):
            return nulls.explain_elements(columns)
        case props.ForeignKey() | props.ReferentialCoverage():
            return coverage.explain_coverage(property)
        case props.EnumeratedDomain() | props.ExhaustiveCase():
            return domain.explain_domain(property)
        case _:
            return None
