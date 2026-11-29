"""Every dialect fact has a provenance (`docs/dialect-provenance.json`), and the
in-process engines still pass their probes (`scripts/certify_dialects.py`)."""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path
from types import ModuleType

import duckdb
import pytest

from sqlassert.dialects import MODELLED_DIALECTS

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "certify_dialects.py"

# The dialects whose engine runs locally (in process or in docker): each of
# their facts is certified on an engine, never only documented.
LOCAL_ENGINES = {"duckdb", "sqlite", "postgres", "mysql", "clickhouse", "trino"}
# Facts of a documented dialect certified on an engine: Spark 4.3 runs locally,
# but only these were probed there.
ENGINE_CERTIFIED = {
    ("spark", name) for name in (
        "checked_sum", "strict([])",
        "values_type(string)=string", "values_type(integer)=int", "values_type(bigint)=bigint", "values_type(decimal)=decimal",
        "literal_type(decimal)=DECIMAL", "literal_type(exponent)=DOUBLE", "text_is_binary", "star_modifier(except)",
    )
}


def _script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("certify_dialects", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their module by name
    spec.loader.exec_module(module)
    return module


certify = _script()


@pytest.mark.parametrize("dialect", sorted(MODELLED_DIALECTS))
def test_every_fact_has_a_provenance(dialect: str):
    """One record per fact, and one per function (`Fact.group`) holding all its facts."""
    provenance = certify.load_provenance()[dialect]
    names = {fact.record for fact in certify.facts(dialect)}

    assert set(provenance) == names
    for name, entry in provenance.items():
        probed = bool(entry.keys() & {"engine", "undefined"})
        local = dialect in LOCAL_ENGINES
        if probed:
            assert entry.keys() <= {"engine", "undefined", "families", "rejected"} and entry.get("engine", entry.get("undefined")), name
            assert set(entry.get("families", ())) <= set(certify._FIXTURES) and set(entry.get("rejected", ())) <= set(certify._FIXTURES), name
        elif "tentative" in entry:
            # From memory, neither probed nor read, until a probe promotes it (AGENTS.md).
            assert entry.keys() == {"tentative"} and entry["tentative"], name
            continue
        else:
            assert entry.keys() == {"doc", "read"} and entry["doc"].startswith("https://"), name
        assert probed == (local or (dialect, name) in ENGINE_CERTIFIED), name


def test_every_type_family_has_a_fixture():
    from typing import get_args

    from sqlassert import ir

    assert set(get_args(ir.TypeFamily.__value__)) == set(certify._FIXTURES)
    for family, fixture in certify._FIXTURES.items():
        assert fixture.ordinary in fixture.values or family in ("decimal",), family
        assert len(set(fixture.values)) == len(fixture.values) >= 2, family


@pytest.mark.parametrize("dialect", sorted(MODELLED_DIALECTS))
def test_the_grid_generates_property_probes_for_what_a_function_claims(dialect: str):
    names = {fact.name for fact in certify.facts(dialect)}

    # `a + 1` of an exact number is one-to-one in `a`.
    assert any(name.startswith("reflects(+,") for name in names), dialect


@pytest.mark.parametrize(("dialect", "connect"), [("duckdb", lambda: duckdb.connect()), ("sqlite", lambda: sqlite3.connect(":memory:"))])
def test_in_process_engines_pass_every_probe(dialect, connect):
    results = certify.run(connect().cursor(), dialect, certify.facts(dialect))

    assert [(result.fact.name, result.detail) for result in results if result.outcome not in ("PASS", "VACUOUS")] == []


def test_a_probe_finds_a_wrong_fact():
    # SQLite's `1 / 0` is NULL, so `/` is not total there.
    strong = certify.replace(certify.semantics("sqlite"), checked_division=True)
    fact, = (fact for fact in certify.facts("sqlite", strong) if fact.name == "total(/)")

    result, = certify.run(sqlite3.connect(":memory:").cursor(), "sqlite", [fact])

    assert result.outcome == "FAIL"


def test_a_cast_probe_finds_a_cast_that_merges_values():
    # Two times of one day are one date; 1.5 and 1.05 are one integer.
    wrong = certify.replace(certify.semantics("duckdb"), casts=(("timestamp", "date", "injective"), ("decimal", "integer", "injective")))
    probed = [fact for fact in certify.facts("duckdb", wrong) if fact.name.startswith("cast(")]

    results = certify.run(duckdb.connect().cursor(), "duckdb", probed)

    assert [result.outcome for result in results] == ["FAIL", "FAIL"]


def test_a_vacuous_fact_is_undefined_on_that_version_not_certified():
    fact = certify.Fact("total(//)", "checked_division=False", ())
    provenance = {"trino": {"total(//)": {"engine": ["trino 484"]}}}

    certify.record(provenance, "trino", "trino 484", [certify.Result(fact, "VACUOUS")])
    assert provenance == {"trino": {"total(//)": {"undefined": ["trino 484"]}}}
    certify.record(provenance, "trino", "trino 490", [certify.Result(fact, "PASS")])
    assert provenance == {"trino": {"total(//)": {"engine": ["trino 490"], "undefined": ["trino 484"]}}}


def test_recording_only_removes_a_failing_engine_and_never_adds_a_fact():
    fact = certify.Fact("total(+)", "checked_arithmetic=False", ())
    provenance = {"duckdb": {"total(+)": {"engine": ["duckdb 1.0", "duckdb 1.5"]}, "gone": {"engine": ["duckdb 1.0"]}}}

    changes = certify.record(provenance, "duckdb", "duckdb 1.5", [certify.Result(fact, "FAIL")])

    assert provenance == {"duckdb": {"total(+)": {"engine": ["duckdb 1.0"]}}}
    assert changes == ["dropped gone: no longer a fact", "total(+): no longer certified on duckdb 1.5"]
    certify.record(provenance, "duckdb", "duckdb 1.0", [certify.Result(fact, "FAIL")])
    assert provenance == {"duckdb": {}}
    certify.record(provenance, "duckdb", "duckdb 1.6", [certify.Result(fact, "ERROR")])
    assert provenance == {"duckdb": {}}


def test_recording_a_pass_replaces_a_doc_with_the_engine():
    fact = certify.Fact("strict(+)", "", ())
    provenance = {"oracle": {"strict(+)": {"doc": "https://docs.oracle.com/x", "read": "26"}}}

    certify.record(provenance, "oracle", "oracle 23.5", [certify.Result(fact, "PASS")])

    assert provenance == {"oracle": {"strict(+)": {"engine": ["oracle 23.5"]}}}


def test_a_function_is_probed_as_written_not_as_sqlglot_rewrites_it():
    # SQLGlot writes DuckDB's concat(a, b) as a || b, which is NULL for a NULL operand.
    fact, = (fact for fact in certify.facts("duckdb") if fact.name == "total(concat)")

    assert all("concat(" in check.query.lower() for check in fact.checks)


def test_an_error_passes_only_when_the_probe_declares_its_message():
    cursor = sqlite3.connect(":memory:").cursor()
    boom = "SELECT abs(-9223372036854775807 - 1)"  # SQLite: "integer overflow"
    syntax = "SELEKT 1"

    declared = certify.Check(boom, "error or true", accepted_error=r"(?i)overflow")
    assert certify._check(cursor, declared)[0] == "PASS"
    assert certify._check(cursor, certify.Check(boom, "error or true", accepted_error=r"(?i)out of range"))[0] == "FAIL"
    assert certify._check(cursor, certify.Check(boom, "error or true"))[0] == "FAIL"
    # A syntax error is no overflow, whatever else the probe accepts.
    outcome, message = certify._check(cursor, certify.Check(syntax, "error or true", accepted_error=r"(?i)overflow"))
    assert outcome == "FAIL" and "syntax error" in message


def test_a_returned_value_passes_only_when_exact():
    cursor = sqlite3.connect(":memory:").cursor()
    assert certify._check(cursor, certify.Check("SELECT 1", "error or true"))[0] == "PASS"
    assert certify._check(cursor, certify.Check("SELECT 0", "error or true", accepted_error=".*"))[0] == "FAIL"
    assert certify._check(cursor, certify.Check("SELECT NULL", "error or true", accepted_error=".*"))[0] == "FAIL"


def test_recording_some_facts_keeps_the_others():
    fact = certify.Fact("strict([])", "", ())
    provenance = {"spark": {"strict(+)": {"doc": "https://spark.apache.org/x", "read": "4.3"}}}

    certify.record(provenance, "spark", "spark 4.3.0", [certify.Result(fact, "PASS")], every_fact=False)

    assert provenance == {"spark": {"strict(+)": {"doc": "https://spark.apache.org/x", "read": "4.3"}, "strict([])": {"engine": ["spark 4.3.0"]}}}


def test_sqlite_sum_of_infinities_is_null_so_checked_sum_fails():
    strong = certify.replace(certify.semantics("sqlite"), checked_sum=True)
    fact, = (fact for fact in certify.facts("sqlite", strong) if fact.name == "checked_sum")

    result, = certify.run(sqlite3.connect(":memory:").cursor(), "sqlite", [fact])

    assert result.outcome == "FAIL"
