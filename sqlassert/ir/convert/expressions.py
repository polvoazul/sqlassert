"""Scalar expressions: columns resolved through bindings, functions and
operators, comparisons, CASE, and the warnings an expression earns."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import replace
from functools import cache
from typing import TYPE_CHECKING, assert_never

from sqlglot import Expr, exp

from sqlassert import diagnostics as diag
from sqlassert import ir
from sqlassert.diagnostics import Diagnostic, quoted
from sqlassert.properties import ExhaustiveCase, NonNullElements
from sqlassert.provenance import AttachmentSite, Origin
from sqlassert.sql_parse import exhaustive_span, literal_value, marker_position, written_sql
from sqlassert.ir.convert.builtins import dialect_builtins, never_total
from sqlassert.ir.convert.shared import (
    _Binding, _source_line, _conjuncts, _TEXT_TYPES, _USING_QUALIFIER, _SCALAR_QUALIFIER, _schema_path, _Carried, _renamed, _row_number_window,
    _NOT_A_FUNCTION_OF_ITS_COLUMNS, _select_label, _placed,
)

if TYPE_CHECKING:
    from sqlassert.ir.convert.parser import IrParser


class _Expressions:
    def _reads_renamed(self: IrParser, column: exp.Column, bindings: Iterable[_Binding], qualifier: str, schema: str, origin: Origin) -> bool:
        """Whether `column` may name a column the engine renamed, one of a
        derived table that repeats a name (`_renamed`): it then binds nothing,
        and warns, since which column it is depends on the engine. A name the
        derived table repeats binds its first column, best effort (ADR 0008),
        and warns too."""
        if column.meta.get("star"):
            return False  # A star's expansion carries each column itself.
        bindings = tuple(bindings)
        name = column.name.lower()
        at = origin if origin.line is not None else replace(origin, line=_source_line(column))
        found = _renamed(bindings, qualifier, schema, name)
        if found is None:
            first = next((
                binding for binding in bindings
                if binding.name == name and name in binding.repeated and not binding.shadowed
                and (not qualifier or (binding.qualifier == qualifier and (not schema or binding.schema == schema)))
            ), None)
            if first is not None:
                self._warnings.append(Diagnostic(
                    diag.AMBIGUOUS_DUPLICATE_COLUMN,
                    f"column {quoted(column.name)} is ambiguous: {first.qualifier} outputs the name {quoted(column.name)} more than once, "
                    "and sqlassert reads the first, as DuckDB does (another engine rejects the reference): "
                    "give the repeated columns distinct aliases",
                    at,
                ))
            return False
        table, repeated = found
        self._warnings.append(Diagnostic(
            diag.AMBIGUOUS_DUPLICATE_COLUMN,
            f"column {quoted(column.name)} may be one the engine renamed: {table} outputs the name {quoted(repeated)} more than once, "
            f"and DuckDB names the repeats {quoted(repeated + '_1')}, {quoted(repeated + '_2')}, ... (another engine rejects them or names them otherwise), "
            "so which column it reads depends on the engine: give the repeated columns distinct aliases",
            at,
        ))
        return True

    def _lower_expression(
        self: IrParser, expression: Expr, bindings: tuple[_Binding, ...], *, schema_complete: bool = False, line: int | None = None
    ) -> ir.ScalarExpr:
        """An unqualified column resolves by name across several sources only
        when every source's schema is complete: otherwise the one visible match
        might be shadowed by a column of a source whose columns are unknown.

        A Builtin becomes a Call; any other function or operator an
        OpaquePureFunction of its lowered arguments, unless its value is not a
        function of them (`_NOT_A_FUNCTION_OF_ITS_COLUMNS`)."""
        origin = self._origin(expression, line)
        if (grouped := self._grouped_values.get(id(expression))) is not None:
            return grouped

        def lower(node: Expr) -> ir.ScalarExpr:
            return self._lower_expression(node, bindings, schema_complete=schema_complete)

        if isinstance(expression, exp.Case | exp.If) and id(expression) not in self._mixed_checked:
            self._mixed_checked.add(id(expression))
            self._mixed_results(expression, lower)
        if isinstance(expression, exp.Subquery) and id(expression) in self._scalar_values:
            qualifier = self._scalar_values[id(expression)]
            value = next((binding.column for binding in bindings if binding.qualifier == qualifier), None)
            if value is not None:
                return ir.ColumnRef(origin=origin, column=value)
        if id(expression) in self._set_returning_values:
            qualifier = self._set_returning_values[id(expression)]
            value = next((binding.column for binding in bindings if binding.qualifier == qualifier), None)
            if value is not None:
                return ir.ColumnRef(origin=origin, column=value)
        if isinstance(expression, exp.Column) and id(expression) in self._scoped_columns:
            column = self._scoped_columns[id(expression)]
            if any(binding.column is column for binding in bindings):
                return ir.ColumnRef(origin=origin, column=column)
        if isinstance(expression, exp.Column) and isinstance(carried := expression.meta.get("star"), _Carried):
            if any(binding.column is carried.column for binding in bindings):
                return ir.ColumnRef(origin=origin, column=carried.column)
        if isinstance(expression, exp.Column):
            if expression.table:
                schema = _schema_path(expression)
                matches = [
                    binding for binding in bindings
                    if binding.qualifier == expression.table.lower() and binding.name == expression.name.lower() and (not schema or binding.schema == schema)
                ]
                if self._reads_renamed(expression, bindings, expression.table.lower(), schema, origin):
                    matches = []
            elif schema_complete or len({
                binding.qualifier for binding in bindings if not binding.qualifier.startswith((_SCALAR_QUALIFIER, _USING_QUALIFIER))
            }) == 1:
                matches = [binding for binding in bindings if binding.name == expression.name.lower() and not binding.shadowed]
                if self._reads_renamed(expression, bindings, "", "", origin):
                    matches = []
            else:
                matches = []
                sources = ", ".join(dict.fromkeys(binding.qualifier for binding in bindings))
                self._warnings.append(Diagnostic(
                    diag.AMBIGUOUS_COLUMN,
                    f"column {quoted(expression.name)} is unqualified and more than one source may own it ({sources}), "
                    "since some have no declared columns: qualify it, declare those tables with CREATE TABLE, "
                    "or analyze with a database connection (analyze_database)",
                    origin if origin.line is not None else replace(origin, line=_source_line(expression)),
                ))
            if len(matches) == 1:
                return ir.ColumnRef(origin=origin, column=matches[0].column)
            return ir.OpaqueExpression(origin=origin, description=expression.sql(dialect=self.dialect))
        if isinstance(expression, _COMPARISONS):
            self._check_zoned_text(expression, lower, self._origin(expression, line or _source_line(expression)))
        description = expression.sql(dialect=self.dialect)
        quantified = isinstance(expression, exp.Binary) and any(
            isinstance(operand, (exp.Any, exp.All)) for operand in (expression.this, expression.expression)
        )  # `n > ANY (...)` is FALSE over no rows, even for a NULL `n`.
        match expression:
            case exp.Paren():
                return self._lower_expression(expression.this, bindings, schema_complete=schema_complete, line=line)
            case exp.Collate():
                return ir.OpaqueExpression(origin=origin, description=description)  # `parse` warns.
            case exp.Null():
                return ir.NullLiteral(origin=origin)
            case exp.Count():
                return ir.Count(origin=origin, description=description)
            case exp.Coalesce():
                return ir.Coalesce(origin=origin, arguments=tuple(lower(argument) for argument in (expression.this, *expression.expressions)))
            case exp.Case() if expression.this is not None:
                return self._lower_case(expression, bindings, schema_complete=schema_complete)
            case exp.And():
                return self._lower_condition(expression, _conjuncts(expression), bindings, schema_complete=schema_complete)
            case exp.Or():
                return ir.Or(origin=origin, parts=tuple(
                    self._lower_condition(branch, _conjuncts(branch), bindings, schema_complete=schema_complete)
                    for branch in _disjuncts(expression)
                ))
            case exp.EQ() if not quantified:
                return ir.Equality(
                    origin=origin, left=lower(expression.this), right=lower(expression.expression),
                    total=self._checked_comparison(expression, lower),
                )
            case exp.NullSafeEQ() if not quantified:
                return ir.NullSafeEquality(
                    origin=origin, left=lower(expression.this), right=lower(expression.expression),
                    rejects=self._checked_comparison(expression, lower),
                )
            case exp.NullSafeNEQ() if not quantified:
                return ir.Call(origin=origin, function=_IS_DISTINCT_FROM, arguments=(lower(expression.this), lower(expression.expression)), description=description)
            case exp.EQ() | exp.NEQ() | exp.GT() | exp.GTE() | exp.LT() | exp.LTE() if isinstance(expression.expression, exp.Any) and not isinstance(expression.this, (exp.Any, exp.All)):
                function = _any_comparison(type(expression))
                arguments = (lower(expression.this), lower(expression.expression))
                return ir.Call(origin=origin, function=function, arguments=arguments, description=description)
            case exp.Exists():
                subquery = ir.OpaqueExpression(origin=origin, description=description)
                return ir.Call(origin=origin, function=_EXISTS, arguments=(subquery,), description=description)
            case exp.Is(expression=exp.Null()):
                return ir.IsNull(origin=origin, operand=lower(expression.this))
            case exp.Is(expression=exp.Boolean() as truth):
                function = _IS_TRUE if truth.this else _IS_FALSE
                return ir.Call(origin=origin, function=function, arguments=(lower(expression.this),), description=description)
            case exp.Not(this=exp.Is(expression=exp.Null()) as test):
                return ir.IsNotNull(origin=origin, operand=lower(test.this))
            case exp.In() if expression.expressions and not any(expression.args.get(key) for key in ("query", "unnest", "field")):
                return ir.InList(origin=origin, operand=lower(expression.this), values=tuple(lower(value) for value in expression.expressions))
            case _:
                pass
        value = literal_value(expression) or _cast_integer_literal(expression)
        if value == ir.LiteralValue(type="string", text="") and self.semantics.empty_string_is_null:
            return ir.NullLiteral(origin=origin)
        if value is not None or isinstance(expression, exp.Literal):
            return self._constant(origin, value)
        builtin = dialect_builtins(self.semantics).get(type(expression))
        if builtin is not None and not quantified:
            function, keys = builtin
            if type(expression) is exp.Cast and self._is_json(expression.this, lower):
                # `CAST(JSON 'null' AS BIGINT)` is NULL.
                function = never_total(function)
            values = [value for key in keys for value in _as_list(expression.args[key])]
            # `trim(x, chars)` and `floor(x, 2)` read more than their Builtin's arguments.
            extra = type(expression) in _ONE_ARGUMENT_BUILTINS and any(
                value for key, value in expression.args.items() if key not in keys
            )
            if function.accepts(len(values)) and not extra:
                arguments = tuple(lower(value) for value in values)
                if (
                    type(expression) is exp.Like and self.semantics.text_is_binary
                    and isinstance(arguments[1], ir.Constant)
                    and (pattern := arguments[1].value) is not None and pattern.type == "string"
                    and not any(character in pattern.text for character in "%_\\")
                    and expression.find_ancestor(exp.Escape) is None
                    and (kind := self._declared_type(arguments[0], through_sets=False)) is not None
                    and kind.this in _TEXT_TYPES
                ):
                    return ir.Equality(origin=origin, left=arguments[0], right=arguments[1], total=True)
                total = function.properties((ir.Argument(),) * len(arguments), None).total is not None
                composites = [
                    (value, argument) for value, argument in zip(values, arguments)
                    if function.name in _ORDER_COMPARISONS and total and self._is_composite(value, lower)
                ]
                if composites:
                    function, arguments = self._composite_comparison(expression, function, arguments, composites, self._origin(expression, line or _source_line(expression)))
                call = ir.Call(origin=origin, function=function, arguments=arguments, description=description)
                if type(expression) is exp.Cast:
                    return replace(call, typing=self._cast_typing(expression))
                return self._typed_call(expression, replace(call, typing=self._fixed_typing(expression), typed_by=self._argument_typing(expression, values)))
        if isinstance(expression, _NOT_A_FUNCTION_OF_ITS_COLUMNS):
            # A function SQLGlot does not know has the type the dialect gives it, if any.
            opaque = ir.OpaqueExpression(origin=origin, description=description, typing=self._fixed_typing(expression) if isinstance(expression, exp.Anonymous) else None)
            if isinstance(expression, exp.Anonymous):
                self._typed_call(expression, opaque)
            if isinstance(expression, exp.Window):
                if _row_number_window(expression) is not None:
                    # An integer type in every engine, whichever (docs/dialects.md).
                    opaque = replace(opaque, typing=self._declared_typing(exp.DataType.build("BIGINT", dialect=self.dialect)))
                self._unsupported.append((opaque, "a window function (other than a row_number() select item or QUALIFY row_number() ... = 1)"))
            return opaque
        if isinstance(expression, exp.Case) or isinstance(expression, exp.If):
            # A searched CASE (a simple one is a SimpleCase) or IF: conditions and results, flat.
            parts = _selection_parts(expression)
            return ir.OpaquePureFunction(
                origin=origin, arguments=tuple(lower(part) for part, _ in parts), description=description,
                results=tuple(index for index, (_, is_result) in enumerate(parts) if is_result),
            )
        children = list(expression.iter_expressions())
        opaque_call = ir.OpaquePureFunction(origin=origin, arguments=tuple(lower(child) for child in children), description=description)
        if isinstance(expression, exp.Cast):
            return replace(opaque_call, typing=self._cast_typing(expression))  # TRY_CAST.
        return self._typed_call(expression, replace(opaque_call, typing=self._fixed_typing(expression), typed_by=self._argument_typing(expression, children)))

    def _typed_call[T: ir.Call | ir.OpaquePureFunction | ir.OpaqueExpression](self: IrParser, expression: Expr, call: T) -> T:
        """`call`, warning `unknown-function` once when it is a function call
        whose result type sqlassert does not know for the dialect: neither one
        the dialect fixes (`_result_type`) nor one that follows an argument's
        (`_argument_typing`). Its value then has no known type, so an equality
        over it binds nothing; the warning names the gap where it is written,
        not as an unknown type further down. Operators, CASE, NULLIF and
        arithmetic are typed by their operands (`rules/value_typing.py`) and
        are not function calls here."""
        untyped = call.typing is None and getattr(call, "typed_by", None) is None
        if not untyped or not isinstance(expression, exp.Func) or isinstance(expression, _OPERAND_TYPED) or id(expression) in self._untyped_calls:
            return call
        self._untyped_calls.add(id(expression))
        name = expression.name if isinstance(expression, exp.Anonymous) else expression.sql_name()
        self._warnings.append(Diagnostic(
            diag.UNKNOWN_FUNCTION,
            f"{name.lower()}() has no result type sqlassert knows in {self.dialect}, so its value has no known type and "
            "an equality on it proves nothing; CAST it to the type it returns",
            _placed(call.origin, expression),
        ))
        return call

    def _checked_comparison(self: IrParser, comparison: exp.Binary, lower: Callable[[Expr], ir.ScalarExpr]) -> bool:
        """Whether `comparison` compares its operands' values as they are:
        where a failed implicit cast raises, and neither is a composite, which
        may hold a NULL element."""
        return self.semantics.casts_raise and not any(
            self._is_composite(operand, lower) for operand in (comparison.this, comparison.expression)
        )

    def _check_zoned_text(self: IrParser, comparison: Expr, lower: Callable[[Expr], ir.ScalarExpr], origin: Origin) -> None:
        """Warn of a comparison with a CAST of a zoned timestamp, where it keeps
        its zone: equal instants cast to different text (or dates, or local
        times), so the comparison depends on the zone each value was given."""
        if self.semantics.zoned_timestamp_is_instant or id(comparison) in self._zone_checked:
            return
        self._zone_checked.add(id(comparison))
        operands = [comparison.this, *_as_list(comparison.args.get("expression") or []), *comparison.expressions]
        operands += [comparison.args[key] for key in ("low", "high") if comparison.args.get(key) is not None]
        for operand in operands:
            while isinstance(operand, exp.Paren):
                operand = operand.this
            if not isinstance(operand, exp.Cast) or operand.to.this in _ZONED_TYPES or not isinstance(operand.this, exp.Column):
                continue
            kind = self._declared_type(lower(operand.this))
            if kind is None or kind.this not in _ZONED_TYPES:
                continue
            cast = operand.sql(dialect=self.dialect)
            self._warnings.append(Diagnostic(
                diag.ZONED_TIMESTAMP_CAST,
                f"{cast} is compared, but a {kind.sql(dialect=self.dialect)} keeps the zone it was given in {self.dialect}, "
                "so equal instants cast to different values and the comparison depends on each value's zone: "
                "compare the timestamps themselves, or convert to one zone first (AT TIME ZONE 'UTC')",
                origin,
            ))

    def _composite_comparison(
        self: IrParser, comparison: Expr, function: ir.Builtin, arguments: tuple[ir.ScalarExpr, ...],
        composites: list[tuple[Expr, ir.ScalarExpr]], origin: Origin,
    ) -> tuple[ir.Builtin, tuple[ir.ScalarExpr, ...]]:
        """A comparison of composites (ARRAYs, ROWs, MAPs), non-null only when
        no element is NULL either: `ARRAY[1, NULL] <> ARRAY[1, NULL]` is NULL in
        Trino. So it also takes each composite operand's Elements, as a
        non-strict, total argument. A composite column or CAST, whose elements
        the SQL does not show, is noted for a warning."""
        count, extra = len(arguments), len(composites)

        def properties(summaries: tuple[ir.Argument, ...], result: ir.ValueTyping | None) -> ir.CallProperties:
            compared = function.properties(summaries[:count], result)
            assert compared.total is not None
            return ir.CallProperties(
                strict=compared.strict + (False,) * extra, total=compared.total + (True,) * extra,
                respects=compared.respects + (False,) * extra, reflects=compared.reflects + (False,) * extra, reason=compared.reason,
            )

        widened = ir.Builtin(function.name, count + extra, properties)
        elements = tuple(ir.Elements(origin=argument.origin, operand=argument) for _, argument in composites)
        for value, argument in composites:
            while isinstance(value, exp.Paren):
                value = value.this
            if isinstance(value, (exp.Column, exp.Cast)) and id(value) not in self._composite_comparisons:
                self._composite_comparisons[id(value)] = (origin, comparison.sql(dialect=self.dialect), value.sql(dialect=self.dialect), argument)
        return widened, arguments + elements

    def _composite_warnings(self: IrParser) -> list[Diagnostic]:
        """A warning for each composite operand whose elements no NOT NULL
        ELEMENTS declaration covers, on it or on a column it passes on from."""
        declared = {column for item in self._declarations if isinstance(item, NonNullElements) for column in item.columns}
        warnings = []
        for origin, comparison, operand, argument in self._composite_comparisons.values():
            expression, covered = argument, False
            while isinstance(expression, ir.ColumnRef) and not covered:
                covered = expression.column in declared
                expression = expression.column.scalar_expr
            if not covered:
                warnings.append(Diagnostic(
                    diag.COMPOSITE_COMPARISON,
                    f"{comparison} compares {operand}, which may hold a NULL element, and a comparison of composites with "
                    "a NULL element may be NULL (it is in Trino), so it is not taken to be non-null: if its elements are "
                    "never NULL, say so with /**DECLARE NOT NULL ELEMENTS(...)**/ on a Select Expression that outputs it",
                    origin,
                ))
        return warnings

    def _is_composite(self: IrParser, node: Expr, lower: Callable[[Expr], ir.ScalarExpr]) -> bool:
        """Whether the operand may be composite, including unknown column types."""
        match node:
            case exp.Paren() | exp.Nullif():
                return self._is_composite(node.this, lower)
            case exp.Cast():
                return node.to.this in _COMPOSITE_TYPES
            case exp.Column():
                kind = self._declared_type(lower(node))
                return self.dialect in {"trino", "postgres"} if kind is None else kind.this in _COMPOSITE_TYPES
            case exp.Array() | exp.Struct() | exp.Map() | exp.VarMap():
                return True
            case exp.Coalesce():
                return any(self._is_composite(each, lower) for each in (node.this, *node.expressions))
            case exp.Case():
                arms = [arm.args["true"] for arm in node.args.get("ifs") or ()]
                default = node.args.get("default")
                return any(self._is_composite(each, lower) for each in (*arms, *([default] if default is not None else [])))
            case exp.If():
                false = node.args.get("false")
                return any(self._is_composite(each, lower) for each in (node.args["true"], *([false] if false is not None else [])))
            case _:
                return False

    def _is_json(self: IrParser, node: Expr, lower: Callable[[Expr], ir.ScalarExpr]) -> bool:
        """Whether the operand may be JSON or VARIANT, whose null can cast to SQL NULL."""
        match node:
            case exp.Paren() | exp.Nullif():
                return self._is_json(node.this, lower)
            case exp.Cast():
                return node.to.this in _JSON_TYPES
            case exp.Column():
                kind = self._declared_type(lower(node))
                return kind is None or kind.this in _JSON_TYPES
            case exp.ParseJSON() | exp.JSONExtract() | exp.JSONBExtract() | exp.JSONObject() | exp.JSONArray() | exp.JSONObjectAgg() | exp.JSONArrayAgg():
                return True
            case exp.Coalesce():
                return any(self._is_json(each, lower) for each in (node.this, *node.expressions))
            case exp.Case():
                arms = [arm.args["true"] for arm in node.args.get("ifs") or ()]
                default = node.args.get("default")
                return any(self._is_json(each, lower) for each in (*arms, *([default] if default is not None else [])))
            case exp.If():
                false = node.args.get("false")
                return any(self._is_json(each, lower) for each in (node.args["true"], *([false] if false is not None else [])))
            case _:
                return False

    def _mixed_results(self: IrParser, expression: exp.Case | exp.If, lower: Callable[[Expr], ir.ScalarExpr]) -> None:
        """Read the results of a CASE or IF (the values it may return, no
        condition) for a Hazard: when they have different declared types the
        engine casts them to a common type (or rejects the query), and a cast
        may lose what told values apart (`'01'` and `'1'` both become 1, a
        large BIGINT a rounded DOUBLE). Integer types only widen, so they mix
        safely. A result whose type is not known is left out, never guessed.
        The type of the CASE itself is the type its results share
        (`rules/value_typing.py`)."""
        kinds: dict[str, str] = {}
        for result in _result_expressions(expression):
            while isinstance(result, exp.Paren):
                result = result.this
            kind: exp.DataType | None = None
            match result:
                case None | exp.Null():
                    continue  # Takes the type of the other results.
                case exp.Column():
                    kind = self._declared_type(lower(result))
                case exp.Cast():
                    kind = result.to
                case exp.Literal(is_string=True):
                    kinds.setdefault("text", "a text literal")
                case _:
                    pass
            if kind is None:
                continue
            family = "integer" if kind.this in exp.DataType.INTEGER_TYPES else "text" if kind.this in exp.DataType.TEXT_TYPES else kind.this.name
            kinds.setdefault(family, kind.sql(dialect=self.dialect))
        select = expression.find_ancestor(exp.Select)
        if len(kinds) < 2 or select is None or (position := marker_position(select)) is None:
            return
        offset, line = position
        self._mixed_cases.append((
            AttachmentSite(_select_label(select), line, offset, True),
            f"{written_sql(expression, self.dialect)} mixes {' and '.join(kinds.values())}",
        ))

    def _lower_case(self: IrParser, case: exp.Case, bindings: tuple[_Binding, ...], *, schema_complete: bool) -> ir.SimpleCase:
        """A simple CASE, and the assertion its marker states, once per CASE."""

        def lower(expression: Expr) -> ir.ScalarExpr:
            return self._lower_expression(expression, bindings, schema_complete=schema_complete)

        arms = case.args.get("ifs") or ()
        default = case.args.get("default")
        origin = self._placed(case)
        lowered = ir.SimpleCase(
            origin=origin,
            operand=lower(case.this),
            whens=tuple(lower(arm.this) for arm in arms),
            thens=tuple(lower(arm.args["true"]) for arm in arms),
            # A missing ELSE shares the CASE's origin, which marks it missing.
            default=lower(default) if default is not None else ir.NullLiteral(origin=origin),
        )
        if id(case) not in self._sited_cases:
            self._sited_cases.add(id(case))
            self._add_attachment_site(case, f"CASE {case.this.sql(dialect=self.dialect)}", lowered)
        span = exhaustive_span(case)
        if span is not None and id(case) not in self._handled_cases:
            self._handled_cases.add(id(case))
            origin = Origin.marked(case.sql(dialect=self.dialect), span)
            self._assertions.append(ir.Assertion(origin=origin, property=ExhaustiveCase(case=lowered)))
        return lowered


def _as_list(value: Expr | list[Expr]) -> list[Expr]:
    return value if isinstance(value, list) else [value]


def _disjuncts(predicate: Expr) -> list[Expr]:
    """The operands of a predicate's top-level ORs, parentheses removed."""
    while isinstance(predicate, exp.Paren):
        predicate = predicate.this
    if isinstance(predicate, exp.Or):
        return _disjuncts(predicate.this) + _disjuncts(predicate.expression)
    return [predicate]


