"""Certify sqlassert's dialect facts against a real engine.

Every claim `sqlassert/dialects.py` makes about a dialect, and every Builtin
fact and result type the function table (`sqlassert/functions/table.py`)
states for it, is a Fact here, with a
probe generated from it: SQL whose result confirms or refutes the claim on an
engine. `docs/dialect-provenance.json` records where each fact comes from:
`{"engine": [versions it passed on]}`, `{"undefined": [versions that cannot
express its construct]}` (both, when versions differ), `{"doc": url,
"read": version}`, or, only for a dialect with no local engine,
`{"tentative": why}`: stated from memory, neither probed nor read. An undefined fact claims nothing on that version: if a
later one supports the construct, its probe runs there and decides.

The runner probes one dialect over a DB-API connection and prints PASS, FAIL,
VACUOUS (the engine cannot express the construct) or ERROR (the probe could
not run) per fact. Unless `--dry-run`, it records the engine version into the
provenance of each fact that passed (`engine`) or was vacuous (`undefined`),
and removes it from each that failed; it never adds or strengthens a fact. A FAIL names
the weaker setting to apply by hand in `dialects.py`. Facts are probed under
the engine's default settings only: sqlassert models each engine's latest
release under its defaults, strict modes on (ADR 0006). Weak settings claim
nothing; the runner reports, as STRONGER, one the engine would also satisfy,
to strengthen by hand when that engine is the latest release.

    python scripts/certify_dialects.py duckdb
    python scripts/certify_dialects.py sqlite
    python scripts/certify_dialects.py postgres --driver psycopg \\
        --connect 'host=127.0.0.1 port=55432 user=postgres password=probe'
    python scripts/certify_dialects.py mysql --driver pymysql \\
        --connect '{"host": "127.0.0.1", "port": 53306, "user": "root", "password": "probe", "database": "probe"}'
    python scripts/certify_dialects.py spark --driver pyhive.hive --only 'checked_sum,strict([])' \\
        --connect '{"host": "127.0.0.1", "port": 50000, "auth": "NOSASL", "username": "probe"}'
    python scripts/certify_dialects.py snowflake --list   # the probes, no connection

`docs/dialects.md` ("Certifying facts") has the docker setup.
"""

from __future__ import annotations

import argparse
import importlib
import json
import re
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

import sqlglot
from sqlglot import Expr, exp

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlassert.dialects import MODELLED_DIALECTS, DialectSemantics, semantics  # noqa: E402
from sqlassert.ir import model as ir  # noqa: E402
from sqlassert import functions  # noqa: E402
from sqlassert.functions import table as function_table  # noqa: E402
from sqlassert.sql_parse import sqlassert_dialect  # noqa: E402

PROVENANCE = ROOT / "docs" / "dialect-provenance.json"

VERSION_SQL: dict[str, str] = {
    "duckdb": "SELECT version()",
    "sqlite": "SELECT sqlite_version()",
    "postgres": "SHOW server_version",
    "mysql": "SELECT version()",
    "clickhouse": "SELECT version()",
    "snowflake": "SELECT CURRENT_VERSION()",
    "redshift": "SELECT version()",
    "databricks": "SELECT current_version().dbr_version",
    "spark": "SELECT version()",
    "hive": "SELECT version()",
    "oracle": "SELECT version_full FROM product_component_version",
    "trino": "SELECT version()",
}

# Appended to each probe table's CREATE: ClickHouse needs a table engine.
TABLE_SUFFIX: dict[str, str] = {"clickhouse": " ENGINE = Memory"}

type Expect = Literal["true", "error or true"]
type Outcome = Literal["PASS", "VACUOUS", "FAIL", "ERROR"]


@dataclass(frozen=True)
class Check:
    """`guard` runs the construct the check is about with ordinary values: an
    engine that rejects it cannot have a program that uses it, so the check is
    vacuous there (`^` in SQLite, an ENUM column in Postgres); so is one with a
    `problem` (no SQL the dialect parses to the construct). Then `setup` must
    succeed and `attempts` may fail (rejecting them is the point), and `query`
    returns one value, or raises, which `expect` judges. `tables` are dropped
    before and after."""

    query: str
    expect: Expect
    guard: tuple[str, ...] = ()
    setup: tuple[str, ...] = ()
    attempts: tuple[str, ...] = ()
    tables: tuple[str, ...] = ()
    problem: str = ""
    # An error whose message matches is a pass; any other error fails. A check
    # that declares none fails on every error.
    accepted_error: str = ""


@dataclass(frozen=True)
class Fact:
    """One claim about a dialect, its probe (every check must hold), and what
    to set when it fails."""

    name: str
    weaken: str
    checks: tuple[Check, ...]


# Facts --------------------------------------------------------------------


def facts(dialect: str, meaning: DialectSemantics | None = None) -> tuple[Fact, ...]:
    """Every claim `meaning` (the dialect's semantics by default) makes, each with its probe."""
    meaning = semantics(dialect) if meaning is None else meaning
    found = [
        *_builtin_facts(dialect, meaning), *_flag_facts(dialect, meaning), *_result_type_facts(dialect, meaning),
        *_values_type_facts(dialect, meaning), *_literal_type_facts(dialect, meaning), *_table_function_facts(dialect, meaning),
        *_cast_facts(dialect, meaning), *_star_modifier_facts(dialect, meaning),
    ]
    return tuple(sorted(found, key=lambda fact: fact.name))


def candidate_facts(dialect: str) -> tuple[Fact, ...]:
    """The facts the strong reading of each weak flag would add: probed only to report."""
    meaning = semantics(dialect)
    strong = replace(
        meaning, checked_arithmetic=True, checked_division=True, checked_sum=True, casts_raise=True, text_is_binary=True, unscaled_decimal=False,
        zoned_timestamp_is_instant=True,
    )
    claimed = {fact.name for fact in facts(dialect, meaning)}
    return tuple(fact for fact in facts(dialect, strong) if fact.name not in claimed)


def _cast(value: Expr | str, to: str) -> Expr:
    this = exp.Literal.string(value) if isinstance(value, str) else value
    return exp.Cast(this=this, to=exp.DataType.build(to))


def _n(value: int) -> Expr:
    return exp.Literal.number(value)


_BIGINT_MAX = _cast("9223372036854775807", "BIGINT")
_BIGINT_MIN = _cast("-9223372036854775808", "BIGINT")
_HUGE_DOUBLE = exp.Mul(this=_cast("1e308", "DOUBLE"), expression=_cast("10", "DOUBLE"))
_X = exp.Literal.string("x")


@dataclass(frozen=True)
class _Shape:
    """How to call a Builtin: its parameters' type (for a typed NULL), ordinary
    arguments, arguments that overflow (an unchecked engine wraps, saturates
    or returns NULL) and arguments a failed implicit cast or a bad value makes
    NULL in an engine that does not raise. A variadic Builtin's `ordinary`
    holds its fixed parameters and one repetition."""

    type: str
    ordinary: tuple[Expr, ...]
    overflow: tuple[tuple[Expr, ...], ...] = ()
    bad: tuple[tuple[Expr, ...], ...] = ()
    extra: tuple[tuple[str, Expr], ...] = ()


