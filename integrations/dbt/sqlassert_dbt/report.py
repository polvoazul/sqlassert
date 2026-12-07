"""What analyzing a dbt project found, as plain values, and its text rendering.

Every item has a `Location` (a project-relative path and a line when known),
so each maps onto a `check` finding: a path, a line, a code, a message, and a
severity.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Literal

import yaml

from sqlassert.check import EXIT_FINDINGS, EXIT_OK
from sqlassert.reporting import Outcome
from sqlassert.rewrites import SuggestType


@dataclass(frozen=True)
class Location:
    path: str
    line: int | None = None

    def __str__(self) -> str:
        return self.path if self.line is None else f"{self.path}:{self.line}"


class Status(Enum):
    PROVED = "proved"
    NOT_PROVED = "not proved"


@dataclass(frozen=True)
class TestOutcome:
    """A dbt test or contract constraint, checked against its model's SQL.

    A PROVED test can never fail, so dbt may skip it; a NOT_PROVED one still
    carries coverage only the warehouse run gives. `reason` says why it was
    not proved; `explanation` is the proof or the failed attempt.
    """

    unique_id: str
    name: str
    kind: Literal["test", "constraint"]
    model: str
    location: Location
    status: Status
    reason: str = ""
    explanation: str = ""

    @property
    def skippable(self) -> bool:
        return self.kind == "test" and self.status is Status.PROVED


@dataclass(frozen=True)
class MarkerOutcome:
    """A Property Marker written in a model file. `location` is the model file
    when its line is known, else the compiled file and its line."""

    model: str
    location: Location
    marker: str
    outcome: Outcome
    explanation: str = ""


@dataclass(frozen=True)
class Problem:
    """A Diagnostic: a part of the project analysis could not model. A warning
    names a fact a connection or the project could supply; it never fails. An
    error fails the check: a model whose own markers went unchecked."""

    code: str
    message: str
    severity: Literal["error", "warning"]
    location: Location | None = None
    model: str | None = None


@dataclass(frozen=True)
class DbtReport:
    dialect: str | None
    tests: tuple[TestOutcome, ...] = ()
    markers: tuple[MarkerOutcome, ...] = ()
    problems: tuple[Problem, ...] = ()

    @property
    def failed(self) -> bool:
        """A marker not proved, or an error. Tests not proved do not fail it:
        the warehouse run still checks them."""
        return any(marker.outcome is Outcome.UNKNOWN for marker in self.markers) or any(
            problem.severity == "error" for problem in self.problems
        )


@dataclass(frozen=True)
class SchemaTest:
    """A schema.yml data test: `entry` under its column, or under the model
    for a test of several columns. `kind` is the Property it states, as
    Expectations name them ("unique", "key", "not_null", "enum"); `entry` is
    YAML (`schema_entry`)."""

    kind: str
    columns: tuple[str, ...]
    entry: str

    @property
    def column(self) -> str | None:
        return self.columns[0] if len(self.columns) == 1 else None


def schema_entry(test: str | dict[str, object]) -> str:
    """A data test as one schema.yml list item's YAML: its name, or its name
    and arguments, each written so it reads back as given (`a: b`, `null`)."""
    if isinstance(test, str):
        return _yaml(test)
    ((name, arguments),) = test.items()
    return f"{_yaml(name)}: {_yaml(arguments)}"


def needs_quoting(name: str) -> bool:
    """Whether dbt must quote column `name` in a test's SQL: it is no plain identifier."""
    return re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) is None


def _yaml(value: object) -> str:
    """`value` as flow YAML on one line."""
    return yaml.safe_dump(value, default_flow_style=True, sort_keys=False, width=math.inf).removesuffix("\n...\n").strip()


@dataclass(frozen=True)
class ModelSuggestion:
    """What `sqlassert suggest` finds in a model's SQL, by `suggest_type`: a
    rewrite a proof justifies (with a caveat when a column's type changes), a marker that will be PROVED, or a hazard: a
    result the SQL leaves unspecified. `location` is the model file's line when
    known, else the compiled file's; `kind` names the rewrite, Property or
    concern; `text` is the marker to paste or the message; `diff` is a
    rewrite's unified diff against the model's compiled SQL. A marker of the
    model's output may also have `schema_tests`: the schema.yml tests that
    state it of the model's table, to add to `schema_file` (None: the model
    has none yet)."""

    model: str
    location: Location
    suggest_type: str
    label: str
    kind: str
    text: str
    explanation: str = ""
    diff: str = ""
    schema_tests: tuple[SchemaTest, ...] = ()
    schema_file: str | None = None


