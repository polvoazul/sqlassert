# 81. One function catalog: each function's typing and properties, decided for every dialect

- **State:** open (needs discussion)
- **Priority:** P2 (needs design): Functions with no result type are the largest source of `unknown-function` warnings in the public dbt audits (699 warnings, 40 functions), and nothing stops a Builtin from being added without a type in any dialect (`floor` today).
- **Theme:** dialects
- **Created:** 2026-11-28
- **Source:** M11 public dbt audits; follows [80](done/0080-builtin-properties-as-functions-and-one-cast-table.md) and [ADR 0011](../adr/0011-builtin-properties-are-functions-of-their-arguments.md)

A large refactoring. Replace the six places that each know part of a
function with one catalog: one entry per function, giving its result type
and its properties in every dialect, with a test that every dialect is
decided explicitly and probes generated over a grid of argument types.

## The problem

`floor` is a Builtin (strict, total where arithmetic is checked, registered
in `ir/convert/builtins.py`), but no dialect gives it a result type, so
`floor(x)` is untyped and an equality over it binds nothing: 89
`unknown-function` warnings in one audited project. BigQuery's comment in
`dialects.py` even says "`floor` and the like of an INT64 are a FLOAT64",
with no entry after it. Nothing caught this, because what sqlassert knows of
one function is spread over places that do not know of each other:

| What | Where |
|---|---|
| Properties (strict, total, respects, reflects) | `ir/convert/builtins.dialect_builtins`, about 20 SQLGlot nodes, one rule for every dialect plus switches |
| Per-dialect switches for those properties | `DialectSemantics.pipes`, `concat`, `concat_ws`, `greatest`, `subscript_strict`, `hash_functions` |
| A fixed result type | `DialectSemantics.result_types`, a hand-written list per dialect, keyed by node name |
| A result type that follows an argument's | `DialectSemantics.argument_result_types`, lowered to `Call.typed_by` / `ir.ArgumentTyping` |
| Arithmetic, NULLIF and CAST types | `rules/value_typing._arithmetic_typing`, `_common_typing`, `IrParser._cast_typing` |
| Probe inputs | `scripts/certify_dialects.py`: `_SHAPES`, `_total_flag`, `_RESULT_TYPE_CALLS`, `_ARGUMENT_RESULT_CALLS`, `_ARGUMENT_VALUES`, `_KEPT_VALUES` |

Two IR nodes overlap too: a function can be typed without being a Builtin
(`OpaquePureFunction` with a typing) and a Builtin without a type (`floor`).