_IMPLICIT_CAST = _Shape("INT", (_n(1), _n(2)), bad=((_n(1), _X),))
_SHAPES: dict[str, _Shape] = {
    **{name: _IMPLICIT_CAST for name in ("<>", ">", ">=", "<", "<=", "&", "|", "^", "<<", ">>")},
    "LIKE": _Shape("VARCHAR", (exp.Literal.string("a"), exp.Literal.string("a")), bad=((_n(1), _X),)),
    "ILIKE": _Shape("VARCHAR", (exp.Literal.string("a"), exp.Literal.string("a")), bad=((_n(1), _X),)),
    "+": _Shape("BIGINT", (_n(1), _n(2)), overflow=((_BIGINT_MAX, _n(1)),), bad=((_HUGE_DOUBLE, exp.Neg(this=_HUGE_DOUBLE)),)),
    "-": _Shape("BIGINT", (_n(1), _n(2)), overflow=((_BIGINT_MIN, _n(1)),), bad=((_HUGE_DOUBLE, _HUGE_DOUBLE),)),
    "*": _Shape("BIGINT", (_n(1), _n(2)), overflow=((_BIGINT_MAX, _n(2)),), bad=((_HUGE_DOUBLE, _cast("0", "DOUBLE")),)),
    "unary -": _Shape("BIGINT", (_n(1),), overflow=((_BIGINT_MIN,),)),
    "/": _Shape("INT", (_n(4), _n(2)), bad=((_n(1), _n(0)),)),
    "//": _Shape("INT", (_n(4), _n(2)), bad=((_n(1), _n(0)),)),
    "%": _Shape("INT", (_n(4), _n(2)), bad=((_n(1), _n(0)),)),
    "NOT": _Shape("BOOLEAN", (exp.true(),), bad=((_X,),)),
    "~": _Shape("INT", (_n(1),), bad=((_X,),)),
    "CAST": _Shape(
        "VARCHAR", (exp.Literal.string("1"),), bad=((_X,), (exp.Literal.string("99999999999999999999"),)),
        extra=(("to", exp.DataType.build("BIGINT")),),
    ),
    "BETWEEN": _Shape("INT", (_n(1), _n(0), _n(2)), bad=((_n(1), _X, _n(2)),)),
    "||": _Shape("VARCHAR", (exp.Literal.string("a"), exp.Literal.string("b"))),
    "concat": _Shape("VARCHAR", (exp.Literal.string("a"),)),
    "concat_ws": _Shape("VARCHAR", (exp.Literal.string(","), exp.Literal.string("a"))),
    "lower": _Shape("VARCHAR", (exp.Literal.string("A"),)),
    "md5": _Shape("VARCHAR", (exp.Literal.string("a"),)),
    "sha1": _Shape("VARCHAR", (exp.Literal.string("a"),)),
    "sha256": _Shape("VARCHAR", (exp.Literal.string("a"),), extra=(("length", exp.Literal.number(256)),)),
    "md5 digest": _Shape("VARBINARY", (_cast("'a'", "VARBINARY"),)),
    "sha1 digest": _Shape("VARBINARY", (_cast("'a'", "VARBINARY"),)),
    "sha256 digest": _Shape("VARBINARY", (_cast("'a'", "VARBINARY"),), extra=(("length", exp.Literal.number(256)),)),
    "upper": _Shape("VARCHAR", (exp.Literal.string("a"),)),
    "length": _Shape("VARCHAR", (exp.Literal.string("abc"),)),
    "trim": _Shape("VARCHAR", (exp.Literal.string(" a "),), bad=((exp.Literal.string(" "),),)),
    "abs": _Shape("BIGINT", (_n(-1),), overflow=((_BIGINT_MIN,),), bad=((_X,),)),
    "floor": _Shape("DOUBLE", (exp.Literal.number("1.5"),), bad=((_X,),)),
    "ceil": _Shape("DOUBLE", (exp.Literal.number("1.5"),), bad=((_X,),)),
    "nullif": _Shape("INT", (_n(1), _n(2))),
    "greatest": _Shape("INT", (_n(1), _n(2))),
    "least": _Shape("INT", (_n(1), _n(2))),
    "[]": _Shape("INT[]", (exp.Array(expressions=[_n(1), _n(2)]), _n(1))),
}
# A dialect whose function takes other arguments than `_SHAPES` gives:
# Trino's hashes take VARBINARY only, Postgres's sha256 bytea only.
_BYTES_ARGUMENT = (_cast("'a'", "VARBINARY"),)
_DIALECT_SHAPES: dict[tuple[str, str], _Shape] = {
    ("trino", "md5"): _Shape("VARBINARY", _BYTES_ARGUMENT),
    ("trino", "sha1"): _Shape("VARBINARY", _BYTES_ARGUMENT),
    ("trino", "sha256"): _Shape("VARBINARY", _BYTES_ARGUMENT, extra=(("length", exp.Literal.number(256)),)),
    ("postgres", "sha256"): _Shape("VARBINARY", _BYTES_ARGUMENT, extra=(("length", exp.Literal.number(256)),)),
}


def _shape(name: str, dialect: str) -> _Shape:
    return _DIALECT_SHAPES.get((dialect, name)) or _SHAPES[name]


# The flag each Builtin's totality and injectivity rest on (`functions/table.py`).
_ARITHMETIC = {"+", "-", "*", "unary -", "CAST", "abs", "floor", "ceil"}
_DIVISION = {"/", "//", "%"}
_TEXT = {
    "||": "make `||` CONSERVATIVE in functions/table.py", "concat": "make concat CONSERVATIVE in functions/table.py",
    "concat_ws": "make concat_ws CONSERVATIVE in functions/table.py",
    "trim": "empty_string_is_null=True",
    **{name: f"make {name} non-total in functions/table.py" for name in ("lower", "upper", "length")},
}


def _total_flag(name: str) -> str:
    if name in _ARITHMETIC:
        return "checked_arithmetic=False"
    if name in _DIVISION:
        return "checked_division=False"
    return _TEXT.get(name, "casts_raise=False")


def _builtin_facts(dialect: str, meaning: DialectSemantics) -> Iterable[Fact]:
    for node, (builtin, keys) in functions.modelled_builtins(dialect, meaning).items():
        shape = _shape(builtin.name, dialect)
        variadic = builtin.variadic
        count = len(shape.ordinary) + (1 if variadic else 0)  # two repetitions
        ordinary = shape.ordinary + (shape.ordinary[-1:] if variadic else ())
        # Facts of the Builtin itself, so of its arguments unknown: no literal divisor.
        properties = builtin.properties((ir.Argument(),) * count, None)
        strict = properties.strict
        total = properties.total

        def call(arguments: Sequence[Expr]) -> Expr:
            args: dict[str, Any] = dict(shape.extra)
            if node is exp.ConcatWs:
                # SQLGlot's node is NULL-strict and writes a dialect whose concat_ws skips
                # NULL as a CASE around it; `coalesce` says the node is that dialect's own,
                # so the probe runs the engine's concat_ws, not SQLGlot's emulation.
                args["coalesce"] = sqlglot.Dialect.get_or_raise(sqlassert_dialect(dialect)).CONCAT_WS_COALESCE
            if node in (exp.Greatest, exp.Least):
                # Likewise: SQLGlot writes a NULL-strict CASE unless the node skips NULLs as the dialect's own does.
                args["ignore_nulls"] = sqlglot.parse_one("greatest(a, b)", read=sqlassert_dialect(dialect)).args.get("ignore_nulls")
            if variadic:
                # The fixed parameters by their own keys (none when one list holds all), then the list.
                fixed = len(keys) - 1
                args.update(zip(keys[:fixed], arguments[:fixed], strict=True))
                args[keys[-1]] = list(arguments[fixed:])
            else:
                # SQLGlot keeps `expressions` as a list (a subscript's index).
                args.update((key, [argument] if key == "expressions" else argument) for key, argument in zip(keys, arguments, strict=True))
            if node is exp.Bracket:
                # PostgreSQL subscripts a CAST only in parentheses.
                args["this"] = exp.Paren(this=args["this"])
            return node(**args)

        def null_at(arguments: Sequence[Expr], positions: Iterable[int]) -> tuple[Expr, ...]:
            nulls = set(positions)
            return tuple(_cast(exp.null(), shape.type) if i in nulls else argument for i, argument in enumerate(arguments))

        label = builtin.name
        guards = _spell(call(ordinary), label, dialect)

        def probe(arguments: Sequence[Expr], expect: Expect, accepted_error: str = "") -> Iterable[Check]:
            """One check per way to write the call, guarded by the same way with ordinary arguments."""
            spellings = _spell(call(arguments), label, dialect)
            if not spellings:
                yield Check("", expect, problem=f"no {dialect} SQL parses to {node.__name__}")
            for key, text in spellings.items():
                query = _is_null(text) if expect == "true" else _is_not_null(text)
                yield Check(query, expect, guard=(f"SELECT {guards[key]}",) if key in guards else (), accepted_error=accepted_error)

        strict_positions = [i for i, flag in enumerate(strict) if flag]
        if strict_positions:
            checks = tuple(check for i in strict_positions for check in probe(null_at(ordinary, [i]), "true"))
            weaken = f"make {label} CONSERVATIVE in functions/table.py" if label in ("greatest", "least") else f"make {label} non-strict in functions/table.py"
            yield Fact(f"strict({label})", weaken, checks)
        if total is not None:
            free = [i for i, flag in enumerate(total) if not flag]
            cases = [ordinary, *(case + ordinary[len(case):] for case in (*shape.overflow, *shape.bad))]
            checks = tuple(check for case in cases for check in probe(null_at(case, free), "error or true", accepted_error=_DATA_ERROR))
            yield Fact(f"total({label})", _total_flag(label), checks)
        if builtin.skips_null:
            # Non-null whenever any argument is: every other one NULL.
            checks = tuple(
                check for i in range(count)
                for check in probe(null_at(ordinary, [j for j in range(count) if j != i]), "error or true", accepted_error=_DATA_ERROR)
            )
            yield Fact(f"skips_null({label})", f"make {label} CONSERVATIVE in functions/table.py", checks)


# The messages of an error that is the engine checking a value: integer overflow, a
# value out of range, a division by zero, a failed cast, and (for `total`: a failed
# implicit cast is the engine refusing the program) a type error at bind time. Any
# other error (syntax, an unknown function) fails the probe.
_OVERFLOW_ERROR = r"(?i)overflow|out of range|out-of-range"
_DATA_ERROR = (
    _OVERFLOW_ERROR + r"|division by (zero|0)|divide by zero|divided by zero|cannot be cast|cannot cast|could not convert"
    r"|conversion error|invalid input syntax|invalid (numeric|value|number|literal)|cannot parse|cannot convert|incorrect .* value|truncated"
    r"|explicit type casts|no function matches|best candidate|operator does not exist|cannot be applied|no matching signature|illegal_type_of_argument"
    # Trino's type errors: a known operator or function given an argument of the wrong type.
    r"|cannot apply operator|unexpected parameters \(.*\) for function|must evaluate to a|cannot check if"
)
# Spellings SQLGlot does not write but parses to the Builtin's node.
_SPELLINGS: dict[str, tuple[str, ...]] = {"//": ("{0} DIV {1}",)}


