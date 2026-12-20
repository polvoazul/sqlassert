"""Symbols, bindings, and the syntax helpers more than one part of lowering reads."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Literal, TypeGuard

from sqlglot import Expr, exp

from sqlassert import ir
from sqlassert.declared_types import TEXT_TYPES as _TEXT_TYPES
from sqlassert.ir.names import has_rename_suffix, may_be_renamed
from sqlassert.provenance import Origin
from sqlassert.sql_parse import ColumnMarker, marker_position, written_at


@dataclass(eq=False)
class _Symbol:
    name: str
    role: ir.RelationRole
    origin: Origin
    body: exp.Query | None = None
    statement: exp.Create | None = None
    column_aliases: tuple[str, ...] = ()
    required_columns: set[str] = field(default_factory=set)
    # Table-level constraints added after CREATE TABLE (ALTER TABLE, CREATE
    # UNIQUE INDEX), shaped like the CREATE TABLE's own, and columns set NOT NULL.
    constraints: list[Expr] = field(default_factory=list)
    not_null: set[str] = field(default_factory=set)
    # Where the SQL first reads it: an undeclared table's warning points there.
    first_line: int | None = None
    # Each unique index with an expression key part: its parts and statement.
    expression_keys: list[tuple[list[Expr], exp.Create]] = field(default_factory=list)


@dataclass(frozen=True)
class _Binding:
    qualifier: str
    # None for a repeat of a derived table's name: no reference reaches it, a star does.
    name: str | None
    column: ir.OutputColumn
    # The schema (and catalog) of an unaliased table, as `s1` in `s1.t.k`.
    schema: str = ""
    # Hidden from unqualified names: a USING column's input sides, which an
    # unqualified name reads merged (`_merge_using`).
    shadowed: bool = False
    # The lower-case names the derived table this column is of repeats
    # (`ir/names.py`): a name `<repeated>_<digits>` may be one the engine gave
    # a repeat, so no reference binds it.
    repeated: frozenset[str] = frozenset()


@dataclass(frozen=True)
class _MarkerReference:
    """A Foreign Key marker whose referencing columns are lowered, awaiting its referenced relation."""

    marker: ColumnMarker
    kind: Literal["foreign-key", "declared-foreign-key"]
    origin: Origin
    columns: tuple[ir.OutputColumn, ...]
    target: _Symbol
    position: int


@dataclass(frozen=True)
class _ConstraintReference:
    """A `REFERENCES` constraint of a declared table onto a relation the program reaches."""

    table: _Symbol
    columns: tuple[str, ...]
    target: _Symbol
    target_columns: tuple[str, ...] | None
    origin: Origin
    # The `REFERENCES` or `FOREIGN KEY` constraint itself.
    node: Expr


@dataclass(frozen=True)
class _Lowered:
    relation: ir.RelationExpr
    bindings: tuple[_Binding, ...]


def _placed(origin: Origin, node: Expr | None) -> Origin:
    """`origin` with the span where `node` is written, when it has one."""
    span = written_at(node) if node is not None else None
    return origin if span is None else replace(origin, line=span.line, span=span)


def _pass_output_columns(inputs: tuple[ir.OutputColumn, ...], origin: Origin) -> tuple[ir.OutputColumn, ...]:
    return tuple(
        ir.OutputColumn(origin=origin, name=column.name, scalar_expr=ir.ColumnRef(origin=origin, column=column))
        for column in inputs
    )


def _source_line(node: Expr) -> int | None:
    """The first source line of `node`, from the positions SQLGlot keeps on its tokens."""
    lines = [descendant.meta["line"] for descendant in node.walk() if "line" in descendant.meta]
    return min(lines, default=None)


@dataclass(frozen=True)
class _Quantified:
    """`x op ANY (subquery)` or `x op ALL (subquery)`, maybe negated; `x IN`
    is `x = ANY`, and a row's `(x, y) IN` compares field by field."""

    operands: tuple[Expr, ...]
    comparison: type[exp.Binary]
    universal: bool  # ALL
    negated: bool

    @property
    def kind(self) -> ir.JoinKind:
        """Semi when some value decides it TRUE (ANY, NOT ALL), else anti: all
        values must (ALL, NOT ANY)."""
        return "semi" if self.universal == self.negated else "anti"


