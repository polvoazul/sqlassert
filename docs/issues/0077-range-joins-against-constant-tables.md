# 77. Range joins against small constant tables

- **State:** not planned
- **Priority:** P4 (not planned): Arguably by design, and needs new facts (row counts, non-overlapping ranges); 12 joins in one audited project.
- **Theme:** properties
- **Labels:** P4, join-cardinality, properties
- **Created:** 2026-11-28
- **Source:** a client dbt audit (12 joins UNKNOWN as unconstrained)

## The case

Joins with no equality, only a range, against a small table of windows,
months or weeks:

```sql
FROM transactions t
JOIN window_defs w ON t.ts >= w.window_start AND t.ts < w.window_end
```

Each is UNKNOWN (`unconstrained`): no key can make it a Unique Join. But the
window table is often a constant (VALUES, `generate_series`, a few literal
rows), so two facts would decide it:

- **Non-overlapping ranges:** if `[window_start, window_end)` never overlap,
  each left row matches at most one window: MANY TO ONE.
- **Row count:** a cross join with a relation of exactly N rows multiplies by
  N, so `UNIQUE(k)` on the left becomes `UNIQUE(k, w.id)`.

Overlapping windows (d30 inside d90, ...) are many-to-many by intent; then
the useful fact is the bound (at most N matches per row), not a proof.

## To do

- Decide whether these are Properties to assert/declare (`DECLARE ROWS(N)`,
  non-overlap) or derived from constant relations only.
- Derive them from VALUES and `generate_series` where the SQL fixes the rows.