def _selection_parts(expression: exp.Case | exp.If) -> list[tuple[Expr, bool]]:
    """The expressions a searched CASE or an IF reads, in order, each with
    whether it is a value the expression may return (not a condition)."""
    match expression:
        case exp.Case():
            parts: list[tuple[Expr, bool]] = []
            for arm in expression.args.get("ifs") or ():
                parts.extend([(arm.this, False), (arm.args["true"], True)])
            default = expression.args.get("default")
            return [*parts, *([(default, True)] if default is not None else [])]
        case exp.If():
            false = expression.args.get("false")
            return [(expression.this, False), (expression.args["true"], True), *([(false, True)] if false is not None else [])]
        case _:
            assert_never(expression)


def _result_expressions(expression: exp.Case | exp.If | exp.Coalesce | exp.Nullif) -> list[Expr | None]:
    """The values `expression` may return (None: an absent ELSE, a NULL), not its conditions."""
    match expression:
        case exp.Case():
            return [*(arm.args["true"] for arm in expression.args.get("ifs") or ()), expression.args.get("default")]
        case exp.If():
            return [expression.args.get("true"), expression.args.get("false")]
        case exp.Coalesce():
            return [expression.this, *expression.expressions]
        case exp.Nullif():
            return [expression.this, expression.expression]
        case _:
            assert_never(expression)