def _spell(node: Expr, name: str, dialect: str) -> dict[str, str]:
    """`node` as the dialect's users may write it, by way of writing: each SQL
    that sqlassert parses back to the same node type (SQLGlot writes DuckDB's
    `concat()` as `||`, which treats NULL differently; MySQL writes integer
    division `a DIV b`)."""
    arguments = [value for value in node.args.values() if isinstance(value, Expr)]
    listed = node.args.get("expressions") or []
    written = [argument.sql(dialect=dialect) for argument in [*arguments, *listed]]
    spellings = {"sqlglot": node.sql(dialect=dialect)}
    spellings.update((f"form {i}", spelling.format(*written)) for i, spelling in enumerate(_SPELLINGS.get(name, ())))
    if name.isidentifier():  # A function: also its own name with the arguments as written.
        spellings["function"] = f"{name}({', '.join(written)})"
    found: dict[str, str] = {}
    for key, text in spellings.items():
        try:
            parsed = sqlglot.parse_one(f"SELECT {text}", read=sqlassert_dialect(dialect))
        except sqlglot.errors.SqlglotError:
            continue
        # Postgres `DIV(a, b)` is a CAST of the IntDiv node.
        if isinstance(parsed, exp.Select) and any(type(each) is type(node) for each in parsed.expressions[0].walk()):
            if text not in found.values():
                found[key] = text
    return found


def _is_null(text: str) -> str:
    return f"SELECT CASE WHEN ({text}) IS NULL THEN 1 ELSE 0 END"


def _is_not_null(text: str) -> str:
    return f"SELECT CASE WHEN ({text}) IS NULL THEN 0 ELSE 1 END"


def _query(sql: str, dialect: str) -> str:
    """A query written in SQLGlot's own dialect, in `dialect`'s."""
    return sqlglot.transpile(sql, write=dialect)[0]


def _table(dialect: str, name: str, columns: str) -> str:
    """A probe table's CREATE, written as the dialect's users write it (not transpiled)."""
    return f"CREATE TABLE {name} ({columns}){TABLE_SUFFIX.get(dialect, '')}"


def _identity_check(dialect: str, column: str) -> Check:
    """Equal text is identical: of 'a', 'A', 'a ' and 'á', only 'a' equals 'a'."""
    table = "sqlassert_probe_text"
    rows = ", ".join(f"('{text}')" for text in ("a", "A", "a ", "á"))
    return Check(
        _query(f"SELECT CASE WHEN count(*) = 1 THEN 1 ELSE 0 END FROM {table} WHERE a = 'a'", dialect), "true",
        setup=(_table(dialect, table, f"a {column}"), f"INSERT INTO {table} (a) VALUES {rows}"), tables=(table,),
    )


# The engines that check declared keys, where a probe shows what a PRIMARY KEY means.
_KEYS_CHECKED = frozenset({"duckdb", "postgres", "mysql", "oracle"})


def _not_null_key_check(dialect: str, columns: str, attempts: tuple[str, ...]) -> Check:
    """No primary key column holds NULL, whatever an INSERT of one does."""
    table = "sqlassert_probe_pk"
    return Check(
        _query(f"SELECT CASE WHEN count(*) = 0 THEN 1 ELSE 0 END FROM {table} WHERE a IS NULL OR b IS NULL", dialect), "true",
        setup=(_table(dialect, table, columns),),
        attempts=tuple(f"INSERT INTO {table} (a, b) VALUES {rows}" for rows in attempts),
        tables=(table,),
    )


# A DOUBLE infinity and NaN, as SQL that SQLGlot writes in the dialect; None
# where a DOUBLE cannot hold one: MySQL has neither, SQLite's NaN is NULL
# (and `CAST('Infinity' AS DOUBLE)` is 0 in both).
_INFINITY: dict[str, str | None] = {"sqlite": "9e999", "mysql": None}
_NAN: dict[str, str | None] = {"sqlite": None, "mysql": None}


def _sum_checks(dialect: str) -> Iterable[Check]:
    """`sum` and `avg` of non-null values that overflow (BIGINT, DOUBLE) or
    meet infinities and NaN raise an overflow error or return a non-null
    value: a widened type, the overflowed sum, an infinity, NaN. A NULL fails."""
    infinity = _INFINITY.get(dialect, "CAST('Infinity' AS DOUBLE)")
    nan = _NAN.get(dialect, "CAST('NaN' AS DOUBLE)")
    summed = (
        ("CAST('9223372036854775807' AS BIGINT)",) * 2,
        ("CAST('1e308' AS DOUBLE)",) * 2,
        (infinity, f"-{infinity}") if infinity else f"{dialect} has no DOUBLE infinity",
        (nan, "CAST('1' AS DOUBLE)") if nan else f"{dialect} has no DOUBLE NaN",
    )
    for function in ("sum", "avg"):
        for values in summed:
            if isinstance(values, str):
                yield Check("", "error or true", problem=values)
                continue
            rows = " UNION ALL ".join(f"SELECT {value} AS x" for value in values)
            yield Check(
                _query(f"SELECT CASE WHEN {function}(x) IS NULL THEN 0 ELSE 1 END FROM ({rows}) AS t", dialect), "error or true",
                guard=(_query(f"SELECT {values[0]}", dialect),), accepted_error=_OVERFLOW_ERROR,
            )


