"""Builds one dialect's Builtins from the function table (`functions/table.py`).

Only the dialect being analyzed is resolved, once (`@cache`): its type names
go through SQLGlot into `ir.ValueTyping`s, and each entry's typing becomes a
function of the arguments' types (`ir.Builtin.typing`)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from functools import cache

from sqlglot import Expr, exp

from sqlassert import ir
from sqlassert.declared_types import declared_typing
from sqlassert.dialects import DialectSemantics, semantics
from sqlassert.functions.table import (
    CONSERVATIVE, FUNCTIONS, Absent, Common, FamilyOf, Function, Keep, OnArg, PerDialect, Properties, Shape, Target, Typing, Undecided,
    Unmodelled,
)

# What a decimal is after any function of it: its precision and scale are not
# claimed, so no type but another computed decimal's is the same.
_DECIMAL_EXPRESSION = ir.ValueTyping("DECIMAL EXPRESSION", False, True, True, family="decimal")


def key(expression: Expr) -> str:
    """The key of a call in the table: its SQLGlot node, or `Anonymous:<lowercase name>` for one SQLGlot does not know."""
    if isinstance(expression, exp.Anonymous):
        return f"Anonymous:{expression.name.lower()}"
    return type(expression).__name__


def call(dialect: str, expression: Expr) -> tuple[ir.Builtin, list[Expr]] | None:
    """The Builtin `expression` is a call of in the dialect, with the
    arguments it takes, or None when it is no function of its arguments the
    table models or types.

    A call that reads exactly the keys of one of the entry's signatures (and
    carries no other argument but those it `ignores`) is a call of the entry's
    property function. Any other call of a function with a result type is a
    call of a conservative Builtin over all its arguments."""
    if isinstance(expression, exp.Anonymous):
        return None  # A function SQLGlot does not know may be a user's or volatile: opaque, typed by `fixed_typing`.
    entry = _entries(dialect.lower(), semantics(dialect)).get(key(expression))
    if entry is None or not (entry.modelled or entry.typed):
        return None
    function = entry.function
    present = {name for name, value in expression.args.items() if _is_expression(value)}
    for signature in function.signatures:
        names = tuple(name.lstrip("*") for name in signature)
        if present - set(names) - set(function.ignores):
            continue
        values = [value for name in names for value in _values(expression.args.get(name))]
        if entry.modelled:
            builtin = entry.builtin(Shape(function.name, sum(not name.startswith("*") for name in signature), any(name.startswith("*") for name in signature)))
            if builtin.accepts(len(values)):
                return builtin, values
        elif entry.typed:
            return entry.conservative(Shape(function.name, len(values))), values
    if entry.typed:
        values = list(expression.iter_expressions())
        return entry.conservative(Shape(function.name, len(values))), values
    return None


def modelled(dialect: str, node: type[Expr]) -> bool:
    """Whether the dialect's table models the node's properties: a call of it is a function of its arguments."""
    entry = _entries(dialect.lower(), semantics(dialect)).get(node.__name__)
    return entry is not None and entry.modelled


def modelled_builtins(dialect: str, meaning: DialectSemantics) -> dict[type[Expr], tuple[ir.Builtin, tuple[str, ...]]]:
    """Each Builtin the dialect models, by the SQLGlot node it lowers from,
    with the argument keys its parameters come from (a list key in place of
    a variadic Builtin's repeated parameter), as `meaning`'s flags make it.
    `scripts/certify_dialects.py` probes each Builtin fact."""
    found: dict[type[Expr], tuple[ir.Builtin, tuple[str, ...]]] = {}
    for entry in _entries(dialect, meaning).values():
        function = entry.function
        if not entry.modelled or isinstance(function.node, str):
            continue
        signature = function.signatures[0]
        shape = Shape(function.name, sum(not name.startswith("*") for name in signature), any(name.startswith("*") for name in signature))
        found[function.node] = (entry.builtin(shape), tuple(name.lstrip("*") for name in signature))
    return found


def result_type(dialect: str, expression: Expr) -> exp.DataType | None:
    """The type the dialect fixes for a call of `expression`'s function whatever its arguments' types."""
    entry = _entries(dialect.lower(), semantics(dialect)).get(key(expression))
    if entry is None or not isinstance(entry.typing, str):
        return None
    return exp.DataType.build(entry.typing, dialect=dialect)


def fixed_typing(dialect: str, expression: Expr) -> ir.ValueTyping | None:
    """How a call of a function SQLGlot does not know compares, where the
    dialect fixes its result type (`Anonymous:<name>` in the table)."""
    kind = result_type(dialect, expression)
    return None if kind is None else declared_typing(kind, dialect)


def captured(function: ir.Builtin, target: ir.ValueTyping | None) -> ir.Builtin:
    """`function`, a CAST, typed by the target the call site names."""

    def typing(arguments: tuple[ir.Argument, ...]) -> tuple[ir.ValueTyping | None, str]:
        return target, "The type the CAST names"

    return replace(function, typing=typing, typed=True, typing_reads=())


def keyword(function: Function, dialect: str) -> Typing:
    """The typing the entry's keyword gives the dialect."""
    chosen = function.keywords[dialect]
    return chosen[0] if isinstance(chosen, tuple) else chosen


# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Entry:
    """One entry for one dialect."""

    function: Function
    properties: Properties
    typing: Typing
    meaning: DialectSemantics
    compiled: _Compiled
    _builtins: dict[tuple[Shape, bool], ir.Builtin] = field(default_factory=dict, compare=False, repr=False)

    @property
    def modelled(self) -> bool:
        """Whether its properties are known (not `CONSERVATIVE`)."""
        return self.properties is not CONSERVATIVE

    @property
    def typed(self) -> bool:
        """Whether the dialect gives it a result type, fixed or following its arguments."""
        return not isinstance(self.typing, Absent | Undecided | Unmodelled)

    def builtin(self, shape: Shape) -> ir.Builtin:
        return self._build(shape, self.properties)

    def conservative(self, shape: Shape) -> ir.Builtin:
        return self._build(shape, CONSERVATIVE)

    def _build(self, shape: Shape, properties: Properties) -> ir.Builtin:
        cached = self._builtins.get((shape, properties is CONSERVATIVE))
        if cached is None:
            cached = replace(
                properties(shape, self.meaning), typing=self.compiled.function, typed=self.typed, typing_reads=self.compiled.reads,
            )
            self._builtins[shape, properties is CONSERVATIVE] = cached
        return cached


@cache
def _entries(dialect: str, meaning: DialectSemantics) -> dict[str, _Entry]:
    """Every entry the table has for the dialect, by key. A dialect the table
    does not list decides nothing: its entries are undecided, and one whose
    properties differ by dialect is not modelled at all."""
    entries: dict[str, _Entry] = {}
    for function in FUNCTIONS:
        chosen = function.keywords.get(dialect)
        if isinstance(function.properties, PerDialect):
            if chosen is None:
                continue
            assert isinstance(chosen, tuple)
            typing, properties = chosen
        else:
            assert not isinstance(chosen, tuple)
            typing, properties = chosen if chosen is not None else Undecided(), function.properties
        _check_indices(function, typing)
        entries[function.key] = _Entry(function, properties, typing, meaning, _compile(typing, dialect))
    return entries


def _check_indices(function: Function, typing: Typing) -> None:
    """Every argument index a typing names is one a signature has."""
    arguments = max((len(signature) + any(name.startswith("*") for name in signature) for signature in function.signatures), default=0)
    for index in _indices(typing):
        assert index < arguments or any(name.startswith("*") for signature in function.signatures for name in signature), (
            f"{function.key}: argument {index} is in no signature"
        )


def _indices(typing: Typing) -> list[int]:
    match typing:
        case Keep(index) | FamilyOf(index):
            return [index]
        case OnArg(index, branches, otherwise):
            return [index, *(i for branch in (*branches.values(), otherwise) for i in _indices(branch))]
        case Common(indices):
            return list(indices)
        case _:
            return []


def _is_expression(value: object) -> bool:
    return isinstance(value, Expr) or isinstance(value, list) and any(isinstance(item, Expr) for item in value)


def _values(value: object) -> list[Expr]:
    if isinstance(value, Expr):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, Expr)]
    return []


