from dataclasses import FrozenInstanceError, is_dataclass

import pytest

from sqlassert import ir
from sqlassert.properties import NonNullUniqueSet, Property, ReferentialCoverage, UniqueJoin, UniqueSet
from sqlassert.provenance import Origin, SQL


def _origin(detail: str) -> Origin:
    return Origin(SQL, detail)


def test_ir_nodes_are_frozen_identity_dataclasses_with_direct_references():
    table_column = ir.OutputColumn(
        origin=_origin("users.id"),
        name="id",
        scalar_expr=ir.OpaqueExpression(origin=_origin("users.id"), written="table column"),
    )
    users = ir.NamedRelation(
        origin=_origin("CREATE TABLE users"),
        output_columns=(table_column,),
        name="users",
        role=ir.RelationRole.TABLE,
        is_schema_complete=True,
    )
    alias_column = ir.OutputColumn(
        origin=_origin("users AS u"),
        name="id",
        scalar_expr=ir.ColumnRef(origin=_origin("u.id"), column=table_column),
    )
    first = ir.Alias(origin=_origin("users AS u"), output_columns=(alias_column,), source=users, name="u")
    second = ir.Alias(origin=_origin("users AS u"), output_columns=(alias_column,), source=users, name="u")

    assert first is not second
    assert first != second
    assert first.source is second.source is users
    assert isinstance(first.output_columns[0].scalar_expr, ir.ColumnRef)
    assert first.output_columns[0].scalar_expr.column is table_column
    assert first.origin == _origin("users AS u")
    with pytest.raises(FrozenInstanceError):
        first.name = "changed"  # ty: ignore[invalid-assignment]


def test_properties_are_values_over_ir_occurrences():
    def column() -> ir.OutputColumn:
        return ir.OutputColumn(
            origin=_origin("t.id"), name="id", scalar_expr=ir.OpaqueExpression(origin=_origin("t.id"), written="table column"),
        )

    first, second = column(), column()
    claim = UniqueSet(columns=frozenset({first}))

    assert claim == UniqueSet(columns=frozenset({first}))
    assert hash(claim) == hash(UniqueSet(columns=frozenset({first})))
    assert claim != NonNullUniqueSet(columns=frozenset({first}))  # Another kind of claim.
    assert claim != UniqueSet(columns=frozenset({second}))  # About another occurrence of a column named alike.
    assert ReferentialCoverage(columns=(first, second), referenced_columns=(second, first)) != ReferentialCoverage(
        columns=(second, first), referenced_columns=(second, first),
    )  # Columns pair by position.
    with pytest.raises(FrozenInstanceError):
        claim.columns = frozenset()  # ty: ignore[invalid-assignment]


def test_assertions_point_directly_into_the_relation_graph():
    column = ir.OutputColumn(
        origin=_origin("result.id"),
        name="id",
        scalar_expr=ir.OpaqueExpression(origin=_origin("result.id"), written="result column"),
    )
    empty = ir.OpaqueRelation(origin=_origin("unsupported"), output_columns=(column,), written="unsupported")
    other = ir.OpaqueRelation(origin=_origin("unsupported"), output_columns=(), written="unsupported")
    join = ir.Join(origin=_origin("JOIN"), output_columns=(), kind="inner", left=empty, right=other)
    join_property = UniqueJoin(join=join)
    set_property = UniqueSet(columns=frozenset({column}))
    join_assertion = ir.Assertion(origin=_origin("marker"), property=join_property)
    set_assertion = ir.Assertion(origin=_origin("marker"), property=set_property)
    program = ir.Program(named_relations=(), root=join, assertions=(join_assertion, set_assertion))

    assert program.root is join
    assert join_assertion.property is join_property
    assert join_property.join is join
    assert set_assertion.property is set_property
    assert set_property.columns == frozenset({column})


def test_only_concrete_ir_nodes_can_be_constructed():
    for node_type in (ir.Node, ir.ScalarExpr, ir.RelationExpr):
        with pytest.raises(TypeError, match="abstract"):
            node_type(origin=_origin("abstract"))  # ty: ignore[missing-argument]


def test_property_is_an_abstract_ir_like_type():
    with pytest.raises(TypeError, match="abstract"):
        Property()


def test_every_node_subclass_is_a_dataclass_without_repeating_the_decorator():
    pending = list(ir.Node.__subclasses__())
    found: list[type[ir.Node]] = []
    while pending:
        node_type = pending.pop()
        found.append(node_type)
        pending.extend(node_type.__subclasses__())

    assert found
    assert all(is_dataclass(node_type) for node_type in found)
    assert all(
        set(node_type.__annotations__) <= set(node_type.__dataclass_fields__)
        for node_type in found
    )


