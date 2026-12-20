"""The function table: what sqlassert knows of each SQL function and operator,
one `Function` per SQLGlot node, decided for every modelled dialect.

The file opens with the vocabulary the entries are written in, then the
shorthand constants built from it, then the entries by domain. An entry gives
the node's property function (strictness, totality, which arguments it is
one-to-one in: ADR 0011) and, in one required keyword per dialect, its result
type. A missing keyword is an error for the type checker and at import, so
every dialect is decided explicitly: `UNDECIDED` is the answer for one not
yet looked at, `Unmodelled(Reason.X)` for one looked at and not modelled.

`functions/load.py` builds one dialect's Builtins from the entries; nothing
else reads this file's data. A result type is a claim about the dialect's
latest release under its default settings (ADR 0006); `docs/dialects.md`
argues them, and a fact tentative from memory is true like any other
(AGENTS.md).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import overload

from sqlglot import Expr, exp

from sqlassert import ir
from sqlassert.declared_types import cast_table
from sqlassert.dialects import MODELLED_DIALECTS, DialectSemantics


# ---------------------------------------------------------------------------
# The vocabulary: result types
# ---------------------------------------------------------------------------

INT: ir.TypeFamily = "integer"
DECIMAL: ir.TypeFamily = "decimal"
FLOAT: ir.TypeFamily = "float"
TEXT: ir.TypeFamily = "text"
BOOLEAN: ir.TypeFamily = "boolean"
UUID: ir.TypeFamily = "uuid"
DATE: ir.TypeFamily = "date"
TIME: ir.TypeFamily = "time"
TIMESTAMP: ir.TypeFamily = "timestamp"
TIMESTAMPTZ: ir.TypeFamily = "timestamptz"
INTERVAL: ir.TypeFamily = "interval"
BYTES: ir.TypeFamily = "bytes"
JSON: ir.TypeFamily = "json"
ARRAY: ir.TypeFamily = "array"
STRUCT: ir.TypeFamily = "struct"
GEOGRAPHY: ir.TypeFamily = "geography"


class Reason(Enum):
    """Why a function has no result type in a dialect, though it was looked
    at. The value is the text the docs and explanations show."""

    STORAGE_CLASS = "a SQLite value's type is its own storage class, not its expression's"
    NOT_A_NUMBER = "an operand is not a number"
    ARGUMENT_TYPE_UNLISTED = "the dialect's result type for this argument type is not modelled"
    DIVISION = "the result type of a division depends on the dialect and the operands (an integer, or a DECIMAL)"
    COMPOSITE = "the result is a composite (an array, a struct), which a ValueTyping cannot say"
    ELEMENT_TYPE = "the result is an element of a composite (an array, a list, a map), whose type a ValueTyping cannot say"
    WRAPS_ARGUMENT = "the result type follows its argument's wrapper (Nullable, LowCardinality)"
    OVERLOADED = "the result type differs by overload (arrays, bytes, the number of arguments)"
    FINER_THAN_FAMILY = "the result type is finer than the argument's family (ClickHouse's abs of Int32 is UInt32)"
    DEPENDS_ON_LITERAL = "the result type depends on a literal argument (a unit, a format)"
    KEEPS_ARGUMENT_PARAMETERS = "the result carries its argument's length and collation"


@dataclass(frozen=True)
class Keep:
    """Exactly argument `index`'s type, parameters included (`abs`, `upper`)."""

    index: int


@dataclass(frozen=True)
class Family:
    """Argument `index`'s base type with its parameters dropped: `DECIMAL(10,2)`
    gives a decimal of no claimed precision or scale, `BIGINT` stays `BIGINT`,
    `VARCHAR(10)` gives `VARCHAR`. Never some integer: an integer's width
    matters to a comparison."""

    index: int


@dataclass(frozen=True)
class OnArg:
    """Branch on argument `index`'s family: each value a typing or a type
    name, so branches nest. An argument of unknown type gives no type, and
    `otherwise` (required) answers every other known family."""

    index: int
    branches: Mapping[ir.TypeFamily, Typing]
    otherwise: Typing = field(kw_only=True)


@dataclass(frozen=True)
class OnLiteral:
    """Branch on the value of a literal the call is written with: SQLGlot's
    argument `key` (`unit` of `date_trunc`, the `this` of `extract(epoch FROM
    ts)`, MySQL's `format`), lower-cased. `otherwise` (required) answers any
    other value and a key that is no literal."""

    key: str
    branches: Mapping[str, Typing]
    otherwise: Typing = field(kw_only=True)


@dataclass(frozen=True)
class OnArity:
    """Branch on the number of arguments the call is written with: Postgres's
    `round(x)` of an integer is a double precision, `round(x, k)` a numeric.
    `otherwise` (required) answers any other number."""

    branches: Mapping[int, Typing]
    otherwise: Typing = field(kw_only=True)


@dataclass(frozen=True, init=False)
class Common:
    """The type the arguments at `indices` share: the widest among integers, a
    string literal taking its neighbour's type, NULL taking any."""

    indices: tuple[int, ...]

    def __init__(self, *indices: int) -> None:
        object.__setattr__(self, "indices", indices)


@dataclass(frozen=True)
class Target:
    """A CAST's target type, captured where the CAST is written."""


@dataclass(frozen=True)
class Absent:
    """SQLGlot reads SQL of the dialect as the node, but the engine has no such
    function (DuckDB's `normalize`, BigQuery's `concat_ws`): a probe checks the
    engine rejects the call (`absent(Node)`)."""


@dataclass(frozen=True)
class Unreachable:
    """No SQL of the dialect lowers to the node: SQLGlot has no spelling of it
    there, or reads the dialect's spelling as another node (Spark's `CAST` is a
    `TryCast`). A test checks the example is not the node in the dialect."""


@dataclass(frozen=True)
class Undecided:
    """Not yet decided for the dialect: the ratchet's count (a test pins it)."""


@dataclass(frozen=True)
class Unmodelled:
    """The function exists in the dialect, or a branch of it has no type, and
    is not modelled: the `Reason` says why."""

    reason: Reason


# A fixed type is a plain string, in the dialect's spelling (`"DOUBLE PRECISION"`).
type Typing = str | Keep | Family | OnArg | OnLiteral | OnArity | Common | Target | Absent | Unreachable | Undecided | Unmodelled

target = Target()
ABSENT = Absent()
UNREACHABLE = Unreachable()
UNDECIDED = Undecided()


# ---------------------------------------------------------------------------
# The vocabulary: property functions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Shape:
    """The call a property function builds a Builtin for: its `name`, its
    `arity` of fixed parameters, and whether the last parameter repeats."""

    name: str
    arity: int
    variadic: bool = False


# A property function: the Builtin of a call shape, its strictness, totality
# and which arguments it is one-to-one in (ADR 0011), as a dialect's
# `DialectSemantics` flags make them. It has no typing yet: the loader adds it.
type Properties = Callable[[Shape, DialectSemantics], ir.Builtin]


@dataclass(frozen=True)
class Volatile:
    """A function that is no function of its arguments (`now()`, `random()`,
    `current_date`): it has a type but lowers to an `OpaqueExpression` carrying
    it, never to a `Call`."""


VOLATILE = Volatile()


@dataclass(frozen=True)
class PerDialect:
    """The properties differ by dialect beyond `DialectSemantics`' flags, so
    each keyword pairs its typing with its property function."""


PER_DIALECT = PerDialect()


def _constant(shape: Shape, strict: bool, total: bool | None, repeated: tuple[bool, bool] | None = None, *, skips_null: bool = False) -> ir.Builtin:
    """A Builtin whose strictness and totality are the same for every call:
    strict in each parameter or none, total in each (None: never total)."""
    flags = (strict,) * shape.arity
    return ir.Builtin.constant(
        shape.name, flags, None if total is None else (total,) * shape.arity,
        repeated=repeated if shape.variadic else None, skips_null=skips_null,
    )


def STRICT(shape: Shape, meaning: DialectSemantics) -> ir.Builtin:
    """NULL exactly when an argument is: strict and total in each. Text
    functions take any value as text, so no cast fails."""
    return _constant(shape, True, True, (True, True))


def STRICT_CHECKED(shape: Shape, meaning: DialectSemantics) -> ir.Builtin:
    """Strict, and total where arithmetic is checked (`checked_arithmetic`):
    a number read from bad text is an error only where a bad CAST is
    (SQLite's `floor('x')` is NULL though its comparisons raise)."""
    return _constant(shape, True, True if meaning.checked_arithmetic else None, (True, True))


def STRICT_CASTS(shape: Shape, meaning: DialectSemantics) -> ir.Builtin:
    """Strict, and total where a failed implicit cast raises (`casts_raise`; in
    Hive `1 < 'x'` is NULL): comparisons, LIKE, NOT and the bitwise operators."""
    return _constant(shape, True, True if meaning.casts_raise else None, (True, True))


def STRICT_UNLESS_EMPTY_IS_NULL(shape: Shape, meaning: DialectSemantics) -> ir.Builtin:
    """Strict, and total unless an empty string is NULL (`trim(' ')` is '', so NULL in Oracle)."""
    return _constant(shape, True, None if meaning.empty_string_is_null else True, (True, True))


def STRICT_TEXT(shape: Shape, meaning: DialectSemantics) -> ir.Builtin:
    """Text cut by a number (`substring(s, 2)`, `left(s, 2)`): strict, and
    total unless an empty string is NULL (`left(s, 0)` is '', so NULL in
    Oracle) or a failed implicit cast of the number is NULL (`casts_raise`;
    Hive's `substr('abc', 'x')`). An out-of-range number gives '' or raises."""
    total = not meaning.empty_string_is_null and meaning.casts_raise
    return _constant(shape, True, True if total else None, (True, True))


def STRICT_GROWING(shape: Shape, meaning: DialectSemantics) -> ir.Builtin:
    """Text made longer (`lpad(s, 5, '0')`, MySQL's
    `concat`): `STRICT_TEXT`, and total only where a result past the
    engine's limit raises (`text_overflow_is_null`: MySQL's is NULL)."""
    total = not meaning.empty_string_is_null and meaning.casts_raise and not meaning.text_overflow_is_null
    return _constant(shape, True, True if total else None, (True, True))


def REPLACE(shape: Shape, meaning: DialectSemantics) -> ir.Builtin:
    """`replace(s, from, to)`: strict, and total unless a long result is NULL
    (`text_overflow_is_null`). Where an empty string is NULL (Oracle), a
    NULL `from` or `to` is '': `replace('ab', 'a', NULL)` is 'b', so it is
    strict in `s` alone, and an empty result is NULL."""
    if meaning.empty_string_is_null:
        return ir.Builtin.constant(shape.name, (True,) + (False,) * (shape.arity - 1), None)
    return _constant(shape, True, None if meaning.text_overflow_is_null else True, (True, True))


def DATE_PART(shape: Shape, meaning: DialectSemantics) -> ir.Builtin:
    """A field of a date or time (`year(d)`, `hour(ts)`, `dayname(d)`):
    strict, and total where an argument that is no date is cast to one that
    raises if it fails (`checked_cast` and `casts_raise`): MySQL's
    `year('x')` is NULL. (NULL reasoning sees no argument's type, so a
    date's own field is not told apart.)"""
    return _constant(shape, True, True if meaning.checked_cast and meaning.casts_raise else None, (True, True))


def STRICT_IN_FIRST(shape: Shape, meaning: DialectSemantics) -> ir.Builtin:
    """NULL for a NULL first argument and, through the others, only sometimes:
    `nullif(a, b)` is NULL when its arguments are equal, `xs[i]` when `i` is
    out of range or the element NULL."""
    return ir.Builtin.constant(shape.name, (True,) + (False,) * (shape.arity - 1), None)


def BETWEEN(shape: Shape, meaning: DialectSemantics) -> ir.Builtin:
    """`1 BETWEEN NULL AND 0` is FALSE: strict in the value alone, and total
    where a failed implicit cast raises."""
    return ir.Builtin.constant(shape.name, (True, False, False), (True, True, True) if meaning.casts_raise else None)


def CONSERVATIVE(shape: Shape, meaning: DialectSemantics) -> ir.Builtin:
    """Nothing known of its strictness or totality: a pure function that
    respects equality in the arguments compared by identity, reflects it in none."""
    return _constant(shape, False, None, (False, False))


def SKIPS_NULL(shape: Shape, meaning: DialectSemantics) -> ir.Builtin:
    """NULL only when every argument is: `greatest(NULL, 1)` is 1."""
    return _constant(shape, False, None, (False, False), skips_null=True)


def NULL_IF_ANY(shape: Shape, meaning: DialectSemantics) -> ir.Builtin:
    """NULL when any argument is, and perhaps otherwise: `greatest(NULL, 1)` is NULL."""
    return _constant(shape, True, None, (True, False))


def NEVER_NULL(shape: Shape, meaning: DialectSemantics) -> ir.Builtin:
    """A NULL argument is skipped, so it is never NULL: `concat(NULL)` is ''."""
    return ir.Builtin.constant(shape.name, (False,) * shape.arity, (False,) * shape.arity, repeated=(False, False) if shape.variadic else None)


def LENIENT(shape: Shape, meaning: DialectSemantics) -> ir.Builtin:
    """A NULL argument does not make it NULL, though two non-null ones make it
    non-null: Postgres's `ARRAY[1] || NULL` is `{1}`."""
    return _constant(shape, False, True)


def SEPARATOR_STRICT(shape: Shape, meaning: DialectSemantics) -> ir.Builtin:
    """`concat_ws(sep, value, ...)` skipping NULL values: strict and total in
    the separator alone, `concat_ws(',', NULL)` is ''; not total where a
    long result is NULL (`text_overflow_is_null`)."""
    return ir.Builtin.constant(shape.name, (True,), None if meaning.text_overflow_is_null else (True,), repeated=(False, False))


def one_to_one(*families: ir.TypeFamily) -> Properties:
    """Strict and total, and one-to-one in its one argument where that argument
    is of one of `families` and compares by identity (bytes always do):
    `to_base64` of bytes, `timestamp` of a date. Named per function, since a
    family it keeps apart for one it merges for another (MySQL's `timestamp`
    of an integer is NULL or a date-like reading of its digits). Equal values
    of an identity type give the same result."""
    over = frozenset(families)

    def build(shape: Shape, meaning: DialectSemantics) -> ir.Builtin:
        def properties(arguments: tuple[ir.Argument, ...], result: ir.ValueTyping | None) -> ir.CallProperties:
            typing = arguments[0].typing if arguments else None
            apart = typing is not None and typing.family in over and (typing.identity_comparison or typing.family == "bytes")
            return ir.CallProperties(
                strict=(True,) * shape.arity, total=(True,) * shape.arity, respects=ir.identity_arguments(arguments),
                reflects=(apart,) + (False,) * (shape.arity - 1),
                reason=f"{shape.name} is one-to-one in its argument over {', '.join(sorted(over))}",
            )

        return ir.Builtin(shape.name, shape.arity, properties)

    return build


