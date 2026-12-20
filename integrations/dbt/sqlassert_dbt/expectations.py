"""Map dbt data tests and model contract constraints onto Properties.

An Expectation is one test or constraint read as a Property of the relation it
is attached to. It is used twice: as an Assertion about its own model (can
analysis prove the test passes?) and, for every model downstream, as a
Property Declaration (the test ran and passed before they were built). The
two can differ: `dbt_utils.unique_combination_of_columns` counts NULL equal
to NULL, so it is proved by a Non-Null Unique Set but declares only a Unique
Set; a test with a `where:` config is proved by the Property on every row but
declares nothing, since it checked only some rows.

A test is mapped by its name when dbt or a package defines it; a project's
own generic test, or a singular test, by what its compiled SQL checks
(`test_sql.py`).
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from typing import Literal

import sqlglot
from sqlglot.errors import SqlglotError

from sqlassert_dbt.manifest import Constraint, Manifest, Relation, Test
from sqlassert_dbt.test_sql import Reading, Relations, read_test_sql
from sqlassert.ir.model import LiteralValue
from sqlassert.sql_parse import literal_value

# How an Expectation enters analysis: "unique" a Unique Set, "key" a Non-Null
# Unique Set, "not_null" Not Null, "enum" an Enumerated Domain, "coverage"
# Referential Coverage (a dbt relationships test checks no Unique Set on its target).
type PropertyKind = Literal["unique", "key", "not_null", "enum", "coverage"]

# Constraints a contracted table declares, whether or not the adapter enforces
# them (ADR 0012); they never apply to views.
_CONSTRAINED_MATERIALIZATIONS = {"table", "incremental"}

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
_QUOTED = re.compile(r'"([^"]+)"|`([^`]+)`|\[([^\]]+)\]')
_CALL = re.compile(r"\b(ref|source)\s*\(.*?\)", re.DOTALL)
_THRESHOLD = re.compile(r"\s*(!=|<>|>=|<=|==|=|>|<)\s*(\d+)\s*")


@dataclass(frozen=True)
class Expectation:
    """One test or constraint as a Property of relation `node`.

    `asserted` is the Property whose proof proves it passes, None when none
    does (`unprovable` says why). `declared` is the Property it guarantees
    downstream once it passed, None when it is no fact (`not_a_fact` says why).
    """

    unique_id: str
    name: str
    kind: Literal["test", "constraint"]
    node: str
    path: str
    asserted: PropertyKind | None
    declared: PropertyKind | None
    columns: tuple[str, ...] = ()
    values: tuple[LiteralValue, ...] = ()
    referenced: str | None = None
    referenced_columns: tuple[str, ...] = ()
    unprovable: str | None = None
    not_a_fact: str | None = None

    @property
    def is_fact(self) -> bool:
        return self.declared is not None and self.not_a_fact is None


def expectations(manifest: Manifest, dialect: str | None) -> Iterator[Expectation]:
    """Every test and constraint of `manifest`, a test's SQL read in `dialect`
    (None: not read)."""
    named = None if dialect is None else Relations(
        dialect, {r.relation_name: r.unique_id for r in manifest.relations.values() if r.relation_name is not None},
    )
    for test in manifest.tests.values():
        expectation = _test(test, manifest.relations, named)
        if expectation is not None:
            yield expectation
    for relation in manifest.relations.values():
        yield from _constraints(relation, manifest)


def _test(test: Test, relations: Mapping[str, Relation], named: Relations | None) -> Expectation | None:
    node = _attached(test, relations)
    if node is None:
        return None  # A test of nothing analysis knows: a seed-less singular test, say.
    base = Expectation(test.unique_id, test.name, "test", node, test.original_file_path, asserted=None, declared=None)
    weakness = _weakness(test)
    unprovable = _threshold_unprovable(test)
    name = test.test_name if test.namespace is None else f"{test.namespace}.{test.test_name}"
    kwargs = test.kwargs
    # Written with or without its package's name, and whether the project
    # overrides it or not: an override that keeps the name and signature is
    # taken to keep the meaning.
    expectation = f"dbt_expectations.{test.test_name}" if test.namespace in (None, "dbt_expectations") else None
    if expectation in _DBT_EXPECTATIONS:
        # The same checks as the core tests, unless a filter or ignored rows narrow them.
        if kwargs.get("row_condition") or kwargs.get("ignore_row_if", "all_values_are_missing") not in _CHECKED_ROWS[expectation]:
            return replace(base, asserted=None, declared=None, unprovable="it checks only the rows its row_condition or ignore_row_if keeps")
        name, kwargs = _DBT_EXPECTATIONS[expectation], {**kwargs, **_expectation_kwargs(kwargs)}
    match name:
        case None:
            return _read(base, test, relations, node, named, "a singular test names no Property")
        case "unique" | "not_null" | "accepted_values" | "relationships":
            column = _column(kwargs.get("column_name") or test.column_name)
            if column is None:
                return replace(
                    base,
                    unprovable=f"it tests the expression {kwargs.get('column_name') or test.column_name!r}, not a column",
                )
        case "dbt_utils.unique_combination_of_columns":
            names = kwargs.get("combination_of_columns")
            columns = tuple(_column(name) for name in names) if isinstance(names, list) and names else (None,)
            if None in columns:
                return replace(base, asserted=None, declared=None, unprovable="its columns are not all plain columns")
            return replace(
                base, asserted="key", declared="unique", columns=tuple(c for c in columns if c is not None),
                unprovable=unprovable, not_a_fact=weakness,
            )
        case _:
            return _read(base, test, relations, node, named, f"the {name} test maps to no Property by its name")
    match name:
        case "unique":
            return replace(base, asserted="unique", declared="unique", columns=(column,), unprovable=unprovable, not_a_fact=weakness)
        case "not_null":
            return replace(base, asserted="not_null", declared="not_null", columns=(column,), unprovable=unprovable, not_a_fact=weakness)
        case "accepted_values":
            values = _accepted_values(kwargs.get("values"), kwargs.get("quote", True))
            if values is None:
                return replace(base, asserted=None, declared=None, unprovable="its values are not all string, numeric or boolean literals")
            return replace(
                base, asserted="enum", declared="enum", columns=(column,), values=values, unprovable=unprovable, not_a_fact=weakness,
            )
        case _:
            target = _resolve_call(kwargs.get("to"), test.depends_on, relations)
            field = _column(kwargs.get("field"))
            if target is None or field is None:
                return replace(base, asserted=None, declared=None, unprovable="its `to` or `field` cannot be resolved")
            return replace(
                base, asserted="coverage", declared="coverage", columns=(column,), referenced=target, referenced_columns=(field,),
                unprovable=unprovable, not_a_fact=weakness,
            )


def _read(base: Expectation, test: Test, relations: Mapping[str, Relation], node: str, named: Relations | None, unnamed: str) -> Expectation:
    """`test` as the Property its compiled SQL checks of relation `node`."""
    relation = relations[node]
    if test.compiled_code is None:
        why = "it has no compiled code; run `dbt compile`"
    elif relation.relation_name is None:
        why = f"{relation.label} has no relation name"
    elif named is None:
        why = "the project's dialect is not supported"
    else:
        why = read_test_sql(test.compiled_code, relation.relation_name, named)
    if not isinstance(why, Reading):
        return replace(base, asserted=None, declared=None, unprovable=f"{unnamed}, and its SQL is not read as one: {why}")
    filtered = f"its SQL checks only the rows where {' and '.join(why.filters)}" if why.filters else None
    return replace(
        base, asserted=why.asserted, declared=why.declared, columns=why.columns, values=why.values,
        referenced=why.referenced, referenced_columns=why.referenced_columns, unprovable=_threshold_unprovable(test), not_a_fact=_weakness(test) or filtered,
    )


# dbt_expectations tests that check at least what a core or dbt_utils test
# checks: compound uniqueness over the rows not all NULL (rows with some NULL
# are checked too, which only adds rows to compare) or over the rows with no
# NULL (a Unique Set exempts the others too), uniqueness, non-null, and a
# value set (which also rejects NULL, more than accepted_values asks).
_DBT_EXPECTATIONS = {
    "dbt_expectations.expect_compound_columns_to_be_unique": "dbt_utils.unique_combination_of_columns",
    "dbt_expectations.expect_column_values_to_be_unique": "unique",
    "dbt_expectations.expect_column_values_to_not_be_null": "not_null",
    "dbt_expectations.expect_column_values_to_be_in_set": "accepted_values",
}
# The `ignore_row_if` each leaves checking enough rows for its Property.
_CHECKED_ROWS = {
    name: ("all_values_are_missing", "any_value_is_missing") if name.endswith("compound_columns_to_be_unique")
    else ("all_values_are_missing",)
    for name in _DBT_EXPECTATIONS
}


def _expectation_kwargs(kwargs: Mapping[str, object]) -> dict[str, object]:
    """A dbt_expectations test's arguments under the names its core twin reads."""
    renamed: dict[str, object] = {}
    if "column_list" in kwargs:
        renamed["combination_of_columns"] = kwargs["column_list"]
    if "value_set" in kwargs:
        renamed["values"] = kwargs["value_set"]
    if "quote_values" in kwargs:
        renamed["quote"] = kwargs["quote_values"]
    return renamed