@dataclass(frozen=True)
class SuggestReport:
    """`models` names every model analyzed, with suggestions or none."""

    dialect: str | None
    models: tuple[str, ...] = ()
    suggestions: tuple[ModelSuggestion, ...] = ()
    problems: tuple[Problem, ...] = ()

    @property
    def failed(self) -> bool:
        return any(problem.severity == "error" for problem in self.problems)


# How many warnings of one code are printed before the rest are suppressed.
DEFAULT_WARNING_LIMIT = 10


@dataclass
class WarningLimit:
    """Prints at most `limit` warnings of each code (0: every one), then one
    line saying the rest are suppressed. Errors are always printed. One
    instance spans every block of a streamed listing."""

    limit: int = DEFAULT_WARNING_LIMIT
    seen: dict[str, int] = field(default_factory=dict)

    def lines(self, problem: Problem) -> list[str]:
        where = f"{problem.location}: " if problem.location is not None else ""
        line = f"{where}{problem.severity} {problem.code}: {problem.message}"
        if problem.severity == "error" or not self.limit:
            return [line]
        count = self.seen[problem.code] = self.seen.get(problem.code, 0) + 1
        if count <= self.limit:
            return [line]
        if count == self.limit + 1:
            return [f"warning: suppressing further '{problem.code}' warnings (--warning-limit 0 prints every one)"]
        return []

    @property
    def suppressed(self) -> int:
        return sum(max(0, count - self.limit) for count in self.seen.values()) if self.limit else 0


def format_suggestions(report: SuggestReport, *, explain: bool = False, schema_yaml: bool = False) -> str:
    """The models' blocks, then the summary."""
    limit = WarningLimit()
    return (
        format_suggestion_blocks(report, explain=explain, limit=limit, schema_yaml=schema_yaml)
        + format_suggestion_summary(report, limit, schema_yaml=schema_yaml)
    )


def _as_yaml(item: ModelSuggestion, schema_yaml: bool) -> bool:
    """Whether `item` is listed as schema.yml tests instead of a row."""
    return schema_yaml and bool(item.schema_tests)


def format_suggestion_blocks(
    report: SuggestReport, *, explain: bool = False, limit: WarningLimit | None = None, schema_yaml: bool = False,
) -> str:
    """One block per model, each suggestion one aligned row (a rewrite's diff
    against the compiled SQL under it), then the report's warnings and
    errors; each block ends in a blank line, so blocks printed as models
    finish read as one listing. Under `schema_yaml`, a marker of the model's
    output that schema.yml tests state is listed in a schema.yml fragment
    after the rows instead, its evidence as comments."""
    lines: list[str] = []
    for model in report.models:
        items = [item for item in report.suggestions if item.model == model]
        if not items:
            lines.append(f"{model}: nothing to suggest")
            continue
        lines.append(f"{model}:")
        listed = [item for item in items if not _as_yaml(item, schema_yaml)]
        rows = [(str(item.location), item.suggest_type, item.label, item.kind, item.text) for item in listed]
        widths = [max((len(row[i]) for row in rows), default=0) for i in range(4)]
        for row, item in zip(rows, listed):
            lines.append("  " + "  ".join(cell.ljust(width) for cell, width in zip(row[:4], widths)) + "  " + row[4])
            lines.extend("      " + line for line in item.diff.splitlines())
            if explain and item.explanation:
                lines.extend("      " + line for line in item.explanation.splitlines())
        lines.extend(_schema_fragment(model, [item for item in items if _as_yaml(item, schema_yaml)], explain))
    limit = limit or WarningLimit(0)
    for problem in report.problems:
        lines.extend(limit.lines(problem))
    return "".join(line + "\n" for line in lines) + ("\n" if lines else "")


def _schema_fragment(model: str, items: list[ModelSuggestion], explain: bool) -> list[str]:
    """The schema.yml lines adding `items`' tests to `model`, indented under a
    header naming the file to add them to."""
    if not items:
        return []
    where = next((item.schema_file for item in items if item.schema_file), None)
    model_tests: list[tuple[SchemaTest, str]] = []
    column_tests: dict[str, list[tuple[SchemaTest, str]]] = {}
    for test, explanation in _distinct_tests(items).items():
        if test.column is None:
            model_tests.append((test, explanation))
        else:
            column_tests.setdefault(test.column, []).append((test, explanation))

    def entries(tests: list[tuple[SchemaTest, str]], indent: str) -> list[str]:
        found = []
        for test, explanation in tests:
            found.append(f"{indent}- {test.entry}")
            if explain and explanation:
                found.extend(f"{indent}  # {line}" for line in explanation.splitlines())
        return found

    header = f"  add to {where}:" if where else "  add to a schema.yml (none describes the model yet):"
    lines = [header, "    models:", f"      - name: {_yaml(model)}"]
    if model_tests:
        lines += ["        data_tests:", *entries(model_tests, "          ")]
    if column_tests:
        lines.append("        columns:")
        for column, tests in column_tests.items():
            lines.append(f"          - name: {_yaml(column)}")
            if needs_quoting(column):
                lines.append("            quote: true")
            lines += ["            data_tests:", *entries(tests, "              ")]
    return lines


