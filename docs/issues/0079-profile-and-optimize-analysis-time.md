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

## Done

- `Engine.session`: one frame per analysis call and a raised recursion limit
  (28568be); positional binding and column maps instead of
  `inspect.Signature.bind`; the Stratum check reads the innermost active
  Stratum of a relation, not the whole active stack.
- Nullability: `_row_lineage` cached per outer request (cached per step it
  kept overlapping sets, quadratic in chain depth: 8.3 GiB at 400 views);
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
- `Program.extended` adds assertions, declarations and unsupported nodes and
  carries over the node walk, relations and column index; `replace` walked
  the whole Program again for each new Program. A large dbt project's check
  walked it three times (14.5 s CPU), now once (4.9 s); check 277 s to 264 s
  CPU on a loaded machine, every outcome the same.
- `relation_of`'s cache dropped: on the large project's check, 312k calls
  over 39.6k column sets (87% hits), but CPU time and peak RSS are the same
  without it (245.9 s and 5.34 GiB cached, 245.3 s and 5.32 GiB not): the
  answer is a few dict lookups, no cheaper than the cache's own.
- Dropped: freezing the cycle collector for a session (6 s of 130 s on the
  large project, but it unfroze the host process's frozen heap).

## Open ideas

- **Memory of a long session.** At 500 models a suggest session holds
  4.2 GB: 33.5M objects, 10.3M of them Results; the Arena cache has 1.6M
  entries, the largest 248k key closures, mostly a model's own key search
  trying column sets once. It grows about 6.5 MB a model. Idea: run a
  model's marker key search in a scratch layer over the Arena (reads go to
  the Arena; what it adds is discarded when the model is done), writing
  through what is about relations outside the model's body. Not worth it
  yet: only a whole-project suggest of a very large project needs it.
- **Past 400 views** time still grows faster than linearly (400 to 1000
  views: 12.8 times the time for 2.5 times the depth). Profile at 1000.
- **Whole-project suggest, the rest:** at 500 models, Program building 32%
  (lowering 16 s, sqlglot parsing 11 s), Rewrites and Hazards found up front
  30%, marker key search 38% (half of it finding the columns every key
  holds).
- **A wide-project benchmark in CI**, so a regression on a real project
  shows, not only on the chain.
- Earlier leads still worth a look: `copy.deepcopy` of SQLGlot trees during
  lowering; `inspect._bind` if anything still binds by signature.
- Precedent: 82a98cc took one project's analysis from 33 minutes to 30 s by
  pruning `minimal_keys`' search over column combinations.
