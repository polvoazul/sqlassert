# 80. Builtin properties as functions of their arguments, one cast table per dialect

- **State:** open
- **Priority:** P2 (ready): Keys are lost through every cast, in every clause; Fivetran-style staging casts every id, so whole join chains go UNKNOWN in public dbt audits.
- **Theme:** lowering
- **Created:** 2026-11-28
- **Source:** M11 public dbt audits (dbt_stripe, stellar, dbt-ga4); takes over [39](0039-smaller-lowering-gaps.md)'s cast and multiplication item

Decided in [ADR 0011](../adr/0011-builtin-properties-are-functions-of-their-arguments.md).

`SELECT CAST(id AS VARCHAR) AS k FROM t` over `id VARCHAR PRIMARY KEY` is
UNKNOWN for UNIQUE(k), and `ON CAST(t.id AS VARCHAR) = f.tid` binds
nothing, while `d_date = ts` (an implicit cast) binds. BigQuery's and
Snowflake's star modifiers leave the select opaque although DuckDB's expand.

## Parts

- [x] **Property functions.** `ir.Builtin` holds a function from argument
  summaries (typing, literal, type literal), result typing and dialect to
  `ir.CallProperties` (per argument strict, total, respects, reflects; a
  reason). Constant flags become constant functions. Generic walkers
  replace `injective_input` and the `exact_numeric` gates in
  `rules/join_cardinality.py` and `rules/uniqueness.py`; `+`/`-` decide
  exactness themselves; `*` by a non-zero literal reflects equality over
  exact numerics; `%` reads its divisor literal for totality.
  Done: `ir.Builtin.properties(arguments, result)`, the dialect bound when
  `dialect_builtins` builds it (`ir/` reads no `DialectSemantics`);
  `Builtin.constant` for fixed flags (it replaces `BuiltinVariadic`).
  `Call.properties` asks it with literals only (NULL reasoning: strict,
  total); `rules/value_typing.call_properties` with derived types, and
  `reflected_operand`/`reflected_column` walk reflecting calls. `/` and `//`
  read their divisor literal as `%` does. Left open:
  - `respects` is computed (arithmetic over exact numbers) but no rule reads
    it: the Functional Dependency gate is still `_identity_inputs` (every
    determinant compared by identity) in `rules/uniqueness.py`. Routing it
    through `respects` needs a respecting-inputs walker over every scalar
    node (Coalesce, SimpleCase, OpaquePureFunction have no property
    function), for little gain: under identity comparison every pure
    function respects equality.
  - A reflecting call's reason reaches a join key's explanation, not a
    projection key's: closure evidence does not record the `down` mapping
    of `_one_to_one`.
- [ ] **One cast table.** `DialectSemantics.casts`: widening, injective or
  lossy per pair of type families, family rules plus per-dialect entries,
  in every dialect (tentative where unprobed). `ValueTyping` carries length,
  precision and scale where they decide it. CAST's properties ask the
  table; implicit casts in comparisons ask it through the dialect's
  coercion side; `ValueTyping.casts_to` and `injective_casts` fold in.
  Certifier probes for the pairs.
- [ ] **Star modifiers in every dialect.** BigQuery, Databricks, Spark and
  ClickHouse `* EXCEPT`/`REPLACE`, Snowflake `* EXCLUDE`/`REPLACE`/`RENAME`
  expand like DuckDB's; `ILIKE`, ClickHouse `APPLY` and `COLUMNS('re')` stay
  opaque.

## Done when

The cases above prove in `.sqltest` files for every dialect where the
construct exists, the soundness oracle passes, and the M11 audits rerun.
