"""Schema statements: CREATE TABLE and VIEW, unique indexes and ALTER TABLE, and
the Knowledge a declared table's columns and constraints state (keys, NOT
NULL, CHECK domains, REFERENCES)."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Literal

from sqlglot import Expr, exp

from sqlassert import diagnostics as diag
from sqlassert import ir
from sqlassert.dialects import DialectSemantics
from sqlassert.diagnostics import Diagnostic, quoted_all
from sqlassert.properties import EnumeratedDomain, NonNullColumn, Property, ReferentialCoverage, UniqueSet
from sqlassert.provenance import ORIGIN_META, Origin, SQL
from sqlassert.sql_parse import literal_value
from sqlassert.ir.convert.shared import _Symbol, _Binding, _ConstraintReference, _source_line, _missing, _qualified_name, _unwrap_query

if TYPE_CHECKING:
    from sqlassert.ir.convert.parser import IrParser


class _Schema:
    def _declare(self: IrParser, statement: exp.Create) -> None:
        kind = (statement.kind or "").upper()
        if kind not in _SUPPORTED_CREATE_KINDS:
            self._diagnostics.append(
                Diagnostic(
                    diag.UNSUPPORTED_CREATE_STATEMENT,
                    f"create statement kind {kind or '<unknown>'} is not supported; only TABLE, VIEW, INDEX, and SCHEMA are analyzed: {statement.sql(dialect=self.dialect)}",
                )
            )
            return

        table = _created_table(statement)
        if table is None:
            return
        name = _qualified_name(table)
        key = name.lower()
        origin = Origin(SQL, statement.sql(dialect=self.dialect))
        if key in self._global_symbols:
            self._diagnostics.append(Diagnostic(diag.DUPLICATE_DECLARATION, f"relation {name} is declared more than once", origin))
            return

        role = ir.RelationRole.TABLE if kind == "TABLE" else ir.RelationRole.VIEW
        body = statement.args.get("expression")
        # The body keeps its parentheses: a LIMIT written after them is part of it.
        query = body if _unwrap_query(body) is not None else None
        aliases = tuple(column.name for column in statement.this.expressions) if role is ir.RelationRole.VIEW and isinstance(statement.this, exp.Schema) else ()
        symbol = _Symbol(name=name, role=role, origin=origin, body=query, statement=statement, column_aliases=aliases)
        self._global_symbols[key] = symbol
        self._symbols.append(symbol)

    def _declare_index(self: IrParser, statement: exp.Create) -> None:
        """A unique index over plain columns is a Unique Set, like UNIQUE; one
        with an expression key part may be (`_expression_key`); a partial one,
        or any other index, states nothing about the data."""
        index = statement.this
        table = index.args.get("table") if isinstance(index, exp.Index) else None
        if not isinstance(table, exp.Table):
            self._unsupported_create(statement, "an index without a table")
            return
        symbol = self._created_before(table, statement)
        if symbol is None or not statement.args.get("unique"):
            return
        params = index.args.get("params")
        columns = params.args.get("columns") or () if isinstance(params, exp.IndexParameters) else ()
        plain = [
            column.this for column in columns
            if isinstance(column, exp.Ordered) and isinstance(column.this, exp.Column) and not column.this.table
        ]
        if not columns or params.args.get("where") is not None:
            # Uniqueness of only some rows is not a Unique Set.
            self._unsupported_create(statement, "a partial unique index")
            return
        if len(plain) != len(columns):
            parts = [column.this if isinstance(column, exp.Ordered) else column for column in columns]
            symbol.expression_keys.append(([part.unnest() for part in parts], statement))
            return
        schema = exp.Schema(expressions=[exp.to_identifier(column.name) for column in plain])
        symbol.constraints.append(exp.UniqueColumnConstraint(this=schema))

    def _alter(self: IrParser, statement: exp.Alter) -> None:
        """ALTER TABLE adding PRIMARY KEY, UNIQUE, FOREIGN KEY or CHECK
        constraints, or setting columns NOT NULL. Any other action could invalidate what is
        known of the table, so a statement with one states nothing."""
        actions = statement.args.get("actions") or ()
        added: list[Expr] = []
        not_null: list[str] = []
        for action in actions:
            match action:
                case exp.AddConstraint():
                    added.extend(_unwrap_constraints(action.expressions))
                case exp.AlterColumn() if action.args.get("allow_null") is False and {
                    key for key, value in action.args.items() if value is not None and value is not False
                } == {"this"}:
                    not_null.append(action.name)
                case _:
                    added.append(action)
        if not actions or not all(_is_added_constraint(constraint) for constraint in added):
            self._diagnostics.append(Diagnostic(
                diag.UNSUPPORTED_STATEMENT,
                f"only ALTER TABLE adding PRIMARY KEY, UNIQUE, FOREIGN KEY or CHECK constraints, or setting NOT NULL, "
                f"is analyzed: {statement.sql(dialect=self.dialect)}",
                self._origin(statement),
            ))
            return
        table = statement.this
        symbol = self._created_before(table, statement) if isinstance(table, exp.Table) else None
        if symbol is None:
            return
        symbol.constraints.extend(added)
        symbol.not_null.update(not_null)
        if statement.args.get("not_valid"):
            self._unvalidated.update(id(constraint) for constraint in added)

    def _created_before(self: IrParser, table: exp.Table, statement: Expr) -> _Symbol | None:
        """The table `statement` amends, which a CREATE TABLE earlier in the
        program must declare; otherwise the statement is diagnosed."""
        name = _qualified_name(table)
        symbol = self._global_symbols.get(name.lower())
        if symbol is None or symbol.role is not ir.RelationRole.TABLE or symbol.statement is None:
            self._diagnostics.append(Diagnostic(
                diag.CONSTRAINT_WITHOUT_TABLE,
                f"{name} is not a table created earlier in the program, so this statement's constraints are ignored: "
                f"{statement.sql(dialect=self.dialect)}",
                self._origin(statement),
            ))
            return None
        return symbol

    def _unsupported_create(self: IrParser, statement: exp.Create, what: str) -> None:
        self._diagnostics.append(Diagnostic(
            diag.UNSUPPORTED_CREATE_STATEMENT,
            f"{what} is not analyzed: {statement.sql(dialect=self.dialect)}",
            self._origin(statement),
        ))

    def _discover_constraint_references(self: IrParser) -> None:
        """`REFERENCES` constraints onto relations the program reaches; one onto
        a relation outside the program can never be used, so it is not linked."""
        for symbol in tuple(self._symbols):
            if symbol.role is not ir.RelationRole.TABLE or symbol.statement is None:
                continue
            for columns, table, target_columns, node in _references(symbol):
                target = self._global_symbols.get(_qualified_name(table).lower())
                if target is None or target.role is not ir.RelationRole.TABLE:
                    continue
                self._require_undeclared(target, target_columns or ())
                self._constraint_references.append(
                    _ConstraintReference(symbol, columns, target, target_columns, self._origin(node.find_ancestor(exp.ColumnDef) or node), node)
                )

    def _table_output_columns(self: IrParser, symbol: _Symbol) -> tuple[tuple[ir.OutputColumn, ...], bool]:
        definitions = list(symbol.statement.this.find_all(exp.ColumnDef)) if symbol.statement is not None else []
        names = [definition.name for definition in definitions]
        seen = {name.lower() for name in names}
        names.extend(column for column in sorted(symbol.required_columns, key=str.lower) if column.lower() not in seen)
        complete = symbol.statement is not None and {column.lower() for column in symbol.required_columns} <= seen
        columns = self._opaque_output_columns(names, symbol.origin)
        by_name = {definition.name: definition for definition in definitions}
        if symbol.statement is not None:
            self._absent.update(column for column in columns if column.name not in by_name)
        # A column declared with a COLLATE compares under a collation sqlassert
        # does not model (`parse` warns): it is left untyped, so its values are unknown.
        collated = {name for name, definition in by_name.items() if _collated(definition)}
        by_name = {name: definition for name, definition in by_name.items() if name not in collated}
        typed = tuple(
            replace(column, typing=self._typing_of_declaration(by_name[column.name])) if column.name in by_name else column
            for column in columns
        )
        for column in typed:
            kind = by_name[column.name].args.get("kind") if column.name in by_name else None
            if isinstance(kind, exp.DataType):
                self._declared_types[column] = kind
        return typed, complete

    def _link_constraint_references(self: IrParser) -> None:
        for reference in self._constraint_references:
            table = self._resolve_symbol(reference.table)
            target = self._resolve_symbol(reference.target)
            target_names = reference.target_columns
            if target_names is None:
                if reference.target.statement is None:
                    continue  # An undeclared table's primary key is unknown.
                target_names = self._primary_key(reference.target)
                if target_names is None:
                    self._diagnostics.append(Diagnostic(
                        diag.UNKNOWN_REFERENCED_COLUMN,
                        f"a foreign key of {table.name} references {target.name} without columns, "
                        f"and {target.name} declares no primary key",
                        reference.origin,
                    ))
                    continue
            columns = self._columns_named(table, reference.columns)
            if columns is None or len(reference.columns) != len(target_names):
                self._diagnostics.append(Diagnostic(
                    diag.INVALID_FOREIGN_KEY_CONSTRAINT,
                    f"a foreign key of {table.name} must pair columns of its own with equally many columns of "
                    f"{target.name}: ({quoted_all(reference.columns)}) references ({quoted_all(target_names)})",
                    reference.origin,
                ))
                continue
            referenced = self._columns_named(target, target_names)
            if referenced is None:
                self._diagnostics.append(Diagnostic(
                    diag.UNKNOWN_REFERENCED_COLUMN,
                    f"a foreign key of {table.name} references {target.name}({quoted_all(target_names)}), "
                    f"but {target.name} has no column {quoted_all(_missing(target, target_names))}",
                    reference.origin,
                ))
                continue
            trust = self._key_trust(reference.node, reference.table, reference.columns)
            if trust is not None:
                (self._knowledge if trust == "enforced" else self._declarations).append(
                    ReferentialCoverage(columns=columns, referenced_columns=referenced)
                )

    def _primary_key(self: IrParser, symbol: _Symbol) -> tuple[str, ...] | None:
        """A declared table's primary key, from its SQL or the catalog alike."""
        if symbol.role is not ir.RelationRole.TABLE or symbol.statement is None:
            return None
        return _declared_primary_key(symbol) or self.catalog_primary_keys.get(symbol.name.lower())

    def _table_knowledge(self: IrParser, relation: ir.NamedRelation, symbol: _Symbol) -> None:
        """A declared table's ENUM types, NOT NULL columns, keys and CHECK
        domains: Knowledge where the dialect enforces them, Property
        Declarations where they are trusted (`_key_trust`)."""
        statement = symbol.statement
        if statement is None:
            return
        columns = {column.name.lower(): column for column in relation.output_columns}
        non_null = {column.lower() for column in symbol.not_null}
        # Each key's columns, its constraint, and whether it is a primary key.
        keys: list[tuple[tuple[str, ...], Expr, bool]] = []
        checks: list[exp.CheckColumnConstraint] = []
        types: dict[str, exp.DataType] = {}
        for definition in statement.this.find_all(exp.ColumnDef):
            if isinstance(kind := definition.args.get("kind"), exp.DataType):
                types[definition.name.lower()] = kind
            domain = _enum_type_values(definition, self.semantics)
            if domain is not None and definition.name.lower() in columns:
                self._knowledge.append(EnumeratedDomain(column=columns[definition.name.lower()], values=domain))
            for constraint in definition.constraints:
                match constraint.args.get("kind"):
                    case exp.NotNullColumnConstraint() as not_null if not not_null.args.get("allow_null"):
                        non_null.add(definition.name.lower())
                    case exp.PrimaryKeyColumnConstraint() as key:
                        keys.append(((definition.name,), key, True))
                    case exp.UniqueColumnConstraint() as key:
                        keys.append(((definition.name,), key, False))
                    case exp.CheckColumnConstraint() as check:
                        checks.append(check)
                    case _:
                        pass  # Other column constraints state nothing about keys or NULL.
        for constraint in _table_constraints(symbol):
            if isinstance(constraint, exp.CheckColumnConstraint):
                checks.append(constraint)
                continue
            constrained = _table_level_unique_columns(constraint)
            if constrained is not None:
                keys.append((constrained, constraint, isinstance(constraint, exp.PrimaryKey)))
        self._knowledge.extend(NonNullColumn(column=columns[name]) for name in sorted(non_null) if name in columns)
        for column_names, constraint, primary in keys:
            members = tuple(columns[name.lower()] for name in column_names if name.lower() in columns)
            if len(members) != len(column_names):
                continue
            trust = self._key_trust(constraint, symbol, column_names)
            if trust is None:
                continue
            facts: list[Property] = [UniqueSet(columns=frozenset(members))]
            if primary and (trust == "declared" or self.semantics.primary_key_not_null):
                facts.extend(NonNullColumn(column=member) for member in members if member.name.lower() not in non_null)
            (self._knowledge if trust == "enforced" else self._declarations).extend(facts)
        for parts, index in symbol.expression_keys:
            members = self._expression_key(relation, parts, index)
            if members is None:
                continue
            names = tuple(member.name for member in members)
            trust = self._key_trust(exp.UniqueColumnConstraint(), symbol, names)
            if trust is not None:
                (self._knowledge if trust == "enforced" else self._declarations).append(UniqueSet(columns=frozenset(members)))
        for check in checks:
            self._check_knowledge(check, symbol, columns, types)

    def _check_knowledge(
        self: IrParser, check: exp.CheckColumnConstraint, symbol: _Symbol, columns: dict[str, ir.OutputColumn], types: dict[str, exp.DataType],
    ) -> None:
        """A CHECK constraint's Enumerated Domains (`_check_domains`), or a
        warning that its shape states none sqlassert reads."""
        domains = _check_domains(check.this, self.semantics, types)
        if domains is None or not all(name in columns for name, _ in domains):
            assert symbol.statement is not None
            self._warnings.append(Diagnostic(
                diag.IGNORED_CHECK_CONSTRAINT,
                f"CHECK ({check.this.sql(dialect=self.dialect)}) of {symbol.name} is ignored: only col IN (...) and col = v, "
                "with literal values, joined by AND, give a column's values",
                self._constraint_origin(check, symbol),
            ))
            return
        trust = self._key_trust(check, symbol, tuple(dict.fromkeys(name for name, _ in domains)))
        if trust is None:
            return
        facts = [EnumeratedDomain(column=columns[name], values=values) for name, values in domains]
        (self._knowledge if trust == "enforced" else self._declarations).extend(facts)

    def _expression_key(
        self: IrParser, relation: ir.NamedRelation, parts: list[Expr], index: exp.Create
    ) -> tuple[ir.OutputColumn, ...] | None:
        """The columns a unique index over `parts` makes a Unique Set, or None
        (diagnosed) when it makes none.

        Two rows equal and non-null on the columns the parts read would give
        equal index keys, which the index forbids, when every part is a pure
        function of its columns (equal inputs, equal keys: so only over columns
        whose equal values are identical; under a case-insensitive collation
        `'A' = 'a'` yet their bytes differ) and total in them (a NULL key part
        exempts the row: `nullif(email, '')` lets every '' through). No
        injectivity is needed: `lower(email)` unique makes `email` unique."""
        bindings = tuple(_Binding(relation.name.lower(), column.name.lower(), column) for column in relation.output_columns)
        found: dict[ir.OutputColumn, None] = {}
        for part in parts:
            lowered = self._lower_expression(part, bindings, schema_complete=relation.is_schema_complete)
            inputs = ir.determinants(lowered)
            text = part.sql(dialect=self.dialect)
            if inputs is None:
                problem = f"{text} is not a function of the table's columns"
            elif not ir.total(lowered):
                problem = f"{text} may be NULL where its columns are not, which exempts the row from the index"
            elif not all(column in relation.output_columns and column.typing is not None and column.typing.identity_comparison for column in inputs):
                problem = f"{text} reads a column whose equal values may differ (a float, or text under a collation)"
            else:
                found.update(dict.fromkeys(inputs))
                continue
            self._unsupported_create(index, f"a unique index whose key states no Unique Set ({problem})")
            return None
        return tuple(found)

    def _key_trust(self: IrParser, constraint: Expr, symbol: _Symbol, columns: tuple[str, ...]) -> Literal["enforced", "declared"] | None:
        """Whether a key or foreign key constraint holds: enforced by the
        database (Knowledge), trusted by its author (a Property Declaration:
        marked `RELY`, or any unenforced one under `trust_unenforced_keys`),
        or neither, which a warning reports. An unenforced one is never
        Knowledge, so never proves anything by itself (ADR 0005)."""
        assert symbol.statement is not None
        foreign = isinstance(constraint, exp.ForeignKey | exp.Reference)
        check = isinstance(constraint, exp.CheckColumnConstraint)
        reference = constraint.args.get("reference") if isinstance(constraint, exp.ForeignKey) else constraint
        options = {str(option).upper() for option in (reference.args.get("options") or ())} if isinstance(reference, Expr) else set()
        meaning = self.semantics
        reason = None
        if "NOT ENFORCED" in options:
            reason = "it is declared NOT ENFORCED"
        elif id(constraint) in self._unvalidated:
            reason = "ALTER TABLE ... NOT VALID added it, so rows already in the table were never checked"
        elif "DEFERRABLE" in options or "INITIALLY DEFERRED" in options:
            reason = "it is DEFERRABLE, so a transaction may see it violated"
        elif (meaning.check_constraints if check else meaning.foreign_keys if foreign else meaning.unique_keys) != "enforced":
            reason = f"{self.dialect} does not enforce it"
        elif isinstance(constraint, exp.Reference) and not meaning.inline_references:
            reason = f"{self.dialect} before 9.0 ignores a column-level REFERENCES"
        elif foreign and meaning.foreign_key_engines is not None and (engine := _engine(symbol)) not in meaning.foreign_key_engines:
            reason = (
                f"ENGINE={engine} does not enforce foreign keys" if engine is not None
                else "its table names no ENGINE, and the server's default_storage_engine may not enforce foreign keys"
            )
        if reason is None:
            return "enforced"
        if ("RELY" in options and meaning.rely) or self.trust_unenforced_keys:
            return "declared"
        kind = "check constraint" if check else "foreign key" if foreign else "primary key" if isinstance(constraint, exp.PrimaryKey | exp.PrimaryKeyColumnConstraint) else "unique constraint"
        fixes = ["mark it RELY"] if meaning.rely and not check else []
        if foreign and meaning.foreign_key_engines is not None and _engine(symbol) is None:
            fixes.append("write ENGINE=InnoDB")
        fixes.append("analyze with trust_unenforced_keys=True")
        self._warnings.append(Diagnostic(
            diag.UNENFORCED_CONSTRAINT,
            f"the {kind} ({quoted_all(columns)}) of {symbol.name} is not Knowledge, since {reason}: "
            f"if the data satisfies it, {' or '.join(fixes)}",
            self._constraint_origin(constraint, symbol),
        ))
        return None

    def _constraint_origin(self: IrParser, constraint: Expr, symbol: _Symbol) -> Origin:
        """Where a table's constraint is stated: the catalog for one a catalog
        declares (`ORIGIN_META`), else the SQL, at its line or its table's."""
        origin = constraint.meta.get(ORIGIN_META)
        if isinstance(origin, Origin):
            return origin
        assert symbol.statement is not None
        return self._origin(constraint, _source_line(constraint) or _source_line(symbol.statement))


