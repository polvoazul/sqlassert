"""Propose DuckDB's keyword for each entry of the function table.

For each entry, the first argument of its `example` is replaced by one
literal per `ir.TypeFamily` (DuckDB spelling), `typeof(f(x))` runs in the
in-process DuckDB, and the proposed keyword (a fixed type, `Keep(0)`,
`Family(0)` or `OnArg(0, {...})`) is printed beside the current one. It
proposes edits to the entries, never a file they read (issue 81). DuckDB
only: no other engine is started.

    python scripts/propose_typing.py            # every entry
    python scripts/propose_typing.py Floor Abs  # these nodes
"""

from __future__ import annotations

import sys
from pathlib import Path

import duckdb
import sqlglot
from sqlglot import exp

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlassert import functions  # noqa: E402
from sqlassert.functions import table  # noqa: E402

# One literal per family, and a second integer width, in DuckDB spelling.
GRID: dict[str, str] = {
    "integer": "1::INTEGER", "bigint": "1::BIGINT", "decimal": "1.5::DECIMAL(10, 2)", "float": "1.5::DOUBLE", "text": "'a'::VARCHAR",
    "boolean": "true", "uuid": "uuid()", "date": "DATE '2020-01-15'", "time": "TIME '10:00:00'", "timestamp": "TIMESTAMP '2020-01-15 10:00:00'",
    "timestamptz": "TIMESTAMPTZ '2020-01-15 10:00:00+00'",
}
FAMILY_OF = {"bigint": "integer"}


def _item(sql: str) -> exp.Expr:
    return sqlglot.parse_one("SELECT " + sql, read="duckdb").expressions[0]


def _typeof(connection: duckdb.DuckDBPyConnection, node: exp.Expr) -> str | None:
    try:
        row = connection.execute(f"SELECT typeof({node.sql(dialect='duckdb')})").fetchone()
    except duckdb.Error:
        return None
    return row[0] if row else None


def probe(connection: duckdb.DuckDBPyConnection, function: table.Function) -> dict[str, tuple[str, str] | None]:
    """Per grid literal: (the argument's type, the call's type), or None where DuckDB rejects the call."""
    if function.spelling != "duckdb":
        return {}
    results: dict[str, tuple[str, str] | None] = {}
    for name, literal in GRID.items():
        call = _item(function.example)
        argument = _item(literal)
        if isinstance(call, exp.Anonymous):
            call.set("expressions", [argument.copy(), *call.expressions[1:]])
        elif "this" in call.args:
            call.set("this", argument.copy())
        else:
            return {}
        argument_type = _typeof(connection, argument)
        call_type = _typeof(connection, call)
        results[name] = None if call_type is None or argument_type is None else (argument_type, call_type)
    return results


def propose(results: dict[str, tuple[str, str] | None]) -> str:
    accepted = {name: pair for name, pair in results.items() if pair is not None}
    if not accepted:
        return "rejected for every argument type"
    call_types = {call_type for _, call_type in accepted.values()}
    if len(call_types) == 1:
        return repr(next(iter(call_types)))
    if all(argument_type == call_type for argument_type, call_type in accepted.values()):
        return "Keep(0)"
    by_family: dict[str, str] = {}
    for name, (argument_type, call_type) in accepted.items():
        family = FAMILY_OF.get(name, name)
        by_family[family] = "Keep(0)" if call_type == argument_type else (
            "Family(0)" if call_type.split("(")[0] == argument_type.split("(")[0] else repr(call_type)
        )
    return "OnArg(0, {" + ", ".join(f"{family}: {shown}" for family, shown in sorted(by_family.items())) + "})"


def current(function: table.Function) -> str:
    return repr(functions.keyword(function, "duckdb"))


def main(only: list[str]) -> None:
    connection = duckdb.connect()
    for function in functions.FUNCTIONS:
        if only and function.key not in only:
            continue
        results = probe(connection, function)
        proposed = propose(results) if results else "(no DuckDB example)"
        print(f"{function.key:26} now {current(function)[:60]:60} proposed {proposed}")


if __name__ == "__main__":
    main(sys.argv[1:])
