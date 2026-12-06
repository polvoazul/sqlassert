# 79. Profile and optimize analysis time

- **State:** open
- **Priority:** P2 (ready): Analysis time grows about quadratically with the depth of a chain of views or CTEs, and lowering still recurses past Python's limit on very deep chains; real dbt projects stack models and CTEs deeply.
- **Theme:** performance
- **Labels:** P2, performance, engine
- **Created:** 2026-11-28
- **Source:** the recursion-limit regression fix (28568be), measured on a synthetic chain of views

## The case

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

## Leads

- The Stratum check walks the whole `arena.active` stack on every analysis
  call (`python_engine.analysis`). That is O(depth) per call, so O(depth²) per
  chain. A per-relation stratum map, or checking only on a cache miss
  (`25e2c6e` moved it before the lookup on purpose: keep that guarantee), may
  remove most of the quadratic term.
- `inspect.Signature.bind` runs on every analysis call. An earlier profile of a
  large project had `inspect._bind` as the top leaf. 28568be halves it (one
  bind per call, not two); binding positional arguments directly would drop it.
- In that same profile, the other hot paths were:
  - `nullability._null_sources` and `_padded_sides`;
  - `foreign_key._known`;
  - `copy.deepcopy` of SQLGlot trees during lowering.
- Precedent: 82a98cc took one project's analysis from 33 minutes to 30 s by
  pruning `minimal_keys`' search over column combinations.
- Lowering: find the recursion (CTE and view resolution in `ir/convert`) and
  make it iterative, or raise the limit there as `Engine.session` does.

## Progress (2026-12-06)

`scripts/benchmark_view_chain_analysis.py` times the chain above, one fresh
process per depth, with peak RSS and the proof:

| Views | 28568be | Now | Peak RSS now |
|---|---|---|---|
| 50 | 0.5 s | 0.2 s | 56 MiB |
| 100 | 1.2 s | 0.6 s | 81 MiB |
| 200 | 5.7 s | 3.1 s | 174 MiB |
| 400 | 34 s | 17 s | 570 MiB |
| 1000 | about 6.5 min | 167 s | 3.5 GiB |

Lowering now handles 1000 views without a `RecursionError`. On a large
public dbt project (about 2,900 models), a full analysis went from 505 s and
18.6 GB to about 130 s and 5.5 GB. `sqlassert-dbt suggest` over every model
of that project did not finish at c0a2fed: stopped after 38 min, each model
having scanned every Attachment Site and Diagnostic of the project.

Time still grows faster than linearly. A profile at 300 views (15 s):

- `foreign_key._input_rows` runs 180,000 times (300 × 600), 11 of 15 s
  inclusive. Each view joins `t0` under its own Alias, so the referenced
  columns of each view's coverage question differ, and no view reuses the
  answers of the view below. Asking coverage of the most upstream target
  (`_targets`) would share them. A UNION on the referencing side may cover
  each arm onto a different target, so keep that case.
- `Program.nodes()` walks the whole Program once per Program object: about
  7.5 s each on the large project, three times, because `replace` on a
  Program drops its cached node set.

## To do

- [x] A benchmark: the view chain above at several depths, timed by a script.
- [ ] The same for one wide project, in CI.
- [x] Profile at 300 views and record the top functions (above).
- [ ] Remove the quadratic term (foreign-key coverage above), then re-time.
- [x] Lowering handles a chain of 1000 views.