def _exact(argument: ir.Argument) -> bool:
    return argument.typing is not None and argument.typing.exact_numeric


def _numeric(argument: ir.Argument) -> bool:
    """An exact number or a float: arithmetic over floats respects their
    equality, since the only distinct floats that compare equal, -0.0 and
    0.0, give results that compare equal under `+`, `-` and `*`."""
    return argument.typing is not None and (argument.typing.exact_numeric or argument.typing.floating)


def _non_zero(argument: ir.Argument) -> bool:
    """A numeric literal whose value is not zero."""
    literal = argument.literal
    if literal is None or literal.type != "numeric":
        return False
    try:
        return Decimal(literal.text) != 0
    except InvalidOperation:
        return False


def SUM(shape: Shape, meaning: DialectSemantics) -> ir.Builtin:
    """`+`, `-` or negation: strict, total where arithmetic is checked, and
    over exact numbers one-to-one in each operand, the others fixed (`a + 1`,
    `10 - a`, `-a`). A float rounds (1e16 + 1 = 1e16). It respects equality
    over any numbers (`_numeric`). Values are assumed to stay in range (ADR
    0007). MySQL's date arithmetic may be NULL (`DATE '9999-12-31' +
    INTERVAL 1 DAY`), but only through an INTERVAL operand, which is never
    known to be non-null (no entry models it; `builtin_strictness.sqltest`
    pins it)."""
    name, arity, checked = shape.name, shape.arity, meaning.checked_arithmetic
    strict = (True,) * arity

    def properties(arguments: tuple[ir.Argument, ...], result: ir.ValueTyping | None) -> ir.CallProperties:
        exact = all(_exact(argument) for argument in arguments)
        if exact:
            reason = f"{name} of exact numbers is one-to-one in each operand"
        else:
            reason = f"{name} is one-to-one only over exact numbers: a float rounds (1e16 + 1 = 1e16)"
        numeric = all(_numeric(argument) for argument in arguments)
        return ir.CallProperties(
            strict=strict, total=strict if checked else None, respects=(numeric,) * arity, reflects=(exact,) * arity, reason=reason,
        )

    return ir.Builtin(name, arity, properties)


def PRODUCT(shape: Shape, meaning: DialectSemantics) -> ir.Builtin:
    """`*`: strict, total where arithmetic is checked, and over exact numbers
    one-to-one in an operand when the other is a non-zero literal (`a * 2`;
    `a * 0` is 0 for every `a`)."""
    checked = meaning.checked_arithmetic

    def properties(arguments: tuple[ir.Argument, ...], result: ir.ValueTyping | None) -> ir.CallProperties:
        left, right = arguments
        exact = _exact(left) and _exact(right)
        reflects = (exact and _non_zero(right), exact and _non_zero(left))
        if not exact:
            reason = "* is one-to-one only over exact numbers: a float rounds"
        elif any(reflects):
            reason = "* of exact numbers by a non-zero literal is one-to-one in the other operand"
        else:
            reason = "* is one-to-one only by a non-zero literal: x * 0 is 0 for every x"
        numeric = _numeric(left) and _numeric(right)
        return ir.CallProperties(
            strict=(True, True), total=(True, True) if checked else None, respects=(numeric, numeric), reflects=reflects, reason=reason,
        )

    return ir.Builtin(shape.name, 2, properties)


# Two values each division operator makes one, for its reason.
_MERGED_BY = {"/": "7 / 2 = 6 / 2 where it truncates integers", "//": "7 // 2 = 6 // 2", "%": "7 % 2 = 9 % 2"}


def DIVISION(shape: Shape, meaning: DialectSemantics) -> ir.Builtin:
    """`/`, integer division or `%`: strict, and total where division by zero
    raises (`checked_division`), or where arithmetic is checked
    (`checked_arithmetic`) and the divisor is a non-zero literal, which
    leaves no division by zero to give NULL. One-to-one in no operand; it
    respects equality only in an operand compared by identity (`1 / -0.0` is
    `-inf`, `1 / 0.0` is `inf`)."""
    name = shape.name

    def properties(arguments: tuple[ir.Argument, ...], result: ir.ValueTyping | None) -> ir.CallProperties:
        total = meaning.checked_division or meaning.checked_arithmetic and _non_zero(arguments[1])
        return ir.CallProperties(
            strict=(True, True), total=(True, True) if total else None, respects=ir.identity_arguments(arguments),
            reflects=(False, False), reason=f"{name} is one-to-one in no operand ({_MERGED_BY[name]})",
        )

    return ir.Builtin(name, 2, properties)


def CAST(shape: Shape, meaning: DialectSemantics) -> ir.Builtin:
    """CAST: strict, total where a bad CAST raises (`checked_cast`: SQLite
    turns a NaN into NULL, MySQL a bad date CAST), and one-to-one in its operand where the
    dialect's cast table (`DialectSemantics.casts`) says the cast from the
    operand's type to the target keeps different values different (widening
    or injective), into a type compared by identity: `CAST(id AS TEXT)` of an
    integer, `CAST(d AS TIMESTAMP)` of a DATE. It respects equality where the
    operand compares by identity (equal values are identical), or the cast
    widens, keeping each value and so how it compares (a REAL into a DOUBLE:
    `-0.0 = 0.0` in both); not from a DOUBLE into text, where `-0.0 = 0.0` but
    '-0.0' <> '0.0'. The target is the call's own type (`target`)."""
    table = cast_table(meaning)
    checked = meaning.checked_cast

    def properties(arguments: tuple[ir.Argument, ...], result: ir.ValueTyping | None) -> ir.CallProperties:
        source = arguments[0].typing
        kind, why = table.classify(source, result)
        identity = result is not None and result.identity_comparison
        reflects = kind != "lossy" and identity
        if kind != "lossy" and not identity:
            why = f"{why}, but the target type does not compare by identity"
        respects = source is not None and (source.identity_comparison or kind == "widening")
        return ir.CallProperties(
            strict=(True,), total=(True,) if checked else None, respects=(respects,), reflects=(reflects,), reason=why,
        )

    return ir.Builtin(shape.name, 1, properties)


def TRY_CAST(shape: Shape, meaning: DialectSemantics) -> ir.Builtin:
    """TRY_CAST: a CAST that gives NULL where the CAST would raise, so CAST's
    properties but never total. Still one-to-one where the CAST is: the NULLs
    of failed casts equal nothing, so no two values are made one."""
    cast = CAST(shape, meaning)

    def properties(arguments: tuple[ir.Argument, ...], result: ir.ValueTyping | None) -> ir.CallProperties:
        return replace(cast.properties(arguments, result), total=None)

    return replace(cast, properties=properties)


# ---------------------------------------------------------------------------
# The vocabulary: an entry
# ---------------------------------------------------------------------------

# The argument keys of a call, in order, as SQLGlot's node names them: a key
# with a leading `*` is a list whose last element repeats (`*expressions`).
type Signature = tuple[str, ...]

# What a keyword gives: a typing, or, in an entry of `PER_DIALECT` properties, the typing and its property function.
type Paired = tuple[Typing, Properties]
type Keyword = Typing | Paired

# The dialects an entry decides, in the order its keywords are written.
DIALECTS = (
    "duckdb", "postgres", "mysql", "snowflake", "bigquery", "redshift", "databricks", "spark", "hive", "sqlite", "clickhouse", "oracle", "trino",
)


class Function:
    """What is known of one SQLGlot node (`Anonymous:<name>` for a function
    SQLGlot does not know) in every dialect.

    `properties` is the property function, or `PER_DIALECT`. `signatures` are
    the argument keys a call of the node reads, one per way to write it; a
    call carrying another argument is no call of the function (`floor(x, 2)`),
    unless the key is in `ignores`. `example` is a call in DuckDB spelling
    (`spelling` names another dialect where DuckDB has none), which
    `tests/test_functions.py` reads as the node in every dialect not `ABSENT`.
    The name labels the Builtin in explanations (`name`, else the node's SQL name). Each dialect is a keyword, all required."""

    node: type[Expr] | str
    properties: Properties | PerDialect | Volatile
    signatures: Sequence[Signature]
    example: str
    spelling: str
    name: str
    ignores: tuple[str, ...]
    keywords: Mapping[str, Keyword]

    @overload
    def __init__(
        self, node: type[Expr] | str, properties: Properties | Volatile, *, signatures: Sequence[Signature], example: str, spelling: str = "duckdb",
        name: str = "", ignores: tuple[str, ...] = (),
        duckdb: Typing, postgres: Typing, mysql: Typing, snowflake: Typing, bigquery: Typing, redshift: Typing, databricks: Typing,
        spark: Typing, hive: Typing, sqlite: Typing, clickhouse: Typing, oracle: Typing, trino: Typing,
    ) -> None: ...

    @overload
    def __init__(
        self, node: type[Expr] | str, properties: PerDialect, *, signatures: Sequence[Signature], example: str, spelling: str = "duckdb",
        name: str = "", ignores: tuple[str, ...] = (),
        duckdb: Paired, postgres: Paired, mysql: Paired, snowflake: Paired, bigquery: Paired, redshift: Paired, databricks: Paired,
        spark: Paired, hive: Paired, sqlite: Paired, clickhouse: Paired, oracle: Paired, trino: Paired,
    ) -> None: ...

    def __init__(
        self, node: type[Expr] | str, properties: Properties | PerDialect | Volatile, *, signatures: Sequence[Signature], example: str, spelling: str = "duckdb",
        name: str = "", ignores: tuple[str, ...] = (), **keywords: Keyword,
    ) -> None:
        if set(keywords) != set(DIALECTS):
            raise TypeError(f"{node}: the keywords must be exactly {sorted(DIALECTS)}, not {sorted(keywords)}")
        paired = [isinstance(keyword, tuple) for keyword in keywords.values()]
        if isinstance(properties, PerDialect) != all(paired) or any(paired) != all(paired):
            raise TypeError(f"{node}: PER_DIALECT properties pair a property function with the typing in every keyword, and no other entry does")
        self.node = node
        self.properties = properties
        self.signatures = tuple(signatures)
        self.example = example
        self.spelling = spelling
        self.ignores = ignores
        self.keywords = keywords
        if not name:
            if isinstance(node, str):
                name = node.split(":", 1)[1]
            else:
                names = node.sql_names() if issubclass(node, exp.Func) else []
                if not names:
                    raise TypeError(f"{node.__name__}: a node with no SQL name needs a `name`")
                name = names[0].lower()
        self.name = name

    @property
    def key(self) -> str:
        """The node's name, `Anonymous:<name>` for a function SQLGlot does not know."""
        return self.node if isinstance(self.node, str) else self.node.__name__


assert set(DIALECTS) == MODELLED_DIALECTS, "the table decides exactly the dialects dialects.py models"


# ---------------------------------------------------------------------------
# Shorthands
# ---------------------------------------------------------------------------

# The result of `+`, `-` and `*` over two typed operands, in every dialect:
# values are assumed to stay in range (ADR 0007), so overflow does not change
# it. A float operand makes the result a float. Integers give the widest
# integer; any other arithmetic over exact numbers is a decimal, whose
# precision is not claimed (`Family` of a decimal). An operand of unknown type
# gives none, and so does one that is no number beside no float.
# Provenance: DuckDB 2.0.0 `typeof` (`x + 1`, `x * 2` of an integer type keep
# it; `DECIMAL(10,2) + 1` is `DECIMAL(13,2)`); other engines from memory
# (docs/dialects.md, "Types of computed expressions").
PROMOTED = OnArg(0, {
    FLOAT: OnArg(1, {}, otherwise=Keep(0)),
    DECIMAL: OnArg(1, {FLOAT: Keep(1), DECIMAL: Family(0), INT: Family(0)}, otherwise=Unmodelled(Reason.NOT_A_NUMBER)),
    INT: OnArg(1, {FLOAT: Keep(1), DECIMAL: Family(1), INT: Common(0, 1)}, otherwise=Unmodelled(Reason.NOT_A_NUMBER)),
}, otherwise=OnArg(1, {FLOAT: Keep(1)}, otherwise=Unmodelled(Reason.NOT_A_NUMBER)))

