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
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

import sqlglot
from sqlglot import Expr, exp

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlassert.declared_types import declared_typing  # noqa: E402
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
    # The type family a generated check probes (`_FIXTURES`), if it does.
    family: str = ""


@dataclass(frozen=True)
class Fact:
    """One claim about a dialect, its probe (every check must hold), and what
    to set when it fails. A claim about a function is one of its `group`
    (`function(Node)`): provenance is one record per function and dialect, not
    per fact; `family` is the type family a generated fact probes."""

    name: str
    weaken: str
    checks: tuple[Check, ...]
    group: str = ""
    family: str = ""

    @property
    def record(self) -> str:
        """The key of the provenance record this fact is filed under."""
        return self.group or self.name


# Facts --------------------------------------------------------------------


def facts(dialect: str, meaning: DialectSemantics | None = None) -> tuple[Fact, ...]:
    """Every claim `meaning` (the dialect's semantics by default) makes, each with its probe."""
    meaning = semantics(dialect) if meaning is None else meaning
    found = [
        *_builtin_facts(dialect, meaning), *_flag_facts(dialect, meaning), *_typing_facts(dialect, meaning),
        *_values_type_facts(dialect, meaning), *_literal_type_facts(dialect, meaning), *_table_function_facts(dialect, meaning),
        *_cast_facts(dialect, meaning), *_star_modifier_facts(dialect, meaning),
    ]
    return tuple(sorted(found, key=lambda fact: fact.name))