def _table_level_unique_columns(constraint: Expr) -> tuple[str, ...] | None:
    if isinstance(constraint, exp.PrimaryKey):
        return tuple(identifier.name for identifier in constraint.expressions)
    if isinstance(constraint, exp.UniqueColumnConstraint) and isinstance(constraint.this, exp.Schema):
        return tuple(identifier.name for identifier in constraint.this.expressions)
    return None


def _table_constraints(symbol: _Symbol) -> list[Expr]:
    """A declared table's table-level constraints, named or not: its CREATE
    TABLE's, then those added later."""
    assert symbol.statement is not None
    schema = symbol.statement.this
    own = _unwrap_constraints(schema.expressions) if isinstance(schema, exp.Schema) else []
    return own + symbol.constraints


def _unwrap_constraints(constraints: Iterable[Expr]) -> list[Expr]:
    """`CONSTRAINT name ...` is the constraints it names."""
    return [
        inner for constraint in constraints
        for inner in (constraint.expressions if isinstance(constraint, exp.Constraint) else (constraint,))
    ]


def _is_added_constraint(constraint: Expr) -> bool:
    return (
        isinstance(constraint, exp.PrimaryKey | exp.ForeignKey | exp.CheckColumnConstraint)
        or _table_level_unique_columns(constraint) is not None
    )


