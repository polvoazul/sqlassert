"""Analysis-scoped memoization and evidence for Python property functions."""

from __future__ import annotations

import sys
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, fields
from enum import IntEnum
from functools import wraps
from inspect import Parameter, signature

from sqlassert import ir
from sqlassert.diagnostics import ALWAYS_NULL_COLUMN, DUPLICATE_DECLARATION, UNSUPPORTED_CONSTRUCT, Diagnostic, quoted
from sqlassert.properties import Property
from sqlassert.reporting import ASSERTED_KINDS, AssertionReport, Outcome, Report, Step

class _NoMembers(dict):
    """The empty `members` every Result without members shares. Typed
    `Mapping`, so nothing adds to it; a dict, so `dataclasses.asdict` copies a
    Report as it copies any dict (a mappingproxy cannot be copied)."""

    __slots__ = ()
    __hash__ = object.__hash__  # a dataclass field default must be hashable


_NO_MEMBERS: Mapping = _NoMembers()


@dataclass(eq=False, slots=True)
class Result[T]:
    """A property function's value and evidence, including collection members.

    An Arena keeps every Result it computes, millions on a large project:
    slots, and no premises or members allocated when there are none."""

    value: T
    reason: str
    subjects: tuple[object, ...] = ()
    premises: Sequence[Result] = ()
    kind: str = "structural"
    members: Mapping = _NO_MEMBERS

    def __bool__(self) -> bool:
        raise TypeError("Use .value to inspect a result, or & and | to compose Boolean evidence")

    def __and__(self: Result[bool], other: Result[bool]) -> Result[bool]:
        return all_of((self, other))

    def __or__(self: Result[bool], other: Result[bool]) -> Result[bool]:
        return any_of((self, other))

    def explain(self) -> str:
        """Render the evidence, referring back to shared premises by number.

        Under an UNKNOWN result, a PROVED premise is one line: what failed is
        what matters, so its proof is not repeated. A PROVED result shows its
        whole proof."""
        lines: list[str] = []
        seen: dict[Result, int] = {}
        folded = self.value is False

        def visit(result: Result, depth: int) -> None:
            indent = "  " * depth
            result, names = _folded(result)
            if result in seen:
                lines.append(f"{indent}see #{seen[result]}")
                return
            seen[result] = len(seen) + 1
            match result.value:
                case True:
                    state = "PROVED"
                case False:
                    state = "UNKNOWN"
                case _:
                    state = "VALUE"
            locations = []
            for subject in result.subjects:
                match subject:
                    case ir.Node(origin=origin):
                        locations.append(origin)
                    case _:
                        pass  # Property arguments may also be sets and other plain values.
            sources = "; ".join(
                _cited(origin.detail) + (f" (line {origin.line})" if origin.line is not None else "")
                for origin in dict.fromkeys(locations)
            )
            suffix = f" — {sources}" if sources else ""
            lines.append(f"{indent}#{seen[result]} {state}: {': '.join((*names, result.reason))}{suffix}")
            if folded and result.value is True:
                return
            for premise in result.premises:
                visit(premise, depth + 1)

        visit(self, 0)
        return "\n".join(lines)


def _folded(result: Result) -> tuple[Result, tuple[str, ...]]:
    """The line a result is shown as: an analysis's own line (`claim`), or
    "one of"/"each of" over a single premise, folds into that premise, and a
    result into its one premise when that says the same thing about a
    relation further down."""
    names: list[str] = []
    while len(result.premises) == 1:
        premise = result.premises[0]
        generic = result.reason in {"Each of these is needed", "One of these suffices"}
        if result.kind == "claim" or generic or (premise.reason == result.reason and premise.value == result.value):
            if result.kind == "claim" and result.reason not in names:
                names.append(result.reason)  # The analysis's name stays on the line it folds into.
            result = premise
        else:
            break
    return result, tuple(names)


def _cited(detail: str) -> str:
    """How evidence cites an Origin: a CREATE statement by its first words
    (`CREATE TABLE users`), not its whole text on every line that cites it."""
    if detail.startswith("CREATE "):
        return detail.split(" (", 1)[0].split(" AS ", 1)[0]
    return detail


def unknown(reason: str, *subjects: object) -> Result[bool]:
    return Result(False, reason, subjects, kind="unknown")


def all_of(results: Iterable[Result[bool]]) -> Result[bool]:
    premises = list(results)
    return Result(all(_boolean_values(premises)), "Each of these is needed", premises=premises, kind="all")


def any_of(results: Iterable[Result[bool]]) -> Result[bool]:
    premises = list(results)
    return Result(any(_boolean_values(premises)), "One of these suffices", premises=premises, kind="any")


