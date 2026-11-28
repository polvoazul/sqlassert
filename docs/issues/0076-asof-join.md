# 76. ASOF JOIN

- **State:** not planned
- **Priority:** P4 (not planned): Rare outside DuckDB-centric projects; one join in one audited project.
- **Theme:** lowering
- **Labels:** P4, lowering, join-cardinality, duckdb, snowflake
- **Created:** 2026-11-28
- **Source:** a client dbt audit (one ASOF join left UNKNOWN)

## The case

`ASOF JOIN` (DuckDB; Snowflake `MATCH_CONDITION`) matches each left row to at most
one right row: the nearest one by the inequality, among rows equal on the
equalities. So it is MANY TO ONE by construction, whatever the right side's
keys, and its right side is padded like a LEFT join when `ASOF LEFT JOIN`.

```sql
SELECT a.account_id, w.week, tt.balance
FROM accounts a CROSS JOIN weeks w
ASOF JOIN balances tt ON a.account_id = tt.account_id AND w.week >= tt.ts
```

Today it is not modelled as such, so the join's cardinality is UNKNOWN.

## To do

- Lower ASOF joins (DuckDB, Snowflake), INNER and LEFT, with at most one match per left row.
- Ties on the inequality column: check each engine picks one row (not all).
- Dialect facts for every engine that has it ("Every engine at once", docs/dialects.md).
