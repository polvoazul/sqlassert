# 39. Smaller lowering gaps

- **State:** open
- **Priority:** P3 (ready): Each loses a few proofs; none is unsound.
- **Theme:** lowering
- **Created:** 2026-11-06
- **Split from:** issue 23

Leftovers found while closing issue 23's items. Each is small and loses some
proofs; none is unsound.

- [ ] More builtins in the function table (`sqlassert/functions/table.py`):
  most built-in functions are strict, and each entry moves one from
  `ir.OpaquePureFunction` to `ir.Call`, which rejects NULL and is non-null
  when its total arguments are. Done: MySQL, Snowflake, ClickHouse and Oracle
  arithmetic checked (MySQL `id + 1`, `abs(id)`, `-id`), CAST split off as
  `checked_cast`; `sign`, `left`, `right`, `substring`, `replace`,
  `reverse`, `translate`, `initcap`, `lpad`/`rpad`, `strpos` and the date
  parts (`year` ... `second`, `dayname`, `monthname`, `week`); MySQL's
  `concat` no longer total (NULL past `max_allowed_packet`). Left:
  `repeat` (Trino's is an array function), `split_part` (Trino NULL out of
  range), `extract`/`date_part` (unit argument), `date_add`/`date_sub`,
  math beyond `sign` (`sqrt`, `ln`, `power`, `mod`), `ascii`, `chr`,
  `starts_with`; and MySQL's `year(d)` of a DATE column, never NULL but
  unproved because NULL reasoning sees no argument's type.
- Injectivity of lossless casts and of multiplication by a non-zero
  constant moved to [80](done/0080-builtin-properties-as-functions-and-one-cast-table.md).
- [ ] Subquery forms not lowered as semi or anti joins: `NOT IN` (NULL
  semantics), tuple `IN`, an EXISTS body with `GROUP BY`, `HAVING`,
  `DISTINCT`, `LIMIT` or `WITH`, and `ANY`/`ALL` comparisons.
- [ ] A unique index over deterministic expressions implies its columns are
  unique; it is reported `unsupported-create-statement` today.
- [ ] Join kinds lowered opaque (each has a TODO in `convert._join_kind`):
  ClickHouse outer, SEMI, ANTI, ANY and ASOF joins (outer joins pad with the
  type's default, not NULL, unless `join_use_nulls` is set), ARRAY JOIN, and
  any other kind not modelled. Model one only after checking its dialect's
  semantics.