def _boolean_values(results):
    values = []
    for result in results:
        match result.value:
            case True | False:
                values.append(result.value)
            case _:
                raise TypeError("Boolean composition requires Result[bool]")
    return values


_active: ContextVar[Arena] = ContextVar("property_analysis")
# Each Property class's evaluator: the analysis function that proves it.
evaluators: dict[type[Property], Callable[..., Result[bool]]] = {}


def cache(function):
    """Memoize only within the active analysis, using normalized arguments."""
    parameters = signature(function)
    count = len(parameters.parameters)
    positional = all(each.kind is Parameter.POSITIONAL_OR_KEYWORD for each in parameters.parameters.values())

    @wraps(function)
    def cached(*args, **kwargs):
        arena = current_arena()
        if positional and not kwargs and len(args) == count:
            key = (function, args)
        else:
            bound = parameters.bind(*args, **kwargs)
            bound.apply_defaults()
            key = (function, tuple(bound.arguments.values()))
        if key in arena.cache:
            return arena.cache[key]
        if key in arena.evaluating:
            raise _cycle(cached.__name__)
        arena.evaluating.add(key)
        try:
            result = function(*args, **kwargs)
            arena.cache[key] = result
            return result
        finally:
            arena.evaluating.remove(key)

    return cached


def _cycle(name: str) -> RuntimeError:
    return RuntimeError(
        f"cyclic property dependency: {name}. This is an internal sqlassert bug, "
        "not a problem with the analyzed SQL: an analysis broke the Stratum order"
    )


class Stratum(IntEnum):
    """The order in which facts about one relation may use each other.

    An analysis about relation R may use any fact about R's inputs, but facts
    about R itself only at its own or a lower stratum. The IR's relations form a
    DAG, so this keeps the whole call graph acyclic: the memoized engine cannot
    compute mutually recursive facts, which would need a fixpoint.

    Comparisons come first: comparison types, directed lax equalities, and
    the constants a predicate fixes, all read from conjuncts. Unique Joins
    (and Exactly One Joins) follow, so a relation's Null Sources may use them.
    Equality Groups follow Null Sources, which strengthen lax equalities;
    dependencies also use Null Sources (a padded side's
    dependencies hold only when the join cannot pad an agreeing row) and Unique
    Joins; closure uses dependencies and non-nullness; Unique Sets and
    Functional Dependency assertions are closure questions; Foreign Keys use
    Unique Sets. Enumerated Domains come last: they read equality groups and,
    for a CASE's unreachable ELSE, non-nullness. A cycle is an internal sqlassert bug, not a problem
    with the analyzed SQL.
    """

    COMPARISON = 5
    UNIQUE_JOIN = 10
    NON_NULL = 20
    EQUALITY_GROUP = 25
    FUNCTIONAL_DEPENDENCY = 30
    CLOSURE = 40
    UNIQUE_SET = 50
    FOREIGN_KEY = 60
    DOMAIN = 70


def analysis(stratum: Stratum, evaluates: type[Property] | None = None):
    """Cache and name an analysis function. One that `evaluates` a Property
    takes that Property's fields as its parameters, and accepted Knowledge of
    the Property stands in for its body."""

    def decorate(function):
        parameters = signature(function)
        names = tuple(parameters.parameters)
        # Arguments given positionally, all of them, need no binding: the common call.
        positional = all(each.kind is Parameter.POSITIONAL_OR_KEYWORD for each in parameters.parameters.values())

        # One frame per call, the Stratum check before the cache lookup, so a
        # cached result cannot bypass it and deep chains of views stay within
        # Python's recursion limit.
        @wraps(function)
        def checked(*args, **kwargs):
            if positional and not kwargs and len(args) == len(names):
                arguments = args
            else:
                bound = parameters.bind(*args, **kwargs)
                bound.apply_defaults()
                arguments = tuple(bound.arguments.values())
            arena = current_arena()
            relation = _subject_relation(arena.program, arguments)
            # The innermost active analysis about the same relation has the
            # lowest stratum of those active about it: checking it checks them all.
            active = arena.active.get(relation) if relation is not None else None
            if active:
                active_stratum, name = active[-1]
                assert stratum <= active_stratum, (
                    f"{function.__name__} ({stratum.name}) called from {name} ({active_stratum.name}) "
                    "about the same relation: a fact may only use facts at its own or a lower stratum"
                )
            key = (function, arguments)
            if key in arena.cache:
                return arena.cache[key]
            if key in arena.evaluating:
                raise _cycle(function.__name__)
            arena.evaluating.add(key)
            if relation is not None:
                arena.active.setdefault(relation, []).append((stratum, function.__name__))
            try:
                accepted = arena.accepted.get(evaluates(**dict(zip(names, arguments))), ()) if evaluates is not None else ()
                result = any_of(accepted) if accepted else function(*args, **kwargs)
                claim = Result(result.value, function.__name__, arguments, [result], "claim", result.members)
                arena.cache[key] = claim
                return claim
            finally:
                if relation is not None:
                    arena.active[relation].pop()
                arena.evaluating.remove(key)

        checked.stratum = stratum  # ty: ignore[missing-attribute]
        if evaluates is not None:
            assert evaluates not in evaluators, f"{evaluates.__name__} already has an evaluator"
            evaluators[evaluates] = checked
        return checked

    return decorate