def _references(symbol: _Symbol) -> list[tuple[tuple[str, ...], exp.Table, tuple[str, ...] | None, Expr]]:
    """Every `REFERENCES` constraint of a table, column-level and table-level,
    as `(columns, referenced table, referenced columns, node)`. Referenced
    columns are None when omitted, meaning the referenced primary key."""
    found = []
    assert symbol.statement is not None
    for definition in symbol.statement.this.find_all(exp.ColumnDef):
        for constraint in definition.constraints:
            reference = constraint.args.get("kind")
            if isinstance(reference, exp.Reference):
                found.append(((definition.name,), *_reference_target(reference), reference))
    for foreign_key in _table_constraints(symbol):
        if not isinstance(foreign_key, exp.ForeignKey):
            continue
        reference = foreign_key.args.get("reference")
        if isinstance(reference, exp.Reference):
            columns = tuple(identifier.name for identifier in foreign_key.expressions)
            found.append((columns, *_reference_target(reference), foreign_key))
    return found


def _reference_target(reference: exp.Reference) -> tuple[exp.Table, tuple[str, ...] | None]:
    target = reference.this
    if isinstance(target, exp.Schema):
        return target.this, tuple(identifier.name for identifier in target.expressions)
    return target, None


def _declared_primary_key(symbol: _Symbol) -> tuple[str, ...] | None:
    assert symbol.statement is not None
    for definition in symbol.statement.this.find_all(exp.ColumnDef):
        if any(isinstance(constraint.args.get("kind"), exp.PrimaryKeyColumnConstraint) for constraint in definition.constraints):
            return (definition.name,)
    for constraint in _table_constraints(symbol):
        if isinstance(constraint, exp.PrimaryKey):
            return tuple(identifier.name for identifier in constraint.expressions)
    return None