# ---------------------------------------------------------------------------
# Typing: an entry's keyword as a function of the arguments' types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Compiled:
    function: ir.TypingFunction
    reads: tuple[int, ...]


def _compile(typing: Typing, dialect: str) -> _Compiled:
    match typing:
        case str():
            result = declared_typing(exp.DataType.build(typing, dialect=dialect), dialect)
            why = f"The type {typing} the dialect gives"
            return _Compiled(lambda arguments: (result, why), ())
        case Keep(index):
            return _Compiled(lambda arguments: _kept(arguments, index, lambda typing: typing, "The type of its argument"), (index,))
        case FamilyOf(index):
            return _Compiled(lambda arguments: _kept(arguments, index, _base, "The base type of its argument"), (index,))
        case OnArg(index, branches, otherwise):
            compiled = {family: _compile(branch, dialect) for family, branch in branches.items()}
            fallback = _compile(otherwise, dialect)

            def on_arg(arguments: tuple[ir.Argument, ...]) -> tuple[ir.ValueTyping | None, str]:
                argument = _argument(arguments, index)
                if argument.typing is None:
                    return None, "The argument its type follows has no known type"
                return compiled.get(_family(argument.typing), fallback).function(arguments)

            reads = dict.fromkeys((index, *(i for branch in (*compiled.values(), fallback) for i in branch.reads)))
            return _Compiled(on_arg, tuple(reads))
        case Common(indices):
            return _Compiled(lambda arguments: _common(arguments, indices), indices)
        case Unmodelled(reason):
            return _Compiled(lambda arguments: (None, reason.value), ())
        case Target() | Absent() | Undecided():
            return _Compiled(ir.untyped, ())
        case _:
            raise TypeError(f"not a typing: {typing!r}")