# Calls of each function over different argument types (DuckDB spelling, read
# as the dialect's), and the engine's function naming a value's type.
_RESULT_TYPE_CALLS: dict[str, tuple[str, ...]] = {
    "MD5": ("md5('a')", "md5(CAST('a' AS BLOB))", "md5(CAST(NULL AS VARCHAR))"),
    "SHA": ("sha1('a')", "sha1(CAST('a' AS BLOB))"),
    "SHA2": ("sha256('a')", "sha256(CAST('a' AS BLOB))"),
    "Lower": ("lower('A')", "lower(CAST(NULL AS VARCHAR))"),
    "Upper": ("upper('a')",),
    "Trim": ("trim(' a ')",),
    "Replace": ("replace('ab', 'a', 'c')",),
    "Left": ("left('abc', 2)",),
    "Right": ("right('abc', 2)",),
    "Substring": ("substring('abcd', 2, 2)", "substring('abcd', 2)"),
    "ConcatWs": ("concat_ws('-', 'a', 1)", "concat_ws('-', [1], [2])", "concat_ws('-', DATE '2020-01-01')"),
    "Dayname": ("dayname(DATE '2020-01-01')", "dayname(TIMESTAMP '2020-01-01 10:00')"),
    "Monthname": ("monthname(DATE '2020-01-01')", "monthname(TIMESTAMPTZ '2020-01-01 10:00+00')"),
    "Length": ("length('abc')", "length([1, 2])", "length(CAST('a' AS BLOB))"),
    "StrPosition": ("strpos('abc', 'b')",),
    "Year": ("year(DATE '2020-01-01')", "year(TIMESTAMP '2020-01-01')", "year(TIMESTAMPTZ '2020-01-01 00:00+00')"),
    "Month": ("month(DATE '2020-01-01')", "month(TIMESTAMP '2020-01-01')"),
    "Day": ("day(DATE '2020-01-01')", "day(TIMESTAMP '2020-01-01')", "day(INTERVAL 3 DAY)"),
    "Pad": ("lpad('a', 3, '0')", "rpad('a', 3, '0')", "lpad(CAST('a' AS BLOB), 3, '0')", "lpad([1], 3, [0])"),
    "RegexpReplace": ("regexp_replace('a', 'a', 'b')", "regexp_replace('a', 'a', 'b', 'g')", "regexp_replace(CAST('a' AS BLOB), 'a', 'b')"),
    "Reverse": ("reverse('ab')", "reverse([1, 2])"),
    "SplitPart": ("split_part('a-b', '-', 1)",),
    "Translate": ("translate('ab', 'a', 'c')",),
    "Overlay": ("overlay('abc' PLACING 'x' FROM 1)", "overlay('abc' PLACING 'x' FROM 1 FOR 2)"),
    "Chr": ("chr(65)",),
    "TimeToStr": ("strftime(DATE '2020-01-01', '%Y')", "strftime(TIMESTAMP '2020-01-01', '%Y')", "strftime(TIMESTAMPTZ '2020-01-01 00:00+00', '%Y')"),
    "ArrayToString": ("array_to_string([1, 2], ',')", "array_to_string(['a'], ',')"),
    "Format": ("format('{}', 1)",),
    "Anonymous:nfc_normalize": ("nfc_normalize('a')",),
    "Hour": ("hour(TIMESTAMP '2020-01-01 10:00')", "hour(TIME '10:00')", "hour(INTERVAL 3 HOUR)", "hour(TIMESTAMPTZ '2020-01-01 10:00+00')"),
    "Minute": ("minute(TIMESTAMP '2020-01-01 10:00')", "minute(INTERVAL 3 MINUTE)"),
    "Second": ("second(TIMESTAMP '2020-01-01 10:00')", "second(INTERVAL 3 SECOND)"),
    "Quarter": ("quarter(DATE '2020-01-01')", "quarter(INTERVAL 3 MONTH)"),
    "Week": ("week(DATE '2020-01-01')", "week(TIMESTAMP '2020-01-01')"),
    "DayOfWeek": ("dayofweek(DATE '2020-01-01')", "dayofweek(TIMESTAMP '2020-01-01')"),
    "DayOfYear": ("dayofyear(DATE '2020-01-01')",),
    "DayOfWeekIso": ("isodow(DATE '2020-01-01')",),
    "DateDiff": (
        "date_diff('day', DATE '2020-01-01', DATE '2020-02-01')", "date_diff('day', TIMESTAMP '2020-01-01', TIMESTAMP '2020-02-01')",
        "date_diff('hour', TIME '10:00', TIME '11:00')",
    ),
    "BitLength": ("bit_length('a')", "bit_length(CAST('1' AS BIT))", "bit_length(CAST('a' AS BLOB))"),
    "Anonymous:octet_length": ("octet_length(CAST('a' AS BLOB))", "octet_length(CAST('1' AS BIT))", "octet_length(CAST('a' AS VARCHAR))"),
    "Anonymous:strlen": ("strlen('a')",),
    "Ln": ("ln(2)", "ln(2.5)", "ln(CAST(2 AS DECIMAL(10, 2)))", "ln(CAST(2 AS HUGEINT))"),
    "Exp": ("exp(2)", "exp(CAST(2 AS DECIMAL(4, 1)))"),
    "Sqrt": ("sqrt(2)", "sqrt(CAST(2 AS DECIMAL(4, 1)))"),
    "Pow": ("power(2, 2)", "power(CAST(2 AS DECIMAL(4, 1)), 2)"),
    "Log": ("log(2)", "log10(2)", "log2(2)", "log(2, 8)", "log(CAST(2 AS DECIMAL(4, 1)))"),
    **{name: (f"{name.lower()}(0.5)", f"{name.lower()}(CAST(1 AS DECIMAL(4, 1)))") for name in ("Sin", "Cos", "Tan", "Asin", "Acos", "Atan")},
    "Atan2": ("atan2(1, 2)",),
    "RegexpLike": ("regexp_matches('a', 'a')", "regexp_matches('a', 'a', 'i')"),
    "RegexpFullMatch": ("regexp_full_match('a', 'a')",),
    "StartsWith": ("starts_with('ab', 'a')",),
    "EndsWith": ("ends_with('ab', 'b')",),
    "Contains": ("contains('ab', 'a')", "contains([1], 1)", "contains(MAP {1: 2}, 1)"),
    "Anonymous:prefix": ("prefix('ab', 'a')",),
    "Anonymous:suffix": ("suffix('ab', 'b')",),
    "Ascii": ("ascii('a')",),
    "Sign": ("sign(1)", "sign(1.5)", "sign(CAST(1 AS HUGEINT))", "sign(CAST(1 AS DOUBLE))"),
    "LastDay": ("last_day(DATE '2020-01-01')", "last_day(TIMESTAMP '2020-01-01')", "last_day(TIMESTAMPTZ '2020-01-01 00:00+00')"),
    "DateFromParts": ("make_date(2020, 1, 1)", "make_date(CAST(2020 AS BIGINT), 1, 1)"),
}
# Calls of a function whose result type follows an argument's
# (`functions/table.py`), with `{}` for that argument
# (DuckDB spelling, read as the dialect's); and literals of each argument type.
_ARGUMENT_RESULT_CALLS: dict[str, str] = {
    "TimestampTrunc": "date_trunc('month', {})",
    "DPipe": "{} || 'b'",
    "Repeat": "repeat({}, 2)",
    "Abs": "abs({})",
}
_ARGUMENT_VALUES: dict[str, str] = {
    "DATE": "DATE '2020-01-15'", "TIMESTAMP": "TIMESTAMP '2020-01-15 10:00'", "TIMESTAMP_S": "CAST('2020-01-15' AS TIMESTAMP_S)",
    "TIMESTAMP_MS": "CAST('2020-01-15' AS TIMESTAMP_MS)", "TIMESTAMP_NS": "CAST('2020-01-15' AS TIMESTAMP_NS)",
    "TIMESTAMP WITH TIME ZONE": "CAST('2020-01-15 10:00+00' AS TIMESTAMP WITH TIME ZONE)", "INTERVAL": "INTERVAL 3 DAY",
    "VARCHAR": "CAST('a' AS VARCHAR)", "BLOB": "CAST('a' AS BLOB)",
}
_ARGUMENT_VALUES.update({
    "integer": "CAST(1 AS INTEGER)", "decimal": "CAST(1.5 AS DECIMAL(10, 2))", "float": "CAST(1.5 AS DOUBLE)", "text": "CAST('a' AS VARCHAR)",
    "boolean": "true", "uuid": "uuid()", "date": "DATE '2020-01-15'", "time": "TIME '10:00:00'", "timestamp": "TIMESTAMP '2020-01-15 10:00:00'",
    "timestamptz": "CAST('2020-01-15 10:00:00+00' AS TIMESTAMP WITH TIME ZONE)",
})
# Argument types a function keeping its argument's type (`("*", "=")`) is probed over.
_KEPT_VALUES = (
    "CAST(1 AS INTEGER)", "CAST(1 AS BIGINT)", "CAST(1 AS SMALLINT)", "CAST(1 AS TINYINT)", "CAST(1 AS HUGEINT)", "CAST(1 AS UTINYINT)",
    "CAST(1.5 AS DECIMAL(10, 2))", "CAST(1.5 AS DOUBLE)", "CAST(1.5 AS FLOAT)", "INTERVAL 3 DAY",
)
# The engine's function naming a value's type, as a template.
_TYPE_OF = {"duckdb": "typeof({})", "postgres": "pg_typeof({})::text", "trino": "typeof({})", "spark": "typeof({})", "databricks": "typeof({})"}
# An engine rejecting a call's argument types at bind time: no program has that call.
_BIND_ERROR = r"(?i)no function matches|unexpected parameters \(.*\) for function|function .*\(.*\) does not exist"


# The function table's result types as facts: a fixed type (`result_type(Node)=TYPE`),
# one that keeps its argument's (`result_type(Node,*)==`), and one that follows
# the family of its argument, probed over the types of each family the
# dialect's table was certified with (`result_type(Node,ARGTYPE)=TYPE`).
_HASH_NODES = {"MD5", "SHA", "SHA2", "MD5Digest", "SHA1Digest", "SHA2Digest"}
_ARGUMENT_TYPES: dict[str, dict[str, tuple[str, ...]]] = {
    "duckdb": {
        "date": ("DATE",), "timestamp": ("TIMESTAMP", "TIMESTAMP_S", "TIMESTAMP_MS", "TIMESTAMP_NS"),
        "timestamptz": ("TIMESTAMP WITH TIME ZONE",), "text": ("VARCHAR",),
    },
    "postgres": {
        "date": ("DATE",), "timestamp": ("TIMESTAMP",), "timestamptz": ("TIMESTAMP WITH TIME ZONE",), "text": ("TEXT", "VARCHAR"),
        "integer": ("SMALLINT", "INTEGER", "BIGINT"), "float": ("REAL", "DOUBLE PRECISION"), "decimal": ("NUMERIC",),
    },
    "redshift": {"date": ("DATE",), "timestamp": ("TIMESTAMP",), "timestamptz": ("TIMESTAMP WITH TIME ZONE",), "text": ("VARCHAR",)},
    "snowflake": {"text": ("VARCHAR",)},
    "trino": {"text": ("VARCHAR",)},
    "spark": {"text": ("STRING",)},
    "databricks": {"text": ("STRING",)},
    "bigquery": {"integer": ("INT64",), "float": ("FLOAT64",), "decimal": ("NUMERIC",)},
}


def _fixed_result_types(dialect: str) -> list[tuple[str, str]]:
    """The functions whose result type the dialect's table fixes, each as (node, type)."""
    return [
        (function.key, typing) for function in functions.FUNCTIONS
        if isinstance(typing := functions.keyword(function, dialect), str)
    ]


# Arithmetic is typed by its operands, not by the family of its first (`PROMOTED`, `NEGATED`): no fact.
_OPERAND_TYPED = {"Add", "Sub", "Mul", "Neg"}