_SUPPORTED_CREATE_KINDS = {"TABLE", "VIEW"}


def _collated(definition: exp.ColumnDef) -> bool:
    """Whether a column is declared with a `COLLATE`."""
    return any(isinstance(constraint.args.get("kind"), exp.CollateColumnConstraint) for constraint in definition.constraints)


def _created_table(statement: exp.Create) -> exp.Table | None:
    target = statement.this
    if isinstance(target, exp.Schema):
        target = target.this
    return target if isinstance(target, exp.Table) else None


def _enum_type_values(definition: exp.ColumnDef, meaning: DialectSemantics) -> frozenset[ir.LiteralValue] | None:
    """The values of a column declared `ENUM('a', ...)`: its members, with
    their trailing spaces removed where the dialect does (MySQL)."""
    kind = definition.args.get("kind")
    if not (isinstance(kind, exp.DataType) and kind.this == exp.DataType.Type.ENUM and kind.expressions):
        return None
    values = [literal_value(member) for member in kind.expressions]
    if any(value is None or value.type != "string" for value in values):
        return None
    members = {value for value in values if value is not None}
    if meaning.enum_strips_trailing_spaces:
        members = {replace(value, text=value.text.rstrip(" ")) for value in members}
    return frozenset(members)


def _check_domains(
    condition: Expr, meaning: DialectSemantics, types: Mapping[str, exp.DataType],
) -> list[tuple[str, frozenset[ir.LiteralValue]]] | None:
    """The Enumerated Domains a CHECK condition states, by lower-cased
    column name, or None for a shape that states none sqlassert reads.
    `types` are the table's declared column types, by lower-cased name.

    A CHECK passes a row unless its condition is FALSE, so NULL passes. Each
    AND-ed `col IN (v, ...)` or `col = v` over non-null literals is FALSE for
    a non-null value equal to no v, which makes the whole condition FALSE: so
    every non-null value of col equals one of them, exactly what ENUM states.
    A NULL among the values would make the IN NULL instead, and pass any row.

    The same CHECK is read in the forms engines store it in, which a catalog
    returns: `col = ANY (ARRAY[v, ...])` is PostgreSQL's IN (TRUE, FALSE and NULL
    alike), a literal may carry a charset (`_check_literal`) or a cast that
    keeps its value, and a column a cast that keeps its value
    (`_check_column`).
    """
    condition = condition.unnest()
    parts = list(condition.flatten()) if isinstance(condition, exp.And) else [condition]
    found = []
    for part in parts:
        match part.unnest():
            case exp.EQ(this=operand, expression=exp.Any(this=array)):
                values = _array_values(array) or []
            case exp.EQ(this=operand, expression=value) if _check_column(operand, types) is not None:
                values = [value]
            case exp.EQ(this=value, expression=operand):
                values = [value]
            case exp.In(this=operand, expressions=list(values)):
                pass
            case _:
                return None
        column = _check_column(operand, types)
        literals = [_check_literal(value) for value in values]
        if column is None or not literals or any(
            literal is None or (meaning.empty_string_is_null and literal.type == "string" and literal.text == "")
            for literal in literals
        ):
            return None
        found.append((column, frozenset(literal for literal in literals if literal is not None)))
    return found


