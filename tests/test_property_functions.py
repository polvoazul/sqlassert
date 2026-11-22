from dataclasses import fields
from inspect import Parameter, signature
from types import FunctionType

from case_conversion import snake

from sqlassert.properties import Property
from sqlassert.python_engine import evaluators
from sqlassert.rules import domain, exactly_one, foreign_key, join_cardinality, nullability, uniqueness  # noqa: F401 — register the rule functions


def test_every_property_has_one_evaluator_named_and_shaped_like_it():
    assert set(evaluators) == set(Property._subclasses)
    for property_type, evaluator in evaluators.items():
        name = snake(property_type.__name__)
        assert isinstance(evaluator, FunctionType) and evaluator.__name__ == name, f"{property_type.__name__}'s evaluator should be named {name}"
        parameters = signature(evaluator).parameters
        assert tuple(parameters) == tuple(field.name for field in fields(property_type)), name
        assert all(p.kind in (Parameter.POSITIONAL_OR_KEYWORD, Parameter.KEYWORD_ONLY) for p in parameters.values()), name