def _distinct_tests(items: list[ModelSuggestion]) -> dict[SchemaTest, str]:
    """The tests of `items`, each once (two keys sharing a column each need
    its not_null; dbt rejects a test declared twice), with the explanation
    of the first item stating it."""
    found: dict[SchemaTest, str] = {}
    for item in items:
        for test in item.schema_tests:
            found.setdefault(test, item.explanation)
    return found


def format_suggestion_summary(report: SuggestReport, limit: WarningLimit | None = None, *, schema_yaml: bool = False) -> str:
    listed = [item for item in report.suggestions if not _as_yaml(item, schema_yaml)]
    counts = {kind: sum(item.suggest_type == kind.value for item in listed) for kind in SuggestType}
    tests = sum(
        len(_distinct_tests([item for item in report.suggestions if item.model == model and _as_yaml(item, schema_yaml)]))
        for model in report.models
    )
    return (
        f"{counts[SuggestType.REWRITE]} rewrites, {counts[SuggestType.REWRITE_WITH_CAVEAT]} rewrites with caveat, "
        f"{counts[SuggestType.MARKER]} markers, {f'{tests} schema.yml tests, ' if schema_yaml else ''}"
        f"{counts[SuggestType.HAZARD]} hazards in {len(report.models)} models, "
        f"{sum(p.severity == 'error' for p in report.problems)} errors, "
        f"{sum(p.severity == 'warning' for p in report.problems)} warnings{_suppressed(limit)}\n"
    )


def _suppressed(limit: WarningLimit | None) -> str:
    return f" ({limit.suppressed} suppressed)" if limit is not None and limit.suppressed else ""


def exit_code(report: DbtReport, *, require_proved: bool = False) -> int:
    """`EXIT_FINDINGS` when the report failed or, under `require_proved`, a
    test is not proved: for a project whose every test the SQL must back."""
    unproved = require_proved and any(test.kind == "test" and test.status is Status.NOT_PROVED for test in report.tests)
    return EXIT_FINDINGS if report.failed or unproved else EXIT_OK


def format_text(report: DbtReport, *, explain: bool = False, warning_limit: int = DEFAULT_WARNING_LIMIT) -> str:
    lines: list[str] = []
    limit = WarningLimit(warning_limit)

    def evidence(text: str) -> None:
        if explain and text:
            lines.extend("    " + line for line in text.splitlines())

    for marker in report.markers:
        lines.append(f"{marker.location}: {marker.outcome.value.upper()} {marker.marker} ({marker.model})")
        if marker.outcome is Outcome.UNKNOWN or explain:
            evidence(marker.explanation)
    for problem in report.problems:
        lines.extend(limit.lines(problem))
    proved = [test for test in report.tests if test.status is Status.PROVED]
    unproved = [test for test in report.tests if test.status is Status.NOT_PROVED]
    if proved:
        lines.append("")
        lines.append("Proved statically (a test here can be skipped):")
        for test in proved:
            lines.append(f"  {test.location}  {test.name}  ({test.kind} on {test.model})")
            evidence(test.explanation)
    if unproved:
        lines.append("")
        lines.append("Not proved (the warehouse run still checks these):")
        for test in unproved:
            lines.append(f"  {test.location}  {test.name}  ({test.kind} on {test.model}): {test.reason}")
            evidence(test.explanation)
    markers_unknown = sum(marker.outcome is Outcome.UNKNOWN for marker in report.markers)
    lines.append("")
    lines.append(
        f"{len(proved)} proved, {len(unproved)} not proved, "
        f"{len(report.markers)} markers ({markers_unknown} unknown), "
        f"{sum(p.severity == 'error' for p in report.problems)} errors, {sum(p.severity == 'warning' for p in report.problems)} warnings"
        f"{_suppressed(limit)}"
    )
    return "\n".join(lines) + "\n"