_TEXT_TYPES = frozenset({exp.DataType.Type.TEXT, exp.DataType.Type.VARCHAR, exp.DataType.Type.NVARCHAR, exp.DataType.Type.BPCHAR})
_INTEGER_TYPES = frozenset({exp.DataType.Type.TINYINT, exp.DataType.Type.SMALLINT, exp.DataType.Type.INT, exp.DataType.Type.BIGINT})
_SIGNED_INTEGER = re.compile(r"-?\d+")
_SIGNED_DECIMAL = re.compile(r"-?(\d+\.?\d*|\.\d+)")


def _check_column(operand: Expr, types: Mapping[str, exp.DataType]) -> str | None:
    """The lower-cased name of the column a CHECK compares, or None: an
    unqualified column, or a VARCHAR or TEXT one cast to TEXT, which keeps
    its value (PostgreSQL stores a comparison of VARCHAR so)."""
    operand = operand.unnest()
    if isinstance(operand, exp.Cast) and operand.to.this == exp.DataType.Type.TEXT and not operand.to.expressions:
        inner = operand.this.unnest()
        declared = types.get(inner.name.lower()) if isinstance(inner, exp.Column) else None
        if declared is None or declared.this not in (exp.DataType.Type.TEXT, exp.DataType.Type.VARCHAR):
            return None
        operand = inner
    return operand.name.lower() if isinstance(operand, exp.Column) and not operand.table else None