# The negation of an exact number or a float has its type (`-x` is `x`'s type in DuckDB 2.0.0).
NEGATED = OnArg(0, {INT: Keep(0), DECIMAL: Keep(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.NOT_A_NUMBER))

# `ln`, `exp`, `sqrt` and `sign` of an integer or a float are a DOUBLE
# PRECISION in Postgres, of a NUMERIC a NUMERIC.
POSTGRES_MATH = OnArg(0, {INT: "DOUBLE PRECISION", FLOAT: "DOUBLE PRECISION", DECIMAL: "NUMERIC"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED))

# `ln`, `exp` and `sqrt` of an INT64 or a FLOAT64 are a FLOAT64, of a NUMERIC a NUMERIC.
BIGQUERY_MATH = OnArg(0, {INT: "FLOAT64", FLOAT: "FLOAT64", DECIMAL: "NUMERIC"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED))


# ---------------------------------------------------------------------------
# The entries
# ---------------------------------------------------------------------------

# Notes on the keywords, by dialect (what the result-type blocks of dialects.py said before this table):
#   duckdb: Certified with `typeof` (scripts/certify_dialects.py).
#   postgres: Hashes certified; beyond them tentative (probed by hand on 18.6, not certified).
#   mysql: No type function to certify result types with. Tentative (probed by hand on 8.4, not certified).
#   snowflake: Tentative, from its docs. VARCHAR or BINARY follows the argument where a keyword keeps it.
#   bigquery: Tentative, from its docs. String functions return STRING or BYTES as their argument is.
#   redshift: Tentative, from its docs and memory. A CHAR argument may give a CHAR.
#   databricks: As Spark (its keywords were never told apart), except where a property differs.
#   spark: Tentative. Spark 4 and Databricks under ANSI mode, their default (ADR 0006).
#   hive: Tentative, from its docs and memory.
#   sqlite: Claims no function result type: a value's type is its own (storage class), not its expression's.
#   clickhouse: Tentative (probed by hand on 26.10, not certified): of a Nullable or LowCardinality argument, the result is wrapped alike.
#   oracle: Tentative, from its docs and memory: text functions return VARCHAR2 or CLOB as their argument is, math functions keep NUMBER or a binary float.
#   trino: md5/sha1/sha256 take and return VARBINARY. Beyond the hashes, tentative (probed by hand on 484, not certified). A text result keeps its argument's length, so only those that lose it are fixed.

FUNCTIONS: tuple[Function, ...] = (
    # arithmetic
    Function(exp.Add, SUM, name="+", signatures=[("this", "expression")], example="1 + 2",
        duckdb=PROMOTED,
        postgres=PROMOTED,
        mysql=PROMOTED,
        snowflake=PROMOTED,
        bigquery=PROMOTED,
        redshift=PROMOTED,
        databricks=PROMOTED,
        spark=PROMOTED,
        hive=PROMOTED,
        sqlite=PROMOTED,
        clickhouse=PROMOTED,
        oracle=PROMOTED,
        trino=PROMOTED),
    Function(exp.Sub, SUM, name="-", signatures=[("this", "expression")], example="3 - 1",
        duckdb=PROMOTED,
        postgres=PROMOTED,
        mysql=PROMOTED,
        snowflake=PROMOTED,
        bigquery=PROMOTED,
        redshift=PROMOTED,
        databricks=PROMOTED,
        spark=PROMOTED,
        hive=PROMOTED,
        sqlite=PROMOTED,
        clickhouse=PROMOTED,
        oracle=PROMOTED,
        trino=PROMOTED),
    Function(exp.Mul, PRODUCT, name="*", signatures=[("this", "expression")], example="2 * 3",
        duckdb=PROMOTED,
        postgres=PROMOTED,
        mysql=PROMOTED,
        snowflake=PROMOTED,
        bigquery=PROMOTED,
        redshift=PROMOTED,
        databricks=PROMOTED,
        spark=PROMOTED,
        hive=PROMOTED,
        sqlite=PROMOTED,
        clickhouse=PROMOTED,
        oracle=PROMOTED,
        trino=PROMOTED),
    Function(exp.Neg, SUM, name="unary -", signatures=[("this",)], example="-(1 + 1)",
        duckdb=NEGATED,
        postgres=NEGATED,
        mysql=NEGATED,
        snowflake=NEGATED,
        bigquery=NEGATED,
        redshift=NEGATED,
        databricks=NEGATED,
        spark=NEGATED,
        hive=NEGATED,
        sqlite=NEGATED,
        clickhouse=NEGATED,
        oracle=NEGATED,
        trino=NEGATED),
    Function(exp.Div, DIVISION, name="/", signatures=[("this", "expression")], example="4 / 2",
        duckdb=Unmodelled(Reason.DIVISION),
        postgres=Unmodelled(Reason.DIVISION),
        mysql=Unmodelled(Reason.DIVISION),
        snowflake=Unmodelled(Reason.DIVISION),
        bigquery=Unmodelled(Reason.DIVISION),
        redshift=Unmodelled(Reason.DIVISION),
        databricks=Unmodelled(Reason.DIVISION),
        spark=Unmodelled(Reason.DIVISION),
        hive=Unmodelled(Reason.DIVISION),
        sqlite=Unmodelled(Reason.DIVISION),
        clickhouse=Unmodelled(Reason.DIVISION),
        oracle=Unmodelled(Reason.DIVISION),
        trino=Unmodelled(Reason.DIVISION)),
    Function(exp.IntDiv, DIVISION, name="//", signatures=[("this", "expression")], example="4 // 2",
        duckdb=Unmodelled(Reason.DIVISION),
        postgres=UNREACHABLE,
        mysql=Unmodelled(Reason.DIVISION),
        snowflake=UNREACHABLE,
        bigquery=Unmodelled(Reason.DIVISION),
        redshift=UNREACHABLE,
        databricks=Unmodelled(Reason.DIVISION),
        spark=Unmodelled(Reason.DIVISION),
        hive=Unmodelled(Reason.DIVISION),
        sqlite=UNREACHABLE,
        clickhouse=UNREACHABLE,
        oracle=UNREACHABLE,
        trino=UNREACHABLE),
    Function(exp.Mod, DIVISION, name="%", signatures=[("this", "expression")], example="5 % 2",
        duckdb=Unmodelled(Reason.DIVISION),
        postgres=Unmodelled(Reason.DIVISION),
        mysql=Unmodelled(Reason.DIVISION),
        snowflake=Unmodelled(Reason.DIVISION),
        bigquery=Unmodelled(Reason.DIVISION),
        redshift=Unmodelled(Reason.DIVISION),
        databricks=Unmodelled(Reason.DIVISION),
        spark=Unmodelled(Reason.DIVISION),
        hive=Unmodelled(Reason.DIVISION),
        sqlite=Unmodelled(Reason.DIVISION),
        clickhouse=Unmodelled(Reason.DIVISION),
        oracle=Unmodelled(Reason.DIVISION),
        trino=Unmodelled(Reason.DIVISION)),
    Function(exp.Abs, STRICT_CHECKED, signatures=[("this",)], example="abs(-1)",
        duckdb=Keep(0),
        postgres=Keep(0),
        mysql=Keep(0),
        snowflake=Keep(0),
        bigquery=Keep(0),
        redshift=Keep(0),
        databricks=OnArg(0, {INT: Keep(0), DECIMAL: Keep(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),  # of text a DOUBLE
        spark=OnArg(0, {INT: Keep(0), DECIMAL: Keep(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),  # of text a DOUBLE
        hive=OnArg(0, {INT: Keep(0), DECIMAL: Keep(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),  # of text a DOUBLE
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=Unmodelled(Reason.FINER_THAN_FAMILY),  # Int32 gives UInt32
        oracle=Keep(0),
        trino=Keep(0)),
    Function(exp.Floor, STRICT_CHECKED, signatures=[("this",)], example="floor(1.5)",
        duckdb=OnArg(0, {INT: "DOUBLE", DECIMAL: Family(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        postgres=OnArg(0, {INT: "DOUBLE PRECISION", DECIMAL: Family(0), FLOAT: "DOUBLE PRECISION"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        mysql=OnArg(0, {INT: Keep(0), DECIMAL: Family(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        snowflake=OnArg(0, {INT: Keep(0), DECIMAL: Family(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        bigquery=OnArg(0, {INT: "FLOAT64", DECIMAL: Keep(0), FLOAT: "FLOAT64"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),  # `floor` and the like of an INT64 are a FLOAT64
        redshift=OnArg(0, {INT: Keep(0), DECIMAL: Family(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        databricks=OnArg(0, {INT: "BIGINT", DECIMAL: Family(0), FLOAT: "BIGINT"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        spark=OnArg(0, {INT: "BIGINT", DECIMAL: Family(0), FLOAT: "BIGINT"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        hive=OnArg(0, {INT: "BIGINT", DECIMAL: Family(0), FLOAT: "BIGINT"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=OnArg(0, {INT: Keep(0), DECIMAL: Keep(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        oracle=OnArg(0, {INT: Keep(0), DECIMAL: Family(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        trino=OnArg(0, {INT: Keep(0), DECIMAL: Family(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED))),
    Function(exp.Ceil, STRICT_CHECKED, signatures=[("this",)], example="ceil(1.5)",
        duckdb=OnArg(0, {INT: "DOUBLE", DECIMAL: Family(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        postgres=OnArg(0, {INT: "DOUBLE PRECISION", DECIMAL: Family(0), FLOAT: "DOUBLE PRECISION"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        mysql=OnArg(0, {INT: Keep(0), DECIMAL: Family(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        snowflake=OnArg(0, {INT: Keep(0), DECIMAL: Family(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        bigquery=OnArg(0, {INT: "FLOAT64", DECIMAL: Keep(0), FLOAT: "FLOAT64"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),  # `floor` and the like of an INT64 are a FLOAT64
        redshift=OnArg(0, {INT: Keep(0), DECIMAL: Family(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        databricks=OnArg(0, {INT: "BIGINT", DECIMAL: Family(0), FLOAT: "BIGINT"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        spark=OnArg(0, {INT: "BIGINT", DECIMAL: Family(0), FLOAT: "BIGINT"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        hive=OnArg(0, {INT: "BIGINT", DECIMAL: Family(0), FLOAT: "BIGINT"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=OnArg(0, {INT: Keep(0), DECIMAL: Keep(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        oracle=OnArg(0, {INT: Keep(0), DECIMAL: Family(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        trino=OnArg(0, {INT: Keep(0), DECIMAL: Family(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED))),
    Function(exp.Round, STRICT_CHECKED, signatures=[("this",), ("this", "decimals")], example="round(1.5)",
        duckdb=OnArg(0, {INT: Keep(0), DECIMAL: Family(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        # `round(x)` of an integer resolves to round(double precision); only `round(numeric, int)` takes a scale.
        postgres=OnArity({
            1: OnArg(0, {INT: "DOUBLE PRECISION", DECIMAL: Family(0), FLOAT: "DOUBLE PRECISION"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
            2: OnArg(0, {INT: "NUMERIC", DECIMAL: Family(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        }, otherwise=Unmodelled(Reason.OVERLOADED)),
        mysql=OnArg(0, {INT: Keep(0), DECIMAL: Family(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        snowflake=OnArg(0, {INT: Keep(0), DECIMAL: Family(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        bigquery=OnArg(0, {INT: "FLOAT64", DECIMAL: Keep(0), FLOAT: "FLOAT64"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        redshift=OnArg(0, {INT: Keep(0), DECIMAL: Family(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        databricks=OnArg(0, {INT: Keep(0), DECIMAL: Family(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        spark=OnArg(0, {INT: Keep(0), DECIMAL: Family(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        hive=OnArg(0, {INT: Keep(0), DECIMAL: Family(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=OnArg(0, {INT: Keep(0), DECIMAL: Family(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        oracle=OnArg(0, {INT: Keep(0), DECIMAL: Family(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        trino=OnArg(0, {INT: Keep(0), DECIMAL: Family(0), FLOAT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED))),

    # comparison, logic and bit operators
    Function(exp.NEQ, STRICT_CASTS, name="<>", signatures=[("this", "expression")], example="1 <> 2",
        duckdb="BOOLEAN",
        postgres="BOOLEAN",
        mysql="BIGINT",
        snowflake="BOOLEAN",
        bigquery="BOOL",
        redshift="BOOLEAN",
        databricks="BOOLEAN",
        spark="BOOLEAN",
        hive="BOOLEAN",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt8",
        oracle="BOOLEAN",
        trino="BOOLEAN"),
    Function(exp.GT, STRICT_CASTS, name=">", signatures=[("this", "expression")], example="1 > 2",
        duckdb="BOOLEAN",
        postgres="BOOLEAN",
        mysql="BIGINT",
        snowflake="BOOLEAN",
        bigquery="BOOL",
        redshift="BOOLEAN",
        databricks="BOOLEAN",
        spark="BOOLEAN",
        hive="BOOLEAN",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt8",
        oracle="BOOLEAN",
        trino="BOOLEAN"),
    Function(exp.GTE, STRICT_CASTS, name=">=", signatures=[("this", "expression")], example="1 >= 2",
        duckdb="BOOLEAN",
        postgres="BOOLEAN",
        mysql="BIGINT",
        snowflake="BOOLEAN",
        bigquery="BOOL",
        redshift="BOOLEAN",
        databricks="BOOLEAN",
        spark="BOOLEAN",
        hive="BOOLEAN",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt8",
        oracle="BOOLEAN",
        trino="BOOLEAN"),
    Function(exp.LT, STRICT_CASTS, name="<", signatures=[("this", "expression")], example="1 < 2",
        duckdb="BOOLEAN",
        postgres="BOOLEAN",
        mysql="BIGINT",
        snowflake="BOOLEAN",
        bigquery="BOOL",
        redshift="BOOLEAN",
        databricks="BOOLEAN",
        spark="BOOLEAN",
        hive="BOOLEAN",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt8",
        oracle="BOOLEAN",
        trino="BOOLEAN"),
    Function(exp.LTE, STRICT_CASTS, name="<=", signatures=[("this", "expression")], example="1 <= 2",
        duckdb="BOOLEAN",
        postgres="BOOLEAN",
        mysql="BIGINT",
        snowflake="BOOLEAN",
        bigquery="BOOL",
        redshift="BOOLEAN",
        databricks="BOOLEAN",
        spark="BOOLEAN",
        hive="BOOLEAN",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt8",
        oracle="BOOLEAN",
        trino="BOOLEAN"),
    Function(exp.Like, STRICT_CASTS, name="LIKE", signatures=[("this", "expression")], example="'a' LIKE 'b'",
        duckdb="BOOLEAN",
        postgres="BOOLEAN",
        mysql="BIGINT",
        snowflake="BOOLEAN",
        bigquery="BOOL",
        redshift="BOOLEAN",
        databricks="BOOLEAN",
        spark="BOOLEAN",
        hive="BOOLEAN",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt8",
        oracle="BOOLEAN",
        trino="BOOLEAN"),
    Function(exp.ILike, STRICT_CASTS, name="ILIKE", signatures=[("this", "expression")], example="'a' ILIKE 'b'",
        duckdb="BOOLEAN",
        postgres="BOOLEAN",
        mysql="BIGINT",
        snowflake="BOOLEAN",
        bigquery="BOOL",
        redshift="BOOLEAN",
        databricks="BOOLEAN",
        spark="BOOLEAN",
        hive="BOOLEAN",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt8",
        oracle="BOOLEAN",
        trino="BOOLEAN"),
    Function(exp.Not, STRICT_CASTS, name="NOT", signatures=[("this",)], example="NOT TRUE",
        duckdb="BOOLEAN",
        postgres="BOOLEAN",
        mysql="BIGINT",
        snowflake="BOOLEAN",
        bigquery="BOOL",
        redshift="BOOLEAN",
        databricks="BOOLEAN",
        spark="BOOLEAN",
        hive="BOOLEAN",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt8",
        oracle="BOOLEAN",
        trino="BOOLEAN"),
    Function(exp.Between, BETWEEN, name="BETWEEN", signatures=[("this", "low", "high")], example="1 BETWEEN 0 AND 2",
        duckdb="BOOLEAN",
        postgres="BOOLEAN",
        mysql="BIGINT",
        snowflake="BOOLEAN",
        bigquery="BOOL",
        redshift="BOOLEAN",
        databricks="BOOLEAN",
        spark="BOOLEAN",
        hive="BOOLEAN",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt8",
        oracle="BOOLEAN",
        trino="BOOLEAN"),
    Function(exp.Nullif, STRICT_IN_FIRST, signatures=[("this", "expression")], example="nullif(1, 2)",
        duckdb=Common(0, 1),
        postgres=Common(0, 1),
        mysql=Common(0, 1),
        snowflake=Common(0, 1),
        bigquery=Common(0, 1),
        redshift=Common(0, 1),
        databricks=Common(0, 1),
        spark=Common(0, 1),
        hive=Common(0, 1),
        sqlite=Common(0, 1),
        clickhouse=Common(0, 1),
        oracle=Common(0, 1),
        trino=Common(0, 1)),
    Function(exp.BitwiseAnd, STRICT_CASTS, name="&", signatures=[("this", "expression")], example="1 & 2",
        duckdb=Common(0, 1),
        postgres=Common(0, 1),
        mysql="BIGINT UNSIGNED",
        snowflake=Common(0, 1),
        bigquery=Common(0, 1),
        redshift=Common(0, 1),
        databricks=Common(0, 1),
        spark=Common(0, 1),
        hive=Common(0, 1),
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=Common(0, 1),
        oracle=Common(0, 1),
        trino=Common(0, 1)),
    Function(exp.BitwiseOr, STRICT_CASTS, name="|", signatures=[("this", "expression")], example="1 | 2",
        duckdb=Common(0, 1),
        postgres=Common(0, 1),
        mysql="BIGINT UNSIGNED",
        snowflake=Common(0, 1),
        bigquery=Common(0, 1),
        redshift=Common(0, 1),
        databricks=Common(0, 1),
        spark=Common(0, 1),
        hive=Common(0, 1),
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=Common(0, 1),
        oracle=Common(0, 1),
        trino=Common(0, 1)),
    Function(exp.BitwiseXor, STRICT_CASTS, name="^", signatures=[("this", "expression")], example="xor(1, 2)",
        duckdb=Common(0, 1),
        postgres=Common(0, 1),
        mysql="BIGINT UNSIGNED",
        snowflake=Common(0, 1),
        bigquery=Common(0, 1),
        redshift=UNREACHABLE,
        databricks=Common(0, 1),
        spark=Common(0, 1),
        hive=Common(0, 1),
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=Common(0, 1),
        oracle=Common(0, 1),
        trino=Common(0, 1)),
    Function(exp.BitwiseLeftShift, STRICT_CASTS, name="<<", signatures=[("this", "expression")], example="1 << 2",
        duckdb=Keep(0),
        postgres=Keep(0),
        mysql="BIGINT UNSIGNED",
        snowflake=Keep(0),
        bigquery=Keep(0),
        redshift=Keep(0),
        databricks=OnArg(0, {INT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        spark=OnArg(0, {INT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        hive=OnArg(0, {INT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=Keep(0),
        oracle=Keep(0),
        trino=Keep(0)),
    Function(exp.BitwiseRightShift, STRICT_CASTS, name=">>", signatures=[("this", "expression")], example="8 >> 2",
        duckdb=Keep(0),
        postgres=Keep(0),
        mysql="BIGINT UNSIGNED",
        snowflake=Keep(0),
        bigquery=Keep(0),
        redshift=Keep(0),
        databricks=OnArg(0, {INT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        spark=OnArg(0, {INT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        hive=OnArg(0, {INT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=Keep(0),
        oracle=Keep(0),
        trino=Keep(0)),
    Function(exp.BitwiseNot, STRICT_CASTS, name="~", signatures=[("this",)], example="~1",
        duckdb=Keep(0),
        postgres=Keep(0),
        mysql="BIGINT UNSIGNED",
        snowflake=Keep(0),
        bigquery=Keep(0),
        redshift=Keep(0),
        databricks=Keep(0),
        spark=Keep(0),
        hive=Keep(0),
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=Keep(0),
        oracle=Keep(0),
        trino=Keep(0)),

    # cast
    Function(exp.Cast, CAST, name="CAST", signatures=[("this",)], ignores=("to", "format", "default",), example="CAST('1' AS BIGINT)",
        duckdb=target,
        postgres=target,
        mysql=target,
        snowflake=target,
        bigquery=target,
        redshift=target,
        databricks=target,
        spark=UNREACHABLE,
        hive=UNREACHABLE,
        sqlite=target,
        clickhouse=target,
        oracle=target,
        trino=target),
    Function(exp.TryCast, TRY_CAST, name="TRY_CAST", signatures=[("this",)], ignores=("to", "format", "default",), example="TRY_CAST('1' AS BIGINT)",
        duckdb=target,
        postgres=ABSENT,
        mysql=ABSENT,
        snowflake=target,
        bigquery=target,
        redshift=target,
        databricks=target,
        spark=target,
        hive=target,
        sqlite=ABSENT,
        clickhouse=target,
        oracle=target,
        trino=target),

    # text
    Function(exp.Lower, STRICT, signatures=[("this",)], example="lower('A')",
        duckdb="VARCHAR",
        postgres="TEXT",
        mysql=Unmodelled(Reason.KEEPS_ARGUMENT_PARAMETERS),  # a text result carries its argument's length and collation
        snowflake="VARCHAR",
        bigquery=Keep(0),
        redshift="VARCHAR",
        databricks="STRING",
        spark="STRING",
        hive="STRING",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="String",
        oracle=Keep(0),
        trino=Keep(0)),
    Function(exp.Upper, STRICT, signatures=[("this",)], example="upper('a')",
        duckdb="VARCHAR",
        postgres="TEXT",
        mysql=Unmodelled(Reason.KEEPS_ARGUMENT_PARAMETERS),  # a text result carries its argument's length and collation
        snowflake="VARCHAR",
        bigquery=Keep(0),
        redshift="VARCHAR",
        databricks="STRING",
        spark="STRING",
        hive="STRING",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="String",
        oracle=Keep(0),
        trino=Keep(0)),
    Function(exp.Length, STRICT, signatures=[("this",)], example="length('abc')",
        duckdb="BIGINT",
        postgres="INTEGER",
        mysql="INT",
        snowflake="NUMBER",
        bigquery="INT64",
        redshift="INTEGER",
        databricks="INT",
        spark="INT",
        hive="INT",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt64",
        oracle="NUMBER",
        trino="BIGINT"),
    Function(exp.Trim, STRICT_UNLESS_EMPTY_IS_NULL, signatures=[("this",)], example="trim(' a ')",
        duckdb="VARCHAR",
        postgres="TEXT",
        mysql=Unmodelled(Reason.KEEPS_ARGUMENT_PARAMETERS),  # a text result carries its argument's length and collation
        snowflake="VARCHAR",
        bigquery=Keep(0),
        redshift="VARCHAR",
        databricks="STRING",
        spark="STRING",
        hive="STRING",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="String",
        oracle=Keep(0),
        trino=Keep(0)),
    Function(exp.Concat, PER_DIALECT, signatures=[("*expressions",)], example="concat('a', 'b')",
        duckdb=(Unmodelled(Reason.OVERLOADED), NEVER_NULL),  # of a list
        postgres=("TEXT", NEVER_NULL),
        mysql=(Unmodelled(Reason.KEEPS_ARGUMENT_PARAMETERS), STRICT_GROWING),  # NULL past max_allowed_packet
        snowflake=(OnArg(0, {TEXT: "VARCHAR"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)), STRICT),
        bigquery=(Keep(0), STRICT),
        redshift=("VARCHAR", CONSERVATIVE),
        databricks=(Unmodelled(Reason.OVERLOADED), STRICT),  # of arrays
        spark=(Unmodelled(Reason.OVERLOADED), STRICT),  # of arrays
        hive=(Unmodelled(Reason.OVERLOADED), STRICT),  # BINARY of BINARY
        sqlite=(Unmodelled(Reason.STORAGE_CLASS), CONSERVATIVE),
        clickhouse=("String", CONSERVATIVE),
        oracle=(Keep(0), CONSERVATIVE),
        trino=("VARCHAR", STRICT)),
    Function(exp.ConcatWs, PER_DIALECT, signatures=[("*expressions",)], example="concat_ws('-', 'a', 1)",
        duckdb=("VARCHAR", SEPARATOR_STRICT),
        postgres=("TEXT", SEPARATOR_STRICT),
        mysql=(Unmodelled(Reason.KEEPS_ARGUMENT_PARAMETERS), SEPARATOR_STRICT),
        snowflake=("VARCHAR", STRICT),
        bigquery=(ABSENT, CONSERVATIVE),  # BigQuery has no concat_ws
        redshift=("VARCHAR", CONSERVATIVE),
        databricks=("STRING", SEPARATOR_STRICT),
        spark=("STRING", SEPARATOR_STRICT),
        hive=("STRING", CONSERVATIVE),
        sqlite=(Unmodelled(Reason.STORAGE_CLASS), SEPARATOR_STRICT),
        clickhouse=("String", STRICT),
        oracle=("VARCHAR2", CONSERVATIVE),
        trino=("VARCHAR", CONSERVATIVE)),  # not modelled: it skips a NULL VARCHAR, but its ARRAY(VARCHAR) overload is NULL for a NULL array, and SQLGlot parses both alike
    Function(exp.DPipe, PER_DIALECT, name="||", signatures=[("this", "expression")], example="'a' || 'b'",
        duckdb=(OnArg(0, {TEXT: "VARCHAR"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)), STRICT),
        postgres=(OnArg(0, {TEXT: "TEXT"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)), LENIENT),  # `ARRAY[1] || NULL` is `{1}`; a TEXT or VARCHAR operand gives a TEXT
        mysql=(UNREACHABLE, CONSERVATIVE),  # `||` is OR in MySQL
        snowflake=(OnArg(0, {TEXT: "VARCHAR"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)), STRICT),
        bigquery=(Keep(0), STRICT),
        redshift=(OnArg(0, {TEXT: "VARCHAR"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)), STRICT),
        databricks=(OnArg(0, {TEXT: "STRING"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)), STRICT),  # not `||` of arrays
        spark=(OnArg(0, {TEXT: "STRING"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)), STRICT),  # not `||` of arrays
        hive=(OnArg(0, {TEXT: "STRING"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)), STRICT),
        sqlite=(Unmodelled(Reason.STORAGE_CLASS), STRICT),
        clickhouse=("String", CONSERVATIVE),
        oracle=(OnArg(0, {TEXT: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)), CONSERVATIVE),
        trino=(OnArg(0, {TEXT: "VARCHAR"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)), STRICT)),  # unlike Postgres, a NULL array or element operand makes `||` NULL too
    Function(exp.Replace, REPLACE, signatures=[("this", "expression", "replacement")], example="replace('ab', 'a', 'c')",
        duckdb="VARCHAR",
        postgres="TEXT",
        mysql=Unmodelled(Reason.KEEPS_ARGUMENT_PARAMETERS),  # a text result carries its argument's length and collation
        snowflake="VARCHAR",
        bigquery=Keep(0),
        redshift="VARCHAR",
        databricks="STRING",
        spark="STRING",
        hive="STRING",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="String",
        oracle=Keep(0),
        trino="VARCHAR"),
    Function(exp.Left, STRICT_TEXT, signatures=[("this", "expression")], example="left('abc', 2)",
        duckdb="VARCHAR",
        postgres="TEXT",
        mysql=Unmodelled(Reason.KEEPS_ARGUMENT_PARAMETERS),  # a text result carries its argument's length and collation
        snowflake=Keep(0),
        bigquery=Keep(0),
        redshift="VARCHAR",
        databricks=OnArg(0, {BYTES: "BINARY"}, otherwise="STRING"),
        spark=OnArg(0, {BYTES: "BINARY"}, otherwise="STRING"),
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="String",
        oracle=ABSENT,
        trino=ABSENT),
    Function(exp.Right, STRICT_TEXT, signatures=[("this", "expression")], example="right('abc', 2)",
        duckdb="VARCHAR",
        postgres="TEXT",
        mysql=Unmodelled(Reason.KEEPS_ARGUMENT_PARAMETERS),  # a text result carries its argument's length and collation
        snowflake=Keep(0),
        bigquery=Keep(0),
        redshift="VARCHAR",
        databricks="STRING",
        spark="STRING",
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="String",
        oracle=ABSENT,
        trino=ABSENT),
    Function(exp.Substring, STRICT_TEXT, signatures=[("this", "start", "length"), ("this", "start")], example="substring('abcd', 2, 2)",
        duckdb="VARCHAR",
        postgres=OnArg(0, {BYTES: "BYTEA"}, otherwise="TEXT"),
        mysql=Unmodelled(Reason.KEEPS_ARGUMENT_PARAMETERS),  # a text result carries its argument's length and collation
        snowflake=Keep(0),
        bigquery=Keep(0),
        redshift="VARCHAR",
        databricks=OnArg(0, {BYTES: "BINARY"}, otherwise="STRING"),
        spark=OnArg(0, {BYTES: "BINARY"}, otherwise="STRING"),
        hive=OnArg(0, {BYTES: "BINARY"}, otherwise="STRING"),
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="String",
        oracle=Keep(0),
        trino=Keep(0)),
    Function(exp.Pad, STRICT_GROWING, signatures=[("this", "expression", "fill_pattern"), ("this", "expression")], example="lpad('a', 3, '0')",
        duckdb="VARCHAR",
        postgres="TEXT",
        mysql=Unmodelled(Reason.KEEPS_ARGUMENT_PARAMETERS),  # a text result carries its argument's length and collation
        snowflake=Keep(0),
        bigquery=Keep(0),
        redshift="VARCHAR",
        databricks="STRING",
        spark="STRING",
        hive="STRING",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="String",
        oracle=Keep(0),
        trino="VARCHAR"),
    Function(exp.Repeat, CONSERVATIVE, signatures=[("this", "times")], example="repeat('a', 2)",
        duckdb=OnArg(0, {TEXT: "VARCHAR", BYTES: "BLOB"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        postgres="TEXT",
        mysql=Unmodelled(Reason.KEEPS_ARGUMENT_PARAMETERS),  # a text result carries its argument's length and collation
        snowflake="VARCHAR",
        bigquery=Keep(0),
        redshift="VARCHAR",
        databricks="STRING",
        spark="STRING",
        hive="STRING",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="String",
        oracle=ABSENT,
        trino=Unmodelled(Reason.OVERLOADED)),  # repeat is an array function
    Function(exp.Reverse, STRICT_UNLESS_EMPTY_IS_NULL, signatures=[("this",)], example="reverse('ab')",
        duckdb="VARCHAR",
        postgres=OnArg(0, {BYTES: "BYTEA"}, otherwise="TEXT"),
        mysql=Unmodelled(Reason.KEEPS_ARGUMENT_PARAMETERS),  # a text result carries its argument's length and collation
        snowflake=Keep(0),
        bigquery=Keep(0),
        redshift="VARCHAR",
        databricks=OnArg(0, {TEXT: "STRING"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),  # not `reverse` of arrays
        spark=OnArg(0, {TEXT: "STRING"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),  # not `reverse` of arrays
        hive="STRING",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="String",
        oracle=ABSENT,
        trino=Keep(0)),
    Function(exp.Initcap, STRICT_UNLESS_EMPTY_IS_NULL, signatures=[("this",)], example="initcap('ab')",
        duckdb=ABSENT,
        postgres="TEXT",
        mysql=ABSENT,
        snowflake="VARCHAR",
        bigquery="STRING",
        redshift="VARCHAR",
        databricks="STRING",
        spark="STRING",
        hive="STRING",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="String",
        oracle=Keep(0),
        trino=ABSENT),
    Function(exp.SplitPart, CONSERVATIVE, signatures=[("this", "delimiter", "part_index")], example="split_part('a-b', '-', 1)",
        duckdb="VARCHAR",
        postgres="TEXT",
        mysql=ABSENT,
        snowflake="VARCHAR",
        bigquery=ABSENT,
        redshift="VARCHAR",
        databricks="STRING",
        spark="STRING",
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="String",
        oracle=ABSENT,
        trino="VARCHAR"),
    Function(exp.Translate, STRICT_UNLESS_EMPTY_IS_NULL, signatures=[("this", "from_", "to")], example="translate('ab', 'a', 'c')",
        duckdb="VARCHAR",
        postgres="TEXT",
        mysql=ABSENT,
        snowflake="VARCHAR",
        bigquery=Keep(0),
        redshift="VARCHAR",
        databricks="STRING",
        spark="STRING",
        hive="STRING",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="String",
        oracle=Keep(0),
        trino="VARCHAR"),
    Function(exp.Overlay, CONSERVATIVE, signatures=[("this", "expression", "from_", "for_")], example="overlay('abc' PLACING 'x' FROM 1)",
        duckdb="VARCHAR",
        postgres=OnArg(0, {BYTES: "BYTEA"}, otherwise="TEXT"),
        mysql=ABSENT,
        snowflake=ABSENT,
        bigquery=ABSENT,
        redshift=ABSENT,
        databricks="STRING",
        spark="STRING",
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="String",
        oracle=ABSENT,
        trino="VARCHAR"),
    Function(exp.Normalize, CONSERVATIVE, signatures=[("this", "form")], example="normalize('a')",
        duckdb=ABSENT,
        postgres="TEXT",
        mysql=ABSENT,
        snowflake=ABSENT,
        bigquery="STRING",
        redshift=ABSENT,
        databricks=ABSENT,
        spark=ABSENT,
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=ABSENT,
        oracle=ABSENT,
        trino="VARCHAR"),
    Function(exp.Chr, CONSERVATIVE, signatures=[("expressions", "charset")], example="chr(65)",
        duckdb="VARCHAR",
        postgres="TEXT",
        mysql="VARBINARY",
        snowflake="VARCHAR",
        bigquery="STRING",
        redshift="VARCHAR",
        databricks="STRING",
        spark="STRING",
        hive="STRING",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="String",
        oracle="VARCHAR2",
        trino="VARCHAR"),
    Function(exp.Format, CONSERVATIVE, signatures=[("this", "expressions")], example="format('{}', 1)",
        duckdb="VARCHAR",
        postgres="TEXT",
        mysql=UNREACHABLE,
        snowflake=ABSENT,
        bigquery="STRING",
        redshift=ABSENT,
        databricks=ABSENT,
        spark=ABSENT,
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="String",
        oracle=ABSENT,
        trino="VARCHAR"),
    Function(exp.ArrayToString, CONSERVATIVE, signatures=[("this", "expression", "null")], example="array_to_string([1, 2], ',')",
        duckdb="VARCHAR",
        postgres="TEXT",
        mysql=ABSENT,
        snowflake="VARCHAR",
        bigquery="STRING",
        redshift=ABSENT,
        databricks="STRING",
        spark="STRING",
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="String",
        oracle=ABSENT,
        trino="VARCHAR"),
    Function(exp.RegexpReplace, CONSERVATIVE, signatures=[("this", "expression", "replacement", "position", "occurrence", "modifiers")], example="regexp_replace('a', 'a', 'b')",
        duckdb="VARCHAR",
        postgres="TEXT",
        mysql="LONGTEXT",  # always LONGTEXT
        snowflake="VARCHAR",
        bigquery=Keep(0),
        redshift="VARCHAR",
        databricks="STRING",
        spark="STRING",
        hive="STRING",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="String",
        oracle=Keep(0),
        trino="VARCHAR"),
    Function(exp.RegexpExtract, CONSERVATIVE, signatures=[("this", "expression", "position", "occurrence", "parameters", "group")], example="regexp_extract('a', 'a')",
        duckdb=Unmodelled(Reason.OVERLOADED),  # a STRUCT for a list of group names
        postgres=ABSENT,
        mysql=ABSENT,
        snowflake="VARCHAR",
        bigquery=Keep(0),
        redshift="VARCHAR",
        databricks="STRING",
        spark="STRING",
        hive="STRING",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="String",
        oracle=ABSENT,
        trino="VARCHAR"),
    Function(exp.RegexpSubstr, CONSERVATIVE, signatures=[("this", "expression", "position", "occurrence", "parameters", "group")], example="regexp_substr('a', 'a')",
        duckdb=ABSENT,
        postgres="TEXT",
        mysql=Unmodelled(Reason.KEEPS_ARGUMENT_PARAMETERS),
        snowflake=UNREACHABLE,
        bigquery=UNREACHABLE,
        redshift=UNREACHABLE,
        databricks="STRING",
        spark="STRING",
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=UNREACHABLE,
        oracle=Keep(0),
        trino=ABSENT),
    Function(exp.RegexpLike, CONSERVATIVE, signatures=[("this", "expression", "flag")], example="regexp_matches('a', 'a')",
        duckdb="BOOLEAN",
        postgres="BOOLEAN",
        mysql="INT",
        snowflake="BOOLEAN",
        bigquery="BOOL",
        redshift=ABSENT,
        databricks="BOOLEAN",
        spark="BOOLEAN",
        hive="BOOLEAN",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt8",
        oracle="BOOLEAN",
        trino="BOOLEAN"),
    Function(exp.RegexpFullMatch, CONSERVATIVE, signatures=[("this", "expression", "options")], example="regexp_full_match('a', 'a')",
        duckdb="BOOLEAN",
        postgres=ABSENT,
        mysql=ABSENT,
        snowflake=ABSENT,
        bigquery=ABSENT,
        redshift=ABSENT,
        databricks=ABSENT,
        spark=ABSENT,
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=ABSENT,
        oracle=ABSENT,
        trino=ABSENT),
    Function(exp.StartsWith, CONSERVATIVE, signatures=[("this", "expression")], example="starts_with('ab', 'a')",
        duckdb="BOOLEAN",
        postgres="BOOLEAN",
        mysql=ABSENT,
        snowflake="BOOLEAN",
        bigquery="BOOL",
        redshift=ABSENT,
        databricks="BOOLEAN",
        spark="BOOLEAN",
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt8",
        oracle=ABSENT,
        trino="BOOLEAN"),
    Function(exp.EndsWith, CONSERVATIVE, signatures=[("this", "expression")], example="ends_with('ab', 'b')",
        duckdb="BOOLEAN",
        postgres=ABSENT,
        mysql=ABSENT,
        snowflake="BOOLEAN",
        bigquery="BOOL",
        redshift=ABSENT,
        databricks="BOOLEAN",
        spark="BOOLEAN",
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt8",
        oracle=ABSENT,
        trino="BOOLEAN"),
    Function(exp.Contains, CONSERVATIVE, signatures=[("this", "expression", "json_scope")], example="contains('ab', 'a')",
        duckdb="BOOLEAN",
        postgres=ABSENT,
        mysql=ABSENT,
        snowflake="BOOLEAN",
        bigquery=ABSENT,
        redshift=ABSENT,
        databricks="BOOLEAN",
        spark="BOOLEAN",
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=ABSENT,
        oracle=ABSENT,
        trino=UNREACHABLE),
    Function(exp.StrPosition, STRICT, signatures=[("this", "substr")], example="strpos('abc', 'b')",
        duckdb="BIGINT",
        postgres="INTEGER",
        mysql="INT",
        snowflake="NUMBER",
        bigquery="INT64",
        redshift="INTEGER",
        databricks="INT",
        spark="INT",
        hive="INT",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt64",
        oracle="NUMBER",
        trino="BIGINT"),
    Function(exp.Ascii, CONSERVATIVE, signatures=[("this",)], example="ascii('a')",
        duckdb="INTEGER",
        postgres="INTEGER",
        mysql="INT",
        snowflake="NUMBER",
        bigquery="INT64",
        redshift="INTEGER",
        databricks="INT",
        spark="INT",
        hive="INT",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="Int32",
        oracle="NUMBER",
        trino=ABSENT),
    Function(exp.BitLength, CONSERVATIVE, signatures=[("this",)], example="bit_length('a')",
        duckdb="BIGINT",
        postgres="INTEGER",
        mysql="INT",
        snowflake="NUMBER",
        bigquery=ABSENT,
        redshift=ABSENT,
        databricks="INT",
        spark="INT",
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=ABSENT,
        oracle=ABSENT,
        trino=ABSENT),
    Function(exp.ToChar, CONSERVATIVE, signatures=[("this", "format", "nlsparam")], example="to_char(DATE '2020-01-01', 'YYYY')",
        duckdb=ABSENT,
        postgres=UNREACHABLE,
        mysql=ABSENT,
        snowflake=UNREACHABLE,
        bigquery=ABSENT,
        redshift=UNREACHABLE,
        databricks="STRING",
        spark="STRING",
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=ABSENT,
        oracle=UNREACHABLE,
        trino=UNREACHABLE),
    Function("Anonymous:octet_length", CONSERVATIVE, signatures=[("*expressions",)], example="octet_length(CAST('a' AS BLOB))",
        duckdb="BIGINT",
        postgres="INTEGER",
        mysql="INT",
        snowflake=UNREACHABLE,
        bigquery=UNREACHABLE,
        redshift="INTEGER",
        databricks="INT",
        spark="INT",
        hive="INT",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt64",
        oracle=ABSENT,
        trino=ABSENT),
    Function("Anonymous:strlen", CONSERVATIVE, signatures=[("*expressions",)], example="strlen('a')",
        duckdb="BIGINT",
        postgres=ABSENT,
        mysql=ABSENT,
        snowflake=ABSENT,
        bigquery=ABSENT,
        redshift=ABSENT,
        databricks=ABSENT,
        spark=ABSENT,
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=ABSENT,
        oracle=ABSENT,
        trino=ABSENT),
    Function("Anonymous:prefix", CONSERVATIVE, signatures=[("*expressions",)], example="prefix('ab', 'a')",
        duckdb="BOOLEAN",
        postgres=ABSENT,
        mysql=ABSENT,
        snowflake=ABSENT,
        bigquery=ABSENT,
        redshift=ABSENT,
        databricks=ABSENT,
        spark=ABSENT,
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=ABSENT,
        oracle=ABSENT,
        trino=ABSENT),
    Function("Anonymous:suffix", CONSERVATIVE, signatures=[("*expressions",)], example="suffix('ab', 'b')",
        duckdb="BOOLEAN",
        postgres=ABSENT,
        mysql=ABSENT,
        snowflake=ABSENT,
        bigquery=ABSENT,
        redshift=ABSENT,
        databricks=ABSENT,
        spark=ABSENT,
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=ABSENT,
        oracle=ABSENT,
        trino=ABSENT),
    Function("Anonymous:nfc_normalize", CONSERVATIVE, signatures=[("*expressions",)], example="nfc_normalize('a')",
        duckdb="VARCHAR",
        postgres=ABSENT,
        mysql=ABSENT,
        snowflake=ABSENT,
        bigquery=ABSENT,
        redshift=ABSENT,
        databricks=ABSENT,
        spark=ABSENT,
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=ABSENT,
        oracle=ABSENT,
        trino=ABSENT),

    # math
    Function(exp.Greatest, PER_DIALECT, signatures=[("this", "*expressions")], example="greatest(1, 2)",
        duckdb=(Common(0, 1), SKIPS_NULL),
        postgres=(Common(0, 1), SKIPS_NULL),
        mysql=(Common(0, 1), NULL_IF_ANY),
        snowflake=(Common(0, 1), CONSERVATIVE),
        bigquery=(Common(0, 1), CONSERVATIVE),
        redshift=(Common(0, 1), CONSERVATIVE),
        databricks=(Common(0, 1), CONSERVATIVE),
        spark=(Common(0, 1), SKIPS_NULL),
        hive=(Common(0, 1), CONSERVATIVE),
        sqlite=(Unmodelled(Reason.STORAGE_CLASS), CONSERVATIVE),
        clickhouse=(Common(0, 1), CONSERVATIVE),
        oracle=(Common(0, 1), CONSERVATIVE),
        trino=(Common(0, 1), NULL_IF_ANY)),
    Function(exp.Least, PER_DIALECT, signatures=[("this", "*expressions")], example="least(1, 2)",
        duckdb=(Common(0, 1), SKIPS_NULL),
        postgres=(Common(0, 1), SKIPS_NULL),
        mysql=(Common(0, 1), NULL_IF_ANY),
        snowflake=(Common(0, 1), CONSERVATIVE),
        bigquery=(Common(0, 1), CONSERVATIVE),
        redshift=(Common(0, 1), CONSERVATIVE),
        databricks=(Common(0, 1), CONSERVATIVE),
        spark=(Common(0, 1), SKIPS_NULL),
        hive=(Common(0, 1), CONSERVATIVE),
        sqlite=(Unmodelled(Reason.STORAGE_CLASS), CONSERVATIVE),
        clickhouse=(Common(0, 1), CONSERVATIVE),
        oracle=(Common(0, 1), CONSERVATIVE),
        trino=(Common(0, 1), NULL_IF_ANY)),
    Function(exp.Sign, STRICT_CHECKED, signatures=[("this",)], example="sign(1)",
        duckdb="TINYINT",
        postgres=OnArg(0, {INT: "DOUBLE PRECISION", DECIMAL: "NUMERIC", FLOAT: "DOUBLE PRECISION"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        mysql="BIGINT",
        snowflake="NUMBER",
        bigquery=Keep(0),
        redshift=Keep(0),
        databricks="DOUBLE",
        spark="DOUBLE",
        hive="DOUBLE",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="Int8",
        oracle="NUMBER",
        trino=OnArg(0, {DECIMAL: Family(0)}, otherwise=Keep(0))),  # `sign` of a decimal(10,2) is a decimal(1,0)
    Function(exp.Ln, CONSERVATIVE, signatures=[("this",)], example="ln(2)",
        duckdb="DOUBLE",
        postgres=OnArg(0, {INT: "DOUBLE PRECISION", DECIMAL: "NUMERIC", FLOAT: "DOUBLE PRECISION"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        mysql="DOUBLE",
        snowflake="FLOAT",  # `ln` and the like are FLOAT but for a DECFLOAT
        bigquery=OnArg(0, {INT: "FLOAT64", DECIMAL: "NUMERIC", FLOAT: "FLOAT64"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),  # BIGNUMERIC gave BIGNUMERIC: not a family yet
        redshift="DOUBLE PRECISION",
        databricks="DOUBLE",
        spark="DOUBLE",
        hive="DOUBLE",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="Float64",
        oracle=Keep(0),
        trino="DOUBLE"),
    Function(exp.Exp, CONSERVATIVE, signatures=[("this",)], example="exp(2)",
        duckdb="DOUBLE",
        postgres=OnArg(0, {INT: "DOUBLE PRECISION", DECIMAL: "NUMERIC", FLOAT: "DOUBLE PRECISION"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        mysql="DOUBLE",
        snowflake="FLOAT",
        bigquery=OnArg(0, {INT: "FLOAT64", DECIMAL: "NUMERIC", FLOAT: "FLOAT64"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),  # BIGNUMERIC gave BIGNUMERIC: not a family yet
        redshift="DOUBLE PRECISION",
        databricks="DOUBLE",
        spark="DOUBLE",
        hive="DOUBLE",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="Float64",
        oracle=Keep(0),
        trino="DOUBLE"),
    Function(exp.Sqrt, CONSERVATIVE, signatures=[("this",)], example="sqrt(2)",
        duckdb="DOUBLE",
        postgres=OnArg(0, {INT: "DOUBLE PRECISION", DECIMAL: "NUMERIC", FLOAT: "DOUBLE PRECISION"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        mysql="DOUBLE",
        snowflake="FLOAT",
        bigquery=OnArg(0, {INT: "FLOAT64", DECIMAL: "NUMERIC", FLOAT: "FLOAT64"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),  # BIGNUMERIC gave BIGNUMERIC: not a family yet
        redshift="DOUBLE PRECISION",
        databricks="DOUBLE",
        spark="DOUBLE",
        hive="DOUBLE",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="Float64",
        oracle=Keep(0),
        trino="DOUBLE"),
    Function(exp.Pow, CONSERVATIVE, signatures=[("this", "expression")], example="power(2, 2)",
        duckdb="DOUBLE",
        postgres=POSTGRES_MATH,
        mysql="DOUBLE",
        snowflake="FLOAT",
        bigquery=BIGQUERY_MATH,
        redshift="DOUBLE PRECISION",
        databricks="DOUBLE",
        spark="DOUBLE",
        hive="DOUBLE",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="Float64",
        oracle=Keep(0),
        trino="DOUBLE"),
    Function(exp.Log, CONSERVATIVE, signatures=[("this", "expression")], example="log(2, 8)",
        duckdb="DOUBLE",
        # `log(x)` of an integer or a double is a double precision; `log(b, x)` takes and gives a numeric only.
        postgres=OnArity({
            1: OnArg(0, {INT: "DOUBLE PRECISION", FLOAT: "DOUBLE PRECISION", DECIMAL: "NUMERIC"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
            2: OnArg(0, {INT: "NUMERIC", DECIMAL: "NUMERIC"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        }, otherwise=Unmodelled(Reason.OVERLOADED)),
        mysql="DOUBLE",
        snowflake="FLOAT",
        bigquery=BIGQUERY_MATH,
        redshift="DOUBLE PRECISION",
        databricks="DOUBLE",
        spark="DOUBLE",
        hive="DOUBLE",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="Float64",
        oracle=Keep(0),
        trino="DOUBLE"),
    Function(exp.Sin, CONSERVATIVE, signatures=[("this",)], example="sin(0.5)",
        duckdb="DOUBLE",
        postgres="DOUBLE PRECISION",
        mysql="DOUBLE",
        snowflake="FLOAT",
        bigquery="FLOAT64",
        redshift="DOUBLE PRECISION",
        databricks="DOUBLE",
        spark="DOUBLE",
        hive="DOUBLE",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="Float64",
        oracle=Keep(0),
        trino="DOUBLE"),
    Function(exp.Cos, CONSERVATIVE, signatures=[("this",)], example="cos(0.5)",
        duckdb="DOUBLE",
        postgres="DOUBLE PRECISION",
        mysql="DOUBLE",
        snowflake="FLOAT",
        bigquery="FLOAT64",
        redshift="DOUBLE PRECISION",
        databricks="DOUBLE",
        spark="DOUBLE",
        hive="DOUBLE",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="Float64",
        oracle=Keep(0),
        trino="DOUBLE"),
    Function(exp.Tan, CONSERVATIVE, signatures=[("this",)], example="tan(0.5)",
        duckdb="DOUBLE",
        postgres="DOUBLE PRECISION",
        mysql="DOUBLE",
        snowflake="FLOAT",
        bigquery="FLOAT64",
        redshift="DOUBLE PRECISION",
        databricks="DOUBLE",
        spark="DOUBLE",
        hive="DOUBLE",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="Float64",
        oracle=Keep(0),
        trino="DOUBLE"),
    Function(exp.Asin, CONSERVATIVE, signatures=[("this",)], example="asin(0.5)",
        duckdb="DOUBLE",
        postgres="DOUBLE PRECISION",
        mysql="DOUBLE",
        snowflake="FLOAT",
        bigquery="FLOAT64",
        redshift="DOUBLE PRECISION",
        databricks="DOUBLE",
        spark="DOUBLE",
        hive="DOUBLE",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="Float64",
        oracle=Keep(0),
        trino="DOUBLE"),
    Function(exp.Acos, CONSERVATIVE, signatures=[("this",)], example="acos(0.5)",
        duckdb="DOUBLE",
        postgres="DOUBLE PRECISION",
        mysql="DOUBLE",
        snowflake="FLOAT",
        bigquery="FLOAT64",
        redshift="DOUBLE PRECISION",
        databricks="DOUBLE",
        spark="DOUBLE",
        hive="DOUBLE",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="Float64",
        oracle=Keep(0),
        trino="DOUBLE"),
    Function(exp.Atan, CONSERVATIVE, signatures=[("this", "expression")], example="atan(0.5)",
        duckdb="DOUBLE",
        postgres="DOUBLE PRECISION",
        mysql="DOUBLE",
        snowflake="FLOAT",
        bigquery="FLOAT64",
        redshift="DOUBLE PRECISION",
        databricks="DOUBLE",
        spark="DOUBLE",
        hive="DOUBLE",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="Float64",
        oracle=Keep(0),
        trino="DOUBLE"),
    Function(exp.Atan2, CONSERVATIVE, signatures=[("this", "expression")], example="atan2(1, 2)",
        duckdb="DOUBLE",
        postgres="DOUBLE PRECISION",
        mysql="DOUBLE",
        snowflake="FLOAT",
        bigquery="FLOAT64",
        redshift="DOUBLE PRECISION",
        databricks="DOUBLE",
        spark="DOUBLE",
        hive="DOUBLE",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="Float64",
        oracle=Keep(0),
        trino="DOUBLE"),

    # datetime
    Function(exp.Year, DATE_PART, signatures=[("this",)], example="year(DATE '2020-01-01')",
        duckdb="BIGINT",
        postgres=ABSENT,  # Postgres has no `year`
        mysql="YEAR",  # `year()` is a YEAR
        snowflake="NUMBER",
        bigquery=ABSENT,
        redshift=ABSENT,
        databricks="INT",
        spark="INT",
        hive="INT",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt16",
        oracle=ABSENT,
        trino="BIGINT"),
    Function(exp.Month, DATE_PART, signatures=[("this",)], example="month(DATE '2020-01-01')",
        duckdb="BIGINT",
        postgres=ABSENT,
        mysql="INT",
        snowflake="NUMBER",
        bigquery=ABSENT,
        redshift=ABSENT,
        databricks="INT",
        spark="INT",
        hive="INT",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt8",
        oracle=ABSENT,
        trino="BIGINT"),
    Function(exp.Day, DATE_PART, signatures=[("this",)], example="day(DATE '2020-01-01')",
        duckdb="BIGINT",
        postgres=ABSENT,
        mysql="INT",
        snowflake="NUMBER",
        bigquery=ABSENT,
        redshift=ABSENT,
        databricks="INT",
        spark="INT",
        hive="INT",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt8",
        oracle=ABSENT,
        trino="BIGINT"),
    Function(exp.Hour, DATE_PART, signatures=[("this",)], example="hour(TIMESTAMP '2020-01-01 10:00')",
        duckdb="BIGINT",
        postgres=ABSENT,
        mysql="INT",
        snowflake="NUMBER",
        bigquery=ABSENT,
        redshift=ABSENT,
        databricks="INT",
        spark="INT",
        hive="INT",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt8",
        oracle=ABSENT,
        trino="BIGINT"),
    Function(exp.Minute, DATE_PART, signatures=[("this",)], example="minute(TIMESTAMP '2020-01-01 10:00')",
        duckdb="BIGINT",
        postgres=ABSENT,
        mysql="INT",
        snowflake="NUMBER",
        bigquery=ABSENT,
        redshift=ABSENT,
        databricks="INT",
        spark="INT",
        hive="INT",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt8",
        oracle=ABSENT,
        trino="BIGINT"),
    Function(exp.Second, DATE_PART, signatures=[("this",)], example="second(TIMESTAMP '2020-01-01 10:00')",
        duckdb="BIGINT",
        postgres=ABSENT,
        mysql="INT",
        snowflake="NUMBER",
        bigquery=ABSENT,
        redshift=ABSENT,
        databricks="INT",
        spark="INT",
        hive="INT",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt8",
        oracle=ABSENT,
        trino="BIGINT"),
    Function(exp.Quarter, DATE_PART, signatures=[("this",)], example="quarter(DATE '2020-01-01')",
        duckdb="BIGINT",
        postgres=ABSENT,
        mysql="INT",
        snowflake="NUMBER",
        bigquery=ABSENT,
        redshift=ABSENT,
        databricks="INT",
        spark="INT",
        hive="INT",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt8",
        oracle=ABSENT,
        trino="BIGINT"),
    Function(exp.Week, DATE_PART, signatures=[("this",)], example="week(DATE '2020-01-01')",
        duckdb="BIGINT",
        postgres=ABSENT,
        mysql="INT",
        snowflake="NUMBER",
        bigquery=UNREACHABLE,
        redshift=ABSENT,
        databricks=ABSENT,  # `weekofyear`, another node; no `week` (probed on Spark 4.3)
        spark=ABSENT,
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt8",
        oracle=ABSENT,
        trino=UNREACHABLE),
    Function(exp.DayOfWeek, DATE_PART, signatures=[("this",)], example="dayofweek(DATE '2020-01-01')",
        duckdb="BIGINT",
        postgres=ABSENT,
        mysql="INT",
        snowflake="NUMBER",
        bigquery=ABSENT,
        redshift=ABSENT,
        databricks="INT",
        spark="INT",
        hive="INT",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt8",
        oracle=ABSENT,
        trino="BIGINT"),
    Function(exp.DayOfYear, DATE_PART, signatures=[("this",)], example="dayofyear(DATE '2020-01-01')",
        duckdb="BIGINT",
        postgres=ABSENT,
        mysql="INT",
        snowflake="NUMBER",
        bigquery=ABSENT,
        redshift=ABSENT,
        databricks="INT",
        spark="INT",
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt16",
        oracle=ABSENT,
        trino="BIGINT"),
    Function(exp.DayOfWeekIso, DATE_PART, signatures=[("this",)], example="isodow(DATE '2020-01-01')",
        duckdb="BIGINT",
        postgres=ABSENT,
        mysql=ABSENT,
        snowflake="NUMBER",
        bigquery=ABSENT,
        redshift=ABSENT,
        databricks=ABSENT,
        spark=ABSENT,
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt8",
        oracle=ABSENT,
        trino="BIGINT"),
    Function(exp.Dayname, DATE_PART, signatures=[("this",)], example="dayname(DATE '2020-01-01')",
        duckdb="VARCHAR",
        postgres=ABSENT,  # Postgres has no `dayname`
        mysql="VARCHAR",
        snowflake="VARCHAR",
        bigquery=ABSENT,
        redshift=ABSENT,
        databricks="STRING",
        spark="STRING",
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="String",
        oracle=ABSENT,
        trino=ABSENT),
    Function(exp.Monthname, DATE_PART, signatures=[("this",)], example="monthname(DATE '2020-01-01')",
        duckdb="VARCHAR",
        postgres=ABSENT,
        mysql=UNREACHABLE,
        snowflake="VARCHAR",
        bigquery=ABSENT,
        redshift=ABSENT,
        databricks="STRING",
        spark="STRING",
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="String",
        oracle=ABSENT,
        trino=ABSENT),
    Function(exp.DateDiff, CONSERVATIVE, signatures=[("this", "expression", "unit", "zone")], example="date_diff('day', DATE '2020-01-01', DATE '2020-02-01')",
        duckdb="BIGINT",
        postgres=ABSENT,  # Postgres has no `datediff`
        mysql="INT",
        snowflake="NUMBER",
        bigquery="INT64",
        redshift=UNREACHABLE,
        databricks=Unmodelled(Reason.OVERLOADED),  # INT for two arguments, BIGINT for three
        spark=Unmodelled(Reason.OVERLOADED),  # INT for two arguments, BIGINT for three
        hive="INT",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="Int64",
        oracle=ABSENT,
        trino="BIGINT"),
    Function(exp.TsOrDsDiff, CONSERVATIVE, signatures=[("this", "expression", "unit")], example="datediff(day, DATE '2020-01-01', DATE '2020-02-01')", spelling="redshift",
        duckdb=UNREACHABLE,
        postgres=UNREACHABLE,
        mysql=UNREACHABLE,
        snowflake=UNREACHABLE,
        bigquery=UNREACHABLE,
        redshift="BIGINT",  # `datediff` parses as TsOrDsDiff
        databricks=UNREACHABLE,
        spark=UNREACHABLE,
        hive=UNREACHABLE,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=ABSENT,
        oracle=ABSENT,
        trino=UNREACHABLE),
    Function(exp.LastDay, CONSERVATIVE, signatures=[("this", "unit")], example="last_day(DATE '2020-01-01')",
        duckdb="DATE",
        postgres=ABSENT,  # Postgres has no `last_day`
        mysql="DATE",
        snowflake="DATE",
        bigquery="DATE",
        redshift="DATE",
        databricks="DATE",
        spark="DATE",
        hive="STRING",  # `last_day` is a STRING
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="Date",
        oracle="DATE",
        trino="DATE"),
    Function(exp.DateFromParts, CONSERVATIVE, signatures=[("year", "month", "day")], example="make_date(2020, 1, 1)",
        duckdb="DATE",
        postgres=ABSENT,
        mysql=ABSENT,
        snowflake="DATE",
        bigquery="DATE",
        redshift=ABSENT,
        databricks=UNREACHABLE,
        spark=UNREACHABLE,
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="Date",
        oracle=ABSENT,
        trino=ABSENT),
    Function("Anonymous:make_date", CONSERVATIVE, signatures=[("*expressions",)], example="make_date(2020, 1, 1)", spelling="postgres",
        duckdb=UNREACHABLE,
        postgres="DATE",
        mysql=ABSENT,
        snowflake=ABSENT,
        bigquery=ABSENT,
        redshift=ABSENT,
        databricks="DATE",
        spark="DATE",
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=ABSENT,
        oracle=ABSENT,
        trino=ABSENT),
    Function(exp.DateTrunc, CONSERVATIVE, signatures=[("this", "unit", "zone")], example="date_trunc(DATE '2020-01-01', MONTH)", spelling="bigquery",
        duckdb="TIMESTAMP",  # `date_trunc` of a DATE, probed on 2.0.1
        postgres=UNREACHABLE,
        mysql=ABSENT,
        snowflake=ABSENT,
        bigquery=Keep(0),
        redshift=UNREACHABLE,
        databricks="DATE",
        spark="DATE",
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=Unmodelled(Reason.DEPENDS_ON_LITERAL),  # by the unit
        oracle="DATE",
        trino="DATE"),
    Function(exp.TimestampTrunc, CONSERVATIVE, signatures=[("this", "unit", "zone")], example="date_trunc('month', TIMESTAMP '2020-01-01')",
        duckdb=OnArg(0, {DATE: "TIMESTAMP", TIMESTAMP: "TIMESTAMP", TIMESTAMPTZ: "TIMESTAMP WITH TIME ZONE", INTERVAL: "INTERVAL"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        postgres=OnArg(0, {DATE: "TIMESTAMP WITH TIME ZONE", TIMESTAMP: "TIMESTAMP", TIMESTAMPTZ: "TIMESTAMP WITH TIME ZONE", INTERVAL: "INTERVAL"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        mysql=UNREACHABLE,
        snowflake=Keep(0),
        bigquery=Keep(0),
        redshift=OnArg(0, {DATE: "TIMESTAMP", TIMESTAMP: "TIMESTAMP", TIMESTAMPTZ: "TIMESTAMP WITH TIME ZONE"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        databricks="TIMESTAMP",
        spark="TIMESTAMP",
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=UNREACHABLE,
        oracle=ABSENT,
        trino=Keep(0)),
    Function(exp.TimeToStr, CONSERVATIVE, signatures=[("this", "format", "culture", "zone")], example="strftime(DATE '2020-01-01', '%Y')",
        duckdb="VARCHAR",
        postgres="TEXT",
        mysql="VARCHAR",
        snowflake="VARCHAR",
        bigquery="STRING",
        redshift="VARCHAR",
        databricks="STRING",
        spark="STRING",
        hive="STRING",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="String",
        oracle="VARCHAR2",
        trino="VARCHAR"),

    # hash
    Function(exp.MD5, PER_DIALECT, signatures=[("this",)], example="md5('a')",
        duckdb=("VARCHAR", STRICT),
        postgres=("TEXT", STRICT),
        mysql=("VARCHAR", STRICT),
        snowflake=("VARCHAR", STRICT),
        bigquery=("STRING", STRICT),  # `md5` and `sha256` return BYTES; `to_hex(md5(x))` parses as MD5
        redshift=("VARCHAR", STRICT),
        databricks=("STRING", STRICT),
        spark=("STRING", STRICT),
        hive=("STRING", STRICT),
        sqlite=(Unmodelled(Reason.STORAGE_CLASS), CONSERVATIVE),
        clickhouse=(UNREACHABLE, CONSERVATIVE),
        oracle=(ABSENT, CONSERVATIVE),
        trino=(UNREACHABLE, CONSERVATIVE)),
    Function(exp.SHA, PER_DIALECT, name="sha1", signatures=[("this",)], example="sha1('a')",
        duckdb=("VARCHAR", STRICT),
        postgres=(ABSENT, CONSERVATIVE),
        mysql=("VARCHAR", STRICT),
        snowflake=("VARCHAR", STRICT),
        bigquery=(UNREACHABLE, CONSERVATIVE),
        redshift=("VARCHAR", STRICT),
        databricks=("STRING", STRICT),
        spark=("STRING", STRICT),
        hive=("STRING", STRICT),
        sqlite=(Unmodelled(Reason.STORAGE_CLASS), CONSERVATIVE),
        clickhouse=(UNREACHABLE, STRICT),
        oracle=(ABSENT, CONSERVATIVE),
        trino=(UNREACHABLE, STRICT)),
    Function(exp.SHA2, PER_DIALECT, name="sha256", signatures=[("this",)], ignores=("length",), example="sha256('a')",
        duckdb=("VARCHAR", STRICT),
        postgres=(UNREACHABLE, CONSERVATIVE),
        mysql=("VARCHAR", CONSERVATIVE),  # not SHA2: its length is free
        snowflake=("VARCHAR", CONSERVATIVE),
        bigquery=(UNREACHABLE, CONSERVATIVE),
        redshift=("VARCHAR", CONSERVATIVE),
        databricks=("STRING", CONSERVATIVE),  # not SHA2: `sha2(x, n)` is NULL for an unsupported `n`
        spark=("STRING", CONSERVATIVE),  # not SHA2: `sha2(x, n)` is NULL for an unsupported `n`
        hive=("STRING", CONSERVATIVE),  # not SHA2: `sha2(x, n)` is NULL for an unsupported `n`
        sqlite=(Unmodelled(Reason.STORAGE_CLASS), CONSERVATIVE),
        clickhouse=(UNREACHABLE, STRICT),
        oracle=(ABSENT, CONSERVATIVE),
        trino=(UNREACHABLE, CONSERVATIVE)),
    Function(exp.MD5Digest, PER_DIALECT, name="md5 digest", signatures=[("this",)], example="md5_binary('a')", spelling="snowflake",
        duckdb=(UNREACHABLE, CONSERVATIVE),
        postgres=(ABSENT, CONSERVATIVE),
        mysql=(ABSENT, CONSERVATIVE),
        snowflake=("BINARY", STRICT),  # `md5_binary` is MD5Digest
        bigquery=("BYTES", STRICT),
        redshift=(ABSENT, CONSERVATIVE),
        databricks=(UNREACHABLE, CONSERVATIVE),
        spark=(UNREACHABLE, CONSERVATIVE),
        hive=(UNREACHABLE, CONSERVATIVE),
        sqlite=(Unmodelled(Reason.STORAGE_CLASS), CONSERVATIVE),
        clickhouse=(Unmodelled(Reason.WRAPS_ARGUMENT), STRICT),  # MD5/SHA1/SHA256 return FixedString bytes, wrapped in Nullable for a Nullable argument
        oracle=(ABSENT, CONSERVATIVE),
        trino=("VARBINARY", STRICT)),
    Function(exp.SHA1Digest, PER_DIALECT, name="sha1 digest", signatures=[("this",)], example="sha1_binary('a')", spelling="snowflake",
        duckdb=(UNREACHABLE, CONSERVATIVE),
        postgres=(ABSENT, CONSERVATIVE),
        mysql=(ABSENT, CONSERVATIVE),
        snowflake=("BINARY", CONSERVATIVE),
        bigquery=("BYTES", STRICT),
        redshift=(ABSENT, CONSERVATIVE),
        databricks=(UNREACHABLE, CONSERVATIVE),
        spark=(UNREACHABLE, CONSERVATIVE),
        hive=(ABSENT, CONSERVATIVE),
        sqlite=(Unmodelled(Reason.STORAGE_CLASS), CONSERVATIVE),
        clickhouse=(Unmodelled(Reason.WRAPS_ARGUMENT), CONSERVATIVE),
        oracle=(ABSENT, CONSERVATIVE),
        trino=("VARBINARY", CONSERVATIVE)),
    Function(exp.SHA2Digest, PER_DIALECT, name="sha256 digest", signatures=[("this",)], ignores=("length",), example="sha256('a'::BYTEA)", spelling="postgres",
        duckdb=(UNREACHABLE, CONSERVATIVE),
        postgres=("BYTEA", STRICT),  # `sha256(x)` returns bytea: SHA2Digest. No Postgres SQL parses to SHA or SHA2
        mysql=(ABSENT, CONSERVATIVE),
        snowflake=("BINARY", CONSERVATIVE),
        bigquery=("BYTES", STRICT),
        redshift=(ABSENT, CONSERVATIVE),
        databricks=(UNREACHABLE, CONSERVATIVE),
        spark=(UNREACHABLE, CONSERVATIVE),
        hive=(ABSENT, CONSERVATIVE),
        sqlite=(Unmodelled(Reason.STORAGE_CLASS), CONSERVATIVE),
        clickhouse=(Unmodelled(Reason.WRAPS_ARGUMENT), CONSERVATIVE),
        oracle=(ABSENT, CONSERVATIVE),
        trino=("VARBINARY", STRICT)),

    # collections
    Function(exp.Bracket, PER_DIALECT, name="[]", signatures=[("this", "expressions")], example="[1, 2][1]",
        duckdb=(Unmodelled(Reason.ELEMENT_TYPE), STRICT_IN_FIRST),
        postgres=(Unmodelled(Reason.ELEMENT_TYPE), STRICT_IN_FIRST),
        mysql=(ABSENT, CONSERVATIVE),
        snowflake=(Unmodelled(Reason.ELEMENT_TYPE), CONSERVATIVE),
        bigquery=(Unmodelled(Reason.ELEMENT_TYPE), CONSERVATIVE),
        redshift=(Unmodelled(Reason.ELEMENT_TYPE), CONSERVATIVE),
        databricks=(Unmodelled(Reason.ELEMENT_TYPE), CONSERVATIVE),
        spark=(Unmodelled(Reason.ELEMENT_TYPE), STRICT_IN_FIRST),
        hive=(Unmodelled(Reason.ELEMENT_TYPE), CONSERVATIVE),
        sqlite=(UNREACHABLE, CONSERVATIVE),
        clickhouse=(Unmodelled(Reason.ELEMENT_TYPE), CONSERVATIVE),
        oracle=(ABSENT, CONSERVATIVE),
        trino=(Unmodelled(Reason.ELEMENT_TYPE), STRICT_IN_FIRST)),

    # date and time: the audit's backlog
    Function("Anonymous:to_seconds", CONSERVATIVE, signatures=[("*expressions",)], example="to_seconds(1.5)",
        duckdb="INTERVAL",
        postgres=ABSENT,
        mysql="BIGINT",
        snowflake=ABSENT,
        bigquery=ABSENT,
        redshift=ABSENT,
        databricks=ABSENT,
        spark=ABSENT,
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=ABSENT,
        oracle=ABSENT,
        trino=ABSENT),
    Function("Anonymous:timezone", CONSERVATIVE, signatures=[("*expressions",)], example="timezone('UTC', TIMESTAMP '2020-01-01 10:00:00')",
        duckdb=Unmodelled(Reason.OVERLOADED),
        postgres=Unmodelled(Reason.OVERLOADED),
        mysql=ABSENT,
        snowflake=ABSENT,
        bigquery=ABSENT,
        redshift=Unmodelled(Reason.OVERLOADED),
        databricks=ABSENT,
        spark=ABSENT,
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=ABSENT,
        oracle=ABSENT,
        trino=ABSENT),
    Function(exp.Timestamp, one_to_one(DATE), signatures=[("this",), ("this", "zone")], example="timestamp(DATE '2020-01-01')",
        duckdb=ABSENT,
        postgres=ABSENT,
        mysql="DATETIME",
        snowflake=ABSENT,
        bigquery="TIMESTAMP",
        redshift=ABSENT,
        databricks=UNREACHABLE,
        spark=UNREACHABLE,
        hive=ABSENT,
        sqlite=ABSENT,
        clickhouse=Unmodelled(Reason.OVERLOADED),
        oracle=ABSENT,
        trino=ABSENT),
    Function(exp.Date, CONSERVATIVE, signatures=[("this", "zone"), ("this", "expressions")], example="date(TIMESTAMP '2020-01-01 10:00:00')",
        duckdb="DATE",
        postgres="DATE",
        mysql=UNREACHABLE,
        snowflake=UNREACHABLE,
        bigquery="DATE",
        redshift="DATE",
        databricks=UNREACHABLE,
        spark=UNREACHABLE,
        hive="DATE",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="Date",
        oracle=ABSENT,
        trino="DATE"),
    Function(exp.TsOrDsToDate, CONSERVATIVE, name="date", signatures=[("this", "format")], spelling="mysql", example="date(x)",
        duckdb=UNREACHABLE,
        postgres=UNREACHABLE,
        mysql="DATE",
        snowflake=ABSENT,
        bigquery=UNREACHABLE,
        redshift=UNREACHABLE,
        databricks="DATE",
        spark="DATE",
        hive="DATE",
        sqlite=UNREACHABLE,
        clickhouse=UNREACHABLE,
        oracle=UNREACHABLE,
        trino=UNREACHABLE),
    Function(exp.DateAdd, CONSERVATIVE, signatures=[("this", "expression", "unit")], example="date_add(DATE '2020-01-01', INTERVAL 1 DAY)",
        duckdb=OnArg(0, {DATE: "TIMESTAMP", TIME: Keep(0), TIMESTAMP: Keep(0), TIMESTAMPTZ: Keep(0)}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        postgres=OnArg(0, {DATE: "TIMESTAMP", TIMESTAMP: "TIMESTAMP", TIMESTAMPTZ: "TIMESTAMP WITH TIME ZONE"}, otherwise=Unmodelled(Reason.ARGUMENT_TYPE_UNLISTED)),
        mysql=Unmodelled(Reason.DEPENDS_ON_LITERAL),
        snowflake=Keep(0),
        bigquery=Keep(0),
        redshift=UNREACHABLE,
        databricks=UNREACHABLE,
        spark=UNREACHABLE,
        hive=UNREACHABLE,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=Keep(0),
        oracle=ABSENT,
        trino=Keep(0)),
    Function(exp.DateSub, CONSERVATIVE, signatures=[("this", "expression", "unit")], spelling="bigquery", example="date_sub(DATE '2020-01-01', INTERVAL 1 DAY)",
        duckdb=UNREACHABLE,
        postgres=ABSENT,
        mysql=Unmodelled(Reason.DEPENDS_ON_LITERAL),
        snowflake=ABSENT,
        bigquery=Keep(0),
        redshift=ABSENT,
        databricks=UNREACHABLE,
        spark=UNREACHABLE,
        hive=UNREACHABLE,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=Keep(0),
        oracle=ABSENT,
        trino=ABSENT),
    Function(exp.TsOrDsAdd, CONSERVATIVE, name="date_add", signatures=[("this", "expression", "unit")], spelling="spark", example="date_add(DATE '2020-01-01', 1)",
        duckdb=UNREACHABLE,
        postgres=UNREACHABLE,
        mysql=UNREACHABLE,
        snowflake=UNREACHABLE,
        bigquery=UNREACHABLE,
        redshift=ABSENT,
        databricks="DATE",
        spark="DATE",
        hive="DATE",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=ABSENT,
        oracle=ABSENT,
        trino=UNREACHABLE),
    Function(exp.StrToDate, CONSERVATIVE, name="str_to_date", signatures=[("this", "format")], spelling="postgres", example="to_date('2020-01-01', 'YYYY-MM-DD')",
        duckdb=UNREACHABLE,
        postgres="DATE",
        mysql=OnLiteral("format", {"%Y-%m-%d": "DATE", "%Y-%m-%d %H:%i:%s": "DATETIME", "%H:%i:%s": "TIME"}, otherwise=Unmodelled(Reason.DEPENDS_ON_LITERAL)),
        snowflake=UNREACHABLE,
        bigquery="DATE",
        redshift="DATE",
        databricks=UNREACHABLE,
        spark=UNREACHABLE,
        hive=UNREACHABLE,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=UNREACHABLE,
        oracle="DATE",
        trino=UNREACHABLE),
    Function(exp.StrToTime, CONSERVATIVE, name="str_to_time", signatures=[("this", "format"), ("this", "format", "zone")], example="strptime('2020-01-01', '%Y-%m-%d')",
        duckdb="TIMESTAMP",
        postgres="TIMESTAMP WITH TIME ZONE",
        mysql=UNREACHABLE,
        snowflake="TIMESTAMP_NTZ",
        bigquery="TIMESTAMP",
        redshift="TIMESTAMP WITH TIME ZONE",
        databricks="TIMESTAMP",
        spark="TIMESTAMP",
        hive=UNREACHABLE,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=ABSENT,
        oracle="TIMESTAMP",
        trino="TIMESTAMP"),
    Function("Anonymous:try_strptime", CONSERVATIVE, signatures=[("*expressions",)], example="try_strptime('2020-01-01', '%Y-%m-%d')",
        duckdb="TIMESTAMP",
        postgres=ABSENT,
        mysql=ABSENT,
        snowflake=ABSENT,
        bigquery=ABSENT,
        redshift=ABSENT,
        databricks=ABSENT,
        spark=ABSENT,
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=ABSENT,
        oracle=ABSENT,
        trino=ABSENT),
    Function(exp.Extract, CONSERVATIVE, signatures=[("this", "expression")], example="extract(year FROM TIMESTAMP '2020-01-01 10:00:00')",
        duckdb=OnLiteral("this", {"epoch": "DOUBLE", "julian": "DOUBLE"}, otherwise="BIGINT"),
        postgres="NUMERIC",
        mysql="BIGINT",
        snowflake="NUMBER",
        bigquery="INT64",
        redshift="NUMERIC",
        databricks=OnLiteral("this", {"second": Unmodelled(Reason.DEPENDS_ON_LITERAL), "epoch": Unmodelled(Reason.DEPENDS_ON_LITERAL)}, otherwise="INT"),
        spark=OnLiteral("this", {"second": Unmodelled(Reason.DEPENDS_ON_LITERAL), "epoch": Unmodelled(Reason.DEPENDS_ON_LITERAL)}, otherwise="INT"),
        hive="INT",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="Int64",
        oracle="NUMBER",
        trino="BIGINT"),
    Function("Anonymous:date_part", CONSERVATIVE, signatures=[("*expressions",)], example="date_part('year', DATE '2020-01-01')",
        duckdb=Unmodelled(Reason.DEPENDS_ON_LITERAL),
        postgres=UNREACHABLE,
        mysql=ABSENT,
        snowflake=UNREACHABLE,
        bigquery=ABSENT,
        redshift=UNREACHABLE,
        databricks=Unmodelled(Reason.DEPENDS_ON_LITERAL),
        spark=Unmodelled(Reason.DEPENDS_ON_LITERAL),
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt16",
        oracle=ABSENT,
        trino=ABSENT),
    Function("Anonymous:yearweek", CONSERVATIVE, signatures=[("*expressions",)], spelling="mysql", example="yearweek(DATE '2020-01-01')",
        duckdb="BIGINT",
        postgres=ABSENT,
        mysql="INT",
        snowflake=ABSENT,
        bigquery=ABSENT,
        redshift=ABSENT,
        databricks=ABSENT,
        spark=ABSENT,
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt32",
        oracle=ABSENT,
        trino=ABSENT),
    Function(exp.UnixSeconds, CONSERVATIVE, name="unix_seconds", signatures=[("this",)], spelling="bigquery", example="unix_seconds(TIMESTAMP '2020-01-01 10:00:00')",
        duckdb=ABSENT,
        postgres=ABSENT,
        mysql=ABSENT,
        snowflake=ABSENT,
        bigquery="INT64",
        redshift=ABSENT,
        databricks="BIGINT",
        spark="BIGINT",
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=ABSENT,
        oracle=ABSENT,
        trino=ABSENT),

    # volatile functions: typed, no function of their arguments: the audit's backlog
    Function(exp.CurrentTimestamp, VOLATILE, signatures=[()], example="current_timestamp",
        duckdb="TIMESTAMP WITH TIME ZONE",
        postgres="TIMESTAMP WITH TIME ZONE",
        mysql="DATETIME",
        snowflake="TIMESTAMP_LTZ",
        bigquery="TIMESTAMP",
        redshift="TIMESTAMP WITH TIME ZONE",
        databricks="TIMESTAMP",
        spark="TIMESTAMP",
        hive="TIMESTAMP",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="DateTime",
        oracle="TIMESTAMP WITH TIME ZONE",
        trino="TIMESTAMP WITH TIME ZONE"),
    Function(exp.CurrentDate, VOLATILE, signatures=[()], example="current_date",
        duckdb="DATE",
        postgres="DATE",
        mysql="DATE",
        snowflake="DATE",
        bigquery="DATE",
        redshift="DATE",
        databricks="DATE",
        spark="DATE",
        hive="DATE",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="Date",
        oracle="DATE",
        trino="DATE"),
    Function(exp.CurrentTime, VOLATILE, signatures=[()], example="current_time",
        duckdb="TIME WITH TIME ZONE",
        postgres="TIME WITH TIME ZONE",
        mysql="TIME",
        snowflake=UNREACHABLE,
        bigquery="TIME",
        redshift="TIME WITH TIME ZONE",
        databricks="TIME",
        spark="TIME",
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=ABSENT,
        oracle=ABSENT,
        trino="TIME WITH TIME ZONE"),
    Function(exp.Localtimestamp, VOLATILE, signatures=[()], example="localtimestamp",
        duckdb="TIMESTAMP",
        postgres="TIMESTAMP",
        mysql="DATETIME",
        snowflake=UNREACHABLE,
        bigquery=UNREACHABLE,
        redshift="TIMESTAMP",
        databricks=UNREACHABLE,
        spark=UNREACHABLE,
        hive=UNREACHABLE,
        sqlite=UNREACHABLE,
        clickhouse=UNREACHABLE,
        oracle="TIMESTAMP",
        trino="TIMESTAMP"),
    Function(exp.Rand, VOLATILE, signatures=[()], example="random()",
        duckdb="DOUBLE",
        postgres="DOUBLE PRECISION",
        mysql="DOUBLE",
        snowflake="NUMBER",
        bigquery="FLOAT64",
        redshift="DOUBLE PRECISION",
        databricks="DOUBLE",
        spark="DOUBLE",
        hive="DOUBLE",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt32",
        oracle=ABSENT,
        trino="DOUBLE"),
    Function(exp.Uuid, VOLATILE, signatures=[()], example="uuid()",
        duckdb="UUID",
        postgres="UUID",
        mysql="VARCHAR",
        snowflake="VARCHAR",
        bigquery="STRING",
        redshift=ABSENT,
        databricks="STRING",
        spark="STRING",
        hive="STRING",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UUID",
        oracle=ABSENT,
        trino="UUID"),
    Function(exp.Seq4, VOLATILE, signatures=[()], spelling="snowflake", example="seq4()",
        duckdb=ABSENT,
        postgres=ABSENT,
        mysql=ABSENT,
        snowflake="NUMBER",
        bigquery=ABSENT,
        redshift=ABSENT,
        databricks=ABSENT,
        spark=ABSENT,
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=ABSENT,
        oracle=ABSENT,
        trino=ABSENT),
    Function("Anonymous:now", CONSERVATIVE, signatures=[("*expressions",)], example="now()",
        duckdb="TIMESTAMP WITH TIME ZONE",
        postgres=UNREACHABLE,
        mysql="DATETIME",
        snowflake="TIMESTAMP_LTZ",
        bigquery="TIMESTAMP",
        redshift=UNREACHABLE,
        databricks=UNREACHABLE,
        spark="TIMESTAMP",
        hive="TIMESTAMP",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="DateTime",
        oracle="TIMESTAMP WITH TIME ZONE",
        trino=UNREACHABLE),

    # encoding: the audit's backlog
    Function(exp.ToBase64, one_to_one(BYTES), name="to_base64", signatures=[("this",)], example="to_base64(CAST('a' AS BLOB))",
        duckdb="VARCHAR",
        postgres=ABSENT,
        mysql=Unmodelled(Reason.KEEPS_ARGUMENT_PARAMETERS),
        snowflake=ABSENT,
        bigquery="STRING",
        redshift=ABSENT,
        databricks="STRING",
        spark="STRING",
        hive="STRING",
        sqlite=ABSENT,
        clickhouse="String",
        oracle=ABSENT,
        trino="VARCHAR"),

    # arithmetic (backlog): the audit's backlog
    Function(exp.SafeDivide, CONSERVATIVE, name="safe_divide", signatures=[("this", "expression")], spelling="bigquery", example="safe_divide(4, 2)",
        duckdb=ABSENT,
        postgres=ABSENT,
        mysql=ABSENT,
        snowflake=ABSENT,
        bigquery=BIGQUERY_MATH,
        redshift=ABSENT,
        databricks=Unmodelled(Reason.DIVISION),
        spark=Unmodelled(Reason.DIVISION),
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=ABSENT,
        oracle=ABSENT,
        trino=ABSENT),

    # json: the audit's backlog
    Function("Anonymous:json_array_length", CONSERVATIVE, signatures=[("*expressions",)], example="json_array_length('[1, 2]')",
        duckdb="UBIGINT",
        postgres="INTEGER",
        mysql=ABSENT,
        snowflake=ABSENT,
        bigquery=ABSENT,
        redshift="BIGINT",
        databricks="INT",
        spark="INT",
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt64",
        oracle=ABSENT,
        trino="BIGINT"),
    Function(exp.JSONExtractArray, CONSERVATIVE, name="json_extract_array", signatures=[("this", "expression")], spelling="bigquery", example="json_extract_array('[1]', '$')",
        duckdb=ABSENT,
        postgres=ABSENT,
        mysql=ABSENT,
        snowflake=ABSENT,
        bigquery=Unmodelled(Reason.COMPOSITE),
        redshift=ABSENT,
        databricks=ABSENT,
        spark=ABSENT,
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=ABSENT,
        oracle=ABSENT,
        trino=ABSENT),
    Function(exp.JSONFormat, CONSERVATIVE, name="json_format", signatures=[("this", "options")], spelling="trino", example="json_format(CAST('[1]' AS JSON))",
        duckdb=ABSENT,
        postgres=ABSENT,
        mysql=ABSENT,
        snowflake="VARCHAR",
        bigquery="STRING",
        redshift=ABSENT,
        databricks="STRING",
        spark="STRING",
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=ABSENT,
        oracle=ABSENT,
        trino="VARCHAR"),

    # composites: the audit's backlog
    Function(exp.Split, CONSERVATIVE, signatures=[("this", "expression", "limit")], example="split('a,b', ',')",
        duckdb=Unmodelled(Reason.COMPOSITE),
        postgres=ABSENT,
        mysql=ABSENT,
        snowflake=Unmodelled(Reason.COMPOSITE),
        bigquery=Unmodelled(Reason.COMPOSITE),
        redshift=ABSENT,
        databricks=UNREACHABLE,
        spark=UNREACHABLE,
        hive=UNREACHABLE,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=Unmodelled(Reason.COMPOSITE),
        oracle=ABSENT,
        trino=Unmodelled(Reason.COMPOSITE)),
    Function(exp.RegexpSplit, CONSERVATIVE, name="split", signatures=[("this", "expression", "limit")], spelling="spark", example="split('a,b', ',')",
        duckdb=Unmodelled(Reason.COMPOSITE),  # `str_split_regex`: a VARCHAR[]
        postgres=ABSENT,
        mysql=ABSENT,
        snowflake=ABSENT,
        bigquery=ABSENT,
        redshift=ABSENT,
        databricks=Unmodelled(Reason.COMPOSITE),
        spark=Unmodelled(Reason.COMPOSITE),
        hive=Unmodelled(Reason.COMPOSITE),
        sqlite=ABSENT,
        clickhouse=Unmodelled(Reason.COMPOSITE),
        oracle=ABSENT,
        trino=Unmodelled(Reason.COMPOSITE)),
    Function(exp.ArraySize, CONSERVATIVE, name="array_length", signatures=[("this", "expression")], example="array_length([1, 2])",
        duckdb="BIGINT",
        postgres="INTEGER",
        mysql=ABSENT,
        snowflake="NUMBER",
        bigquery="INT64",
        redshift=ABSENT,
        databricks="INT",
        spark="INT",
        hive="INT",
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt64",
        oracle=ABSENT,
        trino="BIGINT"),
    Function(exp.Struct, CONSERVATIVE, name="struct", signatures=[("*expressions",)], example="{'a': 1}",
        duckdb=Unmodelled(Reason.COMPOSITE),
        postgres=Unmodelled(Reason.COMPOSITE),
        mysql=ABSENT,
        snowflake=Unmodelled(Reason.COMPOSITE),
        bigquery=Unmodelled(Reason.COMPOSITE),
        redshift=Unmodelled(Reason.COMPOSITE),
        databricks=Unmodelled(Reason.COMPOSITE),
        spark=Unmodelled(Reason.COMPOSITE),
        hive=Unmodelled(Reason.COMPOSITE),
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=Unmodelled(Reason.COMPOSITE),
        oracle=Unmodelled(Reason.COMPOSITE),
        trino=Unmodelled(Reason.COMPOSITE)),
    Function(exp.Array, CONSERVATIVE, name="array", signatures=[("*expressions",)], example="[1, 2]",
        duckdb=Unmodelled(Reason.COMPOSITE),
        postgres=Unmodelled(Reason.COMPOSITE),
        mysql=ABSENT,
        snowflake=Unmodelled(Reason.COMPOSITE),
        bigquery=Unmodelled(Reason.COMPOSITE),
        redshift=Unmodelled(Reason.COMPOSITE),
        databricks=Unmodelled(Reason.COMPOSITE),
        spark=Unmodelled(Reason.COMPOSITE),
        hive=Unmodelled(Reason.COMPOSITE),
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=Unmodelled(Reason.COMPOSITE),
        oracle=Unmodelled(Reason.COMPOSITE),
        trino=Unmodelled(Reason.COMPOSITE)),

    # math (backlog): the audit's backlog
    Function(exp.IsNan, CONSERVATIVE, name="isnan", signatures=[("this",)], example="isnan(1.5)",
        duckdb="BOOLEAN",
        postgres=ABSENT,
        mysql=ABSENT,
        snowflake=ABSENT,
        bigquery="BOOL",
        redshift=ABSENT,
        databricks="BOOLEAN",
        spark="BOOLEAN",
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse="UInt8",
        oracle=ABSENT,
        trino="BOOLEAN"),

    # geography: the audit's backlog
    Function("Anonymous:st_area", CONSERVATIVE, signatures=[("*expressions",)], example="st_area(g)",
        duckdb=ABSENT,
        postgres="DOUBLE PRECISION",
        mysql="DOUBLE",
        snowflake="FLOAT",
        bigquery="FLOAT64",
        redshift="DOUBLE PRECISION",
        databricks="DOUBLE",
        spark=ABSENT,
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=ABSENT,
        oracle=ABSENT,
        trino="DOUBLE"),
    Function("Anonymous:st_intersects", CONSERVATIVE, signatures=[("*expressions",)], example="st_intersects(g, h)",
        duckdb=ABSENT,
        postgres="BOOLEAN",
        mysql="BIGINT",
        snowflake="BOOLEAN",
        bigquery="BOOL",
        redshift="BOOLEAN",
        databricks="BOOLEAN",
        spark=ABSENT,
        hive=ABSENT,
        sqlite=Unmodelled(Reason.STORAGE_CLASS),
        clickhouse=ABSENT,
        oracle=ABSENT,
        trino="BOOLEAN"),

)

_keys = [function.key for function in FUNCTIONS]
assert len(set(_keys)) == len(_keys), f"one entry per node: {sorted({key for key in _keys if _keys.count(key) > 1})} repeat"
