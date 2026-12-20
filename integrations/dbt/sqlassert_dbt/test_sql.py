"""Read the Property a data test checks from its compiled SQL (issue 82).

A data test is a query of failing rows: it passes when it returns none. A
few shapes of that query, over the tested relation, are empty exactly when
a Property holds on the rows they read:

- `select ... where c is null`: Not Null on `c`;
- `select ... where c not in (literal, ...)`: an Enumerated Domain of `c`;
- `select ... group by k having count(*) > 1`, or
  `select ... qualify row_number() over (partition by k) > 1`: no two rows
  share `k`, NULL equal to NULL; a Unique Set when each column of `k` is
  filtered `is not null`, otherwise a Non-Null Unique Set proves it.

Each may also be wrapped as dbt's own tests wrap them: the shape inside a CTE
read by `select * from` it, the relation behind a CTE or derived table that
projects its columns (dbt's `where:` config is one: `(select * from m where
...) dbt_subquery`), and, for the filter shapes, one that groups by the
column (dbt's `accepted_values`). Any other conjunct of a WHERE only narrows
the rows checked: such a test is proved by the Property of every row, but
states it of no row it skipped, so it declares nothing.

Anything else is not read: a join, a set operation, an aggregate without
GROUP BY (one row even of no rows), another relation, a column hidden behind
an expression or a same-named alias, a threshold other than `> 1`. A test
not read states no Property, as before: a near miss stays unproved, never a
false proof.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from sqlassert.ir.model import LiteralValue
from sqlassert.sql_parse import literal_value, written_sql

type ReadKind = Literal["unique", "key", "not_null", "enum"]


@dataclass(frozen=True)
class Reading:
    """What a test's SQL checks: `asserted` is the Property whose proof
    proves it passes, `declared` the one its passing states of every row,
    unless `filters` (SQL of the conjuncts beyond its shape's own) narrow it."""

    asserted: ReadKind
    declared: ReadKind
    columns: tuple[str, ...]
    values: tuple[LiteralValue, ...] = ()
    filters: tuple[str, ...] = ()


class _Unread(Exception):
    """Why a test's SQL is not read as a Property."""


# The clauses a SELECT may have to be read: the rest (DISTINCT, joins,
# LIMIT, sampling, ...) are refused rather than reasoned about.
_SELECT_CLAUSES = {"with_", "expressions", "from_", "where", "group", "having", "qualify", "order"}
_TABLE_PARTS = {"this", "db", "catalog", "alias"}
_WINDOW_PARTS = {"this", "partition_by", "order", "over"}


@dataclass(frozen=True)
class _Scan:
    """Rows of the tested relation that every conjunct keeps.

    `columns` maps an output name (lowercase) to the relation's column it
    is; None, every column under its own name (`select *`). `filters` holds
    each conjunct's SQL with the column it says `is not null`, if any.
    `grouped`: one row per group, not per row, so no uniqueness is read over it.
    """

    columns: Mapping[str, str] | None = None
    filters: tuple[tuple[str, str | None], ...] = ()
    grouped: bool = False


@dataclass(frozen=True)
class _Failing:
    """A relation empty exactly when `kind` holds on the rows `filters` keep."""

    kind: ReadKind
    columns: tuple[str, ...]
    values: tuple[LiteralValue, ...] = ()
    filters: tuple[str, ...] = field(default=())


def read_test_sql(sql: str, relation_name: str, dialect: str) -> Reading | str:
    """The Property `sql`, a test's compiled failing-rows query of the relation
    written `relation_name`, checks; or why it is not read."""
    try:
        statements = [s for s in sqlglot.parse(sql, dialect=dialect) if s is not None]
    except SqlglotError:
        return "its SQL cannot be parsed"
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        return "its SQL is not one SELECT"
    try:
        relation = exp.to_table(relation_name, dialect=dialect)
    except SqlglotError:
        return f"its relation's name {relation_name} cannot be parsed"
    try:
        found = _Reader(relation, dialect).select(statements[0], {})
    except _Unread as why:
        return str(why)
    if not isinstance(found, _Failing):
        return "its SQL is none of the shapes read: a filter `col is null` or `col not in (...)`, `having count(*) > 1`, or `qualify row_number() over (partition by ...) > 1`"
    declared: ReadKind = "unique" if found.kind == "key" else found.kind
    return Reading(found.kind, declared, found.columns, found.values, found.filters)


@dataclass(frozen=True)
class _Reader:
    relation: exp.Table
    dialect: str

    def select(self, select: exp.Expression, ctes: Mapping[str, exp.Expression]) -> _Scan | _Failing:
        if not isinstance(select, exp.Select):
            raise _Unread("it reads a query that is not one SELECT")
        extra = sorted(key for key, value in select.args.items() if value and key not in _SELECT_CLAUSES)
        if extra:
            raise _Unread(f"its SQL has a clause not read ({', '.join(extra)})")
        ctes = {**ctes, **self._ctes(select)}
        source, alias = self._source(select.args.get("from_"), ctes)
        group, having, qualify = (select.args.get(key) for key in ("group", "having", "qualify"))
        if isinstance(source, _Failing):
            if select.args.get("where") or group or having or qualify:
                raise _Unread("it filters or groups a query of failing rows")
            self._projected(select, source=None, alias=alias, grouped=False)
            return source
        conjuncts = _conjuncts(select.args.get("where"))
        if qualify or having:
            return self._unique(select, source, alias, conjuncts)
        checks = [c for c in conjuncts if _null_check(c) is not None or _not_in(c) is not None]
        if group:
            if checks:
                raise _Unread("it groups the rows it checks")
            keys = {self._column(key, select, source, alias).lower() for key in _group_keys(group)}
            filters = source.filters + tuple(self._filter(c, select, source, alias) for c in conjuncts)
            return _Scan(self._projected(select, source, alias, grouped=True, keys=keys), filters, grouped=True)
        columns = self._projected(select, source, alias, grouped=False)
        if not checks:
            return _Scan(columns, source.filters + tuple(self._filter(c, select, source, alias) for c in conjuncts), source.grouped)
        if len(checks) > 1:
            raise _Unread("it checks more than one condition")
        (check,) = checks
        filters = source.filters + tuple(self._filter(c, select, source, alias) for c in conjuncts if c is not check)
        if (column := _null_check(check)) is not None:
            name = self._column(column, select, source, alias)
            return _Failing("not_null", (name,), filters=_rest(filters, ()))
        listed = _not_in(check)
        assert listed is not None
        name = self._column(listed[0], select, source, alias)
        return _Failing("enum", (name,), _literals(listed[1]), _rest(filters, (name,)))

    def _unique(self, select: exp.Select, source: _Scan, alias: str, conjuncts: list[exp.Expression]) -> _Failing:
        group, having, qualify = (select.args.get(key) for key in ("group", "having", "qualify"))
        if source.grouped:
            raise _Unread("it counts the groups of a grouped query, not rows")
        if qualify:
            if group or having:
                raise _Unread("it both groups and filters with QUALIFY")
            keys = _row_number_keys(qualify.this)
        else:
            if group is None or having is None or not _more_than_one(having.this, exp.Count):
                raise _Unread("its HAVING is not `count(*) > 1` over a GROUP BY")
            keys = _group_keys(group)
        if any(_null_check(c) is not None or _not_in(c) is not None for c in conjuncts):
            raise _Unread("it checks more than one condition")
        self._projected(select, source, alias, grouped=bool(group), keys=None)
        columns = tuple(dict.fromkeys(self._column(key, select, source, alias) for key in keys))
        filters = source.filters + tuple(self._filter(c, select, source, alias) for c in conjuncts)
        non_null = {column.lower() for _, column in filters if column is not None}
        kind: ReadKind = "unique" if {column.lower() for column in columns} <= non_null else "key"
        return _Failing(kind, columns, filters=_rest(filters, columns))

    def _ctes(self, select: exp.Select) -> dict[str, exp.Expression]:
        with_ = select.args.get("with_")
        if with_ is None:
            return {}
        if with_.args.get("recursive"):
            raise _Unread("it has a recursive CTE")
        found = {}
        for cte in with_.expressions:
            if cte.args.get("alias") is None or cte.args["alias"].columns:
                raise _Unread("a CTE renames its columns")
            found[cte.alias.lower()] = cte.this
        return found

    def _source(self, from_: exp.Expression | None, ctes: Mapping[str, exp.Expression]) -> tuple[_Scan | _Failing, str]:
        if from_ is None:
            raise _Unread("it reads no relation")
        source = from_.this
        if isinstance(source, exp.Subquery):
            if any(value for key, value in source.args.items() if key not in {"this", "alias"}) or not source.alias:
                raise _Unread("it reads a derived table not read")
            return self.select(source.this, ctes), source.alias
        if not isinstance(source, exp.Table) or any(value for key, value in source.args.items() if key not in _TABLE_PARTS):
            raise _Unread("it reads something other than a table")
        if not source.args.get("db") and not source.args.get("catalog") and source.name.lower() in ctes:
            inner = {name: query for name, query in ctes.items() if name != source.name.lower()}
            return self.select(ctes[source.name.lower()], inner), source.alias_or_name
        written = source.copy()
        written.set("alias", None)
        if written.sql(dialect=self.dialect) != self.relation.sql(dialect=self.dialect):
            raise _Unread(f"it reads {written.sql(dialect=self.dialect)}, not the tested relation")
        return _Scan(), source.alias_or_name

    def _column(self, node: exp.Expression, select: exp.Select, source: _Scan | None, alias: str) -> str:
        """The tested relation's column that `node`, in `select` over
        `source`, names; refused unless that is sure."""
        if not isinstance(node, exp.Column) or node.args.get("db") or node.args.get("catalog"):
            raise _Unread(f"it checks {node.sql(dialect=self.dialect)}, not a column")
        if node.table and node.table.lower() != alias.lower():
            raise _Unread(f"it checks {node.sql(dialect=self.dialect)}, a column of another relation")
        name = node.name
        # A dialect that reads a SELECT alias in WHERE or GROUP BY may read
        # this one: refused unless it names the very column.
        for projection in select.expressions:
            if isinstance(projection, exp.Alias) and projection.alias.lower() == name.lower() and not (
                isinstance(projection.this, exp.Column) and projection.this.name.lower() == name.lower() and not projection.this.table
            ):
                raise _Unread(f"it checks {name}, which its SELECT also names an expression")
        if source is None or source.columns is None:
            return name
        if name.lower() not in source.columns:
            raise _Unread(f"it checks {name}, which is not a column of what it reads")
        return source.columns[name.lower()]

    def _projected(
        self, select: exp.Select, source: _Scan | None, alias: str, *, grouped: bool, keys: set[str] | None = None,
    ) -> dict[str, str] | None:
        """The columns `select` outputs, each by its name; refused for an
        output that could change how many rows there are (an aggregate of
        an ungrouped query, a window, a function that returns rows).
        Under GROUP BY, only `keys` are output (None: none read)."""
        stars = [p for p in select.expressions if isinstance(p, exp.Star)]
        if stars:
            if grouped:
                raise _Unread("it selects * of a grouped query")
            if len(select.expressions) > 1:
                raise _Unread("it selects * and more")
            return None if source is None or source.columns is None else dict(source.columns)
        columns: dict[str, str] = {}
        repeated: set[str] = set()
        for projection in select.expressions:
            inner = projection.this if isinstance(projection, exp.Alias) else projection
            if isinstance(inner, exp.Column) and not isinstance(inner.this, exp.Star):
                try:
                    name = self._column(inner, select, source, alias)
                except _Unread:
                    continue  # Output, not read: a name nothing can check through.
                if grouped and (keys is None or name.lower() not in keys):
                    continue
                output = projection.alias_or_name.lower()
                if output in columns and columns[output] != name:
                    repeated.add(output)
                columns[output] = name
            elif not (
                isinstance(inner, exp.Literal | exp.Boolean | exp.Null)
                or (grouped and isinstance(inner, exp.Count) and isinstance(inner.this, exp.Star) and not inner.expressions)
            ):
                raise _Unread(f"it selects {inner.sql(dialect=self.dialect)}, which is not read")
        return {output: name for output, name in columns.items() if output not in repeated}

    def _filter(self, conjunct: exp.Expression, select: exp.Select, source: _Scan, alias: str) -> tuple[str, str | None]:
        column = None
        if isinstance(conjunct, exp.Not) and (checked := _null_check(conjunct.this)) is not None:
            try:
                column = self._column(checked, select, source, alias)
            except _Unread:
                column = None
        # Parenthesized as written, to be read after AND.
        return written_sql(exp.paren(conjunct) if isinstance(conjunct, exp.Or) else conjunct, self.dialect), column


def _conjuncts(where: exp.Expression | None) -> list[exp.Expression]:
    """The conjuncts of a WHERE, TRUE dropped."""
    found: list[exp.Expression] = []
    pending = [where.this] if where is not None else []
    while pending:
        node = pending.pop(0)
        while isinstance(node, exp.Paren):
            node = node.this
        if isinstance(node, exp.And):
            pending[:0] = [node.this, node.expression]
        elif not (isinstance(node, exp.Boolean) and node.this):
            found.append(node)
    return found


def _null_check(node: exp.Expression) -> exp.Expression | None:
    """The operand of `x is null`."""
    if isinstance(node, exp.Is) and not node.args.get("negate") and isinstance(node.expression, exp.Null):
        return node.this
    return None


def _not_in(node: exp.Expression) -> tuple[exp.Expression, list[exp.Expression]] | None:
    """The operand and list of `x not in (v, ...)`."""
    if not isinstance(node, exp.Not) or not isinstance(node.this, exp.In):
        return None
    found = node.this
    if any(value for key, value in found.args.items() if key not in {"this", "expressions"}) or not found.expressions:
        raise _Unread("its NOT IN reads a query, not a list")
    return found.this, found.expressions


def _literals(values: list[exp.Expression]) -> tuple[LiteralValue, ...]:
    found: list[LiteralValue] = []
    for value in values:
        literal = literal_value(value)
        if literal is None:
            raise _Unread(f"its NOT IN list holds {value.sql()}, not a string, numeric or boolean literal")
        if literal not in found:
            found.append(literal)
    return tuple(found)


def _rest(filters: tuple[tuple[str, str | None], ...], columns: tuple[str, ...]) -> tuple[str, ...]:
    """The filters but `is not null` of `columns`, which keeps every row
    whose `columns` the check could fail on."""
    lowered = {column.lower() for column in columns}
    return tuple(text for text, column in filters if column is None or column.lower() not in lowered)


def _group_keys(group: exp.Group) -> list[exp.Expression]:
    if any(value for key, value in group.args.items() if key != "expressions"):
        raise _Unread("it groups by grouping sets, a cube or a rollup")
    return list(group.expressions)


def _more_than_one(node: exp.Expression, counted: type[exp.Expression]) -> bool:
    """Whether `node` is `<counted> > 1` (or `1 < <counted>`)."""
    if isinstance(node, exp.GT):
        left, right = node.this, node.expression
    elif isinstance(node, exp.LT):
        left, right = node.expression, node.this
    else:
        return False
    if not isinstance(right, exp.Literal) or right.is_string or right.this != "1" or not isinstance(left, counted):
        return False
    return not isinstance(left, exp.Count) or (isinstance(left.this, exp.Star) and not left.expressions)


def _row_number_keys(node: exp.Expression) -> list[exp.Expression]:
    window = node.this if isinstance(node, exp.GT) else node.expression if isinstance(node, exp.LT) else None
    if (
        not isinstance(window, exp.Window) or not _more_than_one(node, exp.Window)
        or not isinstance(window.this, exp.RowNumber) or window.this.args.get("this")
        or any(value for key, value in window.args.items() if key not in _WINDOW_PARTS)
        or not window.args.get("partition_by")
    ):
        raise _Unread("its QUALIFY is not `row_number() over (partition by ...) > 1`")
    return list(window.args["partition_by"])