def _subject_relation(program: ir.Program, arguments: Iterable[object]) -> ir.RelationExpr | None:
    """The relation an analysis call is about: its first argument that names one."""
    for argument in arguments:
        match argument:
            case ir.RelationExpr():
                return argument
            case ir.OutputColumn():
                return program.column_to_parent_relation_index.get(argument)
            case frozenset() | tuple():
                return program.relation_of(frozenset(argument))
            case Result(value=value) if isinstance(getattr(value, "relation", None), ir.RelationExpr):
                return value.relation
            case _:
                pass  # Scalar expressions and plain values are not about one relation.
    return None


def current_arena() -> Arena:
    return _active.get()


# The most column combinations of one size a search tries (`Arena.within_budget`).
DEFAULT_SEARCH_BUDGET = 20_000


class Arena:
    """One immutable program's knowledge, memoized values, and evidence graph.

    `search_budget` bounds every search over combinations of a relation's
    columns, whose number grows faster than its columns: a search of one size
    tries them only when there are at most that many (0: no bound). What a
    search skipped is in `over_budget`, for the caller to warn about."""

    def __init__(self, program: ir.Program, knowledge: tuple[Property, ...], search_budget: int = DEFAULT_SEARCH_BUDGET):
        assert search_budget >= 0, "a search budget is a count, 0 for none"
        self.search_budget = search_budget
        # Each relation a search skipped combinations of: the smallest size skipped, and how many there were.
        self.over_budget: dict[ir.RelationExpr, tuple[int, int]] = {}
        self.cache: dict[tuple, object] = {}
        self.evaluating: set[tuple] = set()
        # The analyses in progress about each relation, innermost last: their strata never rise.
        self.active: dict[ir.RelationExpr, list[tuple[Stratum, str]]] = {}
        # Each accepted claim's evidence, under every Property class it is an instance of.
        self.accepted: dict[Property, tuple[Result[bool], ...]] = {}
        self.program = program
        self.knowledge = (*knowledge, *program.declarations)
        # Schema Knowledge is accepted; Property Declarations are the author's trusted claims.
        sources = [("Accepted", item) for item in knowledge] + [("Declared", item) for item in program.declarations]
        for label, item in sources:
            values = tuple(getattr(item, field.name) for field in fields(item))
            subjects = []
            for value in values:
                match value:
                    case frozenset() | set():
                        # In program order: a set iterates in an order that changes from run to run.
                        order = program.node_order
                        subjects.extend(sorted(value, key=lambda node: order.get(node, len(order))))
                    case list() | tuple():
                        subjects.extend(value)
                    case _:
                        subjects.append(value)
            evidence = Result(True, f"{label} {type(item).__name__}", (item, *subjects), kind="accepted")
            for cls in Property._subclasses:
                if isinstance(item, cls):
                    # A Foreign Key is also Referential Coverage over the same columns.
                    claim = cls(**{field.name: getattr(item, field.name) for field in fields(cls)})
                    self.accepted[claim] = (*self.accepted.get(claim, ()), evidence)

    def accepted_evidence(self, item: Property) -> tuple[Result[bool], ...]:
        """The evidence accepting `item` as Knowledge, empty when it is not."""
        return self.accepted.get(item, ())

    def prove(self, property: Property) -> Result[bool]:
        return evaluators[type(property)](**{field.name: getattr(property, field.name) for field in fields(property)})

    def within_budget(self, relation: ir.RelationExpr, size: int, count: int) -> bool:
        """Whether a search may try `count` combinations of `size` columns of
        `relation`; when not, the skip is recorded. A search that skips a size
        skips every larger one, whose combinations are more."""
        if not self.search_budget or count <= self.search_budget:
            return True
        skipped = self.over_budget.get(relation)
        if skipped is None or size < skipped[0]:
            self.over_budget[relation] = (size, count)
        return False


# Deep enough for a chain of thousands of views or CTEs (`Engine.session`).
_RECURSION_LIMIT = 100_000