def _attached(test: Test, relations: Mapping[str, Relation]) -> str | None:
    if test.attached_node in relations:
        return test.attached_node
    # A source test has no attached node; its model argument names the source.
    attached = _resolve_call(test.kwargs.get("model"), test.depends_on, relations)
    if attached is not None:
        return attached
    candidates = [node for node in test.depends_on if node in relations]
    return candidates[0] if len(candidates) == 1 else None


def _weakness(test: Test) -> str | None:
    """Why a passing test is no fact about every row, or None when it is one."""
    if test.severity != "error":
        return f"its severity is {test.severity}, so a failure does not stop the build"
    if test.where is not None:
        return f"it checks only the rows where {test.where}"
    if _normalized(test.fail_calc) != "count(*)" or not _fails_on_any_failure(test.error_if):
        return f"its thresholds (fail_calc {test.fail_calc}, error_if {test.error_if}) tolerate failing rows"
    return None


def _threshold_unprovable(test: Test) -> str | None:
    """Why proving no row fails does not prove the test passes, or None."""
    if _normalized(test.fail_calc) != "count(*)":
        return f"it computes failures with fail_calc {test.fail_calc}"
    for condition in (test.warn_if, test.error_if):
        if _compare(0, condition) is not False:
            return f"its threshold {condition} is not met by zero failing rows"
    return None