def _check_literal(value: Expr) -> ir.LiteralValue | None:
    """The literal a CHECK compares with, or None: one written plainly, a
    string given a charset (MySQL stores `_utf8mb4'x'`: the same
    characters), or one cast to a type that keeps its value, as PostgreSQL
    stores them: a string to unsized text (`'x'::text`, `'x'::bpchar`), or a
    number, or a string spelling one, to an integer type or unsized NUMERIC
    (`(2)::numeric`, `'-1'::integer`)."""
    value = value.unnest()
    if isinstance(value, exp.Introducer):
        literal = literal_value(value.expression)
        return literal if literal is not None and literal.type == "string" else None
    if not isinstance(value, exp.Cast):
        return literal_value(value)
    literal = _check_literal(value.this)
    to = value.to
    if literal is None or literal.type == "boolean" or to.expressions:
        return None
    if to.this in _TEXT_TYPES:
        return literal if literal.type == "string" else None
    text = literal.text
    if (to.this in _INTEGER_TYPES and _SIGNED_INTEGER.fullmatch(text)) or (to.this == exp.DataType.Type.DECIMAL and _SIGNED_DECIMAL.fullmatch(text)):
        number = exp.Literal.number(text.removeprefix("-"))
        return literal_value(exp.Neg(this=number) if text.startswith("-") else number)
    return None


def _array_values(array: Expr) -> list[Expr] | None:
    """The elements of `ARRAY[v, ...]`, each under the cast of the array to
    an array type (`(ARRAY['a'::varchar])::text[]`) as a cast of its own, or
    None for any other operand of ANY."""
    array = array.unnest()
    if isinstance(array, exp.Cast):
        to = array.to
        values = _array_values(array.this) if to.this == exp.DataType.Type.ARRAY and len(to.expressions) == 1 else None
        return None if values is None else [exp.Cast(this=value, to=to.expressions[0].copy()) for value in values]
    return [value.copy() for value in array.expressions] if isinstance(array, exp.Array) else None


def _engine(symbol: _Symbol) -> str | None:
    """The storage ENGINE a CREATE TABLE names (lower-cased), if any."""
    assert symbol.statement is not None
    engine = symbol.statement.find(exp.EngineProperty)
    return engine.name.lower() if engine is not None else None
