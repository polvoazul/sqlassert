"""Joins: the join kinds, ON and USING conditions (USING columns merged), join
markers, and semi and anti joins."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, assert_never

from sqlglot import Expr, exp

from sqlassert import diagnostics as diag
from sqlassert import ir
from sqlassert.ir.names import may_be_renamed
from sqlassert.diagnostics import Diagnostic
from sqlassert.properties import ExactlyOneJoin, ManyToOneJoin, OneToManyJoin, OneToOneJoin, UniqueJoin
from sqlassert.provenance import Origin
from sqlassert.sql_parse import JOIN_MARKER_NOUNS, join_marker_kind, join_origin
from sqlassert.ir.convert.shared import (
    _Binding, _Lowered, _placed, _pass_output_columns, _source_line, _and, _filter_conjuncts, _flattened, _nested_join, _USING_QUALIFIER,
    _SCALAR_QUALIFIER,
)

if TYPE_CHECKING:
    from sqlassert.ir.convert.parser import IrParser


class _Joins:
    def _lower_join(self: IrParser, left: _Lowered, join: exp.Join) -> _Lowered:
        right = self._lower_source(join.this)
        origin = _placed(self._origin(join), join)
        kind = _join_kind(join, self.dialect)
        if kind is None:
            return self._opaque_join(left, right, join, origin)
        predicate = self._lower_join_predicate(join, left, right)
        if kind == "semi" or kind == "anti":
            # RIGHT SEMI and RIGHT ANTI keep right rows: the same join, inputs swapped.
            kept, other = (right, left) if (join.args.get("side") or "").lower() == "right" else (left, right)
            filtered = self._filtering_join(kept, other.relation, kind, predicate, origin)
            assert isinstance(filtered.relation, ir.Join)
            self._join_marker(join, filtered.relation)
            self._add_attachment_site(join, _join_label(join, self.dialect), filtered.relation)
            return filtered
        if _is_positional(join):
            # A FULL JOIN on row position: an opaque condition, as no column holds it.
            predicate = ir.OpaqueExpression(origin=origin, description="row position")
        input_columns = left.relation.output_columns + right.relation.output_columns
        output_columns = _pass_output_columns(input_columns, origin)
        remapped = {source: output for source, output in zip(input_columns, output_columns)}
        relation = ir.Join(
            origin=origin,
            output_columns=output_columns,
            is_schema_complete=left.relation.is_schema_complete and right.relation.is_schema_complete,
            kind=kind,
            left=left.relation,
            right=right.relation,
            predicate=predicate,
            # A RIGHT or FULL join cannot read its left input (DuckDB rejects it).
            lateral=kind in {"inner", "left", "cross"} and self._reads_left(join.this, left),
        )
        bindings = tuple(
            replace(binding, column=remapped[binding.column])
            for binding in left.bindings + right.bindings
        )
        self._join_marker(join, relation)
        self._add_attachment_site(join, _join_label(join, self.dialect), relation)
        lowered = _Lowered(relation, bindings)
        return self._merge_using(lowered, join, kind, len(left.bindings), origin) if join.args.get("using") else lowered

    def _merge_using(self: IrParser, lowered: _Lowered, join: exp.Join, kind: ir.JoinKind, left_count: int, origin: Origin) -> _Lowered:
        """`JOIN ... USING (k)` outputs one `k`: the left input's for an INNER
        or LEFT JOIN (equal to the right's wherever both exist), the right's
        for a RIGHT JOIN, and `coalesce(left.k, right.k)` for a FULL JOIN,
        where either side may be padded. An unqualified `k` reads it, so a
        later `USING (k)` or `WHERE k = ...` sees one column; `a.k` and `b.k`
        still read their own side.

        The bindings are in the order a star over the join selects them (the
        shadowed ones, which a star skips, stay for `a.k` and `a.*`): the
        merged columns first in USING order, then the left input's columns,
        then the right's (standard SQL); or each at its left column's place, or
        first in the left input's order, where the dialect does so
        (`using_star_order`). A
        USING name that is not one column of each input leaves the join's
        columns unknown, as the engine's are then not these."""
        bindings = list(lowered.bindings)
        merging: list[tuple[int, str, int]] = []
        unmerged = False
        for identifier in join.args.get("using") or ():
            name = identifier.name.lower()
            sides = [
                [index for index in (range(left_count) if left else range(left_count, len(bindings)))
                 if bindings[index].name == name and not bindings[index].shadowed and not bindings[index].qualifier.startswith(_SCALAR_QUALIFIER)
                 and not may_be_renamed(bindings[index].repeated, name)]
                for left in (True, False)
            ]
            if any(len(side) != 1 for side in sides):
                unmerged = True
                continue
            (mine,), (theirs,) = sides
            for index in (mine, theirs):
                bindings[index] = replace(bindings[index], shadowed=True)
            merging.append((mine, name, theirs))
        relation = lowered.relation
        values: tuple[ir.OutputColumn, ...] = ()
        if (kind == "full" and merging) or (unmerged and relation.is_schema_complete):
            passed = _pass_output_columns(relation.output_columns, origin)
            remapped = dict(zip(relation.output_columns, passed))
            bindings = [replace(binding, column=remapped[binding.column]) for binding in bindings]
            if kind == "full":
                values = tuple(
                    ir.OutputColumn(origin=origin, name=name, scalar_expr=ir.Coalesce(origin=origin, arguments=(
                        ir.ColumnRef(origin=origin, column=bindings[mine].column), ir.ColumnRef(origin=origin, column=bindings[theirs].column),
                    )))
                    for mine, name, theirs in merging
                )
            relation = ir.Project(
                origin=origin, output_columns=(*passed, *values), is_schema_complete=relation.is_schema_complete and not unmerged, input=relation,
            )
        merged: list[tuple[int, _Binding]] = []
        for position, (mine, name, theirs) in enumerate(merging):
            column = values[position] if kind == "full" else bindings[theirs if kind == "right" else mine].column
            self._using_columns += 1
            merged.append((mine, _Binding(f"{_USING_QUALIFIER}{self._using_columns}", name, column)))
        order = self.semantics.using_star_order
        if order == "left_position":
            at = dict(merged)
            ordered = []
            for index, binding in enumerate(bindings):
                ordered.extend((at[index], binding) if index in at else (binding,))
        else:
            ordered = [*(binding for _, binding in (sorted(merged, key=lambda item: item[0]) if order == "left_order" else merged)), *bindings]
        return _Lowered(relation, tuple(ordered))

    def _opaque_join(self: IrParser, left: _Lowered, right: _Lowered, join: exp.Join, origin: Origin) -> _Lowered:
        """A join whose kind is not modelled: every column it outputs is opaque,
        and a marker on it is reported as unanalyzed."""
        description = join.sql(dialect=self.dialect)
        input_columns = left.relation.output_columns + right.relation.output_columns
        opaque = {
            column: ir.OutputColumn(origin=origin, name=column.name, scalar_expr=ir.OpaqueExpression(origin=origin, description=description))
            for column in input_columns
        }
        relation = ir.OpaqueRelation(origin=origin, output_columns=tuple(opaque.values()), is_schema_complete=False, description=description)
        keywords = " ".join(part for part in (join.args.get("method"), join.side, join.kind, "JOIN") if part)
        self._unsupported.append((relation, keywords + (" in ClickHouse" if self.dialect == "clickhouse" else "")))
        return _Lowered(relation, tuple(
            replace(binding, column=opaque[binding.column]) for binding in left.bindings + right.bindings
        ))

    def _join_marker(self: IrParser, join: exp.Join, relation: ir.Join) -> None:
        kind = join_marker_kind(join)
        if kind is not None:
            self._handled_joins.add(id(join))
        cardinality = {"unique-join": UniqueJoin, "many-to-one-join": ManyToOneJoin, "one-to-many-join": OneToManyJoin, "one-to-one-join": OneToOneJoin}
        if kind in cardinality and relation.kind in {"semi", "anti"}:
            # It keeps or drops left rows whole and outputs no right row: cardinality does not apply.
            self._diagnostics.append(Diagnostic(
                diag.CARDINALITY_ON_FILTERING_JOIN,
                f"the {JOIN_MARKER_NOUNS[kind]} marker on line {join_origin(join, self.dialect).line} is on a {relation.kind} join, "
                "which outputs no right rows: join cardinality does not apply to it",
                join_origin(join, self.dialect),
            ))
            return
        match kind:
            case "unique-join" | "many-to-one-join" | "one-to-many-join" | "one-to-one-join":
                self._assertions.append(ir.Assertion(origin=join_origin(join, self.dialect), property=cardinality[kind](join=relation)))
            case "exactly-one-join":
                self._assertions.append(
                    ir.Assertion(origin=join_origin(join, self.dialect), property=ExactlyOneJoin(join=relation))
                )
            case None:
                pass
            case _:
                assert_never(kind)

    def _lower_join_predicate(self: IrParser, join: exp.Join, left: _Lowered, right: _Lowered) -> ir.ScalarExpr | None:
        """The ON condition; USING is an AND of one equality per column."""
        using = join.args.get("using")
        if using:
            return _and(tuple(
                ir.Equality(
                    origin=self._origin(identifier, _source_line(identifier)),
                    left=self._lower_expression(
                        exp.column(identifier.name), left.bindings, schema_complete=left.relation.is_schema_complete, line=_source_line(identifier),
                    ),
                    right=self._lower_expression(
                        exp.column(identifier.name), right.bindings, schema_complete=right.relation.is_schema_complete, line=_source_line(identifier),
                    ),
                )
                for identifier in using
            ), self._origin(join))
        predicate = join.args.get("on")
        if predicate is None:
            return None
        complete = left.relation.is_schema_complete and right.relation.is_schema_complete
        return self._lower_condition(predicate, _filter_conjuncts(predicate), left.bindings + right.bindings, schema_complete=complete)

    def _lower_condition(
        self: IrParser, source: Expr, conjuncts: list[Expr], bindings: tuple[_Binding, ...], *, schema_complete: bool
    ) -> ir.ScalarExpr:
        """The AND of `conjuncts`, the top-level conjuncts of `source`."""
        assert conjuncts, "a condition has at least one conjunct"
        lowered = _and(
            tuple(self._lower_conjunct(conjunct, bindings, schema_complete=schema_complete) for conjunct in conjuncts),
            self._origin(source, _source_line(source)),
        )
        assert lowered is not None
        return lowered

    def _lower_conjunct(self: IrParser, conjunct: Expr, bindings: tuple[_Binding, ...], *, schema_complete: bool) -> ir.ScalarExpr:
        return self._lower_expression(conjunct, bindings, schema_complete=schema_complete, line=_source_line(conjunct))

    def _filtering_join(
        self: IrParser, left: _Lowered, right: ir.RelationExpr, kind: ir.JoinKind, predicate: ir.ScalarExpr | None, origin: Origin
    ) -> _Lowered:
        """A semi or anti join: it keeps or drops left rows, and outputs only theirs."""
        output_columns = _pass_output_columns(left.relation.output_columns, origin)
        remapped = {source: output for source, output in zip(left.relation.output_columns, output_columns)}
        relation = ir.Join(
            origin=origin, output_columns=output_columns, is_schema_complete=left.relation.is_schema_complete,
            kind=kind, left=left.relation, right=right, predicate=predicate,
        )
        return _Lowered(relation, tuple(replace(binding, column=remapped[binding.column]) for binding in left.bindings))


def _is_positional(join: exp.Join) -> bool:
    return (join.args.get("method") or "").lower() == "positional"


def _join_kind(join: exp.Join, dialect: str) -> ir.JoinKind | None:
    """SEMI, ANTI and CROSS whatever the side; otherwise the side, else INNER
    (`STRAIGHT_JOIN`, and ASOF, which keeps a subset of the inner join's rows).
    None for a join whose semantics are not modelled: it lowers opaque."""
    if _is_positional(join):
        return "full"
    kind, side = (join.args.get("kind") or "").lower(), (join.args.get("side") or "").lower()
    if dialect == "clickhouse" and (side or kind not in {"", "inner", "cross"}):
        # TODO: check ClickHouse semantics. Outer joins pad with the column
        # type's default, not NULL, unless join_use_nulls is set; SEMI and ANTI
        # joins keep the right columns; ANY and ASOF pick one match.
        return None
    match kind, side:
        case ("semi" | "anti" | "cross") as kind, _:
            return kind
        case "" | "inner" | "outer" | "straight_join", ("left" | "right" | "full") as side:
            return side
        case "outer", "":
            return "full"
        case "" | "inner" | "straight_join", "":
            return "inner"
        case _:
            # TODO: check the semantics of each dialect's other join kinds
            # (ClickHouse ARRAY JOIN, ANY, ...) before modelling one.
            return None


def _join_label(join: exp.Join, dialect: str) -> str:
    keywords = " ".join(part for part in (join.side, join.kind, "JOIN") if part)
    source = join.this
    if _nested_join(source) is not None:
        return f"{keywords} ({', '.join(part.alias_or_name for part in _flattened([source]))})"
    if isinstance(source, exp.Subquery):
        return f"{keywords} subquery {source.alias}".rstrip()
    return f"{keywords} {source.sql(dialect=dialect)}"