def _fails_on_any_failure(condition: str) -> bool:
    """Whether `condition` errors on one failing row and on every count above it."""
    match = _THRESHOLD.fullmatch(condition)
    return (
        match is not None and match.group(1) in {"!=", "<>", ">", ">="}
        and _compare(0, condition) is False and _compare(1, condition) is True
    )


def _compare(failures: int, condition: str) -> bool | None:
    match = _THRESHOLD.fullmatch(condition)
    if match is None:
        return None
    operator, bound = match.group(1), int(match.group(2))
    return {
        "!=": failures != bound, "<>": failures != bound, ">": failures > bound, ">=": failures >= bound,
        "<": failures < bound, "<=": failures <= bound, "=": failures == bound, "==": failures == bound,
    }[operator]


def _normalized(text: str) -> str:
    return re.sub(r"\s+", "", text).lower()


def _column(name: object) -> str | None:
    """A plain or quoted column name; None for an expression."""
    if not isinstance(name, str):
        return None
    name = name.strip()
    if _IDENTIFIER.fullmatch(name):
        return name
    quoted = _QUOTED.fullmatch(name)
    return next((group for group in quoted.groups() if group), None) if quoted else None


def _accepted_values(values: object, quote: object) -> tuple[LiteralValue, ...] | None:
    """The literals dbt's accepted_values test compares with: each value quoted
    as a string, or with `quote: false`, its text read as a SQL literal."""
    if not isinstance(values, list) or not values:
        return None
    found: list[LiteralValue] = []
    for value in values:
        text = _jinja_text(value)
        if quote is not False:
            literal = LiteralValue(type="string", text=text)
        else:
            try:
                literal = literal_value(sqlglot.parse_one(text))
            except SqlglotError:
                return None
            if literal is None:
                return None
        if literal not in found:
            found.append(literal)
    return tuple(found)


def _jinja_text(value: object) -> str:
    """How Jinja prints a YAML value inside `'{{ value }}'`."""
    return str(value)