# TIMESTAMPTZ is too, where it holds an instant only (`zoned_timestamp_is_instant`).

# Types whose values keep the zone they were given, where a TIMESTAMP WITH
# TIME ZONE is not an instant only: a CAST to another type reads that zone.
_ZONED_TYPES = {exp.DataType.Type.TIMESTAMPTZ, exp.DataType.Type.TIMETZ}

# Types whose `null` (JSON's, a VARIANT's) is a non-null value that a CAST turns into NULL.
_JSON_TYPES = {exp.DataType.Type.JSON, exp.DataType.Type.JSONB, exp.DataType.Type.VARIANT, exp.DataType.Type.OBJECT}

# Composite types: a comparison of their values may be NULL for a NULL element.
_COMPOSITE_TYPES = {exp.DataType.Type.ARRAY, exp.DataType.Type.LIST, exp.DataType.Type.STRUCT, exp.DataType.Type.MAP, exp.DataType.Type.NESTED}

# The Builtins that compare two values, which compare composites element by element.
# Never NULL, in every dialect: a NULL operand is a value they compare.
_IS_DISTINCT_FROM = ir.Builtin.constant("IS DISTINCT FROM", (False, False), (False, False))
# Never NULL: TRUE or FALSE, whatever its subquery returns.
_EXISTS = ir.Builtin.constant("EXISTS", (False,), (False,))
_ORDER_COMPARISONS = {"<>", ">", ">=", "<", "<=", "BETWEEN"}
# Never NULL: `NULL IS TRUE` is FALSE, so never TRUE where the operand is NULL.
_IS_TRUE = ir.Builtin.constant("IS TRUE", (False,), (False,), true_only_if_argument=True)
_IS_FALSE = ir.Builtin.constant("IS FALSE", (False,), (False,), rejecting=(True,))