def _argument_result_types(dialect: str) -> list[tuple[str, tuple[tuple[str, str], ...]]]:
    """The functions whose result type follows an argument's, each as (node,
    ((argument type, result type), ...)): `("*", "=")` for one that keeps any
    type, and per family of the first argument its result type, `=` where it
    keeps the argument's and `~` where it keeps the base type, the parameters
    dropped. The argument types are those of `_ARGUMENT_TYPES`, else the family's name."""
    found: list[tuple[str, tuple[tuple[str, str], ...]]] = []
    for function in functions.FUNCTIONS:
        typing = functions.keyword(function, dialect)
        if function.key in _OPERAND_TYPED:
            continue
        if isinstance(typing, function_table.Keep) and typing.index == 0:
            found.append((function.key, (("*", "="),)))
        elif isinstance(typing, function_table.OnArg) and typing.index == 0:
            mapping = []
            for family, branch in typing.branches.items():
                if isinstance(branch, str):
                    result = branch
                elif isinstance(branch, function_table.Keep) and branch.index == 0:
                    result = "="
                elif isinstance(branch, function_table.FamilyOf) and branch.index == 0:
                    result = "~"
                else:
                    continue
                mapping.extend((argument_type, result) for argument_type in _ARGUMENT_TYPES.get(dialect, {}).get(family, (family,)))
            if mapping:
                found.append((function.key, tuple(mapping)))
    return found


def _example(function_key: str) -> str | None:
    function = next(function for function in functions.FUNCTIONS if function.key == function_key)
    return function.example if function.spelling == "duckdb" else None


def _template(function_key: str) -> str | None:
    """The function's example with `{0}` for its first argument (DuckDB spelling)."""
    function = next(function for function in functions.FUNCTIONS if function.key == function_key)
    if function.spelling != "duckdb":
        return None
    call = sqlglot.parse_one("SELECT " + function.example, read="duckdb").expressions[0]
    if isinstance(call, exp.Anonymous):
        call.set("expressions", [exp.var("__ARG__"), *call.expressions[1:]])
    elif "this" in call.args:
        call.set("this", exp.var("__ARG__"))
    else:
        return None
    return call.sql(dialect="duckdb").replace("{", "{{").replace("}", "}}").replace("__ARG__", "{0}")


def _result_type_facts(dialect: str, meaning: DialectSemantics) -> Iterable[Fact]:
    """Each claimed result type, probed over every listed argument type. The
    first call must run (a hash's from its Builtin shape); the others may be
    rejected for their argument types, which claims nothing there."""
    names = {function.key: function.name for function in functions.FUNCTIONS if function.key in _HASH_NODES}
    for node, type_name in _fixed_result_types(dialect):
        calls: list[Expr] = []
        if node in names:
            shape = _shape(names[node], dialect)
            calls.append(getattr(exp, node)(this=shape.ordinary[0], **dict(shape.extra)))
        for call in _RESULT_TYPE_CALLS.get(node) or (_example(node),):
            if call is None:
                continue
            parsed = sqlglot.parse_one(call, read="duckdb")
            if (f"Anonymous:{parsed.name.lower()}" if isinstance(parsed, exp.Anonymous) else type(parsed).__name__) == node and _writable(parsed, dialect):
                calls.append(parsed)
        remedy = f"make {node} UNDECIDED for {dialect} in functions/table.py"
        if dialect not in _TYPE_OF or not calls:
            yield Fact(f"result_type({node})={type_name}", remedy, (
                Check("", "true", problem=f"{dialect} has no type function, or there is no probe call for {node}"),
            ))
            continue
        checks = tuple(
            Check(
                f"SELECT CASE WHEN lower({_TYPE_OF[dialect].format(call.sql(dialect=sqlassert_dialect(dialect)))}) = lower('{type_name}') THEN 1 ELSE 0 END",
                "true", accepted_error=_BIND_ERROR if index else "",
            )
            for index, call in enumerate(calls)
        )
        yield Fact(f"result_type({node})={type_name}", remedy, checks)
    for node, mapping in _argument_result_types(dialect):
        template = _ARGUMENT_RESULT_CALLS.get(node) or _template(node)
        for argument_type, type_name in mapping:
            name = f"result_type({node},{argument_type})={type_name}"
            remedy = f"drop {argument_type} of {node} for {dialect} from functions/table.py"
            if dialect not in _TYPE_OF or template is None or (argument_type != "*" and argument_type not in _ARGUMENT_VALUES):
                yield Fact(name, remedy, (Check("", "true", problem=f"{dialect} has no type function, or there is no probe call for {node}"),))
                continue
            if argument_type == "*":
                # Keeps its argument's type: the same type name, over each type the engine accepts.
                checks = tuple(
                    Check(
                        f"SELECT CASE WHEN {_TYPE_OF[dialect].format(_dialect_sql(template.format(value), dialect))}"
                        f" = {_TYPE_OF[dialect].format(_dialect_sql(value, dialect))} THEN 1 ELSE 0 END",
                        "true", accepted_error=_BIND_ERROR if index else "",
                    )
                    for index, value in enumerate(_KEPT_VALUES)
                )
            else:
                value = _ARGUMENT_VALUES[argument_type]
                call = _TYPE_OF[dialect].format(_dialect_sql(template.format(value), dialect))
                if type_name in ("=", "~"):
                    # Keeps the argument's type, or its base type with the parameters dropped.
                    argument = _TYPE_OF[dialect].format(_dialect_sql(value, dialect))
                    if type_name == "~":
                        call, argument = (f"split_part({text}, '(', 1)" for text in (call, argument))
                    query = f"SELECT CASE WHEN {call} = {argument} THEN 1 ELSE 0 END"
                else:
                    query = f"SELECT CASE WHEN lower({call}) = lower('{type_name}') THEN 1 ELSE 0 END"
                # An engine rejecting the argument type at bind time claims nothing for it.
                checks = (Check(query, "true", accepted_error=_BIND_ERROR),)
            yield Fact(name, remedy, checks)


def _writable(call: Expr, dialect: str) -> bool:
    """Whether SQLGlot writes `call` in `dialect` (a DuckDB MAP literal has no Spark spelling)."""
    try:
        call.sql(dialect=sqlassert_dialect(dialect))
    except ValueError:
        return False
    return True


def _dialect_sql(sql: str, dialect: str) -> str:
    """`sql`, written in DuckDB's spelling, as `dialect` writes it."""
    return sqlglot.parse_one(sql, read="duckdb").sql(dialect=sqlassert_dialect(dialect))


# The literal rows of a VALUES column, by kind of literal (`DialectSemantics.values_types`):
# each row list is a column the engine types from its literals, with the type it
# must have. A type parameter is `(p, s)` for a decimal, read from the literals.
_VALUES_SAMPLES: dict[str, tuple[tuple[str, ...], ...]] = {
    "string": (("'a'", "'bc'"), ("'a'", "NULL"), ("'1'", "'2'")),
    # Not -2147483648, which sqlassert leaves untyped: DuckDB 2.0.1 types it BIGINT.
    "integer": (("1", "2"), ("-2147483647", "2147483647"), ("NULL", "1")),
    "bigint": (("1", "2147483648"), ("-2147483649",), ("9223372036854775807",), ("-9223372036854775808", "NULL")),
    "decimal": (
        ("1.5",), ("1.5", "10.25"), ("1.50",), ("-1.5",), ("1.5", "NULL"), ("123456789012345678.123456789012345678",),
    ),
}
_DECIMAL_PARTS = re.compile(r"-?([0-9]+)\.([0-9]+)")


def _values_type_facts(dialect: str, meaning: DialectSemantics) -> Iterable[Fact]:
    """Each claimed VALUES column type, probed over literals of its kind: the
    engine's own name for the column's type (its type function, or for MySQL the
    column of a table made from the VALUES list) is the claimed one, or the
    claimed one with parameters (`varchar(2)`, `decimal(4,2)`)."""
    for kind, type_name in meaning.values_types:
        checks = []
        for rows in _VALUES_SAMPLES[kind]:
            expected = type_name.lower()
            if kind == "decimal":
                parts = [match.groups() for row in rows if (match := _DECIMAL_PARTS.fullmatch(row))]
                whole, scale = max(len(part[0]) for part in parts), max(len(part[1]) for part in parts)
                expected = f"{expected}({whole + scale},{scale})"
            checks.append(_values_type_check(dialect, rows, expected, exact=kind != "string"))
        yield Fact(f"values_type({kind})={type_name}", f"drop {kind} from values_types in dialects.py", tuple(checks))