def candidate_facts(dialect: str) -> tuple[Fact, ...]:
    """The facts the strong reading of each weak flag would add: probed only to report."""
    meaning = semantics(dialect)
    strong = replace(
        meaning, checked_arithmetic=True, checked_cast=True, checked_division=True, checked_sum=True, casts_raise=True, text_is_binary=True,
        unscaled_decimal=False, zoned_timestamp_is_instant=True, text_overflow_is_null=False,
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
_ABC = exp.Literal.string("abc")
_TEXT_INT = ("VARCHAR", "INT")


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
    # Each parameter's type where they differ (`left(text, n)`); else `type` for each.
    types: tuple[str, ...] = ()

    def type_at(self, index: int) -> str:
        return self.types[index] if index < len(self.types) else self.type


_IMPLICIT_CAST = _Shape("INT", (_n(1), _n(2)), bad=((_n(1), _X),))
_SHAPES: dict[str, _Shape] = {
    **{name: _IMPLICIT_CAST for name in ("<>", ">", ">=", "<", "<=", "&", "|", "^", "<<", ">>")},
    "LIKE": _Shape("VARCHAR", (exp.Literal.string("a"), exp.Literal.string("a")), bad=((_n(1), _X),)),
    "ILIKE": _Shape("VARCHAR", (exp.Literal.string("a"), exp.Literal.string("a")), bad=((_n(1), _X),)),
    "+": _Shape("BIGINT", (_n(1), _n(2)), overflow=((_BIGINT_MAX, _n(1)), (_HUGE_DOUBLE, exp.Neg(this=_HUGE_DOUBLE)))),
    "-": _Shape("BIGINT", (_n(1), _n(2)), overflow=((_BIGINT_MIN, _n(1)), (_HUGE_DOUBLE, _HUGE_DOUBLE))),
    "*": _Shape("BIGINT", (_n(1), _n(2)), overflow=((_BIGINT_MAX, _n(2)), (_HUGE_DOUBLE, _cast("0", "DOUBLE")))),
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
    "TRY_CAST": _Shape("VARCHAR", (exp.Literal.string("1"),), extra=(("to", exp.DataType.build("BIGINT")),)),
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
    "round": _Shape("DOUBLE", (exp.Literal.number("1.5"),), bad=((_X,),)),
    "sign": _Shape("BIGINT", (_n(-2),), bad=((_X,),)),
    "left": _Shape("VARCHAR", (_ABC, _n(2)), types=_TEXT_INT, bad=((_ABC, _n(-5)), (_ABC, _X))),
    "right": _Shape("VARCHAR", (_ABC, _n(2)), types=_TEXT_INT, bad=((_ABC, _n(-5)), (_ABC, _X))),
    "substring": _Shape("VARCHAR", (_ABC, _n(2), _n(1)), types=("VARCHAR", "INT", "INT"), bad=((_ABC, _n(10), _n(1)), (_ABC, _n(1), _n(-1)), (_ABC, _X, _n(1)))),
    "pad": _Shape("VARCHAR", (_ABC, _n(5), exp.Literal.string("0")), types=("VARCHAR", "INT", "VARCHAR"), bad=((_ABC, _n(-1), exp.Literal.string("0")),)),
    "replace": _Shape("VARCHAR", (_ABC, exp.Literal.string("b"), exp.Literal.string("x")), bad=((_ABC, _ABC, exp.Literal.string("")),)),
    "translate": _Shape("VARCHAR", (_ABC, exp.Literal.string("b"), exp.Literal.string("x")), bad=((_ABC, _ABC, exp.Literal.string("")),)),
    "reverse": _Shape("VARCHAR", (_ABC,)),
    "initcap": _Shape("VARCHAR", (_ABC,)),
    "str_position": _Shape("VARCHAR", (_ABC, exp.Literal.string("b")), bad=((_ABC, exp.Literal.string("z")),)),
    **{name: _Shape("DATE", (_cast("2020-01-01", "DATE"),), bad=((_X,),)) for name in (
        "year", "month", "day", "quarter", "week", "day_of_week", "day_of_year", "dayofweek_iso", "dayname", "monthname",
    )},
    **{name: _Shape("TIMESTAMP", (_cast("2020-01-01 10:00:00", "TIMESTAMP"),), bad=((_X,),)) for name in ("hour", "minute", "second")},
    "nullif": _Shape("INT", (_n(1), _n(2))),
    "to_base64": _Shape("VARBINARY", (_cast("a", "VARBINARY"),)),
    "timestamp": _Shape("DATE", (_cast("2020-01-01", "DATE"),)),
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
_ARITHMETIC = {"+", "-", "*", "unary -", "abs", "floor", "ceil", "round", "sign"}
_DATE_PARTS = {
    "year", "month", "day", "quarter", "week", "day_of_week", "day_of_year", "dayofweek_iso", "dayname", "monthname", "hour", "minute", "second",
}
_DIVISION = {"/", "//", "%"}
_TEXT = {
    "||": "make `||` CONSERVATIVE in functions/table.py", "concat": "make concat CONSERVATIVE in functions/table.py",
    "concat_ws": "make concat_ws CONSERVATIVE in functions/table.py",
    "trim": "empty_string_is_null=True", "reverse": "empty_string_is_null=True", "initcap": "empty_string_is_null=True",
    "translate": "empty_string_is_null=True", "left": "casts_raise=False", "right": "casts_raise=False", "substring": "casts_raise=False",
    "pad": "text_overflow_is_null=True", "replace": "text_overflow_is_null=True",
    "str_position": "make str_position non-total in functions/table.py",
    **{name: f"make {name} non-total in functions/table.py" for name in ("lower", "upper", "length")},
}


def _total_flag(name: str) -> str:
    if name in _ARITHMETIC:
        return "checked_arithmetic=False"
    if name == "CAST" or name in _DATE_PARTS:
        return "checked_cast=False"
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
            return tuple(_cast(exp.null(), shape.type_at(i)) if i in nulls else argument for i, argument in enumerate(arguments))

        label = builtin.name
        group = f"function({node.__name__})"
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
            yield Fact(f"strict({label})", weaken, checks, group=group)
        if total is not None:
            free = [i for i, flag in enumerate(total) if not flag]
            cases = [ordinary, *(case + ordinary[len(case):] for case in (*shape.overflow, *shape.bad))]
            checks = tuple(check for case in cases for check in probe(null_at(case, free), "error or true", accepted_error=_DATA_ERROR))
            yield Fact(f"total({label})", _total_flag(label), checks, group=group)
        if builtin.skips_null:
            # Non-null whenever any argument is: every other one NULL.
            checks = tuple(
                check for i in range(count)
                for check in probe(null_at(ordinary, [j for j in range(count) if j != i]), "error or true", accepted_error=_DATA_ERROR)
            )
            yield Fact(f"skips_null({label})", f"make {label} CONSERVATIVE in functions/table.py", checks, group=group)
        if not isinstance(_keyword(node.__name__, dialect), function_table.Absent):  # An engine with no such function has nothing to probe.
            yield from _property_facts(dialect, builtin, label, node.__name__, call, meaning)


# The messages of an error that is the engine checking a value: integer overflow, a
# value out of range, a division by zero, a failed cast, and (for `total`: a failed
# implicit cast is the engine refusing the program) a type error at bind time. Any
# other error (syntax, an unknown function) fails the probe.
_OVERFLOW_ERROR = r"(?i)overflow|out of range|out-of-range"
_DATA_ERROR = (
    _OVERFLOW_ERROR + r"|division by (zero|0)|divide by zero|divided by zero|cannot be cast|cannot cast|could not convert"
    r"|conversion error|invalid input syntax|invalid (numeric|value|number|literal)|cannot parse|cannot convert|incorrect .* value|truncated"
    # A length argument out of range (Postgres's `substring(s FROM 1 FOR -1)`, ClickHouse's `rpad(s, -1, '0')`).
    r"|negative substring length|padded length .* is negative|must be in the range"
    r"|explicit type casts|no function matches|best candidate|operator does not exist|cannot be applied|no matching signature|illegal_type_of_argument"
    # Trino's type errors: a known operator or function given an argument of the wrong type.
    r"|cannot apply operator|unexpected parameters \(.*\) for function|must evaluate to a|cannot check if"
)
# Spellings SQLGlot does not write but parses to the Builtin's node.
_SPELLINGS: dict[str, tuple[str, ...]] = {"//": ("{0} DIV {1}",)}


# A Builtin's name a dialect's engine does not call it by (Spark's is `base64`).
_NO_SPELLING = {(dialect, "to_base64") for dialect in ("spark", "databricks", "hive")}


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
    if name.isidentifier() and (dialect, name) not in _NO_SPELLING:  # A function: also its own name with the arguments as written.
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


# The type grid ------------------------------------------------------------
#
# One fixture per `ir.TypeFamily`, written once in DuckDB spelling (a value is
# the text a `CAST('value' AS family-type)` reads) and transpiled to each
# dialect; `_DIALECT_FIXTURES` overrides only where transpiling fails.
# `ordinary` is one value; `values` are values a function claimed to be
# one-to-one must keep apart (`reflects`); each `equal` pair holds two values
# the type compares equal though they are written differently, which a
# function claimed to respect equality must treat alike (`respects`), where the
# type's equality is not identity.


@dataclass(frozen=True)
class _Fixture:
    ordinary: str
    values: tuple[str, ...]
    equal: tuple[tuple[str, str], ...] = ()


_FIXTURES: dict[str, _Fixture] = {
    "integer": _Fixture("7", ("0", "1", "-1", "7", "2147483648")),
    "decimal": _Fixture("1.50", ("0.1", "1.5", "2.5", "100.05"), (("1.0", "1.00"),)),
    "float": _Fixture("1.5", ("0.5", "1.5", "10000000000000000", "10000000000000001"), (("-0.0", "0.0"),)),
    "text": _Fixture("a", ("a", "A", "01", "1", "a "), (("a", "A"), ("a", "a "))),
    "boolean": _Fixture("true", ("true", "false")),
    "uuid": _Fixture("00000000-0000-0000-0000-000000000001", ("00000000-0000-0000-0000-000000000001", "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11")),
    "date": _Fixture("2024-01-15", ("2024-01-15", "2024-01-16", "1924-01-15")),
    "time": _Fixture("10:00:00", ("10:00:00", "10:00:00.001", "22:00:00")),
    "timestamp": _Fixture("2024-01-15 10:00:00", ("2024-01-15 10:00:00", "2024-01-15 10:00:00.001", "2024-01-16 10:00:00")),
    "timestamptz": _Fixture(
        "2024-01-15 10:00:00+00", ("2024-01-15 10:00:00+00", "2024-01-15 10:00:00.001+00", "2024-01-16 10:00:00+00"),
        (("2024-01-15 10:00:00+00", "2024-01-15 11:00:00+01"),),
    ),
    "interval": _Fixture("3 days", ("1 day", "2 days", "1 month"), (("30 days", "1 month"),)),
    "bytes": _Fixture("a", ("a", "A", "01", "1", "a ")),
    "json": _Fixture("[1, 2]", ('{"a": 1}', '{"a": 2}', "[1]")),  # an array, which every JSON function takes
    # A value starting with `=` is SQL, not text to cast.
    "array": _Fixture("=[1, 2]", ("=[1, 2]", "=[1, 3]", "=[2, 1]")),
    "struct": _Fixture("={'a': 1}", ("={'a': 1}", "={'a': 2}", "={'a': 3}")),
    "geography": _Fixture("=CAST('POINT(1 2)' AS GEOGRAPHY)", ("=CAST('POINT(1 2)' AS GEOGRAPHY)", "=CAST('POINT(3 4)' AS GEOGRAPHY)")),
}
# The families a dialect has no literal of (its engine rejects the type itself, not a call of it): nothing is probed over them.
_NO_FIXTURE: dict[str, frozenset[str]] = {
    "duckdb": frozenset({"geography"}),
    "postgres": frozenset({"struct", "geography"}),  # a row is no literal of its own; geography needs PostGIS
    "mysql": frozenset({"uuid"}),
    "spark": frozenset({"geography"}),
    "sqlite": frozenset({"interval", "json", "array", "struct", "geography", "uuid", "boolean", "date", "time", "timestamp", "timestamptz", "decimal"}) - {"decimal"},
}


def _families(dialect: str) -> list[str]:
    """The families the dialect's engine has literals of."""
    return [family for family in _FIXTURES if family not in _NO_FIXTURE.get(dialect, ())]
# The literal of a family's value, written for a dialect, where transpiling the
# DuckDB spelling does not give one the dialect reads (none yet).
_DIALECT_FIXTURES: dict[tuple[str, str, str], str] = {
    # MySQL casts to BINARY, not VARBINARY.
    **{("mysql", "bytes", value): f"CAST('{value}' AS BINARY)" for value in _FIXTURES["bytes"].values},
}


def _literal(dialect: str, family: str, value: str) -> str:
    """The value of `family` as a literal of `dialect`."""
    if (written := _DIALECT_FIXTURES.get((dialect, family, value))) is not None:
        return written
    return _dialect_sql(_duckdb_literal(family, value), dialect)


def _duckdb_literal(family: str, value: str) -> str:
    if value.startswith("="):
        return value[1:]
    return value.upper() if family == "boolean" else f"CAST('{value}' AS {_FAMILY_TYPES[family]})"


# The engine's function naming a value's type.
_TYPE_OF = {"duckdb": "typeof({})", "postgres": "pg_typeof({})::text", "trino": "typeof({})", "spark": "typeof({})", "databricks": "typeof({})"}
# The errors that are an engine rejecting a call's argument types at bind time:
# no program has that call, so it claims nothing for that family. Matched
# narrowly, per message: any other error is a mistake on our side (a fixture,
# a spelling, a probe) and fails (AGENTS.md: fail fast).
_BIND_ERROR = (
    r"(?i)no function matches|unexpected parameters \(.*\) for function|function .*\(.*\) does not exist|binder error|best candidate"
    r"|explicit cast|operator does not exist|cannot be applied|no matching signature|cannot apply operator"
    r"|argument of \w+ must be type"  # Postgres: `NOT 7`
    r"|name=TYPE_MISMATCH"  # Trino
    r"|\[DATATYPE_MISMATCH\."  # Spark
)
# How an engine's type function spells a type the table names otherwise (lower case).
_TYPE_SPELLINGS = {
    "postgres": {
        "timestamp": "timestamp without time zone", "timestamptz": "timestamp with time zone", "time": "time without time zone",
        "timetz": "time with time zone", "varchar": "character varying", "int": "integer", "int4": "integer", "int8": "bigint",
        "int2": "smallint", "float8": "double precision", "float4": "real", "bool": "boolean", "decimal": "numeric",
    },
}


def _type_is(dialect: str, typed: str, expected: str) -> str:
    """SQL that is 1 when the type function's text `typed` names `expected`:
    in the engine's own spelling, and, for an expected name with no
    parameters, whatever parameters the engine's carries (Trino's `varchar(5)`)."""
    name = expected.lower()
    name = _TYPE_SPELLINGS.get(dialect, {}).get(name, name)
    # A backslash in a Spark or Hive string literal escapes the next character, so it is doubled there.
    pattern = r"\\([^)]*\\)" if dialect in ("spark", "databricks", "hive") else r"\([^)]*\)"
    text = f"lower({typed})" if "(" in name else f"regexp_replace(lower({typed}), '{pattern}', '')"
    return f"SELECT CASE WHEN {text} = '{name}' THEN 1 ELSE 0 END"


# Hashes take bytes in some dialects: they are called as their Builtin shape says.
_HASH_NODES = {"MD5", "SHA", "SHA2", "MD5Digest", "SHA1Digest", "SHA2Digest"}
# Arithmetic is typed by its operands, not by the family of its first (`PROMOTED`, `NEGATED`): no fact.
_OPERAND_TYPED = {"Add", "Sub", "Mul", "Neg"}


def _template(function: function_table.Function) -> str | None:
    """The function's example with `{0}` for its first argument (DuckDB spelling)."""
    if function.spelling != "duckdb":
        return None
    call = sqlglot.parse_one("SELECT " + function.example, read="duckdb").expressions[0]
    if function.key in _NOT_A_VALUE_FIRST or call.find(exp.Column) is not None:
        return None  # its first argument is no value (`extract`'s unit), or the example reads columns: no runnable grid call
    if isinstance(call, exp.Anonymous):
        if not call.expressions:
            return None  # `now()`: no argument to vary
        call.set("expressions", [exp.var("__ARG__"), *call.expressions[1:]])
    elif "this" in call.args:
        call.set("this", exp.var("__ARG__"))
    else:
        return None
    return call.sql(dialect="duckdb").replace("{", "{{").replace("}", "}}").replace("__ARG__", "{0}")


def _keyword(key: str, dialect: str) -> function_table.Typing:
    return functions.keyword(next(function for function in functions.FUNCTIONS if function.key == key), dialect)


# Examples SQLGlot writes in a spelling the engine rejects: Postgres's `CURRENT_TIME()`.
_NO_EXAMPLE: set[tuple[str, str]] = {("postgres", "CurrentTime")}


# Calls over a family that SQLGlot does not write as the function itself: DuckDB's
# `left` of bytes is written as an emulation (`UNHEX(LEFT(HEX(x), ...))`) the engine would reject.
# Each declared: an undeclared error fails the probe (fail fast).
_NO_GRID = {
    ("duckdb", "Left", "bytes"), ("duckdb", "Right", "bytes"),
    ("trino", "TimestampTrunc", "time"),  # the example's MONTH is no unit of a TIME
    # Spark 4.3 raises INTERNAL_ERROR for `to_timestamp` of a number and a format.
    *(("spark", "StrToTime", family) for family in ("integer", "decimal", "float")),
}
# Functions whose first argument is no value to vary over the grid.
_NOT_A_VALUE_FIRST = {"Extract"}
# The value a function is probed with for a family, where the family's ordinary
# value is outside the function's domain (`acos(7)`, `to_timestamp('a', ...)`).
_GRID_VALUES: dict[tuple[str, str], str] = {
    **{(key, family): value for key in ("Acos", "Asin") for family, value in (("integer", "1"), ("decimal", "0.50"), ("float", "0.5"))},
    **{(key, "text"): "2024-01-15" for key in ("StrToTime", "StrToDate")},
}


def _grid_value(key: str, family: str) -> str:
    """The value of `family` a function is probed with (DuckDB spelling)."""
    return _duckdb_literal(family, _GRID_VALUES.get((key, family), _FIXTURES[family].ordinary))


def _grid_call(function: function_table.Function, dialect: str, family: str) -> str | None:
    """The function's example with its first argument the family's ordinary
    value, written for the dialect; None where there is no such call."""
    template = _template(function)
    if template is None or (dialect, function.key, family) in _NO_GRID:
        return None
    try:
        written = _dialect_sql(template.format(_grid_value(function.key, family)), dialect)
        # Transpiled, it is kept only where the dialect reads it back as the function: SQLGlot
        # writes Spark's `date_trunc` of a DATE as `trunc`, another node with another type. In
        # DuckDB, the example's own dialect, it is the call as written (`date_add` is `d + i`).
        back = sqlglot.parse_one("SELECT " + written, read=sqlassert_dialect(dialect)).expressions[0]
    except (ValueError, sqlglot.errors.SqlglotError):
        return None
    expected = exp.Anonymous if isinstance(function.node, str) else function.node
    return written if dialect == "duckdb" or isinstance(back, expected) else None


def _typing_facts(dialect: str, meaning: DialectSemantics) -> Iterable[Fact]:
    """The function table's result types as facts: a fixed type
    (`result_type(Node)=TYPE`) over the ordinary value of every family; one that
    keeps its argument's (`result_type(Node,*)==`); and, per family of the
    first argument, `result_type(Node,family)=TYPE`, `=` where the result is the
    argument's type, `~` its base type with the parameters dropped. An engine
    rejecting a family's call at bind time claims nothing for it."""
    shapes = {function.key: _shape(function.name, dialect) for function in functions.FUNCTIONS if function.key in _HASH_NODES}
    for function in functions.FUNCTIONS:
        if function.key in _OPERAND_TYPED:
            continue
        typing = functions.keyword(function, dialect)
        if isinstance(typing, function_table.OnArity):
            # Probed at the example's number of arguments, which the grid keeps.
            example = sqlglot.parse_one("SELECT " + function.example, read=function.spelling).expressions[0]
            typing = typing.branches.get(len(list(example.iter_expressions())), typing.otherwise)
        group = f"function({function.key})"
        remedy = f"make {function.key} UNDECIDED for {dialect} in functions/table.py"
        if isinstance(typing, function_table.Absent):
            yield _absent_fact(function, dialect, group)
            continue

        def checks(family: str, query: Callable[[str], str]) -> list[Check]:
            call = _grid_call(function, dialect, family)
            if call is None or dialect not in _TYPE_OF:
                return []
            return [Check(query(call), "true", accepted_error=_BIND_ERROR, family=family)]

        def of(text: str) -> str:
            return _TYPE_OF[dialect].format(text)

        if isinstance(typing, str):
            name = f"result_type({function.key})={typing}"
            found: list[Check] = []
            if function.key in shapes:
                shape = shapes[function.key]
                node = getattr(exp, function.key)(this=shape.ordinary[0], **dict(shape.extra))
                if dialect in _TYPE_OF and _writable(node, dialect):
                    found.append(Check(
                        _type_is(dialect, of(node.sql(dialect=sqlassert_dialect(dialect))), typing), "true",
                    ))
            for family in _families(dialect):
                found += checks(family, lambda call: _type_is(dialect, of(call), typing))
            if dialect in _TYPE_OF and function.spelling == "duckdb":  # the example itself too: a function of no argument has no grid
                example = sqlglot.parse_one("SELECT " + function.example, read="duckdb").expressions[0]
                if _writable(example, dialect) and example.find(exp.Column) is None:  # an example reading columns cannot run alone
                    written = example.sql(dialect=sqlassert_dialect(dialect))
                    if (dialect, function.key) not in _NO_EXAMPLE:
                        found.append(Check(_type_is(dialect, of(written), typing), "true"))
            yield Fact(name, remedy, tuple(found) or (_no_probe(dialect, function.key),), group=group)
        elif isinstance(typing, function_table.OnLiteral) and function.spelling == "duckdb" and dialect in _TYPE_OF:
            example = sqlglot.parse_one("SELECT " + function.example, read="duckdb").expressions[0]
            written = example.args.get(typing.key)
            literals = {*typing.branches, *([written.name.lower()] if isinstance(written, exp.Literal | exp.Var) else [])}
            for value in sorted(literals):
                expected = typing.branches.get(value, typing.otherwise)
                if not isinstance(expected, str):
                    continue
                call = example.copy()
                call.set(typing.key, exp.var(value.upper()) if isinstance(written, exp.Var) else exp.Literal.string(value))
                if not _writable(call, dialect):
                    continue
                check = Check(
                    _type_is(dialect, of(call.sql(dialect=sqlassert_dialect(dialect))), expected), "true",
                )
                yield Fact(f"result_type({function.key},{typing.key}={value})={expected}", remedy, (check,), group=group)
        elif isinstance(typing, function_table.Keep) and typing.index == 0:
            found = []
            for family in _families(dialect):
                found += checks(family, lambda call, family=family: _same_type(dialect, call, function.key, family, base=False))
            yield Fact(f"result_type({function.key},*)==", remedy, tuple(found) or (_no_probe(dialect, function.key),), group=group)
        elif isinstance(typing, function_table.OnArg) and typing.index == 0:
            for family, branch in typing.branches.items():
                if isinstance(branch, str):
                    expected, query = branch, lambda call, branch=branch: _type_is(dialect, of(call), branch)
                elif isinstance(branch, function_table.Keep) and branch.index == 0:
                    expected, query = "=", lambda call, family=family: _same_type(dialect, call, function.key, family, base=False)
                elif isinstance(branch, function_table.Family) and branch.index == 0:
                    expected, query = "~", lambda call, family=family: _same_type(dialect, call, function.key, family, base=True)
                else:
                    continue
                found = checks(family, query)
                yield Fact(
                    f"result_type({function.key},{family})={expected}", f"drop {family} of {function.key} for {dialect} from functions/table.py",
                    tuple(found) or (_no_probe(dialect, function.key),), group=group, family=family,
                )


# The errors that are an engine having no function of the name called.
_NO_FUNCTION = (
    r"(?i)function .* does not exist|no such function|unknown function|FUNCTION_NOT_FOUND|UNRESOLVED_ROUTINE"
    r"|Scalar Function with name .* (does not exist|is not in the catalog)"  # DuckDB; the latter: an extension not loaded by default
)


# The engines that reject a missing function's syntax rather than its name, each declared.
_SYNTAX = {
    "sqlite": r"syntax error", "duckdb": r"syntax error", "postgres": r"syntax error at or near", "mysql": r"\(1064, ",
    "trino": r"name=SYNTAX_ERROR", "clickhouse": r"Syntax error",
}
_ABSENT_ERRORS: dict[tuple[str, str], str] = {
    **{(dialect, key): _SYNTAX[dialect] for dialect, keys in {
        "sqlite": ("TryCast",),
        "duckdb": ("Timestamp",),  # TIMESTAMP is a type keyword, no function
        "postgres": ("DateSub", "Timestamp", "TryCast"),
        "mysql": ("Array", "ArraySize", "ArrayToString", "Bracket", "Contains", "Overlay", "SHA2Digest", "TryCast"),
        "trino": ("DateSub", "Left", "Right"),
    }.items() for key in keys},
    ("mysql", "Struct"): r"Incorrect parameters in the call to stored function",  # no built-in: read as a stored function
    ("clickhouse", "Anonymous:timezone"): r"Number of arguments for function timezone doesn't match",  # its timezone() takes none
    ("clickhouse", "JSONFormat"): r"Cannot insert data into JSON column",  # its JSON holds objects only; no JSON_FORMAT reached
    **{("clickhouse", key): r"Unknown expression or function identifier `DAY`" for key in ("TsOrDsAdd", "TsOrDsDiff")},
}


def _absent_fact(function: function_table.Function, dialect: str, group: str) -> Fact:
    """`absent(Node)`: the dialect's SQL for the node (the example, as the
    dialect writes it) is rejected because the engine has no such function.
    It fails where the call runs, and on any other error (fail fast)."""
    example = sqlglot.parse_one("SELECT " + function.example, read=function.spelling).expressions[0]
    # The example as SQLGlot writes it for the dialect, where that is still the node; else its
    # own text (SQLGlot writes SQLite's `TRY_CAST` as a CAST the engine runs).
    node = exp.Anonymous if isinstance(function.node, str) else function.node
    transpiled = example.sql(dialect=sqlassert_dialect(dialect))
    back = sqlglot.parse_one("SELECT " + transpiled, read=sqlassert_dialect(dialect)).expressions[0]
    written = transpiled if isinstance(back, node) else function.example
    if example.find(exp.Column) is not None:  # an example reading columns cannot run alone
        return Fact(f"absent({function.key})", "", (_no_probe(dialect, function.key),), group=group)
    query = f"SELECT CASE WHEN ({written}) IS NULL THEN 0 ELSE 0 END"
    return Fact(
        f"absent({function.key})", f"type {function.key} for {dialect} in functions/table.py: the engine has it",
        (Check(query, "true", accepted_error=_ABSENT_ERRORS.get((dialect, function.key), _NO_FUNCTION)),), group=group,
    )


def _no_probe(dialect: str, key: str) -> Check:
    return Check("", "true", problem=f"{dialect} has no type function, or there is no probe call for {key}")


def _same_type(dialect: str, call: str, key: str, family: str, *, base: bool) -> str:
    """The call's type is its argument's (`base`: with the parameters dropped)."""
    argument = _TYPE_OF[dialect].format(_dialect_sql(_grid_value(key, family), dialect))
    result = _TYPE_OF[dialect].format(call)
    if base:
        result, argument = (f"split_part({text}, '(', 1)" for text in (result, argument))
    return f"SELECT CASE WHEN {result} = {argument} THEN 1 ELSE 0 END"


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


# The generated property probes ---------------------------------------------


def _property_facts(
    dialect: str, builtin: ir.Builtin, label: str, key: str, call: Callable[[Sequence[Expr]], Expr], meaning: DialectSemantics,
) -> Iterable[Fact]:
    """For each family of the Builtin's one varying argument, what its property
    function claims there, probed over the family's fixture: `reflects` (different
    values give different results: `count(DISTINCT x) = count(DISTINCT f(x))`
    over the family's values) and, for a type whose equality is not identity,
    `respects` (values that compare equal give results that compare equal)."""
    if builtin.variadic or builtin.name == "CAST" or builtin.arity == 0:
        return
    integer = declared_typing(exp.DataType.build("INT", dialect=sqlassert_dialect(dialect)), dialect)
    two = ir.Argument(integer, ir.LiteralValue(type="numeric", text="2"))
    for family in _families(dialect):
        fixture = _FIXTURES[family]
        typing = declared_typing(exp.DataType.build(_family_type(dialect, family), dialect=sqlassert_dialect(dialect)), dialect)
        reflecting: list[Check] = []
        respecting: list[Check] = []
        for position in range(builtin.arity):
            arguments = tuple(ir.Argument(typing) if i == position else two for i in range(builtin.arity))
            claimed = builtin.properties(arguments, None)
            others = [exp.Literal.number(2)] * builtin.arity

            def written(qualifier: str | None, others: list[Expr] = others, position: int = position) -> dict[str, str]:
                column = exp.column("x", table=qualifier)
                return _spell(call([column if i == position else others[i] for i in range(builtin.arity)]), label, dialect)

            union = " UNION ALL ".join(f"SELECT {_literal(dialect, family, value)} AS x{_FROM_NOTHING.get(dialect, '')}" for value in fixture.values)
            if claimed.reflects[position]:
                for text in written(None).values():
                    query = f"SELECT CASE WHEN count(DISTINCT x) = count(DISTINCT {text}) THEN 1 ELSE 0 END FROM ({union}) t"
                    reflecting.append(Check(query, "true", accepted_error=_DATA_ERROR, family=family))
            if claimed.respects[position] and typing is not None and not typing.identity_comparison:
                for first, second in fixture.equal:
                    spelled_q = written("q")
                    for spelling, text_p in written("p").items():
                        text_q = spelled_q[spelling]
                        left = _literal(dialect, family, first)
                        right = _literal(dialect, family, second)
                        nothing = _FROM_NOTHING.get(dialect, "")
                        query = (
                            f"SELECT CASE WHEN p.x = q.x THEN CASE WHEN ({text_p} = {text_q}) OR ({text_p} IS NULL AND {text_q} IS NULL) "
                            f"THEN 1 ELSE 0 END ELSE 1 END FROM (SELECT {left} AS x{nothing}) p, (SELECT {right} AS x{nothing}) q"
                        )
                        respecting.append(Check(query, "true", accepted_error=_DATA_ERROR, family=family))
        if reflecting:
            yield Fact(
                f"reflects({label},{family})", f"make {label} one-to-one in no {family} argument in functions/table.py", tuple(reflecting),
                group=f"function({key})", family=family,
            )
        if respecting:
            yield Fact(
                f"respects({label},{family})", f"make {label} respect equality in no {family} argument in functions/table.py", tuple(respecting),
                group=f"function({key})", family=family,
            )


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
    "interval": "INTERVAL", "bytes": "BLOB", "json": "JSON", "array": "INT[]", "struct": "STRUCT(a INT)", "geography": "GEOGRAPHY",
    "integer": "BIGINT", "decimal": "DECIMAL(10, 2)", "float": "DOUBLE", "text": "VARCHAR", "sized text": "VARCHAR(2)", "boolean": "BOOLEAN",
    "uuid": "UUID", "date": "DATE", "time": "TIME", "timestamp": "TIMESTAMP", "timestamptz": "TIMESTAMPTZ",
}
_DIALECT_FAMILY_TYPES: dict[str, dict[str, str]] = {
    "duckdb": {"sized text": "VARCHAR(2)"},
    "spark": {"timestamp": "TIMESTAMP_NTZ"},
    "databricks": {"timestamp": "TIMESTAMP_NTZ"},
    "mysql": {"text": "CHAR", "sized text": "CHAR(2)", "integer": "SIGNED"},
    "oracle": {"text": "VARCHAR2(4000)", "integer": "NUMBER(19)"},
    "clickhouse": {"integer": "Int64", "decimal": "Decimal(10, 2)", "float": "Float64", "text": "String", "boolean": "Bool", "date": "Date", "timestamp": "DateTime"},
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
        if (dialect, source, target) == ("postgres", "boolean", "integer"):
            target_type = "INTEGER"  # Postgres casts a boolean to integer, not to bigint.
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
    # The families whose generated checks ran, and those the engine rejected at bind time.
    probed: tuple[str, ...] = ()
    rejected: tuple[str, ...] = ()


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
    `_ProbeError` when its setup fails. A pass by an accepted error says
    `rejected:` first: the engine rejected the call."""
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
            if accepted:
                return "PASS", f"{_REJECTED}{check.query} raised {message}"
            return "FAIL", f"{check.query} raised {message} (accepted: {check.accepted_error!r})"
        value = rows[0][0] if rows and rows[0] else None
        truthy = value in (1, True) or value == "1"
        return ("PASS" if truthy else "FAIL"), f"{check.query} returned {value!r}"
    finally:
        _drop(cursor, check.tables)


_REJECTED = "rejected: "


def _first_line(error: BaseException) -> str:
    return (str(error).strip().splitlines() or [type(error).__name__])[0][:160]


def run(cursor: Any, dialect: str, probed: Sequence[Fact]) -> list[Result]:
    """Each fact's outcome under the engine's default settings."""
    return [_run_fact(cursor, fact) for fact in probed]


def _run_fact(cursor: Any, fact: Fact) -> Result:
    """FAIL if a check fails, ERROR if one cannot run, PASS if one ran and
    every one held, VACUOUS if none applied (or the engine rejected every
    family a generated fact probes)."""
    vacuous: list[str] = []
    probed: list[str] = []
    rejected: list[str] = []
    held = False  # a check of no family (the example itself) ran and held
    for check in fact.checks:
        try:
            outcome, detail = _check(cursor, check)
        except _ProbeError as error:
            return Result(fact, "ERROR", str(error))
        if outcome == "FAIL":
            return Result(fact, "FAIL", detail)
        if outcome == "VACUOUS":
            vacuous.append(detail)
        elif check.family:
            (rejected if detail.startswith(_REJECTED) else probed).append(check.family)
        elif not detail.startswith(_REJECTED):
            held = True
    if len(vacuous) == len(fact.checks):
        return Result(fact, "VACUOUS", vacuous[0])
    if fact.checks[0].family and not probed and not held:
        return Result(fact, "VACUOUS", "the engine rejects the call for every family", rejected=tuple(sorted(set(rejected))))
    return Result(fact, "PASS", probed=tuple(sorted(set(probed))), rejected=tuple(sorted(set(rejected) - set(probed))))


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
    """File `version` under each passing record's `engine` versions and each
    vacuous record's `undefined` ones (replacing a doc or tentative
    provenance), and remove it from each failing record's; when the results
    cover `every_fact`, drop records the dialect no longer has. A record is a
    fact's, or a function's (`Fact.group`): it holds when every fact of it
    does, and lists the families probed and those the engine rejected. An ERROR
    changes nothing. Returns what changed."""
    entries = provenance.setdefault(dialect, {})
    changes: list[str] = []
    grouped: dict[str, list[Result]] = {}
    for result in results:
        grouped.setdefault(result.fact.record, []).append(result)
    for name in sorted(set(entries) - set(grouped) if every_fact else ()):
        del entries[name]
        changes.append(f"dropped {name}: no longer a fact")
    for name, group in grouped.items():
        outcomes = {result.outcome for result in group}
        outcome = "FAIL" if "FAIL" in outcomes else "ERROR" if "ERROR" in outcomes else "PASS" if "PASS" in outcomes else "VACUOUS"
        entry = entries.get(name) or {}
        lists = {key: [each for each in entry.get(key, ()) if each != version] for key in ("engine", "undefined")}
        extra: dict[str, list[str]] = {}
        match outcome:
            case "PASS":
                lists["engine"].append(version)
                change = f"{name}: certified on {version}"
                probed = sorted({family for result in group for family in result.probed})
                rejected = sorted({family for result in group for family in result.rejected} - set(probed))
                extra = {key: families for key, families in (("families", probed), ("rejected", rejected)) if families}
            case "VACUOUS":
                lists["undefined"].append(version)
                change = f"{name}: undefined on {version}"
            case "FAIL":
                change = f"{name}: no longer certified on {version}"
                extra = {key: entry[key] for key in ("families", "rejected") if key in entry}
            case _:
                continue
        updated: dict[str, Any] = {key: sorted(versions) for key, versions in lists.items() if versions}
        if updated:
            updated.update(extra)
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
