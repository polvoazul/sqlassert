# 79. Profile and optimize analysis time

- **State:** open (epic)
- **Priority:** P2 (ready): A large dbt project (about 2,900 models) checks in about 130 s, but a whole-project suggest takes 454 s and about 19 GB, and memory grows linearly with the models one session analyzes.
- **Theme:** performance
- **Labels:** epic, P2, performance, engine
- **Created:** 2026-11-28
- **Source:** the recursion-limit regression fix (28568be), measured on a synthetic chain of views

An epic: what was measured and done, and the ideas not yet taken. Benchmark
with `scripts/benchmark_view_chain_analysis.py` (the chain below, one
process per depth, time, peak RSS and the proof) and the audit
(`scripts/audit.py`) for real projects.

## The case (when opened)

One analysis recurses through every relation below the one it is about,
about 25 Python frames per view or CTE. 28568be made each analysis call one
frame and raised the recursion limit to 100,000 for the length of an
`Engine.session`, so analysis no longer stops at a chain of about 40. Two
problems remain.

### Time grows about quadratically with depth

A chain of `n` views, each `SELECT a.id, a.v FROM t{i-1} AS a LEFT JOIN t0 AS b ON b.id = a.v`,
with `ASSERT UNIQUE(id)` on the last, timed with `analyze` on DuckDB at
28568be:

| Views | Time |
|---|---|
| 50 | 0.5 s |
| 100 | 1.2 s |
| 200 | 5.7 s |
| 1000 | about 6.5 min (recursion limit raised by hand for lowering) |

Each doubling costs about 4.6 times as much. A hundred stacked models with a
few CTEs each is a realistic dbt project.

### Lowering still recurses past the limit

The raised limit covers analysis only. At 400 views, `IrParser` lowering fails
with `RecursionError` before an analysis starts.

## Where it stands (2026-12-06)

The view chain below, then and now:

| Views | 28568be | Now | Peak RSS now |
|---|---|---|---|
| 50 | 0.5 s | 0.08 s | 51 MiB |
| 100 | 1.2 s | 0.2 s | 61 MiB |
| 200 | 5.7 s | 0.65 s | 95 MiB |
| 400 | 34 s | 3.7 s | 239 MiB |
| 1000 | about 6.5 min | 47 s | 1.9 GiB |

A large public dbt project (about 2,900 models), every proof the same:

| Command | Before the branch `optimizing` | Now |
|---|---|---|
| check (`analyze_project`) | 505 s, 18.6 GB (profiled) | about 130 s, 5.5 GB |
| suggest, every model | did not finish in 38 min | 454 s, 19 GB |

## Past 400 views (2026-12-20)

Profiled at 1000 views, two quadratic terms were left, each a walk down the
whole chain once per view:

- **Row lineage** (`nullability._row_lineage`, about 70% of the time at 400
  views, and nearly all the memory). Each view's ON condition asks whether
  it rejects the row a column comes from, so each view built the flat set of
  every column below it, each paired with the Aliases above it: `n` sets of
  up to `n` elements, copied up level by level. Now a column's lineage is
  built once and shared: its columns outside any view or CTE, and under each
  Alias of a view or CTE it enters, the lineages of that relation's columns,
  which do not depend on what is above. Two lineages share a row when they
  meet on a column outside every Named Relation or through the same Alias
  (`_share_a_row`, memoized). Same answers: the flat set was exactly the
  pairs this nests.
- **Declared types in lowering** (`_declared_type`, 17% at 1000 views once
  the lineage was fixed). Each view's comparison `b.id = a.v` asks whether
  `a.v` may be composite, walking pass-through columns down to the CREATE
  TABLE. Every column walked now keeps the answer.

`scripts/benchmark_view_chain_analysis.py` now also prints CPU seconds and
analyzes the checkout it runs from (it imported the installed package, so a
worktree measured the main checkout). Measured on a heavily loaded machine
(load average 100 to 280), so CPU seconds are the figure to compare; wall
time is shown as measured:

| Views | Before: wall | CPU | Peak RSS | After: wall | CPU | Peak RSS |
|---|---|---|---|---|---|---|
| 50 | 0.84 s | 0.25 s | 74 MiB | 0.92 s | 0.21 s | 73 MiB |
| 100 | 1.48 s | 0.51 s | 85 MiB | 1.4 s | 0.35 s | 82 MiB |
| 200 | 4.61 s | 1.57 s | 116 MiB | 2.67 s | 0.65 s | 96 MiB |
| 400 | 26 s | 7.9 s | 256 MiB | 5.3 s | 1.28 s | 129 MiB |
| 1000 | 398 s | 104 s | 1.8 GiB | 15.7 s | 3.8 s | 225 MiB |
| 2000 | | | | 26 s | 8.4 s | 357 MiB |