def _argument(arguments: tuple[ir.Argument, ...], index: int) -> ir.Argument:
    return arguments[index] if index < len(arguments) else ir.Argument()


def _kept(
    arguments: tuple[ir.Argument, ...], index: int, derive: Callable[[ir.ValueTyping], ir.ValueTyping], why: str,
) -> tuple[ir.ValueTyping | None, str]:
    typing = _argument(arguments, index).typing
    if typing is None:
        return None, "The argument its type follows has no known type"
    return derive(typing), why


def _family(typing: ir.ValueTyping) -> ir.TypeFamily | None:
    """The family `on_arg` branches on. A decimal literal, or an unsigned
    integer, has no family of its own but is an exact number that is no
    signed integer: a decimal."""
    if typing.family is not None:
        return typing.family
    if typing.exact_numeric and typing.integer is None:
        return "decimal"
    return None


def _base(typing: ir.ValueTyping) -> ir.ValueTyping:
    """`typing` with its parameters dropped: a decimal has no claimed
    precision or scale, a sized text no length."""
    if _family(typing) == "decimal":
        return _DECIMAL_EXPRESSION
    if typing.length is None and typing.precision is None and typing.scale is None and "(" not in typing.comparison_type:
        return typing
    return replace(typing, comparison_type=typing.comparison_type.split("(")[0].strip(), length=None, precision=None, scale=None)


def _common(arguments: tuple[ir.Argument, ...], indices: tuple[int, ...]) -> tuple[ir.ValueTyping | None, str]:
    """The type of a call that returns one of the arguments at `indices` (or
    NULL): the one they share (the NULLs take it); among integer types the
    widest, an integer type being all that every engine promotes them to; a
    string literal beside text compared by identity, or beside a date, time
    or timestamp, is that type. None when an argument has no known type, or
    the types differ (the Hazard `Mixed CASE types`)."""
    values = [argument for argument in (_argument(arguments, index) for index in indices) if not argument.null]
    literals = [value for value in values if value.literal is not None and value.literal.type == "string"]
    rest = [value for value in values if not any(value is literal for literal in literals)]
    typings = [value.typing for value in rest]
    if None in typings:
        return None, "A result has no known type"
    known = [typing for typing in typings if typing is not None]
    if not known:
        # Only NULLs and string literals: the literals' type.
        if not literals:
            return None, "Every result is NULL"
        return literals[0].typing, "Every result is a string literal"
    if literals and not all(typing.binary_text or typing.temporal for typing in known):
        return None, "A string literal beside a type that is not text compared by identity, nor a date or time"
    if len(set(known)) == 1:
        return known[0], "The results share a type"
    if known and all(typing.integer is not None for typing in known):
        return max(known, key=lambda typing: typing.integer or 0), "The results are integers: the widest"
    return None, "The results have different types"