def _opaque_column(name: str) -> ir.OutputColumn:
    return ir.OutputColumn(
        origin=_origin(name), name=name, scalar_expr=ir.OpaqueExpression(origin=_origin(name), written=name)
    )


def test_program_indexes_each_output_column_to_its_parent_relation():
    users_id = _opaque_column("users.id")
    users = ir.NamedRelation(
        origin=_origin("users"), output_columns=(users_id,), name="users", role=ir.RelationRole.TABLE
    )
    alias_id = ir.OutputColumn(
        origin=_origin("u.id"), name="id", scalar_expr=ir.ColumnRef(origin=_origin("u.id"), column=users_id)
    )
    alias = ir.Alias(origin=_origin("users AS u"), output_columns=(alias_id,), source=users, name="u")
    program = ir.Program(named_relations=(users,), root=alias)

    assert users_id.get_relation(program) is users
    assert alias_id.get_relation(program) is alias
    assert program.relation_of(frozenset({alias_id})) is alias
    assert program.relation_of(frozenset({users_id, alias_id})) is None
    assert program.relation_of(frozenset()) is None
    assert program.relation_of(frozenset({_opaque_column("orphan")})) is None


def test_program_rejects_an_output_column_shared_by_two_relations():
    shared = _opaque_column("shared")
    left = ir.OpaqueRelation(origin=_origin("left"), output_columns=(shared,), written="left")
    right = ir.OpaqueRelation(origin=_origin("right"), output_columns=(shared,), written="right")
    join = ir.Join(origin=_origin("JOIN"), output_columns=(), kind="inner", left=left, right=right)

    with pytest.raises(ValueError, match="belongs to both"):
        ir.Program(root=join)


def test_program_rejects_a_relation_read_twice():
    # Only a Named Relation is shared, each occurrence through its own Alias.
    subquery = ir.OpaqueRelation(origin=_origin("(SELECT ...)"), output_columns=(), written="subquery")
    join = ir.Join(origin=_origin("JOIN"), output_columns=(), kind="inner", left=subquery, right=subquery)

    with pytest.raises(ValueError, match="OpaqueRelation is read twice, by Join and Join"):
        ir.Program(root=join)


def test_program_rejects_a_named_relation_read_without_an_alias():
    users = ir.NamedRelation(origin=_origin("users"), output_columns=(), name="users", role=ir.RelationRole.TABLE)
    other = ir.OpaqueRelation(origin=_origin("other"), output_columns=(), written="other")
    join = ir.Join(origin=_origin("JOIN"), output_columns=(), kind="inner", left=users, right=other)

    with pytest.raises(ValueError, match="named relation users is read by a Join, not an Alias"):
        ir.Program(named_relations=(users,), root=join)


def test_program_accepts_a_named_relation_read_through_one_alias_per_occurrence():
    users = ir.NamedRelation(origin=_origin("users"), output_columns=(), name="users", role=ir.RelationRole.TABLE)
    first = ir.Alias(origin=_origin("users AS a"), output_columns=(), source=users, name="a")
    second = ir.Alias(origin=_origin("users AS b"), output_columns=(), source=users, name="b")
    join = ir.Join(origin=_origin("JOIN"), output_columns=(), kind="inner", left=first, right=second)

    assert ir.Program(named_relations=(users,), root=join).root is join


def test_an_extended_program_has_the_nodes_a_new_program_would_have():
    users_id = _opaque_column("users.id")
    users = ir.NamedRelation(
        origin=_origin("users"), output_columns=(users_id,), name="users", role=ir.RelationRole.TABLE
    )
    first = ir.Assertion(origin=_origin("first"), property=UniqueSet(columns=frozenset({users_id})))
    added = ir.Assertion(origin=_origin("added"), property=UniqueSet(columns=frozenset({users_id})))
    declared = NonNullUniqueSet(columns=frozenset({users_id}))
    program = ir.Program(named_relations=(users,), assertions=(first,), unsupported=((users, "first"),))

    extended = program.extended(assertions=(added,), declarations=(declared,), unsupported=((users_id, "added"),))

    assert extended == ir.Program(
        named_relations=(users,), assertions=(first, added), declarations=(declared,),
        unsupported=((users, "first"), (users_id, "added")),
    )
    assert set(extended.nodes()) == {users, users_id, users_id.scalar_expr, first, added}
    assert extended.relations() == program.relations()
    assert extended.unsupported_constructs == {id(users): "first", id(users_id): "added"}
    assert program.assertions == (first,)

