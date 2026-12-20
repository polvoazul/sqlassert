"""Read the Property a data test checks from its compiled SQL (issue 82).

A data test is a query of failing rows: it passes when it returns none. A
few shapes of that query, over the tested relation, are empty exactly when
a Property holds on the rows they read:

- `select ... where c is null`: Not Null on `c`;
- `select ... where c not in (literal, ...)`: an Enumerated Domain of `c`;
- `select ... group by k having count(*) > 1`,
  `select ... qualify row_number() over (partition by k) > 1`, or `rn > 1`
  over a query that outputs that row number as `rn`: no two rows share `k`,
  NULL equal to NULL; a Unique Set when each column of `k` is filtered
  `is not null`, otherwise a Non-Null Unique Set proves it;
- `child left join parent on child.c = parent.f where parent.f is null`,
  the child filtered `c is not null` and the parent unfiltered: Referential
  Coverage of `c` by `f` (dbt's `relationships`).

Each may also be wrapped as dbt's own tests wrap them: the shape inside a CTE
read by `select * from` it, the relation behind a CTE or derived table that
projects its columns (dbt's `where:` config is one: `(select * from m where
...) dbt_subquery`), and, for the filter shapes, one that groups by the
column (dbt's `accepted_values`). Any other conjunct of a WHERE only narrows
the rows checked: such a test is proved by the Property of every row, but
states it of no row it skipped, so it declares nothing.

Anything else is not read: DISTINCT, another join, a set operation, an
aggregate without GROUP BY (one row even of no rows), another relation, a
column hidden behind an expression or a same-named alias, a threshold other
than `> 1`. A test not read states no Property, as before: a near miss stays
unproved, never a false proof.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import cached_property
from typing import Literal

import sqlglot
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect
from sqlglot.errors import SqlglotError

from sqlassert.ir.model import LiteralValue
from sqlassert.sql_parse import literal_value, written_sql

type ReadKind = Literal["unique", "key", "not_null", "enum", "coverage"]


@dataclass(frozen=True)
class Reading:
    """What a test's SQL checks: `asserted` is the Property whose proof
    proves it passes, `declared` the one its passing states of every row,
    unless `filters` (SQL of the conjuncts beyond its shape's own) narrow it.
    Coverage names the `referenced` relation (its unique id) and columns."""

    asserted: ReadKind
    declared: ReadKind
    columns: tuple[str, ...]
    values: tuple[LiteralValue, ...] = ()
    filters: tuple[str, ...] = ()
    referenced: str | None = None
    referenced_columns: tuple[str, ...] = ()


class _Unread(Exception):
    """Why a test's SQL is not read as a Property."""


# The clauses a SELECT may have to be read: the rest (DISTINCT, LIMIT,
# sampling, ...) are refused rather than reasoned about. Joins only in the
# anti-join of a coverage test.
_SELECT_CLAUSES = {"with_", "expressions", "from_", "where", "group", "having", "qualify", "order"}
_TABLE_PARTS = {"this", "db", "catalog", "alias"}
_WINDOW_PARTS = {"this", "partition_by", "order", "over"}
_JOIN_PARTS = {"this", "on", "side", "kind"}


@dataclass(frozen=True)
class _RowNumber:
    """An output `row_number() over (partition by keys)`."""

    keys: tuple[str, ...]


@dataclass(frozen=True)
class _Scan:
    """Rows of `relation` (as SQL writes its name) that every conjunct keeps.

    `columns` maps an output name (as the dialect normalizes it) to the
    relation's column, or row number, it is; None, every column under its
    own name (`select *`). `filters` holds each conjunct's SQL with the
    column it says `is not null`, if any. `grouped`: one row per group, not
    per row, so no uniqueness is read over it.
    """

    relation: str
    columns: Mapping[str, str | _RowNumber] | None = None
    filters: tuple[tuple[str, str | None], ...] = ()
    grouped: bool = False


@dataclass(frozen=True)
class _Failing:
    """A relation empty exactly when `kind` holds on the rows `filters` keep."""

    relation: str
    kind: ReadKind
    columns: tuple[str, ...]
    values: tuple[LiteralValue, ...] = ()
    filters: tuple[str, ...] = field(default=())
    referenced: str | None = None
    referenced_columns: tuple[str, ...] = ()


# A CTE in scope: its query and the CTEs it sees (those defined before it).
type _Ctes = Mapping[str, tuple[exp.Expression, Mapping]]


class Relations:
    """A project's relations by their names as `dialect` writes them, each
    to its unique id: what a test's SQL is read in, built once for all of them."""

    def __init__(self, dialect: str, names: Mapping[str, str]) -> None:
        self.dialect = dialect
        self._names = names

    @cached_property
    def written(self) -> Mapping[str, str]:
        found: dict[str, str] = {}
        for name, unique_id in self._names.items():
            try:
                found[_written(name, self.dialect)] = unique_id
            except SqlglotError:
                continue  # A name no SQL can write, so none a test reads.
        return found


def read_test_sql(sql: str, relation_name: str, relations: Relations) -> Reading | str:
    """The Property `sql`, a test's compiled failing-rows query of the relation
    written `relation_name`, checks; or why it is not read. A coverage test
    may reference any of `relations`."""
    dialect = relations.dialect
    try:
        statements = [s for s in sqlglot.parse(sql, dialect=dialect) if s is not None]
    except SqlglotError:
        return "its SQL cannot be parsed"
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        return "its SQL is not one SELECT"
    try:
        tested = _written(relation_name, dialect)
    except SqlglotError:
        return f"its relation's name {relation_name} cannot be parsed"
    reader = _Reader(dialect, tested, relations.written)
    try:
        found = reader.select(statements[0], {}, top=True)
    except _Unread as why:
        return str(why)
    if not isinstance(found, _Failing):
        return (
            "its SQL is none of the shapes read: a filter `col is null` or `col not in (...)`, `having count(*) > 1`, "
            "`row_number() over (partition by ...) > 1`, or a `left join` keeping the rows with no parent"
        )
    if found.relation != reader.tested:
        return f"it reads {found.relation}, not the tested relation"
    declared: ReadKind = "unique" if found.kind == "key" else found.kind
    return Reading(found.kind, declared, found.columns, found.values, found.filters, found.referenced, found.referenced_columns)


def _written(relation_name: str, dialect: str) -> str:
    return exp.to_table(relation_name, dialect=dialect).sql(dialect=dialect)


class _Reader:
    def __init__(self, dialect: str, tested: str, relations: Mapping[str, str]) -> None:
        self.dialect = dialect
        self.tested = tested
        self.relations = relations
        self._dialect = Dialect.get_or_raise(dialect)

    def name(self, identifier: exp.Expression | str) -> str:
        """An identifier as the dialect compares it: a quoted one exactly
        where the dialect distinguishes case."""
        node = exp.to_identifier(identifier) if isinstance(identifier, str) else identifier
        assert isinstance(node, exp.Identifier)
        return self._dialect.normalize_identifier(node.copy()).name

    def select(self, select: exp.Expression, ctes: _Ctes, *, top: bool = False) -> _Scan | _Failing:
        if not isinstance(select, exp.Select):
            raise _Unread("it reads a query that is not one SELECT")
        extra = sorted(key for key, value in select.args.items() if value and key not in _SELECT_CLAUSES | ({"joins"} if top else set()))
        if extra:
            raise _Unread(f"its SQL has a clause not read ({', '.join(extra)})")
        ctes = self._ctes(select, ctes)
        if select.args.get("joins"):
            return self._anti_join(select, ctes)
        source, alias = self._source(select.args.get("from_"), ctes)
        group, having, qualify = (select.args.get(key) for key in ("group", "having", "qualify"))
        if isinstance(source, _Failing):
            if select.args.get("where") or group or having or qualify:
                raise _Unread("it filters or groups a query of failing rows")
            self._projected(select, None, alias, grouped=False)
            return source
        conjuncts = _conjuncts(select.args.get("where"))
        if qualify or having:
            return self._unique(select, source, alias, conjuncts)
        numbered = [(c, keys) for c in conjuncts if (keys := self._numbered(c, select, source, alias)) is not None]
        checks = [c for c in conjuncts if _null_check(c) is not None or _not_in(c) is not None]
        if group:
            if checks or numbered:
                raise _Unread("it groups the rows it checks")
            keys = {self._column(key, select, source, alias) for key in _group_keys(group)}
            filters = source.filters + tuple(self._filter(c, select, source, alias) for c in conjuncts)
            return _Scan(source.relation, self._projected(select, source, alias, grouped=True, keys=keys), filters, grouped=True)
        columns = self._projected(select, source, alias, grouped=False)
        if not checks and not numbered:
            filters = source.filters + tuple(self._filter(c, select, source, alias) for c in conjuncts)
            return _Scan(source.relation, columns, filters, source.grouped)
        if len(checks) + len(numbered) > 1:
            raise _Unread("it checks more than one condition")
        check = (checks or [c for c, _ in numbered])[0]
        filters = source.filters + tuple(self._filter(c, select, source, alias) for c in conjuncts if c is not check)
        if numbered:
            return self._duplicates(source, numbered[0][1], filters)
        if (column := _null_check(check)) is not None:
            name = self._column(column, select, source, alias)
            return _Failing(source.relation, "not_null", (name,), filters=_rest(filters, ()))
        listed = _not_in(check)
        assert listed is not None
        name = self._column(listed[0], select, source, alias)
        return _Failing(source.relation, "enum", (name,), _literals(listed[1]), _rest(filters, (name,)))

    def _unique(self, select: exp.Select, source: _Scan, alias: exp.Expression, conjuncts: list[exp.Expression]) -> _Failing:
        group, having, qualify = (select.args.get(key) for key in ("group", "having", "qualify"))
        if qualify:
            if group or having:
                raise _Unread("it both groups and filters with QUALIFY")
            keys = self._row_number_keys(qualify.this, select, source, alias)
        else:
            if group is None or having is None or not _more_than_one(having.this, _is_count_star):
                raise _Unread("its HAVING is not `count(*) > 1` over a GROUP BY")
            keys = tuple(self._column(key, select, source, alias) for key in _group_keys(group))
        if any(_null_check(c) is not None or _not_in(c) is not None for c in conjuncts):
            raise _Unread("it checks more than one condition")
        self._projected(select, source, alias, grouped=bool(group), keys=None)
        filters = source.filters + tuple(self._filter(c, select, source, alias) for c in conjuncts)
        return self._duplicates(source, keys, filters)

    def _duplicates(self, source: _Scan, keys: tuple[str, ...], filters: tuple[tuple[str, str | None], ...]) -> _Failing:
        """The rows of `source` whose `keys` another row shares."""
        if source.grouped:
            raise _Unread("it counts the groups of a grouped query, not rows")
        columns = tuple(dict.fromkeys(keys))
        non_null = {column for _, column in filters if column is not None}
        kind: ReadKind = "unique" if set(columns) <= non_null else "key"
        return _Failing(source.relation, kind, columns, filters=_rest(filters, columns))

    def _anti_join(self, select: exp.Select, ctes: _Ctes) -> _Failing:
        """`child left join parent on child.c = parent.f where parent.f is null`."""
        (join, *more) = select.args["joins"]
        if (
            more or join.side != "LEFT" or join.kind not in ("", "OUTER")
            or any(value for key, value in join.args.items() if key not in _JOIN_PARTS)
            or any(select.args.get(key) for key in ("group", "having", "qualify"))
        ):
            raise _Unread("it joins, and not as one LEFT JOIN that keeps the rows with no parent")
        child, child_alias = self._source(select.args.get("from_"), ctes)
        parent, parent_alias = self._source(join, ctes)
        child_key, parent_key = self.name(child_alias), self.name(parent_alias)
        if child_key == parent_key:
            raise _Unread("its child and parent have one name")
        for side, rows in (("child", child), ("parent", parent)):
            if not isinstance(rows, _Scan) or rows.grouped or any(isinstance(out, _RowNumber) for out in (rows.columns or {}).values()):
                raise _Unread(f"its {side} is grouped, numbered or failing rows")
        assert isinstance(child, _Scan) and isinstance(parent, _Scan)
        if parent.filters:
            raise _Unread("it filters the parent, so not all the parent's rows are matched")
        sides = {child_key: (child, child_alias), parent_key: (parent, parent_alias)}

        def resolved(node: exp.Expression, want: str | None = None) -> tuple[str, str]:
            """The side (its key) and relation column a qualified column names."""
            if not isinstance(node, exp.Column) or not node.table or node.args.get("db") or node.args.get("catalog"):
                raise _Unread(f"it names {node.sql(dialect=self.dialect)}, not a column of its child or parent")
            key = self.name(node.args["table"])
            if key not in sides or (want is not None and key != want):
                raise _Unread(f"it names {node.sql(dialect=self.dialect)}, not a column of the side it joins it from")
            rows, alias = sides[key]
            return key, self._column(node, select, rows, alias, guard=False)

        on = join.args.get("on")
        if not isinstance(on, exp.EQ):
            raise _Unread(f"it joins on {on.sql(dialect=self.dialect) if on else 'nothing'}, not child.column = parent.column")
        ends = dict([resolved(on.this), resolved(on.expression)])
        if set(ends) != {child_key, parent_key}:
            raise _Unread(f"it joins on {on.sql(dialect=self.dialect)}, not child.column = parent.column")
        referencing, referenced = ends[child_key], ends[parent_key]
        missing = False
        filters = list(child.filters)
        for conjunct in _conjuncts(select.args.get("where")):
            names = list(conjunct.find_all(exp.Column))
            if any(not column.table or self.name(column.args["table"]) == parent_key for column in names):
                checked = _null_check(conjunct)
                if missing or checked is None or resolved(checked, parent_key)[1] != referenced:
                    raise _Unread(f"its filter {conjunct.sql(dialect=self.dialect)} names more than the child's columns")
                missing = True
                continue
            for column in names:
                resolved(column, child_key)
            filters.append(self._filter(conjunct, select, child, child_alias, guard=False))
        if not missing:
            raise _Unread("it does not keep only the rows with no parent (`parent.column is null`)")
        for projection in select.expressions:
            inner = projection.this if isinstance(projection, exp.Alias) else projection
            if not isinstance(inner, exp.Column | exp.Star | exp.Literal):
                raise _Unread(f"it selects {inner.sql(dialect=self.dialect)}, which is not read")
        if referencing not in {column for _, column in filters if column is not None}:
            raise _Unread(f"it does not drop the rows with a NULL {referencing}, which have no parent")
        target = self.relations.get(parent.relation)
        if target is None:
            raise _Unread(f"its parent {parent.relation} is no relation of the manifest")
        return _Failing(
            child.relation, "coverage", (referencing,), filters=_rest(tuple(filters), (referencing,)),
            referenced=target, referenced_columns=(referenced,),
        )

    def _ctes(self, select: exp.Select, ctes: _Ctes) -> _Ctes:
        """The CTEs `select` sees: each sees the ones before it only."""
        with_ = select.args.get("with_")
        if with_ is None:
            return ctes
        if with_.args.get("recursive"):
            raise _Unread("it has a recursive CTE")
        found = dict(ctes)
        for cte in with_.expressions:
            if cte.args.get("alias") is None or cte.args["alias"].columns:
                raise _Unread("a CTE renames its columns")
            found[self.name(cte.args["alias"].this)] = (cte.this, dict(found))
        return found

    def _source(self, item: exp.Expression | None, ctes: _Ctes) -> tuple[_Scan | _Failing, exp.Expression]:
        """A FROM or JOIN item's rows and the identifier it is qualified by."""
        if item is None:
            raise _Unread("it reads no relation")
        source = item.this
        if isinstance(source, exp.Subquery):
            alias = source.args.get("alias")
            if any(value for key, value in source.args.items() if key not in {"this", "alias"}) or alias is None or alias.columns:
                raise _Unread("it reads a derived table not read")
            return self.select(source.this, ctes), alias.this
        if not isinstance(source, exp.Table) or any(value for key, value in source.args.items() if key not in _TABLE_PARTS):
            raise _Unread("it reads something other than a table")
        alias = source.args.get("alias")
        if alias is not None and alias.columns:
            raise _Unread("it renames a table's columns")
        qualifier = alias.this if alias is not None else source.this
        if not source.args.get("db") and not source.args.get("catalog") and (name := self.name(source.this)) in ctes:
            query, scope = ctes[name]
            return self.select(query, scope), qualifier
        written = source.copy()
        written.set("alias", None)
        relation = written.sql(dialect=self.dialect)
        if relation != self.tested and relation not in self.relations:
            raise _Unread(f"it reads {relation}, not the tested relation")
        return _Scan(relation), qualifier

    def _column(self, node: exp.Expression, select: exp.Select, source: _Scan | None, alias: exp.Expression, *, guard: bool = True) -> str:
        """The relation's column that `node`, in `select` over `source`
        (qualified by `alias`), names; refused unless that is sure."""
        found = self._output(node, select, source, alias, guard=guard)
        if not isinstance(found, str):
            raise _Unread(f"it checks {node.sql(dialect=self.dialect)}, a row number, not a column")
        return found

    def _output(
        self, node: exp.Expression, select: exp.Select, source: _Scan | None, alias: exp.Expression, *, guard: bool = True,
    ) -> str | _RowNumber:
        if not isinstance(node, exp.Column) or node.args.get("db") or node.args.get("catalog") or isinstance(node.this, exp.Star):
            raise _Unread(f"it checks {node.sql(dialect=self.dialect)}, not a column")
        if node.table and self.name(node.args["table"]) != self.name(alias):
            raise _Unread(f"it checks {node.sql(dialect=self.dialect)}, a column of another relation")
        name = self.name(node.this)
        # A dialect that reads a SELECT alias in WHERE or GROUP BY may read
        # this one: refused unless it names the very column.
        for projection in select.expressions if guard and not node.table else ():
            if isinstance(projection, exp.Alias) and self.name(projection.args["alias"]) == name and not (
                isinstance(projection.this, exp.Column) and not projection.this.table and self.name(projection.this.this) == name
            ):
                raise _Unread(f"it checks {node.name}, which its SELECT also names an expression")
        if source is None or source.columns is None:
            return name
        if name not in source.columns:
            raise _Unread(f"it checks {node.name}, which is not a column of what it reads")
        return source.columns[name]

    def _projected(
        self, select: exp.Select, source: _Scan | None, alias: exp.Expression, *, grouped: bool, keys: set[str] | None = None,
    ) -> dict[str, str | _RowNumber] | None:
        """The columns `select` outputs, each by its name; refused for an
        output that could change how many rows there are (an aggregate of
        an ungrouped query, a window but a row number, a function that
        returns rows). Under GROUP BY, only `keys` are output (None: none read)."""
        if any(isinstance(p, exp.Star) for p in select.expressions):
            if grouped:
                raise _Unread("it selects * of a grouped query")
            if len(select.expressions) > 1:
                raise _Unread("it selects * and more")
            return None if source is None or source.columns is None else dict(source.columns)
        columns: dict[str, str | _RowNumber] = {}
        repeated: set[str] = set()
        for projection in select.expressions:
            inner = projection.this if isinstance(projection, exp.Alias) else projection
            output = self.name(projection.args["alias"] if isinstance(projection, exp.Alias) else inner.this if isinstance(inner, exp.Column) else exp.to_identifier("_"))
            if isinstance(inner, exp.Column) and not isinstance(inner.this, exp.Star):
                try:
                    found = self._output(inner, select, source, alias)
                except _Unread:
                    continue  # Output, not read: a name nothing can check through.
                if grouped and (keys is None or not isinstance(found, str) or found not in keys):
                    continue
            elif isinstance(inner, exp.Window) and not grouped and isinstance(projection, exp.Alias) and source is not None:
                found = _RowNumber(self._partition(inner, select, source, alias))
            elif isinstance(inner, exp.Literal | exp.Boolean | exp.Null) or (grouped and _is_count_star(inner)):
                continue
            else:
                raise _Unread(f"it selects {inner.sql(dialect=self.dialect)}, which is not read")
            if output in columns and columns[output] != found:
                repeated.add(output)
            columns[output] = found
        return {output: found for output, found in columns.items() if output not in repeated}

    def _filter(
        self, conjunct: exp.Expression, select: exp.Select, source: _Scan, alias: exp.Expression, *, guard: bool = True,
    ) -> tuple[str, str | None]:
        column = None
        if (checked := _not_null_check(conjunct)) is not None:
            try:
                column = self._column(checked, select, source, alias, guard=guard)
            except _Unread:
                column = None
        # Parenthesized as written, to be read after AND.
        return written_sql(exp.paren(conjunct) if isinstance(conjunct, exp.Or) else conjunct, self.dialect), column

    def _partition(self, window: exp.Window, select: exp.Select, source: _Scan, alias: exp.Expression) -> tuple[str, ...]:
        if (
            not isinstance(window.this, exp.RowNumber) or window.this.args.get("this")
            or any(value for key, value in window.args.items() if key not in _WINDOW_PARTS)
            or not window.args.get("partition_by")
        ):
            raise _Unread(f"its window {window.sql(dialect=self.dialect)} is not `row_number() over (partition by ...)`")
        return tuple(self._column(key, select, source, alias) for key in window.args["partition_by"])

    def _row_number_keys(self, node: exp.Expression, select: exp.Select, source: _Scan, alias: exp.Expression) -> tuple[str, ...]:
        if not _more_than_one(node, lambda window: isinstance(window, exp.Window)):
            raise _Unread("its QUALIFY is not `row_number() over (partition by ...) > 1`")
        window = node.this if isinstance(node, exp.GT) else node.expression
        try:
            return self._partition(window, select, source, alias)
        except _Unread:
            raise _Unread("its QUALIFY is not `row_number() over (partition by ...) > 1`") from None

    def _numbered(self, conjunct: exp.Expression, select: exp.Select, source: _Scan, alias: exp.Expression) -> tuple[str, ...] | None:
        """The partition keys of `rn > 1`, `rn` a row number `source` outputs."""
        if not _more_than_one(conjunct, lambda column: isinstance(column, exp.Column)):
            return None
        column = conjunct.this if isinstance(conjunct, exp.GT) else conjunct.expression
        try:
            found = self._output(column, select, source, alias)
        except _Unread:
            return None
        return found.keys if isinstance(found, _RowNumber) else None


def _conjuncts(where: exp.Expression | None) -> list[exp.Expression]:
    """The conjuncts of a WHERE, TRUE dropped."""
    found: list[exp.Expression] = []
    pending = [where.this] if where is not None else []
    while pending:
        node = pending.pop(0).unnest()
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


def _not_null_check(node: exp.Expression) -> exp.Expression | None:
    """The operand of `x is not null`: `not (x is null)`, or (as SQLGlot
    parses it in Postgres) a negated IS."""
    if isinstance(node, exp.Is) and node.args.get("negate") and isinstance(node.expression, exp.Null):
        return node.this
    return _null_check(node.this.unnest()) if isinstance(node, exp.Not) else None


def _not_in(node: exp.Expression) -> tuple[exp.Expression, list[exp.Expression]] | None:
    """The operand and list of `x not in (v, ...)`, or `not (x in (...))`."""
    if not isinstance(node, exp.Not) or not isinstance(node.this.unnest(), exp.In):
        return None
    found = node.this.unnest()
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
    return tuple(text for text, column in filters if column is None or column not in columns)


def _group_keys(group: exp.Group) -> list[exp.Expression]:
    if any(value for key, value in group.args.items() if key != "expressions"):
        raise _Unread("it groups by grouping sets, a cube or a rollup")
    return list(group.expressions)


def _more_than_one(node: exp.Expression, counted) -> bool:
    """Whether `node` is `x > 1` (or `1 < x`) with `counted(x)`."""
    if isinstance(node, exp.GT):
        left, right = node.this, node.expression
    elif isinstance(node, exp.LT):
        left, right = node.expression, node.this
    else:
        return False
    return isinstance(right, exp.Literal) and not right.is_string and right.this == "1" and counted(left)


def _is_count_star(node: exp.Expression) -> bool:
    """`count(*)` or `count(1)`: the rows of a group."""
    if not isinstance(node, exp.Count) or node.expressions or node.args.get("distinct"):
        return False
    counted = node.this
    return isinstance(counted, exp.Star) or (isinstance(counted, exp.Literal) and not counted.is_string and counted.this == "1")