_QUANTIFIED_COMPARISONS = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)


def _subquery_conjunct(conjunct: Expr, dialect: str) -> tuple[ir.JoinKind, exp.Select, _Quantified | None] | None:
    """A WHERE conjunct lowered as a filtering join: its kind, the subquery,
    and the comparison with its values (None for EXISTS).

    In ClickHouse only `IN` and `= ANY`: its NULL is not compared three-valued
    (`transform_null_in` is off), and ALL and a negated ANY are not anti joins."""
    negated = isinstance(conjunct, exp.Not)
    test = _unparenthesized(conjunct.this) if negated else conjunct
    match test:
        case exp.Exists(this=exp.Select() as select):
            return ("anti" if negated else "semi"), select, None
        case exp.In(this=operand, args={"query": exp.Subquery() as subquery}):
            body = _unwrap_query(subquery)
            operands = tuple(operand.expressions) if isinstance(operand, exp.Tuple) else (operand,)
            quantified = _Quantified(operands, exp.EQ, universal=False, negated=negated)
        case exp.Binary(this=operand, expression=exp.Any() | exp.All() as values) if isinstance(test, _QUANTIFIED_COMPARISONS) and not isinstance(operand, exp.Tuple):
            body = _unwrap_query(values.this)
            quantified = _Quantified((operand,), type(test), universal=isinstance(values, exp.All), negated=negated)
        case _:
            return None
    if not isinstance(body, exp.Select) or dialect == "clickhouse" and (quantified.comparison, quantified.universal, negated) != (exp.EQ, False, False):
        return None
    return quantified.kind, body, quantified


def _unparenthesized(expression: Expr) -> Expr:
    while isinstance(expression, exp.Paren):
        expression = expression.this
    return expression


def _and(parts: tuple[ir.ScalarExpr, ...], origin: Origin) -> ir.ScalarExpr | None:
    """The AND of `parts`: None for none, the part itself for one."""
    match parts:
        case ():
            return None
        case (part,):
            return part
        case _:
            return ir.And(origin=origin, parts=parts)


def _conjuncts(predicate: Expr) -> list[Expr]:
    """The operands of a predicate's top-level ANDs, parentheses removed."""
    while isinstance(predicate, exp.Paren):
        predicate = predicate.this
    if isinstance(predicate, exp.And):
        return _conjuncts(predicate.this) + _conjuncts(predicate.expression)
    return [predicate]


def _filter_conjuncts(predicate: Expr) -> list[Expr]:
    """The conjuncts of a WHERE, ON or HAVING condition, each `p IS TRUE` as
    `p`'s own: a filter keeps only the rows where its condition is TRUE, where
    `p IS TRUE` is TRUE exactly when `p` is. Not in a value, where `p IS TRUE`
    is FALSE, not NULL, on a NULL `p`."""
    found: list[Expr] = []
    for conjunct in _conjuncts(predicate):
        if isinstance(conjunct, exp.Is) and isinstance(conjunct.expression, exp.Boolean) and conjunct.expression.this:
            found.extend(_filter_conjuncts(conjunct.this))
        else:
            found.append(conjunct)
    return found


def _direct_sources(select: exp.Select) -> list[Expr]:
    """The sources of `select`'s FROM, those of a parenthesized join in place of it."""
    source = _from_source(select)
    return _flattened(([] if source is None else [source]) + [join.this for join in select.args.get("joins") or ()])


def _flattened(sources: list[Expr]) -> list[Expr]:
    flat: list[Expr] = []
    for source in sources:
        nested = _nested_join(source)
        flat.extend([source] if nested is None else _flattened([nested[0], *(join.this for join in nested[1])]))
    return flat