def _resolve_call(text: object, depends_on: tuple[str, ...], relations: Mapping[str, Relation]) -> str | None:
    """The relation a `ref(...)` or `source(...)` call written in `text` names,
    looked up among `depends_on` only: dbt resolved it there."""
    if not isinstance(text, str):
        return None
    match = _CALL.search(text)
    if match is None:
        return None
    try:
        call = ast.parse(match.group(0), mode="eval").body
    except SyntaxError:
        return None
    if not isinstance(call, ast.Call) or not all(isinstance(argument, ast.Constant) for argument in call.args):
        return None
    arguments = tuple(str(argument.value) for argument in call.args if isinstance(argument, ast.Constant))
    options: dict[str, object] = {
        keyword.arg: keyword.value.value for keyword in call.keywords
        if keyword.arg is not None and isinstance(keyword.value, ast.Constant)
    }
    return resolve(match.group(1), arguments, options, depends_on, relations)


def resolve(
    function: str, arguments: tuple[str, ...], options: Mapping[str, object], depends_on: tuple[str, ...],
    relations: Mapping[str, Relation],
) -> str | None:
    """The unique id among `depends_on` a `ref` or `source` call resolves to, or None."""
    candidates = [relations[node] for node in depends_on if node in relations]
    match function, arguments:
        case "source", (source_name, name):
            found = [r for r in candidates if r.resource_type == "source" and r.source_name == source_name and r.name == name]
        case "ref", (name,) | (_, name):
            package = arguments[0] if len(arguments) == 2 else None
            version = options.get("v", options.get("version"))
            found = [
                r for r in candidates
                if r.resource_type != "source" and r.name == name and (package is None or r.package_name == package)
                and (version is None or r.version == str(version))
            ]
        case _:
            return None
    return found[0].unique_id if len(found) == 1 else None


def _constraints(relation: Relation, manifest: Manifest) -> Iterator[Expectation]:
    for index, constraint in enumerate(relation.constraints):
        kind: PropertyKind
        match constraint.type:
            case "not_null":
                kind = "not_null"
            case "unique":
                kind = "unique"
            case "primary_key":
                kind = "key"
            case "foreign_key":
                kind = "coverage"
            case _:
                continue  # A check or custom constraint states no Property.
        if not relation.contract_enforced:
            not_a_fact = "the model's contract is not enforced"
        elif relation.materialized not in _CONSTRAINED_MATERIALIZATIONS:
            not_a_fact = f"constraints are not applied to a {relation.materialized} materialization"
        else:
            not_a_fact = None
        base = Expectation(
            f"{relation.unique_id}.constraint.{index}",
            f"{constraint.type} constraint on {relation.name}({', '.join(constraint.columns)})",
            "constraint", relation.unique_id, relation.patch_path or relation.original_file_path, asserted=None, declared=None,
        )
        if not constraint.columns:
            yield replace(base, asserted=None, declared=None, unprovable="it names no columns")
            continue
        if kind != "coverage":
            yield replace(base, asserted=kind, declared=kind, columns=constraint.columns, not_a_fact=not_a_fact)
            continue
        target, target_columns = _foreign_key_target(constraint, relation, manifest)
        if target is None or len(target_columns) != len(constraint.columns):
            yield replace(base, asserted=None, declared=None, unprovable="its referenced relation or columns cannot be resolved")
            continue
        yield replace(
            base, asserted=kind, declared=kind, columns=constraint.columns, referenced=target, referenced_columns=target_columns,
            not_a_fact=not_a_fact,
        )


def _foreign_key_target(constraint: Constraint, relation: Relation, manifest: Manifest) -> tuple[str | None, tuple[str, ...]]:
    if constraint.to is not None:
        return _resolve_call(constraint.to, relation.depends_on, manifest.relations) or _resolve_call(
            constraint.to, tuple(manifest.relations), manifest.relations
        ), constraint.to_columns
    # An older foreign key's expression is raw SQL: `relation (column, ...)`.
    match = re.fullmatch(r"\s*(.+?)\s*\(([^()]*)\)\s*", constraint.expression or "")
    if match is None:
        return None, ()
    name = _canonical(match.group(1))
    found = [r.unique_id for r in manifest.relations.values() if r.relation_name is not None and _canonical(r.relation_name) == name]
    columns = tuple(column for part in match.group(2).split(",") if (column := _column(part)) is not None)
    return (found[0] if len(found) == 1 else None), columns


def _canonical(name: str) -> str:
    return re.sub(r'["`\[\]\s]', "", name).lower()