def _values_type_check(dialect: str, rows: tuple[str, ...], expected: str, *, exact: bool) -> Check:
    """The type of the one column of a VALUES list of `rows` is `expected`
    (lower case, no spaces), or, unless `exact`, `expected` with parameters."""
    # MySQL spells a row `ROW(...)`; SQLite has no column list for a VALUES list.
    values = ", ".join(f"ROW({row})" if dialect == "mysql" else f"({row})" for row in rows)
    if dialect == "sqlite":
        return Check("", "true", problem="sqlite has no column list for a VALUES list: no program has one")

    def matches(type_text: str) -> str:
        shown = f"replace(lower({type_text}), ' ', '')"
        return f"CASE WHEN {shown} = '{expected}'" + ("" if exact else f" OR {shown} LIKE '{expected}(%'") + " THEN 1 ELSE 0 END"

    source = f"(VALUES {values}) AS v (c)"
    if dialect == "mysql":
        table = "sqlassert_probe_values"
        column = f"SELECT column_type FROM information_schema.columns WHERE table_schema = DATABASE() AND table_name = '{table}' AND column_name = 'c'"
        return Check(
            f"SELECT {matches(f'({column})')}", "true", setup=(f"CREATE TABLE {table} AS SELECT * FROM {source}",), tables=(table,),
        )
    if dialect not in _TYPE_OF:
        return Check("", "true", problem=f"{dialect} has no type function")
    return Check(f"SELECT {matches(_TYPE_OF[dialect].format('c'))} FROM {source} LIMIT 1", "true")


# Number literals of each kind (`DialectSemantics.literal_types`), as written in SQL.
_LITERAL_SAMPLES: dict[str, tuple[str, ...]] = {"decimal": ("0.1", "1.5", "-123.456"), "exponent": ("1e0", "2.5E3", "1e-2")}
# The type function of a literal: the dialect's own (`_TYPE_OF`), SQLite's
# storage class, ClickHouse's type name.
_LITERAL_TYPE_OF = {**_TYPE_OF, "sqlite": "typeof({})", "clickhouse": "toTypeName({})"}


def _literal_type_facts(dialect: str, meaning: DialectSemantics) -> Iterable[Fact]:
    """Each claimed number literal type, probed over literals of its kind: the
    engine's own name for the type (its type function, or for MySQL the column
    of a table made from the literal) is the claimed one, or the claimed one
    with parameters (`decimal(2,1)`)."""
    for kind, type_name in meaning.literal_types:
        checks = tuple(_literal_type_check(dialect, literal, type_name.lower()) for literal in _LITERAL_SAMPLES[kind])
        yield Fact(f"literal_type({kind})={type_name}", f"drop {kind} from literal_types in dialects.py", checks)


def _literal_type_check(dialect: str, literal: str, expected: str) -> Check:
    def matches(type_text: str) -> str:
        shown = f"replace(lower({type_text}), ' ', '')"
        return f"CASE WHEN {shown} = '{expected}' OR {shown} LIKE '{expected}(%' THEN 1 ELSE 0 END"

    if dialect == "mysql":
        table = "sqlassert_probe_literal"
        column = f"SELECT column_type FROM information_schema.columns WHERE table_schema = DATABASE() AND table_name = '{table}' AND column_name = 'c'"
        return Check(f"SELECT {matches(f'({column})')}", "true", setup=(f"CREATE TABLE {table} AS SELECT {literal} AS c",), tables=(table,))
    if dialect not in _LITERAL_TYPE_OF:
        return Check("", "true", problem=f"{dialect} has no type function")
    return Check(f"SELECT {matches(_LITERAL_TYPE_OF[dialect].format(literal))}", "true")


# The type each family is probed as (`DialectSemantics.casts`), as the
# dialect spells it: SQLGlot's spelling of a generic type, but where a
# dialect's differs (Spark's TIMESTAMP is an instant, MySQL casts text only to
# CHAR, Oracle's VARCHAR2 takes a length).
_FAMILY_TYPES: dict[str, str] = {
    "integer": "BIGINT", "decimal": "DECIMAL(10, 2)", "text": "VARCHAR", "sized text": "VARCHAR(2)", "boolean": "BOOLEAN",
    "uuid": "UUID", "date": "DATE", "time": "TIME", "timestamp": "TIMESTAMP", "timestamptz": "TIMESTAMPTZ",
}
_DIALECT_FAMILY_TYPES: dict[str, dict[str, str]] = {
    "duckdb": {"sized text": "VARCHAR(2)"},
    "spark": {"timestamp": "TIMESTAMP_NTZ"},
    "databricks": {"timestamp": "TIMESTAMP_NTZ"},
    "mysql": {"text": "CHAR", "sized text": "CHAR(2)", "integer": "SIGNED"},
    "oracle": {"text": "VARCHAR2(4000)", "integer": "NUMBER(19)"},
    "clickhouse": {"integer": "Int64", "decimal": "Decimal(10, 2)", "text": "String", "boolean": "Bool", "date": "Date", "timestamp": "DateTime"},
}
# Values of each source family chosen to break a cast that is claimed to keep
# them apart: integers past 32 bits and negative ones; decimals equal at their
# scale but written differently (0.1, 0.10), which must stay one value; text
# that a truncation to two characters merges; times and timestamps a
# millisecond and a microsecond apart, and a year a century off.
_CAST_SAMPLES: dict[str, tuple[str, ...]] = {
    "integer": ("0", "1", "-1", "10", "100", "2147483648", "-2147483649"),
    "decimal": ("0", "0.1", "0.10", "1.5", "-1.5", "10", "1.05", "100.5"),
    "text": ("a", "ab", "abc", "abd", "abcd"),
    "boolean": ("true", "false"),
    "uuid": ("00000000-0000-0000-0000-000000000001", "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11"),
    "date": ("2024-01-01", "2024-01-02", "1924-01-01", "2024-10-01", "2024-01-10"),
    "time": ("10:00:00", "10:00:00.001", "10:00:00.000001", "22:00:00"),
    "timestamp": ("2024-01-01 10:00:00", "2024-01-01 10:00:00.001", "2024-01-01 10:00:00.000001", "1924-01-01 10:00:00", "2024-01-01 22:00:00"),
}
# What a SELECT of no table needs.
_FROM_NOTHING = {"oracle": " FROM DUAL"}


def _family_type(dialect: str, family: str) -> str:
    if (spelled := _DIALECT_FAMILY_TYPES.get(dialect, {}).get(family)) is not None:
        return spelled
    return exp.DataType.build(_FAMILY_TYPES[family]).sql(dialect=sqlassert_dialect(dialect))


def _cast_facts(dialect: str, meaning: DialectSemantics) -> Iterable[Fact]:
    """Each claimed cast `(T, U, kind)` that keeps values apart: over sample
    T values chosen to break it, as many distinct values after the cast to U
    as before (a widening or raising cast into sized text: an error passes).
    A DATE into a timestamp, which a comparison of the two applies too, is
    also equal to its midnight and not to a later time that day, which an
    engine casting the timestamp down to a DATE would match."""
    for source, target, kind in meaning.casts:
        name = f"cast({source}->{target})={kind}"
        remedy = f"drop ({source!r}, {target!r}, {kind!r}) from casts in dialects.py"
        if dialect == "sqlite" or source not in _CAST_SAMPLES:
            yield Fact(name, remedy, (Check("", "true", problem=f"no {source} type to probe in {dialect}"),))
            continue
        source_type, target_type = _family_type(dialect, source), _family_type(dialect, target)
        values = [
            (value.upper() if source == "boolean" else f"CAST('{value}' AS {source_type})")
            for value in _CAST_SAMPLES[source]
        ]
        rows = " UNION ALL ".join(f"SELECT {value} AS v{_FROM_NOTHING.get(dialect, '')}" for value in values)
        query = f"SELECT CASE WHEN count(DISTINCT v) = count(DISTINCT CAST(v AS {target_type})) THEN 1 ELSE 0 END FROM ({rows}) s"
        sized = target == "sized text"
        checks = [Check(query, "error or true" if sized else "true", accepted_error=_DATA_ERROR + r"|too long|length" if sized else "")]
        if source == "date" and target in ("timestamp", "timestamptz"):
            def compare(left: str, right: str, expected: str) -> Check:
                return Check(
                    f"SELECT CASE WHEN CAST('{left}' AS {source_type}) = CAST('{right}' AS {target_type}) THEN {expected} ELSE 1 - {expected} END"
                    f"{_FROM_NOTHING.get(dialect, '')}",
                    "true",
                )

            checks += [compare("2024-01-01", "2024-01-01 00:00:00", "1"), compare("2024-01-01", "2024-01-01 10:00:00", "0")]
        yield Fact(name, remedy, tuple(checks))


# Calls of each table function a dialect claims, with the argument lists its
# engine accepts (SQLite has no call: `pragma_table_info` names the function).
_TABLE_FUNCTION_CALLS: dict[str, dict[str, tuple[str, ...]]] = {
    "duckdb": {
        "json_each": ("json_each('[1]')", "json_each('{\"a\": [1]}', '$.a')"),
        "json_tree": ("json_tree('[1]')", "json_tree('{\"a\": [1]}', '$.a')"),
        "range": ("range(3)", "range(1, 10, 2)"),
        "generate_series": ("generate_series(1, 3)", "generate_series(5)"),
        "unnest": ("unnest([1, 2])",),
    },
    "postgres": {
        "generate_series": ("generate_series(1, 3)", "generate_series(1, 10, 2)"),
        "unnest": ("unnest(ARRAY[1, 2])",),
        "regexp_split_to_table": ("regexp_split_to_table('a,b', ',')",),
        "jsonb_array_elements": ("jsonb_array_elements('[1]'::jsonb)",),
        "json_array_elements": ("json_array_elements('[1]'::json)",),
        "jsonb_array_elements_text": ("jsonb_array_elements_text('[1]'::jsonb)",),
        "json_array_elements_text": ("json_array_elements_text('[1]'::json)",),
        "jsonb_each": ("jsonb_each('{\"a\": 1}'::jsonb)",),
        "json_each": ("json_each('{\"a\": 1}'::json)",),
        "jsonb_each_text": ("jsonb_each_text('{\"a\": 1}'::jsonb)",),
        "json_each_text": ("json_each_text('{\"a\": 1}'::json)",),
    },
    "trino": {"unnest": ("UNNEST(ARRAY[1, 2])",)},
}