def _all_joins(select: exp.Select) -> list[exp.Join]:
    """The joins of `select`'s FROM, those inside a parenthesized join included."""
    return [join for joins, _ in _join_levels(select) for join in joins]


def _join_levels(select: exp.Select) -> list[tuple[list[exp.Join], list[Expr]]]:
    """The joins of `select`'s FROM and of each parenthesized join in it, each
    list with the sources it joins, flattened: a USING column is one of theirs."""
    source = _from_source(select)
    levels: list[tuple[list[exp.Join], list[Expr]]] = [(list(select.args.get("joins") or ()), _direct_sources(select))]
    pending: list[Expr | None] = [source, *(join.this for join in select.args.get("joins") or ())]
    while pending:
        source = pending.pop()
        nested = _nested_join(source) or _aliased_join(source)
        if nested is not None:
            first, joins = nested
            levels.append((joins, _flattened([first, *(join.this for join in joins)])))
            pending.extend([first, *(join.this for join in joins)])
    return levels


def _nested_join(source: Expr | None) -> tuple[Expr, list[exp.Join]] | None:
    """A parenthesized join, `(a JOIN b ON ...)` without an alias: its first
    source, which SQLGlot hangs the joins on, and those joins. Its columns keep
    the names and qualifiers of its sources. Not with an alias, which DuckDB
    reads as a subquery renaming repeated names (`x`, `x_1`) and other dialects
    as names that may be ambiguous."""
    if not isinstance(source, exp.Subquery) or any(value for key, value in source.args.items() if key not in {"this", "joins"}):
        return None
    first = source.this
    if not isinstance(first, exp.Table | exp.Subquery) or not first.args.get("joins"):
        return None
    return first, list(first.args["joins"])


def _aliased_join(source: Expr | None) -> tuple[Expr, list[exp.Join]] | None:
    """A parenthesized join with an alias, `(a JOIN b ON ...) AS x`, perhaps
    naming its columns: its first source and its joins, as `_nested_join`."""
    if not isinstance(source, exp.Subquery) or not source.alias or any(
        value for key, value in source.args.items() if key not in {"this", "alias"}
    ):
        return None
    first = source.this
    if not isinstance(first, exp.Table | exp.Subquery) or not first.args.get("joins"):
        return None
    return first, list(first.args["joins"])


def _missing(relation: ir.RelationExpr, names: Iterable[str]) -> list[str]:
    known = {column.name.lower() for column in relation.output_columns}
    return [name for name in names if name.lower() not in known]


def _is_named_table(source: Expr) -> TypeGuard[exp.Table]:
    """A FROM source naming a table, view or CTE. SQLGlot parses a
    table-valued function (`json_each(x)`, `read_parquet('f')`,
    `generate_series(1, 3)`) as a Table whose `this` is the call: its rows
    are opaque, like an UNNEST, and it names no relation."""
    return isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier)


def _column_aliases(source: Expr) -> tuple[str, ...]:
    alias = source.args.get("alias")
    return tuple(column.name for column in alias.columns) if isinstance(alias, exp.TableAlias) else ()


def _qualified_name(table: exp.Table) -> str:
    return ".".join(part for part in (table.catalog, table.db, table.name) if part)


def _unwrap_query(body: Expr | None) -> exp.Query | None:
    while isinstance(body, exp.Subquery):
        body = body.this
    return body if isinstance(body, exp.Query) else None


def _arg(node: Expr, name: str) -> Expr | None:
    return node.args.get(f"{name}_") or node.args.get(name)


def _from_source(select: exp.Query) -> Expr | None:
    source = _arg(select, "from")
    return source.this if isinstance(source, exp.From) else None