class Engine:
    @contextmanager
    def session(
        self, program: ir.Program, knowledge: tuple[Property, ...] = (), *, search_budget: int = DEFAULT_SEARCH_BUDGET,
    ) -> Generator[Arena]:
        with self.entered(Arena(program, knowledge, search_budget)) as arena:
            yield arena

    @contextmanager
    def entered(self, arena: Arena) -> Generator[Arena]:
        """Analyze in `arena` again: what it proved before stays cached, as
        the program is immutable."""
        assert _active.get(None) is None, "An analysis arena is already active"
        # Importing registers analysis functions; inference remains in rules/.
        from sqlassert.rules import domain, equality, exactly_one, foreign_key, join_cardinality, nullability, uniqueness  # noqa: F401

        token = _active.set(arena)
        # An analysis recurses through every relation below the one it is about,
        # about 25 frames per view or CTE, so Python's default limit of 1000 stops
        # a chain of about 40. Python 3.13 keeps pure-Python calls off the C stack
        # and guards the C recursion separately, so a high limit is safe.
        limit = sys.getrecursionlimit()
        sys.setrecursionlimit(max(limit, _RECURSION_LIMIT))
        try:
            yield arena
        finally:
            sys.setrecursionlimit(limit)
            _active.reset(token)

    def run(
        self, program: ir.Program, knowledge: tuple[Property, ...] = (), diagnostics: tuple[Diagnostic, ...] = (),
        warnings: tuple[Diagnostic, ...] = (),
    ) -> Report:
        return self.run_in(Arena(program, knowledge), diagnostics, warnings)

    def run_in(self, arena: Arena, diagnostics: tuple[Diagnostic, ...] = (), warnings: tuple[Diagnostic, ...] = ()) -> Report:
        """`run` in `arena`, which keeps what it proved for later analysis of the same program."""
        from sqlassert.rules.domain import always_null_columns

        program = arena.program
        with self.entered(arena):
            assertions = []
            found = list(warnings)
            always_null: set[ir.OutputColumn] = set()
            duplicated = any(diagnostic.code == DUPLICATE_DECLARATION for diagnostic in diagnostics)
            for index, assertion in enumerate(program.assertions, 1):
                evidence = arena.prove(assertion.property)
                if duplicated:
                    evidence = evidence & unknown("Duplicate declarations prevent accepting a proof", assertion)
                unsupported = None if evidence.value else _unsupported_reached(program, assertion.property)
                assertions.append(AssertionReport(
                    f"assert_{index}", Outcome.PROVED if evidence.value else Outcome.UNKNOWN, assertion.origin,
                    ASSERTED_KINDS[type(assertion.property)], evidence, unsupported,
                    None if evidence.value else _explanation(assertion.property),
                ))
                if evidence.value:
                    # NULL is exempt from the Property, so a column that is always NULL satisfies it: say so, once.
                    kind = ASSERTED_KINDS[type(assertion.property)].upper().replace("-", " ")
                    for column in always_null_columns(assertion.property):
                        if column not in always_null:
                            always_null.add(column)
                            found.append(Diagnostic(
                                ALWAYS_NULL_COLUMN, f"{quoted(column.name)} is always NULL, so this {kind} holds trivially: no non-null value of it is possible",
                                assertion.origin,
                            ))
                if unsupported is not None:
                    found.append(Diagnostic(
                        UNSUPPORTED_CONSTRUCT, f"{unsupported} is not supported by sqlassert yet, which may be why this assertion is UNKNOWN",
                        assertion.origin,
                    ))
            return Report(tuple(assertions), tuple(diagnostics), tuple(found))


def _explanation(property: Property) -> Step | None:
    """Why an UNKNOWN assertion is UNKNOWN, down to its Causes (`rules/causes`)."""
    from sqlassert.rules.causes import explain

    return explain(property)


def _unsupported_reached(program: ir.Program, property: Property) -> str | None:
    """The first construct sqlassert does not support yet that `property`'s
    proof depends on: reached from its columns through the expressions that
    compute them, and from their relations through those relations' inputs.
    Sibling columns are not followed, so a window function beside an
    asserted column is not blamed for it."""
    unsupported = program.unsupported_constructs
    if not unsupported:
        return None
    seen: set[int] = set()
    pending: list[ir.Node] = []
    for item in fields(property):
        value = getattr(property, item.name)
        pending.extend(value if isinstance(value, frozenset | tuple) else (value,))
    while pending:
        node = pending.pop()
        if not isinstance(node, ir.Node) or id(node) in seen:
            continue
        seen.add(id(node))
        if id(node) in unsupported:
            return unsupported[id(node)]
        match node:
            case ir.OutputColumn():
                pending.append(node.scalar_expr)
                pending.append(node.get_relation(program))
            case ir.ColumnRef(column=column):
                pending.append(column)
            case ir.ScalarExpr():
                pending.extend(ir.children(node))
            case ir.RelationExpr():
                pending.extend(child for child in ir.children(node) if isinstance(child, ir.RelationExpr | ir.ScalarExpr))
            case _:
                pass
    return None
