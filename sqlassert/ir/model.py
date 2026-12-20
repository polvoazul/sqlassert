"""Framework-independent relational intermediate representation.

The IR is an immutable semantic object graph. Nodes refer directly to other
nodes and carry no identifiers.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from copy import copy
from dataclasses import dataclass, field, fields
from functools import cached_property
from enum import Enum
from typing import TYPE_CHECKING, Literal, Protocol, assert_never, cast, dataclass_transform

from sqlassert.provenance import AttachmentSite, Origin

if TYPE_CHECKING:
    from sqlassert.properties import Property

type JoinKind = Literal["inner", "cross", "left", "right", "full", "semi", "anti"]
type SetOperator = Literal["union", "intersect", "except"]


@dataclass_transform(eq_default=False, frozen_default=True, kw_only_default=True)
class NodeMeta(type):
    """Turn every Node subclass into the same kind of semantic value.

    A node is the occurrence it stands for, so it equals only itself: two
    Aliases of one table, or two Output Columns named alike, are different
    nodes. A metaclass with `value_equality` makes its classes compare by
    class and fields instead (ADR 0002)."""

    _subclasses: list
    value_equality = False

    def __new__(metaclass, name, bases, namespace, *, abstract: bool = False):
        node_type = super().__new__(metaclass, name, bases, namespace)
        node_type = dataclass(frozen=True, eq=metaclass.value_equality, kw_only=True)(node_type)
        node_type.__ir_abstract__ = abstract
        node_type._subclasses = []
        if not abstract:
            for base in node_type.__mro__[1:]:
                match base:
                    case NodeMeta():
                        base._subclasses.append(node_type)
        return node_type

    def __call__(cls, *args, **kwargs):
        if getattr(cls, "__ir_abstract__", False):
            raise TypeError(f"cannot construct abstract IR node {cls.__name__}")
        return super().__call__(*args, **kwargs)


class Node(metaclass=NodeMeta, abstract=True):
    """An immutable semantic node with object-identity equality."""

    origin: Origin


class ScalarExpr(Node, abstract=True):
    """A scalar expression produced or consumed by a relational operation."""

    @property
    def closed(self) -> AnyScalar:
        """This node as one of the concrete ScalarExprs, to match exhaustively."""
        return cast(AnyScalar, self)


class _HasWritten(Protocol):
    @property
    def written(self) -> str | Callable[[], str]: ...


class Written:
    """A node whose `description` is the SQL it stands for. `written` is that
    text, or what renders it: lowering writes it out only when it is read."""

    @property
    def description(self: _HasWritten) -> str:
        if not isinstance(self.written, str):
            object.__setattr__(self, "written", self.written())
        assert isinstance(self.written, str)
        return self.written


class OpaqueExpression(ScalarExpr, Written):
    """An expression nothing is known about: not even which columns its value
    depends on. A user-defined or volatile function, an aggregate or window,
    a subquery, or a column that does not resolve.

    `typing` is how its values compare, where the type is known though the
    value is not: a `row_number()` window is an integer."""

    written: str | Callable[[], str]
    typing: ValueTyping | None = None


@dataclass(frozen=True)
class Argument:
    """What a Builtin's property and typing functions see of one argument (ADR
    0011): its `typing`, when known, and its `literal` value, when it is a
    literal; `null` when it is the NULL literal, which has no type of its
    own. None is unknown, and an unknown gives no property."""

    typing: ValueTyping | None = None
    literal: LiteralValue | None = None
    null: bool = False


@dataclass(frozen=True)
class CallProperties:
    """What a Builtin is in each of its arguments, for one call (ADR 0011).

    A `strict` argument makes the value NULL whenever it is NULL. The value is
    non-null whenever every `total` argument is non-null: all False means
    never NULL, and `total` None means it may be NULL even then (`n % 0` in
    DuckDB). Unless `total` is None, a strict argument is total.

    An argument the value `respects` equality in gives equal values for
    equal arguments, the others fixed; one it `reflects` equality in (is
    one-to-one in) gives different values for different arguments, the
    others fixed: `a + 1` over integers. Each relative to the equality the
    argument's and the value's types compare by. Values are assumed to stay
    in range, so how the dialect overflows does not matter (ADR 0007).

    `reason` says why, for explanations."""

    strict: tuple[bool, ...]
    total: tuple[bool, ...] | None
    respects: tuple[bool, ...]
    reflects: tuple[bool, ...]
    reason: str

    def __post_init__(self) -> None:
        count = len(self.strict)
        assert self.total is None or len(self.total) == count, "one total flag per argument"
        assert len(self.respects) == len(self.reflects) == count, "one respects and reflects flag per argument"
        assert self.total is None or all(total for strict, total in zip(self.strict, self.total) if strict), "a strict argument is total"


# A Builtin's properties as a function of what is known of its arguments and
# of the call's own typing (a CAST's target).
type PropertyFunction = Callable[[tuple[Argument, ...], ValueTyping | None], CallProperties]

# A Builtin's result type as a function of what is known of its arguments: the
# type, or None and why there is none.
type TypingFunction = Callable[[tuple[Argument, ...]], tuple[ValueTyping | None, str]]


def untyped(arguments: tuple[Argument, ...]) -> tuple[ValueTyping | None, str]:
    """The typing of a Builtin whose result type is not known."""
    return None, "sqlassert knows no result type for the function in this dialect"


@dataclass(frozen=True)
class Builtin:
    """A built-in operator or function whose behaviour is modelled: a pure
    function of its arguments' values, whose `properties` are a function of
    what is known of them (ADR 0011; a constant one when they are fixed,
    `Builtin.constant`). It takes `arity` arguments, or, when `variadic`, at
    least that many, the last parameter repeating.

    A `rejecting` parameter makes the value never TRUE (FALSE or NULL)
    whenever its argument is NULL, though perhaps not NULL: `x > ANY (...)`
    is FALSE over no rows. A strict parameter is one too, so only one that
    is not strict needs the flag; `()` when none does.

    With `true_only_if_argument` the value is TRUE only where its one
    argument is TRUE (`p IS TRUE`), so as a condition it rejects whatever
    that argument would.

    With `skips_null` the value is non-null whenever any argument is
    (`greatest` where it ignores NULLs), and it is not total.

    Its `typing` is the type of its value as a function of what is known of
    its arguments (`untyped` when the dialect gives it no result type), which
    `typed` says it is statically, and `typing_reads` the positions of the
    arguments it reads. A CAST's target is captured in a Builtin built for
    its call site (`functions.captured`), so `Call.arguments` stay values.
    A Builtin that is not `modelled` (a function sqlassert knows only as a
    pure function of its arguments, or a searched CASE) says nothing of its
    properties: explanations say sqlassert does not model it.
    """

    name: str
    arity: int
    properties: PropertyFunction
    variadic: bool = field(default=False, kw_only=True)
    rejecting: tuple[bool, ...] = field(default=(), kw_only=True)
    skips_null: bool = field(default=False, kw_only=True)
    true_only_if_argument: bool = field(default=False, kw_only=True)
    typing: TypingFunction = field(default=untyped, kw_only=True)
    typed: bool = field(default=False, kw_only=True)
    typing_reads: tuple[int, ...] = field(default=(), kw_only=True)
    modelled: bool = field(default=True, kw_only=True)

    def __post_init__(self) -> None:
        unknown = self.properties((Argument(),) * self.arity, None)
        assert len(unknown.strict) == self.arity, f"{self.name}: one property per argument"
        assert not self.rejecting or len(self.rejecting) == self.arity, f"{self.name}: one rejecting flag per parameter"
        assert not self.rejecting or not self.variadic, f"{self.name}: a variadic Builtin rejects through its strict arguments only"
        assert not self.skips_null or unknown.total is None, f"{self.name}: skipping NULLs, it is not total in each argument"
        assert not self.true_only_if_argument or self.arity == 1 and not self.variadic, f"{self.name}: TRUE only if its one argument is"

    @staticmethod
    def constant(
        name: str, strict: tuple[bool, ...], total: tuple[bool, ...] | None, *, repeated: tuple[bool, bool] | None = None,
        rejecting: tuple[bool, ...] = (), skips_null: bool = False, true_only_if_argument: bool = False,
    ) -> Builtin:
        """A Builtin whose strictness and totality are the same for every call,
        one flag of each per parameter, that respects equality in an argument
        compared by identity (as any pure function does: equal values are
        identical), and reflects it in none. With `repeated`, the (strict, total) flags of
        a last parameter that repeats any number of times, none included:
        `concat_ws(sep, value, ...)` is strict and total in `sep` alone."""
        assert total is None or len(total) == len(strict), f"{name}: one total flag per parameter"

        def properties(arguments: tuple[Argument, ...], result: ValueTyping | None) -> CallProperties:
            extra = len(arguments) - len(strict)
            repeated_strict, repeated_total = repeated or (False, False)
            return CallProperties(
                strict=strict + (repeated_strict,) * extra,
                total=None if total is None else total + (repeated_total,) * extra,
                respects=identity_arguments(arguments), reflects=(False,) * len(arguments),
                reason=f"{name} is one-to-one in no argument",
            )

        return Builtin(
            name, len(strict), properties, variadic=repeated is not None, rejecting=rejecting, skips_null=skips_null,
            true_only_if_argument=true_only_if_argument,
        )

    def accepts(self, count: int) -> bool:
        return count >= self.arity if self.variadic else count == self.arity


NO_KNOWN_TYPE = "A result has no known type"


def common_typing(arguments: Sequence[Argument]) -> tuple[ValueTyping | None, str]:
    """The type of an expression that returns one of `arguments` (or NULL): the
    one they share (the NULLs take it); among integer types the widest, an
    integer type being all that every engine promotes them to; a string
    literal beside text compared by identity, or beside a date, time or
    timestamp, is that type. None when an argument has no known type, or the
    types differ (the Hazard `Mixed CASE types`). NULLIF, a searched CASE or
    IF, COALESCE and a simple CASE all ask this."""
    values = [argument for argument in arguments if not argument.null]
    literals = [value for value in values if value.literal is not None and value.literal.type == "string"]
    rest = [value for value in values if not any(value is literal for literal in literals)]
    typings = [value.typing for value in rest]
    if None in typings:
        return None, NO_KNOWN_TYPE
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
    if all(typing.integer is not None for typing in known):
        return max(known, key=lambda typing: typing.integer or 0), "The results are integers: the widest"
    return None, "The results have different types"


def identity_arguments(arguments: tuple[Argument, ...]) -> tuple[bool, ...]:
    """Which arguments compare by identity: any pure function respects
    equality in those (ADR 0011)."""
    return tuple(argument.typing is not None and argument.typing.identity_comparison for argument in arguments)


# What a type is, for its casts (`CastTable`): the families a dialect's
# cast table classifies casts between, and `OnArg` branches on (the function
# table). The cast table has no entry for an interval, bytes, json, array,
# struct or geography: they cast only to their own type. A type in no family
# (an unsigned integer, CHAR, a map) casts only to its own type too.
type TypeFamily = Literal[
    "integer", "decimal", "float", "text", "boolean", "uuid", "date", "time", "timestamp", "timestamptz",
    "interval", "bytes", "json", "array", "struct", "geography",
]
# ADR 0009's three kinds of cast: values unchanged; values changed but
# different ones kept different; two values possibly made one.
type CastKind = Literal["widening", "injective", "lossy"]
# The target of a cast table entry: a family, or "sized text", a text type of
# declared length shorter than the value (`text -> sized text` is "widening"
# where such a cast keeps the value or raises, absent where it truncates).
type CastTarget = TypeFamily | Literal["sized text"]


@dataclass(frozen=True)
class ValueTyping:
    """How the values of a typed expression compare, as a column declared with
    that type would: its `comparison_type` (the type's SQL name, which two
    values of one type share), whether it is `binary_text` (text compared by
    identity: VARCHAR or TEXT in a dialect whose default collation is binary,
    `DialectSemantics.text_is_binary`), whether `identity_comparison` holds
    (equal values are identical: an integer, decimal, boolean, date, time,
    timestamp, UUID or binary text; not a float, `-0.0 = 0.0`, an interval, or
    text under a case-insensitive collation), whether it is `exact_numeric` (an
    integer or decimal), whether it is `floating` (REAL, FLOAT, DOUBLE), and
    its `integer` width rank when it is a signed integer type (TINYINT 0, up;
    unsigned types are none), whether it is `text` (any character type, in any
    collation the dialect ships as default), and whether it is `temporal` (a
    date, time or timestamp).

    For its casts (`CastTable`): its `family`, and the parameters that decide
    a cast within one: a text type's declared `length` (None: unsized), a
    decimal's `precision` and `scale`, a time or timestamp's fractional
    `precision` (None: not declared, the dialect's default). `casts` is the
    dialect's cast table, which a comparison with another type asks; None
    where no dialect made the type. An expression whose type is not known
    has no ValueTyping."""

    comparison_type: str
    binary_text: bool
    identity_comparison: bool
    exact_numeric: bool
    floating: bool = False
    integer: int | None = None
    text: bool = False
    temporal: bool = False
    family: TypeFamily | None = None
    length: int | None = None
    precision: int | None = None
    scale: int | None = None
    casts: CastTable | None = field(default=None, compare=False, repr=False)


# The digits of the largest value of each signed integer width rank
# (`ValueTyping.integer`: TINYINT 127 has 3), and the digits every value of
# that many digits fits in (TINYINT holds every 2-digit number).
_INTEGER_DIGITS = (3, 5, 7, 10, 19, 39, 77)
_INTEGER_FULL_DIGITS = (2, 4, 6, 9, 18, 38, 76)

# Which side a comparison of two families casts (`CastTable.compared`): the
# one earlier in its group, into the other's type. Text beside any other
# family is cast to it. Pairs in no group have no modelled common type.
_COERCION_GROUPS: tuple[tuple[TypeFamily, ...], ...] = (("integer", "decimal", "float"), ("date", "timestamp", "timestamptz"))


def _merged(source: TypeFamily, target: TypeFamily) -> str:
    """Two values a lossy cast between families makes one, for its reason."""
    match source, target:
        case "text", "integer" | "decimal" | "float":
            return " (text like '01' and '1' becomes one number)"
        case "text", _:
            return f" (two spellings of one {target} become one value)"
        case "float" | "decimal", "integer" | "decimal":
            return " (1.2 and 1.4 may round to one value)"
        case "timestamp" | "timestamptz", "date":
            return " (two times of one day become one date)"
        case _:
            return ""


@dataclass(frozen=True)
class CastTable:
    """A dialect's casts (ADR 0011): whether a cast from one type to another
    keeps each value (widening), changes values but keeps different ones
    different (injective), or may make two values one (lossy), ADR 0009.

    Family rules, the same in every dialect, decide a cast within a family:
    an integer into one at least as wide; a decimal into one with at least
    its scale and integer digits; text into unsized text, or into text at
    least as long; a time or timestamp into one of its own precision or a
    declared finer one. An integer goes into a decimal with room for its
    digits, a decimal of scale 0 into an integer that holds its digits. Any
    other type casts only to itself. Across families, `entries` are the
    dialect's facts (`DialectSemantics.casts`): each pair of families listed
    is that kind; any other pair is lossy. An unknown type is lossy.

    The same cast serves a comparison (`compared`), which casts one side into
    the other's type."""

    entries: tuple[tuple[TypeFamily, CastTarget, CastKind], ...] = ()

    def classify(self, source: ValueTyping | None, target: ValueTyping | None) -> tuple[CastKind, str]:
        """The kind of a cast of `source` values to `target`'s type, and why."""
        if source is None or target is None:
            return "lossy", "a type is not known"
        cast = f"{source.comparison_type} to {target.comparison_type}"
        if source.family is None or target.family is None:
            if source.comparison_type == target.comparison_type:
                return "widening", f"a cast from {cast} is to the same type"
            return "lossy", f"sqlassert knows no cast from {cast} that keeps values apart"
        if source.family == target.family:
            return self._within(source, target, cast)
        match source.family, target.family:
            case "integer", "decimal":
                room = target.precision is not None and target.scale is not None and source.integer is not None
                if room and target.precision - target.scale >= _INTEGER_DIGITS[source.integer]:
                    return "widening", f"a cast from {cast} has room for every integer"
                return "lossy", f"a cast from {cast} may lack room for an integer"
            case "decimal", "integer":
                if source.scale == 0 and source.precision is not None and target.integer is not None and source.precision <= _INTEGER_FULL_DIGITS[target.integer]:
                    return "widening", f"a cast from {cast} holds every value"
                return "lossy", f"a cast from {cast} may round or lack room (1.2 and 1.4 both become 1)"
            case _:
                pass
        kind = self._entry(source.family, target.family)
        if kind == "lossy":
            return "lossy", f"a cast from {cast} may make two values one{_merged(source.family, target.family)}"
        if target.family == "text" and target.length is not None and self._entry("text", "sized text") != "widening":
            return "lossy", f"a cast from {cast} truncates to {target.length} characters"
        return kind, f"a cast from {cast} keeps different values different"

    def _within(self, source: ValueTyping, target: ValueTyping, cast: str) -> tuple[CastKind, str]:
        same = source.comparison_type == target.comparison_type
        match source.family:
            case "integer" if source.integer is not None and target.integer is not None:
                if target.integer >= source.integer:
                    return "widening", f"a cast from {cast} widens"
                return "lossy", f"a cast from {cast} narrows"
            case "decimal" if not same:
                match source.precision, source.scale, target.precision, target.scale:
                    case int(precision), int(scale), int(wider), int(finer) if finer >= scale and wider - finer >= precision - scale:
                        return "widening", f"a cast from {cast} widens"
                    case _:
                        pass
                return "lossy", f"a cast from {cast} may round or lack room"
            case "text":
                if target.length is None or source.length is not None and source.length <= target.length:
                    return "widening", f"a cast from {cast} keeps the text"
                if self._entry("text", "sized text") == "widening":
                    return "widening", f"a cast from {cast} keeps the text or raises"
                return "lossy", f"a cast from {cast} truncates to {target.length} characters"
            case "time" | "timestamp" | "timestamptz":
                finer = source.precision is not None and target.precision is not None and target.precision >= source.precision
                if same and (source.precision == target.precision or finer):
                    return "widening", f"a cast from {cast} keeps the fraction of a second"
                return "lossy", f"a cast from {cast} may round"
            case _:
                pass
        if same:
            return "widening", f"a cast from {cast} is to the same type"
        return "lossy", f"sqlassert knows no cast from {cast} that keeps values apart"

    def _entry(self, source: TypeFamily, target: CastTarget) -> CastKind:
        return next((kind for entry_source, entry_target, kind in self.entries if (entry_source, entry_target) == (source, target)), "lossy")

    def compared(self, left: ValueTyping, right: ValueTyping) -> tuple[CastKind, str]:
        """The kind of the cast a comparison of `left` with `right` applies to
        the side it casts into the other's type (the other is unchanged):
        within a family the narrower side, else the side earlier in its
        coercion group (an integer beside a decimal, a date beside a
        timestamp), text beside anything else. Lossy where no common type is
        modelled."""
        if left.family is not None and left.family == right.family:
            kind, why = self.classify(left, right)
            return (kind, why) if kind != "lossy" else self.classify(right, left)
        for source, target in ((left, right), (right, left)):
            if source.family == "text" and target.family is not None:
                return self.classify(source, target)
            for group in _COERCION_GROUPS:
                if source.family in group and target.family in group and group.index(source.family) < group.index(target.family):
                    return self.classify(source, target)
        return "lossy", f"no common type of {left.comparison_type} and {right.comparison_type} is modelled"


class Call(ScalarExpr, Written):
    """A Builtin applied to arguments: `n + 1`, `n > 0`, `CAST(n AS BIGINT)`, `NOT p`.

    How its values compare is its Builtin's `typing`, asked with the
    arguments' types (`rules/value_typing.scalar_typing`)."""

    function: Builtin
    arguments: tuple[ScalarExpr, ...]
    written: str | Callable[[], str]

    def __post_init__(self) -> None:
        assert self.function.accepts(len(self.arguments)), f"{self.function.name} takes no {len(self.arguments)} arguments"

    @cached_property
    def properties(self) -> CallProperties:
        """The Builtin's properties known from the call alone: each argument's
        literal, no derived type. NULL reasoning reads these: a property that
        needs a type is unknown here, so false (ADR 0011), and no Builtin's
        strictness or totality needs one. The rules derive types and ask for
        the rest (`rules/value_typing.call_properties`)."""
        summaries = tuple(Argument(literal=argument.value if isinstance(argument, Constant) else None) for argument in self.arguments)
        return self.function.properties(summaries, self.function.typing(summaries)[0])

    @property
    def strict_arguments(self) -> tuple[ScalarExpr, ...]:
        """The arguments whose NULL makes the value NULL."""
        return tuple(argument for argument, strict in zip(self.arguments, self.properties.strict) if strict)

    @property
    def rejecting_arguments(self) -> tuple[ScalarExpr, ...]:
        """The arguments whose NULL makes the value never TRUE: the strict ones
        and the `rejecting` ones."""
        flags = self.properties.strict
        rejecting = self.function.rejecting or (False,) * len(flags)
        return tuple(argument for argument, strict, rejects in zip(self.arguments, flags, rejecting) if strict or rejects)

    @property
    def total_arguments(self) -> tuple[ScalarExpr, ...] | None:
        """The arguments whose being non-null makes the value non-null (none:
        never NULL), or None when the value may be NULL regardless."""
        flags = self.properties.total
        return None if flags is None else tuple(argument for argument, total in zip(self.arguments, flags) if total)


class Count(ScalarExpr, Written):
    """`count(*)` or `count(...)`: never NULL, even over no rows; its value is
    otherwise opaque."""

    written: str | Callable[[], str]


@dataclass(frozen=True)
class LiteralValue:
    """A non-null SQL literal's value: its SQL type and canonical text.

    `type` is "string", "numeric", or "boolean". Two values are the same only
    when both match, so numeric 1 never collides with string '1'. A string's
    text is its contents; a boolean's is TRUE or FALSE. A numeric literal's
    text is its spelling, which carries its SQL type: an integer is written
    without sign or leading zeros (`+007` is `7`), while a decimal keeps its
    scale (`1.0` is not `1`) and an exponent form stays a double (`1e0` is
    not `1`). Those differ in how a column is compared with them, so only
    identical literals are the same value; whether distinct ones can equal one
    value is a separate, conservative question (`rules/domain.py`).
    """

    type: Literal["string", "numeric", "boolean"]
    text: str

    def sql(self) -> str:
        match self.type:
            case "string":
                return "'" + self.text.replace("'", "''") + "'"
            case "numeric" | "boolean":
                return self.text
            case _:
                assert_never(self.type)


class Constant(ScalarExpr):
    """A non-null literal; `value` is None while its type is not modelled.

    `typing` is how it compares, from the dialect's type for a literal of its
    kind (`IrParser._literal_typing`); None where that is not known: a decimal
    or exponent literal in a dialect whose type for it is not claimed."""

    value: LiteralValue | None = None
    typing: ValueTyping | None = None


class NullLiteral(ScalarExpr):
    """The NULL literal, kept apart from Constant so it is never taken as non-null."""


class Coalesce(ScalarExpr):
    """The first non-null argument: `coalesce`, `ifnull`, and `nvl`."""

    arguments: tuple[ScalarExpr, ...]


class SimpleCase(ScalarExpr):
    """`CASE operand WHEN whens[i] THEN thens[i] ... ELSE default END`.

    Each arm compares `operand = whens[i]`; a NULL operand matches none. A
    missing ELSE is lowered as a NULL literal `default`.
    """

    operand: ScalarExpr
    whens: tuple[ScalarExpr, ...]
    thens: tuple[ScalarExpr, ...]
    default: ScalarExpr


class AnyAggregate(ScalarExpr):
    """An arbitrary value selected from the input rows of an aggregate group:
    a column outside every aggregate that the grouping determines (constant
    across the group), or `min` and `max`, which take one of its non-null values.

    `empty` marks a group that may have no rows, where the value is NULL: an
    aggregate grouped by nothing has one row even over no input rows, and one
    with FILTER may see none of its group's rows."""

    input: ScalarExpr
    empty: bool = False


class Accumulation(ScalarExpr):
    """An aggregate of a group's values of `input` that skips NULLs: `sum`
    and `avg` where the dialect's `checked_sum` holds (never NULL over non-null
    values: overflow raises, NaN and infinities are not NULL). NULL only
    when no value is non-null, or when the group is `empty` (see
    AnyAggregate); its value is otherwise opaque."""

    input: ScalarExpr
    empty: bool = False


class Elements(ScalarExpr):
    """Every element of a composite `operand` (an ARRAY's elements, a ROW's
    fields, a MAP's values, nested ones included) as one value, non-null when
    each element is. Not a value SQL computes: a comparison of composites
    takes one per composite operand as a non-strict argument, since
    `ARRAY[1, NULL] <> ARRAY[1, NULL]` and `ROW(1, NULL) = ROW(1, NULL)` may be NULL."""

    operand: ScalarExpr


class ColumnRef(ScalarExpr):
    """A direct reference to an upstream relation expression's output."""

    column: OutputColumn


class Equality(ScalarExpr):
    """`left = right`. As a conjunct it holds only on rows where both sides are non-null.

    `total` marks one that is non-null whenever both sides are: where a failed
    implicit cast raises (`DialectSemantics.casts_raise`) and neither side is
    a composite, which may hold a NULL element (`ROW(1, NULL) = ROW(1, NULL)`
    is NULL)."""

    left: ScalarExpr
    right: ScalarExpr
    total: bool = False


class NullSafeEquality(ScalarExpr):
    """`left IS NOT DISTINCT FROM right`: never NULL, TRUE when both sides
    are equal or both NULL.

    `rejects` marks one where a non-null side stays non-null as it is
    compared, so a TRUE comparison makes the other side non-null too: where a
    failed implicit cast raises (in Hive `n <=> 'x'` is
    `n IS NULL`) and neither side is a composite."""

    left: ScalarExpr
    right: ScalarExpr
    rejects: bool = False


class InList(ScalarExpr):
    """`operand IN (values...)` over a list of values, not a subquery."""

    operand: ScalarExpr
    values: tuple[ScalarExpr, ...]


class IsNull(ScalarExpr):
    """`operand IS NULL`."""

    operand: ScalarExpr


class IsNotNull(ScalarExpr):
    """`operand IS NOT NULL`."""

    operand: ScalarExpr


class And(ScalarExpr):
    """`p AND q ...`, flattened: TRUE when every part is."""

    parts: tuple[ScalarExpr, ...]


class Or(ScalarExpr):
    """`p OR q ...`, flattened: TRUE when some part is."""

    parts: tuple[ScalarExpr, ...]


def conjuncts(predicate: ScalarExpr | None) -> tuple[ScalarExpr, ...]:
    """The parts of `predicate`'s top-level AND; none for no predicate."""
    match predicate:
        case None:
            return ()
        case And(parts=parts):
            return parts
        case _:
            return (predicate,)


def determinants(expression: ScalarExpr) -> tuple[OutputColumn, ...] | None:
    """The columns `expression` is a pure function of, in order of first use,
    or None when it is not one of any: its value may depend on other rows, on
    state, or on nothing known (Paulley §3.1.4)."""
    expression = expression.closed
    match expression:
        case ColumnRef(column=column):
            return (column,)
        case OpaqueExpression() | Count() | AnyAggregate() | Accumulation():
            return None
        case (
            Constant() | NullLiteral() | Call() | Coalesce() | SimpleCase() | Elements() | Equality()
            | NullSafeEquality() | InList() | IsNull() | IsNotNull() | And() | Or()
        ):
            found: dict[OutputColumn, None] = {}
            for child in children(expression):
                assert isinstance(child, ScalarExpr)
                inputs = determinants(child)
                if inputs is None:
                    return None
                found.update(dict.fromkeys(inputs))
            return tuple(found)
        case _:
            assert_never(expression)


def total(expression: ScalarExpr) -> bool:
    """Whether `expression` is non-null whenever every column it reads is: a
    column, a literal, `count(...)`, the IS family, a Builtin total in its
    arguments over total ones, a total equality of total sides, or a coalesce
    or a Builtin that skips NULLs with one total argument. NULL, CASE (a
    missed WHEN), IN, AND, OR (not inferred), and unmodelled functions may be
    NULL on non-null columns."""
    expression = expression.closed
    match expression:
        case ColumnRef() | Constant() | Count() | IsNull() | IsNotNull() | NullSafeEquality():
            return True
        case Call(function=Builtin(skips_null=True), arguments=arguments):
            return any(total(argument) for argument in arguments)
        case Call(total_arguments=tuple() as arguments):
            return all(total(argument) for argument in arguments)
        case Equality(total=True, left=left, right=right):
            return total(left) and total(right)
        case Coalesce(arguments=arguments):
            return any(total(argument) for argument in arguments)
        case (
            Call() | NullLiteral() | SimpleCase() | OpaqueExpression() | AnyAggregate() | Accumulation() | Elements()
            | Equality() | InList() | And() | Or()
        ):
            return False
        case _:
            assert_never(expression)


def strict_inputs(expression: ScalarExpr) -> tuple[OutputColumn, ...]:
    """The columns whose NULL makes `expression` NULL, in order of first use.

    A Builtin passes on its strict arguments'; `=` both sides'; `IN (...)` its
    operand's (`1 IN (1, NULL)` is TRUE); AND and OR only a column every part
    is strict in (`NULL OR TRUE` is TRUE). Coalesce, CASE, the IS family
    (IS NOT DISTINCT FROM included) and
    unmodelled functions may turn NULL into a value; a literal, `count(...)`,
    an opaque expression or an aggregate's value has no column of its own."""
    expression = expression.closed
    match expression:
        case ColumnRef(column=column):
            return (column,)
        case Call(strict_arguments=arguments):
            return tuple(dict.fromkeys(column for argument in arguments for column in strict_inputs(argument)))
        case Equality(left=left, right=right):
            return tuple(dict.fromkeys((*strict_inputs(left), *strict_inputs(right))))
        case InList(operand=operand):
            return strict_inputs(operand)
        case And(parts=(first, *others)) | Or(parts=(first, *others)):
            rest = [strict_inputs(other) for other in others]
            return tuple(column for column in strict_inputs(first) if all(column in columns for columns in rest))
        case (
            And() | Or() | Constant() | NullLiteral() | Coalesce() | SimpleCase() | OpaqueExpression()
            | Count() | AnyAggregate() | Accumulation() | Elements() | IsNull() | IsNotNull() | NullSafeEquality()
        ):
            return ()
        case _:
            assert_never(expression)


# Closed unions of every concrete ScalarExpr and RelationExpr, for an
# exhaustive `match` ending in `assert_never`. Python has no sealed classes, so
# a type checker treats a base class as open and cannot prove a match covers
# it. tests/test_ir_unions.py checks these stay in sync with the subclasses,
# which makes `ScalarExpr.closed` and `RelationExpr.closed` sound.
type AnyScalar = (
    ColumnRef | Constant | NullLiteral | Coalesce | SimpleCase | Call | OpaqueExpression
    | Count | AnyAggregate | Accumulation | Elements | Equality | NullSafeEquality | InList | IsNull | IsNotNull | And | Or
)


class OutputColumn(Node):
    """One named output of one relational stage and the expression producing it.

    `typing` is how the values of a column declared with a type compare: a
    table column, or a VALUES column (`IrParser._declared_typing`). None for a
    column whose type is not declared; one that computes or passes on a value
    has the type of its expression (`rules/value_typing.py`).
    """

    name: str
    scalar_expr: ScalarExpr
    typing: ValueTyping | None = None

    def get_relation(self, program: Program) -> RelationExpr:
        """The one relation in ``program`` whose output includes this column."""
        relation = program.column_to_parent_relation_index.get(self)
        assert relation is not None, f"output column {self.name} has no parent relation in this program"
        return relation


class RelationExpr(Node, abstract=True):
    """A relation-producing expression with an explicit output schema."""

    output_columns: tuple[OutputColumn, ...]
    is_schema_complete: bool = False

    @property
    def closed(self) -> AnyRelation:
        """This node as one of the concrete RelationExprs, to match exhaustively."""
        return cast(AnyRelation, self)


class RelationRole(Enum):
    TABLE = "table"
    VIEW = "view"
    CTE = "cte"


class NamedRelation(RelationExpr):
    """A table, view, or CTE declaration shared by every reference to it."""

    name: str
    role: RelationRole
    body: RelationExpr | None = None


class Alias(RelationExpr):
    """One occurrence of a relation expression in a query scope."""

    source: RelationExpr
    name: str


class Join(RelationExpr):
    """A join and its ON (or USING) condition; None for a cross join.

    A condition is `And` and `Or` over the recognized `Equality`,
    `NullSafeEquality`, `InList`, `IsNull`, and `IsNotNull`; anything else is an opaque scalar expression, so
    the predicate is the whole condition.
    """

    kind: JoinKind
    left: RelationExpr
    right: RelationExpr
    predicate: ScalarExpr | None = None
    # A left join a scalar subquery lowers to: its right input is the
    # subquery's body, and each left row matches at most one right row, or
    # the query fails (more than one row is a runtime error).
    scalar_subquery: bool = False
    # An INNER, LEFT or CROSS join whose right input is a table function or
    # UNNEST with an argument that reads a column of the left input: it is
    # evaluated once per left row, so each right row is produced by exactly
    # one left row and none is repeated (a left row may repeat, once per row
    # the function returns for it).
    lateral: bool = False

    @property
    def conjuncts(self) -> tuple[ScalarExpr, ...]:
        return conjuncts(self.predicate)


class Filter(RelationExpr):
    """A WHERE clause, its condition lowered as in `Join`."""

    input: RelationExpr
    predicate: ScalarExpr | None = None

    @property
    def conjuncts(self) -> tuple[ScalarExpr, ...]:
        return conjuncts(self.predicate)


class Project(RelationExpr):
    input: RelationExpr


class Limit(RelationExpr):
    """A row subset selected by LIMIT/FETCH or OFFSET; count is a known hard bound, if any."""

    input: RelationExpr
    count: int | None = None


class AggregateCall(Node, Written):
    """One aggregate function call in a grouped Select's list or its HAVING:
    its SQL, and its arguments lowered against the Aggregate's input (none
    for `count(*)`). Only hazards and rewrites read it; an aggregate's value
    is opaque to every proof."""

    written: str | Callable[[], str]
    arguments: tuple[ScalarExpr, ...]


class Aggregate(RelationExpr):
    input: RelationExpr
    grouping_outputs: tuple[OutputColumn, ...]
    calls: tuple[AggregateCall, ...] = ()


class Distinct(RelationExpr):
    input: RelationExpr


class SetOperation(RelationExpr):
    """UNION, INTERSECT, or EXCEPT. Output columns refer to the left input;
    `arms` pairs each with the right input's column at its position. A
    `UNION BY NAME` is lowered to that form (convert's `_align_by_name`).

    `recursive` is the body of a recursive CTE or view: the left input is the
    base case and the right one reads the relation itself. The engine fixes
    each output column's type from the base case, whatever the recursive arm
    computes (it casts the arm, or rejects a mismatch), so the type of a
    column is its base case column's. Typing only: values, NULLs, keys and
    domains still come from both inputs."""

    operator: SetOperator
    left: RelationExpr
    right: RelationExpr
    distinct: bool = True
    unpaired: bool = False
    recursive: bool = False

    def arms(self, column: OutputColumn) -> tuple[OutputColumn, OutputColumn] | None:
        """The left and right input columns `column` is computed from, or None
        when the inputs do not pair by position: `unpaired` (a form of `BY
        NAME` the IR does not model) or a different width (an input whose
        columns are unknown)."""
        if self.unpaired or len(self.left.output_columns) != len(self.right.output_columns):
            return None
        position = self.output_columns.index(column)
        return self.left.output_columns[position], self.right.output_columns[position]


class QualifyByPartition(RelationExpr):
    """One row per partition: ``QUALIFY row_number() OVER (PARTITION BY ...) = 1`` or ``DISTINCT ON (...)``.
    A partition key is an output column, possibly hidden (a Project over this drops it); no key is one row in all."""

    input: RelationExpr
    partition_outputs: tuple[OutputColumn, ...]
    ordering: tuple[ScalarExpr, ...] = ()


class OpaqueRelation(RelationExpr, Written):
    written: str | Callable[[], str]


class RecursiveRelation(OpaqueRelation):
    """An explicit unsupported recursive reference, represented without a cycle.

    Its rows and values are unknown, but the engine fixes each column's type
    from the base case, so `typed_by` is, per output column, the base case's
    column whose type it takes (None when it has none: an untyped base column
    is read through it). Typing only: no value, NULL, key, domain or lineage
    is shared, since the recursive rows differ from the base case's."""

    relation_name: str
    typed_by: tuple[OutputColumn | None, ...] = ()


class ValuesList(OpaqueRelation):
    """`(VALUES (...), ...) AS t (a, ...)`: rows of written values, its
    columns stated as Knowledge. No column has a declared type."""


type AnyRelation = (
    NamedRelation | Alias | Join | Filter | Project | Limit | Aggregate | Distinct | SetOperation
    | QualifyByPartition | OpaqueRelation | RecursiveRelation | ValuesList
)


class Assertion(Node):
    """A request to prove one Property. For now its just a wrapper around a Property, but it could be extended with metadata in the future"""

    property: Property


@dataclass(frozen=True)
class Program:
    named_relations: tuple[NamedRelation, ...] = () # First pass collects all named relations so that we can reference them
    root: RelationExpr | None = None # The root of the query tree, which is the entry point for the engine to start reasoning
    assertions: tuple[Assertion, ...] = () # The properties that the engine should attempt to prove
    declarations: tuple[Property, ...] = () # The properties that the engine should assume to be true
    # Every JOIN, Select Expression, and simple CASE a marker can attach to, with
    # the Join, the relation the Select produces, or the lowered CASE.
    attachment_sites: tuple[tuple[AttachmentSite, RelationExpr | SimpleCase], ...] = ()
    # Each node standing for a construct sqlassert does not support yet (an
    # opaque relation or value), with what it is: an assertion whose proof
    # reaches one says so when it stays UNKNOWN.
    unsupported: tuple[tuple[Node, str], ...] = ()
    column_to_parent_relation_index: dict[OutputColumn, RelationExpr] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        # Every stage mints its own output columns, so each column has exactly one parent relation.
        index: dict[OutputColumn, RelationExpr] = {}
        relations = self.relations()
        for relation in relations:
            for column in relation.output_columns:
                parent = index.setdefault(column, relation)
                if parent is not relation:
                    raise ValueError(
                        f"output column {column.name} belongs to both {type(parent).__name__} and {type(relation).__name__}"
                    )
        object.__setattr__(self, "column_to_parent_relation_index", index)
        self._check_relations_read_once(relations)

    def _check_relations_read_once(self, relations: tuple[RelationExpr, ...]) -> None:
        """Apart from Named Relations, the relations form a tree: a subquery
        or other relation is the input of one relation, read once, and a
        Named Relation is read only through an Alias, one per occurrence.
        Analyses rely on it: two columns reaching one column through the
        same Aliases reach it on the same row (`nullability._row_lineage`)."""
        readers: dict[RelationExpr, RelationExpr] = {}
        for relation in relations:
            for child in children(relation):
                match child:
                    case NamedRelation() if not isinstance(relation, Alias):
                        raise ValueError(f"named relation {child.name} is read by a {type(relation).__name__}, not an Alias")
                    case NamedRelation():
                        pass  # Each occurrence has its own Alias.
                    case RelationExpr() if child in readers:
                        raise ValueError(
                            f"{type(child).__name__} is read twice, by {type(readers[child]).__name__} and {type(relation).__name__}"
                        )
                    case RelationExpr():
                        readers[child] = relation
                    case _:
                        pass  # Scalar expressions and columns hold no relation.

    def nodes(self) -> tuple[Node, ...]:
        """Every node reachable from the program, each once."""
        return self._nodes

    @cached_property
    def _nodes(self) -> tuple[Node, ...]:
        return _reach((*self.named_relations, *self.assertions, *(() if self.root is None else (self.root,))), {})

    def extended(
        self, *, assertions: tuple[Assertion, ...] = (), declarations: tuple[Property, ...] = (),
        unsupported: tuple[tuple[Node, str], ...] = (),
    ) -> Program:
        """This Program with more assertions, declarations and unsupported
        nodes. Its relations are the same (an assertion reaches no node but
        itself: its Property is no Node), so what is worked out from them
        carries over: only the new assertions are walked, not the whole
        Program again (seconds on a large dbt project), and the relation
        checks are not run again."""
        extended = copy(self)
        for name, more in (("assertions", assertions), ("declarations", declarations), ("unsupported", unsupported)):
            object.__setattr__(extended, name, (*getattr(self, name), *more))
        extended.__dict__.pop("unsupported_constructs", None)
        extended.__dict__["_nodes"] = _reach(assertions, dict.fromkeys(self._nodes))
        return extended

    def relations(self) -> tuple[RelationExpr, ...]:
        """Every relation reachable from the program, each once."""
        return self._relations

    @cached_property
    def _relations(self) -> tuple[RelationExpr, ...]:
        return tuple(node for node in self.nodes() if isinstance(node, RelationExpr))

    @cached_property
    def unsupported_constructs(self) -> dict[int, str]:
        """`unsupported` by each node's id."""
        return {id(node): construct for node, construct in self.unsupported}

    def relation_of(self, columns: frozenset[OutputColumn]) -> RelationExpr | None:
        """The parent relation shared by every column, or None when they span several or none."""
        if columns in self._relations_of:
            return self._relations_of[columns]
        parents = {self.column_to_parent_relation_index.get(column) for column in columns}
        found = None if len(parents) != 1 or None in parents else next(iter(parents))
        self._relations_of[columns] = found
        return found

    @cached_property
    def _relations_of(self) -> dict[frozenset[OutputColumn], RelationExpr | None]:
        """`relation_of`'s answers so far: every analysis call asks it of its arguments."""
        return {}


def _reach(starts: Sequence[Node], nodes: dict[Node, None]) -> tuple[Node, ...]:
    """`nodes` and every node reachable from `starts`, in the order first reached, each once."""

    def visit(node: Node) -> None:
        if node in nodes:
            return
        nodes[node] = None
        for child in children(node):
            visit(child)

    for start in starts:
        visit(start)
    return tuple(nodes)


# Each Node class's field names, in order: `fields` is slow, and `children` runs on every node.
_FIELD_NAMES: dict[type, tuple[str, ...]] = {}


def children(node: Node) -> tuple[Node, ...]:
    """Direct semantic references held by ``node``, in dataclass field order."""
    names = _FIELD_NAMES.get(type(node))
    if names is None:
        names = _FIELD_NAMES[type(node)] = tuple(each.name for each in fields(node))
    found: list[Node] = []
    for name in names:
        value = getattr(node, name)
        if isinstance(value, Node):
            found.append(value)
        elif isinstance(value, tuple):
            found.extend(item for item in value if isinstance(item, Node))
    return tuple(found)