def _unsupported_grouping(select: exp.Select) -> str | None:
    """The grouping construct that makes `select` opaque, if any."""
    group = select.args.get("group")
    if group is None:
        return None
    if group.args.get("all") and any(_projection_star(item) is not None or item.find(exp.Subquery) for item in select.expressions):
        return "GROUP BY ALL"  # Its keys are the items, which a star or a subquery leaves unknown.
    for key, name in (("grouping_sets", "GROUPING SETS"), ("rollup", "ROLLUP"), ("cube", "CUBE"), ("totals", "WITH TOTALS")):
        if group.args.get(key):
            return name
    for node, name in ((exp.GroupingSets, "GROUPING SETS"), (exp.Rollup, "ROLLUP"), (exp.Cube, "CUBE")):
        if any(isinstance(expression, node) for expression in group.expressions):
            return name
    return None


def _unlowered_query(body: Expr | None) -> str:
    """What stands where a query body is expected but is not a SELECT or set
    operation, which is not lowered."""
    while isinstance(body, exp.Subquery):
        body = body.this
    if body is None:
        return "a CTE or view body that is not a SELECT or set operation"
    return "a VALUES list as a query body" if isinstance(body, exp.Values) else f"{body.key.upper()} as a query body"

# A USING column's merged binding (`_merge_using`): no qualifier can name it.
_USING_QUALIFIER = "\0using"

# A scalar subquery's value binding: no SQL name can match it.
_SCALAR_QUALIFIER = "\0scalar"

# Calls that return rows, not a value, in a select list: `unnest(arr)`,
# Spark's `explode(arr)`, Postgres's `generate_series(1, 3)`. Not DuckDB's
# `generate_series`, which there returns a list.
_SET_RETURNING = (exp.Explode, exp.Inline, exp.Stack, exp.ExplodingGenerateSeries, exp.Unnest)

# Set-returning functions SQLGlot parses as anonymous calls, by dialect.
_SET_RETURNING_NAMES: dict[str, frozenset[str]] = {
    "postgres": frozenset({
        "generate_subscripts", "json_array_elements", "json_array_elements_text", "json_each", "json_each_text",
        "json_object_keys", "json_populate_recordset", "json_to_recordset", "jsonb_array_elements", "jsonb_array_elements_text",
        "jsonb_each", "jsonb_each_text", "jsonb_object_keys", "jsonb_path_query", "jsonb_populate_recordset", "jsonb_to_recordset",
        "regexp_matches", "regexp_split_to_table", "string_to_table",
    }),
    "spark": frozenset({"json_tuple", "inline_outer"}),
    "databricks": frozenset({"json_tuple", "inline_outer"}),
    "hive": frozenset({"json_tuple", "inline_outer"}),
}


def _set_returning_calls(item: Expr, dialect: str) -> list[Expr]:
    """The outermost set-returning calls a select list item evaluates itself:
    not one inside a subquery, which returns rows of its own."""
    names = _SET_RETURNING_NAMES.get(dialect, frozenset())
    calls: list[Expr] = []

    def returns_rows(node: Expr) -> bool:
        return isinstance(node, _SET_RETURNING) or (isinstance(node, exp.Anonymous) and node.name.lower() in names)

    for node in item.walk(prune=lambda node: isinstance(node, exp.Query | exp.Subquery) or returns_rows(node)):
        if returns_rows(node):
            calls.append(node)
    return calls


def _scalar_subqueries(expression: Expr) -> list[exp.Subquery]:
    """The scalar subqueries `expression` evaluates itself: not one under
    EXISTS, IN, ANY or ALL, nor inside another subquery."""
    found = []
    for node in expression.walk(prune=lambda node: isinstance(node, (exp.Subquery, exp.Query, exp.Exists))):
        if isinstance(node, exp.Subquery) and not isinstance(node.parent, (exp.In, exp.Exists, exp.Any, exp.All)):
            found.append(node)
    return found


def _schema_path(node: exp.Table | exp.Column) -> str:
    """The catalog and schema a table or column is written with, as `s1` or `c.s1`."""
    return ".".join(part for part in (node.catalog, node.db) if part).lower()