# The query that lists, in order, the columns of the probe table a CREATE TABLE
# AS over the call makes, joined by commas, in the dialects that have no DESCRIBE
# of a query (`_table_function_facts`).
_COLUMN_LIST_SQL = {
    "postgres": "SELECT string_agg(column_name, ',' ORDER BY ordinal_position) FROM information_schema.columns "
    "WHERE table_schema = current_schema() AND table_name = '{table}'",
    "trino": "SELECT array_join(array_agg(column_name ORDER BY ordinal_position), ',') FROM information_schema.columns "
    "WHERE table_schema = current_schema AND table_name = '{table}'",
}


def _table_function_facts(dialect: str, meaning: DialectSemantics) -> Iterable[Fact]:
    """Each claimed table function's columns: `SELECT *` over it returns
    exactly them, in order; an alias column list renames the leading ones and,
    for a function in `alias_named_table_functions`, an alias alone names its
    one column (any other keeps its own names). DuckDB asks DESCRIBE, SQLite
    `pragma_table_info` (which has no alias column list), Postgres and Trino the
    columns of a table made from the call. Trino's unaliased UNNEST has an
    anonymous column, so only a column list is probed there. No other dialect
    has a probe."""
    for name, columns in meaning.table_functions:
        claimed = ",".join(columns)
        checks: list[Check] = []
        if dialect in ("duckdb", "postgres", "trino"):
            variants = [] if dialect == "trino" else [("", claimed)]
            variants.append((" AS a(x)", ",".join(("x", *columns[1:]))))
            if dialect != "trino":
                variants.append((" AS r", "r" if name in meaning.alias_named_table_functions else claimed))
            for call in _TABLE_FUNCTION_CALLS[dialect][name]:
                checks.extend(_table_function_check(dialect, f"{call}{alias}", expected) for alias, expected in variants)
        elif dialect == "sqlite":
            checks.append(Check(
                f"SELECT CASE WHEN (SELECT group_concat(name) FROM pragma_table_info('{name}')) = '{claimed}' THEN 1 ELSE 0 END", "true",
            ))
        else:
            checks.append(Check("", "true", problem=f"no probe of {dialect} table functions"))
        yield Fact(f"table_function({name})={claimed}", f"drop {name} from table_functions in dialects.py", tuple(checks))


def _table_function_check(dialect: str, source: str, expected: str) -> Check:
    """`SELECT *` over `source`, a table function call with its alias, has the
    columns `expected` (comma-separated, in order)."""
    if dialect == "duckdb":
        return Check(
            f"SELECT CASE WHEN (SELECT string_agg(column_name, ',') FROM (DESCRIBE SELECT * FROM {source})) = '{expected}' THEN 1 ELSE 0 END", "true",
        )
    table = "sqlassert_probe_function"
    columns = _COLUMN_LIST_SQL[dialect].format(table=table)
    return Check(
        f"SELECT CASE WHEN ({columns}) = '{expected}' THEN 1 ELSE 0 END", "true",
        setup=(f"CREATE TABLE {table} AS SELECT * FROM {source}",), tables=(table,),
    )


# Each star modifier over `(a, b, c)` = `(1, 2, 3)`: the modifier, the row it
# selects and the columns it names, each with its value.
_STAR_MODIFIERS = {
    "except": ("EXCEPT ({b})", "1, 3", {"a": 1, "c": 3}),
    "replace": ("REPLACE (a + 10 AS {b})", "1, 11, 3", {"a": 1, "b": 11, "c": 3}),
    "rename": ("RENAME ({b} AS z)", "1, 2, 3", {"a": 1, "z": 2, "c": 3}),
}


def _star_modifier_facts(dialect: str, meaning: DialectSemantics) -> Iterable[Fact]:
    """Each claimed star modifier selects the columns it should, in place and
    under their names, for `*` and `s.*`: a UNION DISTINCT with the row
    expected is one row (a different width is an error), whose columns read
    by name hold their values. Where names are not case-sensitive, a modifier
    spelling its column in upper case means the same."""
    for kind in meaning.star_modifiers:
        modifier, row, named = _STAR_MODIFIERS[kind]
        spellings = ("b",) if meaning.case_sensitive_names else ("b", "B")
        conditions = " AND ".join(["count(*) = 1", *(f"min({name}) = {value}" for name, value in named.items())])
        checks = tuple(
            Check(_query(
                f"SELECT CASE WHEN {conditions} THEN 1 ELSE 0 END FROM (SELECT {star} {modifier.format(b=spelled)} "
                f"FROM (SELECT 1 AS a, 2 AS b, 3 AS c) AS s UNION DISTINCT SELECT {row}) AS u", dialect,
            ), "true")
            for star in ("*", "s.*") for spelled in spellings
        )
        yield Fact(f"star_modifier({kind})", f"drop {kind!r} from star_modifiers in dialects.py", checks)


def _flag_facts(dialect: str, meaning: DialectSemantics) -> Iterable[Fact]:
    if meaning.checked_sum:
        yield Fact("checked_sum", "checked_sum=False", tuple(_sum_checks(dialect)))
    if meaning.text_is_binary:
        yield Fact("text_is_binary", "text_is_binary=False", (_identity_check(dialect, "VARCHAR(10)"),))
    if not meaning.unscaled_decimal:
        table = "sqlassert_probe_decimal"
        check = Check(
            _query(f"SELECT CASE WHEN count(DISTINCT CAST(d AS VARCHAR(40))) = 1 THEN 1 ELSE 0 END FROM {table}", dialect), "true",
            setup=(_table(dialect, table, "d DECIMAL"), f"INSERT INTO {table} (d) VALUES (1.0), (1.00)"), tables=(table,),
        )
        yield Fact("unscaled_decimal=False", "unscaled_decimal=True", (check,))
    if meaning.zoned_timestamp_is_instant:
        table = "sqlassert_probe_zoned"
        zoned = exp.DataType.build("TIMESTAMPTZ").sql(dialect=dialect)
        rows = "('2024-01-01 00:00:00+00:00'), ('2024-01-01 01:00:00+01:00')"
        check = Check(
            _query(f"SELECT CASE WHEN count(DISTINCT CAST(t AS VARCHAR(60))) = 1 AND count(DISTINCT t) = 1 THEN 1 ELSE 0 END FROM {table}", dialect),
            "true", setup=(_table(dialect, table, f"t {zoned}"), f"INSERT INTO {table} (t) VALUES {rows}"), tables=(table,),
        )
        yield Fact("zoned_timestamp_is_instant", "zoned_timestamp_is_instant=False", (check,))
    # Declared constraints are trusted, not probed (ADR 0012); only what a
    # PRIMARY KEY means is, where the engine checks its keys.
    if meaning.primary_key_not_null and dialect in _KEYS_CHECKED:
        yield Fact("primary_key_not_null", "primary_key_not_null=False", (
            _not_null_key_check(dialect, "a INT PRIMARY KEY, b INT", ("(NULL, 1)", "(1, 1), (NULL, 2)")),
            _not_null_key_check(dialect, "a INT, b INT, PRIMARY KEY (a, b)", ("(NULL, 1)", "(1, NULL)", "(1, 1), (2, NULL)")),
        ))
    # An ENUM holds only its members (as the dialect stores them), whatever is inserted.
    table = "sqlassert_probe_enum"
    stored = "'x', 'y'" if meaning.enum_strips_trailing_spaces else "'x', 'y '"
    check = Check(
        _query(f"SELECT CASE WHEN count(*) = 0 THEN 1 ELSE 0 END FROM {table} WHERE a NOT IN ({stored})", dialect), "true",
        guard=(_table(dialect, table, "a ENUM('x', 'y ')"),),
        attempts=tuple(f"INSERT INTO {table} (a) VALUES ('{value}')" for value in ("z", "", "y ", "y")),
        tables=(table,),
    )
    yield Fact("enum_members_only", "an ENUM holds a value outside its members (or keeps trailing spaces): model it", (check,))
    empty = meaning.empty_string_is_null
    check = Check(_is_null("''") if empty else _is_not_null("''"), "true")
    yield Fact(f"empty_string_is_null={empty}", f"empty_string_is_null={not empty}", (check,))


# Running ------------------------------------------------------------------