What is guaranteed today: every fact a dialect claims has a provenance
(`test_every_fact_has_a_provenance`); DuckDB and SQLite pass every probe on
each test run; a missing entry is sound (untyped, warns `unknown-function`).
What is not: completeness across dialects (the `result_types` lists drift:
`Abs`/`Sign` in some dialects, not others), across argument types
(`("*", "=")` hides BigQuery's INT64 to FLOAT64), and the per-dialect truth of
a property written once for all dialects (probed only on DuckDB and SQLite).

### Unknown functions in the public dbt audits

From `tmp/vendor-facts/analyze/*` (warnings, not distinct calls):
`floor` 89, `to_seconds` 83, `timezone` 81, `json_array_length` 81,
`round` 81, `timestamp` 59, `date` 44, `concat` 31, `date_add` 27,
`str_to_date`/`str_to_time` (SQLGlot's names for `parse_date`, `strptime`,
`to_date`) 24, `timestamp_trunc` 18, `json_extract_array` 10, `date_sub` 9,
`date_part` 8, `to_base64` 7, `safe_divide` 6, `st_area` 6, `split` 4,
`seq4` 4, `st_intersects` 4, `now` 3, and about 20 more with one or two each
(`least`, `greatest`, `extract`, `struct`, `array`, `array_to_string`,
`json_format`, `try_strptime`, `yearweek`, `is_nan`, `array_size`, ...).

## The target

### 1. A function catalog, `sqlassert/functions/`

One module per domain: `arithmetic.py`, `text.py`, `datetime.py`,
`json.py`, `hash.py`, `cast.py`. Each declares `Function` entries:

```python
Function(exp.Floor, "floor", signatures=[("this",)],
    standard=Semantics(typing=same_as(0), properties=strict(total=checked)),
    follows_standard=ALL - {"bigquery", "postgres"},
    dialects={
        "bigquery": Semantics(typing=by_family(0, {"integer": "FLOAT64"}, otherwise=same), ...),
        "postgres": Semantics(typing=by_family(0, {"integer": "DOUBLE PRECISION"}, otherwise=same), ...),
    })
```

- Typing combinators: `fixed(T)`, `same_as(i)`, `by_family(i, {...})`,
  `promoted(...)` (arithmetic), `common(...)` (NULLIF, greatest, least),
  `target()` (CAST).
- Property combinators: today's `_sum`, `_product`, `_division`, `_cast`,
  plus `strict(total=...)` and `conservative()`.
- Per dialect, `Unmodelled("why")` (exists, not modelled) or `Absent` (no
  SQL in that dialect parses to the node).
- `signatures` covers overloads by argument keys and arity: `round(x)` and
  `round(x, k)`, `floor(x, k)`; `_ONE_ARGUMENT_BUILTINS` goes.

### 2. Typing becomes part of the Builtin

`Builtin` gets `typing(arguments, ctx) -> (ValueTyping | None, reason)` beside
`properties`. `scalar_typing(Call)` calls it, so a type in a proof explains
itself through the rules' `Result`. Deleted: `Call.typing`, `Call.typed_by`,
`ir.ArgumentTyping`, `_arithmetic_typing`, the NULLIF case. A CAST's target
is an argument of kind type, as ADR 0011 already describes.

### 3. `OpaquePureFunction` shrinks

A known but unmodelled function is a `Call` with `conservative()`
properties (strictness and totality unknown, respects equality in identity
arguments only, reflects none): sound for any pure function.
`OpaquePureFunction` stays for searched CASE / IF and functions the catalog
does not know.

### 4. `DialectSemantics` keeps engine-wide facts only

Out: `result_types`, `argument_result_types`, `hash_functions`, `pipes`,
`concat`, `concat_ws`, `greatest`, `subscript_strict`; they become catalog
entries. Kept, read by the combinators: `checked_arithmetic`,
`checked_division`, `casts`, `text_is_binary`, `empty_string_is_null`,
literal types.

### 5. A completeness test: the guarantee

For every `Function` and every dialect in `_SEMANTICS` (13),
`follows_standard ∪ dialects` must cover it: a decision, even `Unmodelled`.
A new function fails CI until all 13 are named; a new dialect fails every
entry until each is decided. Group constants (`ALL`, `CHECKED`, ...) keep
entries short.

### 6. Probes generated over a type grid

A per-dialect fixture table: one literal per type family (integer widths,
decimal, double, text, date, timestamp, zoned timestamp, boolean, bytes) and
adversarial value sets (`-0.0`/`0.0`, `1.0`/`1.00`, `'a'`/`'A'`, equal
instants in different zones, `'01'`/`'1'`). For each function, dialect and
argument type:

- typing: `typeof(f(x))` is the predicted type, or the engine rejects the
  call at bind time and none is predicted;
- reflects: `count(distinct x) = count(distinct f(x))` over the adversarial
  set (as the cast probes do now);
- respects: over values of x that compare equal, `count(distinct f(x)) = 1`.

Provenance: one record per function and dialect (probed, with the engine
version, or tentative), not one fact per tuple. DuckDB and SQLite run
in-process; Postgres and MySQL in Docker; the warehouses stay tentative.

### 7. Generated docs and an audit backlog

A function × dialect table on the docs site, generated from the catalog.
The audit report gets an "unknown functions by count" section that orders
what to add next.

## Edge cases

- One SQLGlot node, different functions: `StrToDate` is BigQuery's
  `parse_date(fmt, s)` and Postgres's `to_date(s, fmt)`; `Date` is both
  `date(ts)` and `date(y, m, d)`; argument keys are not argument order.
  Signatures match on keys and arity.
- Parameterized result types: `round(numeric, k)` has scale k; `concat` of
  `varchar(n)` has no claimed length, `DECIMAL + DECIMAL` no claimed
  precision. A typing returns a family with unknown precision, never a guess.
- `unknown-function` stays a lowering warning: the catalog says statically
  whether the dialect types the node at all. An argument of unknown type
  stays silent.
- BigQuery `floor`/`ceil`/`round`/`trunc` of an INT64 is a FLOAT64, so a key
  through it is lost there: correct, not a regression.
- Out of scope: aggregates (`sum`, `avg` types), window functions, table
  functions.

## Phases

1. Catalog and combinators. Move the existing Builtins, the result-type
   lists, arithmetic, NULLIF and CAST typing into it; delete the old fields
   and nodes (no shims). Every `.sqltest` unchanged.
2. Completeness test; decide the existing functions per dialect, filling the
   `floor`/`ceil`/`round`/`concat`/`greatest` type gaps.
3. Grid certifier and provenance restructure.
4. The audit's backlog functions, about 25, in batches.
5. Generated docs table, audit backlog section, ADR 0012 ("One function
   catalog", extends ADR 0011).

Effort: phases 1-3 about 3-4 days, phase 4 about 1-2, phase 5 half a day.

## Codebase impact (estimate)

| Area | Today | Change |
|---|---|---|
| `ir/convert/builtins.py` | 272 | −272 (moved) |
| `dialects.py` result-type blocks and function switches | about 250 of 766 | −250 |
| `ir/model.py` (`ArgumentTyping`, `typed_by`, Call typing) | | −40 |
| `ir/convert/value_types.py` (`_result_type`, `_argument_typing`, `_function_key`) | 258 | −50 |
| `ir/convert/expressions.py` builtin lowering | 579 | −30 |
| `rules/value_typing.py` (arithmetic, NULLIF, typed_by) | 538 | −60 |
| `scripts/certify_dialects.py` shapes and result-type probes | about 350 of 1,161 | −350 |
| Removed | | about −1,050 |
| `functions/` machinery | | +250 |
| Entries for the existing ~25 functions × 13 dialects | | +300 |
| Grid prober and type fixtures | | +330 |
| Completeness test and docs generator | | +140 |
| Added, phases 1-3 | | about +1,020 |
| Net, refactor only | | about −30 |
| Phase 4: ~25 functions | | +250 |
| Phase 4: `.sqltest` cases | | +400-500 |
| `docs/dialect-provenance.json` (generated) | 1,413 function-fact lines | likely −500 to −800 |

## Open questions

- Keyed by SQLGlot node, or by our own function name with SQLGlot nodes as
  spellings? Nodes are what lowering sees, but one node can be two
  functions (above).
- Is `follows_standard` explicit enough, or should every entry list all 13
  dialects verbatim?
- Provenance granularity: one record per function × dialect, or per
  function × dialect × argument family?
- Where do value fixtures live: beside each dialect in `dialects.py`, or in
  the certifier?