400 to 1000 views now costs 2.9 times the CPU (was 13.2) and 1000 to 2000
2.2 times; memory grows about 130 KiB a view. What is left is spread
evenly (closure, nullability, SQLGlot parsing, lowering), sqlglot parsing
a slightly growing share.

A chain whose join is one-to-many (`LEFT JOIN t0 AS b ON b.v = a.w WHERE
b.id IS NOT NULL`, so `UNIQUE(id)` stays unknown) walked every key gap below
each join: `_key_gaps` is now kept per closure (CPU, same load):

| Views | Before | After | Peak RSS before | after |
|---|---|---|---|---|
| 200 | 1.65 s | 1.09 s | 118 MiB | 122 MiB |
| 400 | 5.1 s | 2.6 s | 194 MiB | 208 MiB |
| 1000 | 27.2 s | 10.8 s | 542 MiB | 617 MiB |

## Done

- `Engine.session`: one frame per analysis call and a raised recursion limit
  (28568be); positional binding and column maps instead of
  `inspect.Signature.bind`; the Stratum check reads the innermost active
  Stratum of a relation, not the whole active stack.
- Nullability: `_row_lineage` cached per outer request (cached per step it
  kept overlapping sets, quadratic in chain depth: 8.3 GiB at 400 views),
  then built once per column and shared (below).
  a relation's input columns cached.
- Foreign keys: entering a named relation, coverage is asked onto the one
  upstream target left, so every reader of a view shares the answer (each
  view of the chain joined `t0` under its own Alias and asked its own
  question through the whole chain: the quadratic term).
- Keys: `minimal_keys` prunes by required columns and shrinks by blocks; it
  is the one key search, for suggestions too (`SELECT *` of a 40-column
  table with one key: 19,844 closures to 87); a search budget
  (`--search-budget`, default 20,000 combinations) bounds it, with a
  warning. The join hazard asks one closure, not every key.
- Lowering and rendering: SQL descriptions and Origins rendered only when a
  report reads them; line lookups by bisection; consolidated walks; one
  unsupported-node index.
- Indexes in place of scans: accepted domains by column, coverage by column
  pairs, dependency uses per relation, `relation_of` answers.
- `Result` has slots and shares empty premises and members.
- dbt plugin: check no longer searches suggestions it discards (268 s of
  505 s on one wide model); suggest skips the marker search of a model it
  cannot render whole; Attachment Sites, Assertions and Diagnostics are
  placed by statement once, not scanned by every statement; marker spans
  live on the Body.
- Rewrites: an unused CTE's tokens are found only for unused CTEs; tokens by
  position by bisection (whole-project suggest 834 s to 454 s).
- Dropped: freezing the cycle collector for a session (6 s of 130 s on the
  large project, but it unfroze the host process's frozen heap).

## Open ideas

- **An unknown one-to-many join's evidence** lists every key gap below it
  (`_uncovered_keys`: a new Result per gap per join), still quadratic in a
  chain of views of that join (about 11 s at 1000 views, about 2.9 times per
  doubling). Fixing it means sharing those Results, which changes explain's
  premise numbering.
- **Memory of a long session.** At 500 models a suggest session holds
  4.2 GB: 33.5M objects, 10.3M of them Results; the Arena cache has 1.6M
  entries, the largest 248k key closures, mostly a model's own key search
  trying column sets once. It grows about 6.5 MB a model. Idea: run a
  model's marker key search in a scratch layer over the Arena (reads go to
  the Arena; what it adds is discarded when the model is done), writing
  through what is about relations outside the model's body. Not worth it
  yet: only a whole-project suggest of a very large project needs it.
- **`Program.nodes()`** walks the whole Program once per Program object:
  about 7.5 s each on the large project, three times, because `replace` on a
  Program drops the cached node set. Carry it over when the replacement only
  adds assertions and declarations, or ask for it once.
- **Whole-project suggest, the rest:** at 500 models, Program building 32%
  (lowering 16 s, sqlglot parsing 11 s), Rewrites and Hazards found up front
  30%, marker key search 38% (half of it finding the columns every key
  holds).
- **`relation_of`'s cache** keeps every column set asked; its keys are the
  analysis cache's own, so it should cost one slot each: measure.
- **A wide-project benchmark in CI**, so a regression on a real project
  shows, not only on the chain.
- Earlier leads still worth a look: `copy.deepcopy` of SQLGlot trees during
  lowering; `inspect._bind` if anything still binds by signature.
- Precedent: 82a98cc took one project's analysis from 33 minutes to 30 s by
  pruning `minimal_keys`' search over column combinations.