@dataclass(frozen=True)
class Result:
    fact: Fact
    outcome: Outcome
    detail: str = ""


class _ProbeError(Exception):
    pass


def _execute(cursor: Any, sql: str) -> list[tuple[Any, ...]]:
    cursor.execute(sql)
    return list(cursor.fetchall()) if cursor.description else []


def _drop(cursor: Any, tables: Iterable[str]) -> None:
    for table in tables:
        try:
            _execute(cursor, f"DROP TABLE IF EXISTS {table}")
        except Exception:  # noqa: BLE001 - best effort: the table may not exist
            pass


def _check(cursor: Any, check: Check) -> tuple[Outcome, str]:
    """Whether `check` holds (PASS or FAIL) or is VACUOUS; raises
    `_ProbeError` when its setup fails."""
    if check.problem:
        return "VACUOUS", check.problem
    _drop(cursor, check.tables)
    try:
        for statement in check.guard:
            try:
                _execute(cursor, statement)
            except Exception as error:  # noqa: BLE001 - any driver's error
                return "VACUOUS", f"the engine rejects {statement}: {_first_line(error)}"
        for statement in check.setup:
            try:
                _execute(cursor, statement)
            except Exception as error:  # noqa: BLE001 - any driver's error
                raise _ProbeError(f"{statement}: {_first_line(error)}") from error
        for statement in check.attempts:
            try:
                _execute(cursor, statement)
            except Exception:  # noqa: BLE001, S110 - rejecting it is the point
                pass
        try:
            rows = _execute(cursor, check.query)
        except Exception as error:  # noqa: BLE001 - any driver's error
            message = _first_line(error)
            accepted = bool(check.accepted_error) and re.search(check.accepted_error, str(error)) is not None
            return ("PASS" if accepted else "FAIL"), f"{check.query} raised {message}" + ("" if accepted else f" (accepted: {check.accepted_error!r})")
        value = rows[0][0] if rows and rows[0] else None
        truthy = value in (1, True) or value == "1"
        return ("PASS" if truthy else "FAIL"), f"{check.query} returned {value!r}"
    finally:
        _drop(cursor, check.tables)


def _first_line(error: BaseException) -> str:
    return (str(error).strip().splitlines() or [type(error).__name__])[0][:160]


def run(cursor: Any, dialect: str, probed: Sequence[Fact]) -> list[Result]:
    """Each fact's outcome under the engine's default settings."""
    return [_run_fact(cursor, fact) for fact in probed]


def _run_fact(cursor: Any, fact: Fact) -> Result:
    """FAIL if a check fails, ERROR if one cannot run, PASS if one ran and
    every one held, VACUOUS if none applied."""
    vacuous: list[str] = []
    for check in fact.checks:
        try:
            outcome, detail = _check(cursor, check)
        except _ProbeError as error:
            return Result(fact, "ERROR", str(error))
        if outcome == "FAIL":
            return Result(fact, "FAIL", detail)
        if outcome == "VACUOUS":
            vacuous.append(detail)
    if len(vacuous) == len(fact.checks):
        return Result(fact, "VACUOUS", vacuous[0])
    return Result(fact, "PASS")


def engine_version(cursor: Any, dialect: str) -> str:
    """`<engine> <version>`, e.g. `postgres 17.6`, `mariadb 11.4.3`."""
    value = str(_execute(cursor, VERSION_SQL[dialect])[0][0])
    engine = "mariadb" if "mariadb" in value.lower() else dialect
    match = re.search(r"\d+(\.\d+)*", value)
    return f"{engine} {match.group(0) if match else value}"


# Provenance ---------------------------------------------------------------


def load_provenance(path: Path = PROVENANCE) -> dict[str, dict[str, dict[str, Any]]]:
    return json.loads(path.read_text()) if path.exists() else {}


def write_provenance(provenance: dict[str, dict[str, dict[str, Any]]], path: Path = PROVENANCE) -> None:
    """One line per fact, dialects and facts sorted, so a change is a readable diff."""
    lines = ["{"]
    for i, dialect in enumerate(sorted(provenance)):
        lines.append(f"  {json.dumps(dialect)}: {{")
        entries = sorted(provenance[dialect].items())
        lines.extend(
            f"    {json.dumps(name)}: {json.dumps(entry, ensure_ascii=False)}{',' if j < len(entries) - 1 else ''}"
            for j, (name, entry) in enumerate(entries)
        )
        lines.append("  }" + ("," if i < len(provenance) - 1 else ""))
    lines.append("}")
    path.write_text("\n".join(lines) + "\n")


def record(
    provenance: dict[str, dict[str, dict[str, Any]]], dialect: str, version: str, results: Sequence[Result], *, every_fact: bool = True,
) -> list[str]:
    """File `version` under each passing fact's `engine` versions and each
    vacuous fact's `undefined` ones (replacing a doc provenance), and remove it
    from each failing fact's; when the results cover `every_fact`, drop facts
    the dialect no longer has. An ERROR changes nothing. Returns what changed."""
    entries = provenance.setdefault(dialect, {})
    changes: list[str] = []
    current = {result.fact.name for result in results}
    for name in sorted(set(entries) - current if every_fact else ()):
        del entries[name]
        changes.append(f"dropped {name}: no longer a fact")
    for result in results:
        name, entry = result.fact.name, entries.get(result.fact.name) or {}
        lists = {key: [each for each in entry.get(key, ()) if each != version] for key in ("engine", "undefined")}
        match result.outcome:
            case "PASS":
                lists["engine"].append(version)
                change = f"{name}: certified on {version}"
            case "VACUOUS":
                lists["undefined"].append(version)
                change = f"{name}: undefined on {version}"
            case "FAIL":
                change = f"{name}: no longer certified on {version}"
            case "ERROR":
                continue
        updated = {key: sorted(versions) for key, versions in lists.items() if versions}
        if updated == entry:
            continue
        if updated:
            entries[name] = updated
        elif name in entries:
            del entries[name]
        changes.append(change)
    return changes


# Command line -------------------------------------------------------------


def _connect(dialect: str, driver: str | None, connect: str | None) -> Any:
    driver = driver or {"duckdb": "duckdb", "sqlite": "sqlite3"}.get(dialect)
    if driver is None:
        raise SystemExit(f"{dialect}: pass --driver (a DB-API module) and --connect")
    module = importlib.import_module(driver)
    if connect is None:
        connect = ":memory:" if driver in ("duckdb", "sqlite3") else ""
    if connect.lstrip().startswith("{"):
        connection = module.connect(**json.loads(connect))
    else:
        connection = module.connect(connect)
    # Each statement in its own transaction, so a rejected one rolls back alone.
    if driver in ("psycopg", "sqlite3"):
        connection.autocommit = True
    elif driver == "pymysql":
        connection.autocommit(True)
    return connection


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("dialect", choices=sorted(MODELLED_DIALECTS))
    parser.add_argument("--driver", help="DB-API module (default: duckdb or sqlite3 for those dialects)")
    parser.add_argument("--connect", help="its connect() argument, or a JSON object of keyword arguments")
    parser.add_argument("--dry-run", action="store_true", help="probe, but record nothing")
    parser.add_argument("--list", action="store_true", help="print each fact and its probe; connect to nothing")
    parser.add_argument("--only", help="comma-separated fact names: probe and record those alone (the others keep their provenance)")
    options = parser.parse_args(argv)
    dialect = options.dialect
    probed = facts(dialect)
    if options.only:
        only = set(options.only.split(","))
        if unknown := only - {fact.name for fact in probed}:
            raise SystemExit(f"{dialect} has no fact {', '.join(sorted(unknown))}")
        probed = tuple(fact for fact in probed if fact.name in only)
    if options.list:
        for fact in probed:
            print(f"{fact.name}  (fails: {fact.weaken})")
            for check in fact.checks:
                for statement in (*check.setup, *check.attempts):
                    print(f"    {statement};")
                print(f"    {check.query};  -- expect {check.expect}")
        return 0
    connection = _connect(dialect, options.driver, options.connect)
    cursor = connection.cursor()
    version = engine_version(cursor, dialect)
    print(f"{dialect} on {version}")
    results = run(cursor, dialect, probed)
    for result in results:
        hint = f"  -> set {result.fact.weaken}" if result.outcome == "FAIL" else ""
        print(f"{result.outcome:7} {result.fact.name}{hint}{'  ' + result.detail if result.detail else ''}")
    for result in () if options.only else run(cursor, dialect, candidate_facts(dialect)):
        if result.outcome == "PASS":
            print(f"STRONGER {result.fact.name}: holds on {version} too (not claimed: strengthen it by hand if {version} is the latest release)")
    failed = [result for result in results if result.outcome in ("FAIL", "ERROR")]
    if not options.dry_run:
        provenance = load_provenance()
        changes = record(provenance, dialect, version, results, every_fact=not options.only)
        write_provenance(provenance)
        print(*(f"recorded: {change}" for change in changes), sep="\n")
    print(f"{len(results) - len(failed)} of {len(results)} facts hold on {version}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
