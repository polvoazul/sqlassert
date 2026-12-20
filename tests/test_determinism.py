"""The same Program gives the same output on every run.

IR nodes hash by identity, so a set of them iterates in the order of their
memory addresses, and strings hash under `PYTHONHASHSEED`: both change from
one process to the next. Evidence built in set order (a closure's premises,
an accepted Property's columns) would explain the same proof differently on
each run. Each case runs in fresh processes under different hash seeds, and
every explanation, Rewrite and Hazard they print must be the same text.
"""

from __future__ import annotations

import os
import subprocess
import sys
from functools import cache
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent

# Cases whose evidence was once built in set order: joins through a closure,
# Hazards over joins, a declared composite key, a row number's Unique Set.
CASES = (
    ("calcite_audit_keys.sqltest", "uk_join_constant_columns"),
    ("calcite_audit_keys.sqltest", "uk_uncorrelated_scalar_subquery"),
    ("calcite_audit_keys.sqltest", "uk_inner_join_left_key_right_not_key"),
    ("calcite_audit_iq.sqltest", "parenthesized_join_unique_from_the_outside"),
    ("not_null.sqltest", "a_composite_primary_key_declaration_also_declares_each_column_non_null"),
    ("qualify_by_partition.sqltest", "a_composite_partition_key_is_unique_only_as_a_whole"),
)

# Prints every assertion's explained evidence, then `suggest --explain` (Rewrites,
# markers and Hazards with their evidence) for each case.
_SCRIPT = """
import contextlib, io, os, sys, tempfile
from pathlib import Path
tests = Path.cwd() / "tests"
sys.path[:0] = [str(Path.cwd()), str(tests)]
import sqlassert
from sqltest import parse_file
from sqlassert_cli import main

os.chdir(tempfile.mkdtemp())  # `suggest` names the file in each diff: the same relative name every run
for file, name in (argument.split(" ", 1) for argument in sys.argv[1:]):
    case = next(case for case in parse_file(tests / file) if case.name == name)
    print("==", file, name)
    for assertion in sqlassert.analyze(case.sql, dialect=case.dialect).assertions:
        print(assertion.outcome.name)
        print(assertion.evidence.explain() if assertion.evidence is not None else "")
    Path("case.sql").write_text(case.sql)
    with contextlib.redirect_stderr(io.StringIO()):
        main(["suggest", "--explain", "--dialect", case.dialect, "case.sql"])
"""


@cache
def _output(seed: int) -> str:
    environment = {**os.environ, "PYTHONHASHSEED": str(seed)}
    arguments = [f"{file} {name}" for file, name in CASES]
    completed = subprocess.run(
        [sys.executable, "-c", _SCRIPT, *arguments], cwd=ROOT, env=environment, capture_output=True, text=True, check=True
    )
    return completed.stdout


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_output_is_the_same_under_every_hash_seed(seed):
    first, other = _output(0), _output(seed)
    assert "PROVED" in first and "hazard" in first
    assert other == first
