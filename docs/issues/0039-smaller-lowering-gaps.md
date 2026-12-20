# 39. Smaller lowering gaps

- **State:** open
- **Priority:** P3 (ready): Each loses a few proofs; none is unsound.
- **Theme:** lowering
- **Created:** 2026-11-06
- **Split from:** issue 23

Leftovers found while closing issue 23's items. Each is small and loses some
proofs; none is unsound.

- [ ] More builtins in the registry (`convert._builtins`): most built-in
  functions are strict, and each entry moves one from `ir.OpaquePureFunction`
  to `ir.Call`, which rejects NULL and is non-null when its total arguments are.
- Injectivity of lossless casts and of multiplication by a non-zero
  constant moved to [80](done/0080-builtin-properties-as-functions-and-one-cast-table.md).
- [x] Subquery forms not lowered as semi or anti joins: `NOT IN` (an anti
  join on `x = a OR (x = a) IS NULL`, exact under NULLs), tuple `IN` and
  `NOT IN`, `ANY`/`ALL` comparisons and their negations, and an EXISTS body
  with `DISTINCT`, a positive `LIMIT` or `FETCH`, or a plain `GROUP BY`.
  ClickHouse keeps only `IN` and `= ANY` (its `transform_null_in` is off).
- [ ] An EXISTS body with `HAVING`, `OFFSET`, `QUALIFY` or `WITH`, and a
  quantified comparison whose body is a set operation, still stay opaque.
- [ ] A unique index over deterministic expressions implies its columns are
  unique; it is reported `unsupported-create-statement` today.
- [ ] Join kinds lowered opaque (each has a TODO in `convert._join_kind`):
  ClickHouse outer, SEMI, ANTI, ANY and ASOF joins (outer joins pad with the
  type's default, not NULL, unless `join_use_nulls` is set), ARRAY JOIN, and
  any other kind not modelled. Model one only after checking its dialect's
  semantics.