@cache
def _any_comparison(node: type[Expr]) -> ir.Builtin:
    """`x op ANY (...)`, in every dialect: FALSE over no values, even for a
    NULL `x`, else NULL where `x` is, so never TRUE where `x` is NULL. Not
    `ALL`, which is TRUE over no values."""
    names: dict[type[Expr], str] = {exp.EQ: "=", exp.NEQ: "<>", exp.GT: ">", exp.GTE: ">=", exp.LT: "<", exp.LTE: "<="}
    name = names[node]
    return ir.Builtin.constant(f"{name} ANY", (False, False), None, rejecting=(True, False))

# Comparisons, whose operands a zoned timestamp's text may be.
_COMPARISONS = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.NullSafeEQ, exp.NullSafeNEQ, exp.In, exp.Like, exp.ILike, exp.Between)

# The largest value of each signed integer type, the same in every dialect.
_INTEGER_MAXIMA = {
    exp.DataType.Type.TINYINT: 2**7 - 1, exp.DataType.Type.SMALLINT: 2**15 - 1,
    exp.DataType.Type.INT: 2**31 - 1, exp.DataType.Type.BIGINT: 2**63 - 1,
}


def _cast_integer_literal(expression: Expr) -> ir.LiteralValue | None:
    """The value of `CAST('1' AS INTEGER)` or `CAST(1 AS BIGINT)`: a
    non-negative integer, written as a number or a string with no sign,
    leading zero or space, within a signed integer type's range. That is the
    same integer in every dialect; a decimal (`CAST('1.5' AS INTEGER)` rounds
    or truncates by dialect) or any other cast is not folded."""
    if type(expression) is not exp.Cast:  # TRY_CAST and the like are not modelled
        return None
    to = expression.args.get("to")
    maximum = _INTEGER_MAXIMA.get(to.this) if isinstance(to, exp.DataType) else None
    value = literal_value(expression.this)
    if maximum is None or value is None or value.type == "boolean" or not _PLAIN_INTEGER.fullmatch(value.text):
        return None
    return ir.LiteralValue(type="numeric", text=value.text) if int(value.text) <= maximum else None


_PLAIN_INTEGER = re.compile(r"0|[1-9][0-9]{0,18}")

# Nodes whose value is not a function of the columns an expression reads.
# Builtins modelled only when the call sets no argument but their own.
_ONE_ARGUMENT_BUILTINS = (exp.Lower, exp.Upper, exp.Length, exp.Trim, exp.Abs, exp.Floor, exp.Ceil)

# Functions whose type follows their operands' (`rules/value_typing.py`), or that
# are not calls of a named function: no `unknown-function` warning.
_OPERAND_TYPED = (exp.Case, exp.If, exp.Nullif, exp.Coalesce, exp.Binary, exp.Unary, exp.Predicate, exp.Cast, exp.AggFunc, exp.Window)