def _projection_star(item: Expr) -> exp.Star | None:
    star = item.this if isinstance(item, exp.Column) else item
    return star if isinstance(star, exp.Star) else None


class _Carried:
    """A star's column, in the meta of the item it expands to: SQLGlot's deep
    copy keeps it as itself, so the item binds that column, not a name."""

    def __init__(self, column: ir.OutputColumn):
        self.column = column

    def __deepcopy__(self, memo: object) -> _Carried:
        return self


def _renamed(bindings: Iterable[_Binding], qualifier: str, schema: str, name: str) -> tuple[str, str] | None:
    """The derived table's qualifier and the repeated name that `name` may
    be a rename of, when a column written `schema.qualifier.name` (no
    qualifier: of any source) is of the form `<repeated>_<digits>`, in a
    derived table that repeats the name: which column it reads is then the
    engine's (`ir/names.py`)."""
    if not has_rename_suffix(name):
        return None
    for binding in bindings:
        if not binding.repeated or (qualifier and (binding.qualifier != qualifier or (schema and binding.schema != schema))):
            continue
        base = next((base for base in sorted(binding.repeated) if may_be_renamed((base,), name)), None)
        if base is not None:
            return binding.qualifier, base
    return None


def _star_only(select: exp.Select) -> bool:
    return _only_star(select.expressions)


def _only_star(items: list[Expr]) -> bool:
    """Whether `items` is a lone `*` with no modifier: all the input's columns, as they are."""
    return len(items) == 1 and isinstance(items[0], exp.Star) and not any(items[0].args.values())


def _selected_output_names(select: exp.Select) -> tuple[str, ...]:
    return tuple(item.alias_or_name for item in select.expressions if not isinstance(item, exp.Star))


def _matching_output(group_expression: Expr, items: list[Expr]) -> Expr | None:
    return next(
        (item for item in items if (item.this if isinstance(item, exp.Alias) else item) == group_expression),
        None,
    )


def _unaliased(item: Expr) -> Expr:
    return item.this if isinstance(item, exp.Alias) else item


def _row_number_window(expression: Expr) -> exp.Window | None:
    """`expression` when it is a `row_number()` window call, however it is partitioned."""
    while isinstance(expression, exp.Paren):
        expression = expression.this
    return expression if isinstance(expression, exp.Window) and isinstance(expression.this, exp.RowNumber) else None


def _ended_set_operation(query: exp.Query, offset: int) -> exp.SetOperation | None:
    """The outermost set operation that `query`, ending at `offset`, is the
    last operand of (or the last operand of its last operand, ...) and that
    ends there too. Parentheses cannot end there: they are only passed
    through where INTERSECT, binding first, is regrouped in them."""
    found, node = None, query
    while isinstance(node.parent, exp.SetOperation | exp.Subquery):
        node = node.parent
        position = marker_position(node)
        if isinstance(node, exp.SetOperation) and position is not None and position[0] == offset:
            found = node
    return found

_NOT_A_FUNCTION_OF_ITS_COLUMNS = (
    exp.Anonymous, exp.Rand, exp.Randn, exp.Uuid, exp.AggFunc, exp.Filter, exp.WithinGroup, exp.Window, exp.Query, exp.Subquery,
    exp.CurrentDate, exp.CurrentDatetime, exp.CurrentTime, exp.CurrentTimestamp, exp.Localtimestamp, exp.Seq4, exp.Placeholder, exp.Parameter, exp.Star,
)


def _select_label(select: exp.Query) -> str:
    node = select.parent
    while node is not None:
        match node:
            case exp.CTE():
                return f"CTE {node.alias}"
            case exp.Create():
                table = node.this.this if isinstance(node.this, exp.Schema) else node.this
                return f"view {table.name}"
            case exp.Subquery() if node.alias:
                return f"subquery {node.alias}"
            case exp.Subquery():
                return "subquery"
            case _:
                node = node.parent
    return "Root Select"
