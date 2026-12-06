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
| 50 | 0.5 s | 0.08 s | 51 MiB |
| 100 | 1.2 s | 0.2 s | 61 MiB |
| 200 | 5.7 s | 0.65 s | 95 MiB |
| 400 | 34 s | 3.7 s | 239 MiB |
| 1000 | about 6.5 min | 47 s | 1.9 GiB |

Lowering handles 1000 views without a `RecursionError`. Foreign-key
coverage was the quadratic term: each view joined `t0` under its own Alias,
so each asked its own coverage question through the whole chain. Entering a
named relation, coverage is now asked onto the upstream target left once
the referencing query's own targets are dropped, so the answer is shared.
Time still grows faster than linearly past 400 views.

On a large public dbt project (about 2,900 models), with every proof the
same: a full check takes about 130 s and 5.5 GB (151 s at c0a2fed, both
timed beside other jobs). `sqlassert-dbt suggest` over every model did not
finish at c0a2fed (stopped after 38 min: each model scanned every Attachment
Site and Diagnostic of the project); now 834 s, with a 22.9 GB peak.

Leads:

- `Program.nodes()` walks the whole Program once per Program object: about
  7.5 s each on the large project, three times, because `replace` on a
  Program drops its cached node set.
- Whole-project suggest: 834 s and 22.9 GB, not yet broken down.

## To do

- [x] A benchmark: the view chain above at several depths, timed by a script.
- [ ] The same for one wide project, in CI.
- [x] Profile at 300 views and record the top functions (above).
- [x] Remove the quadratic term (foreign-key coverage above), then re-time.
- [x] Lowering handles a chain of 1000 views.
