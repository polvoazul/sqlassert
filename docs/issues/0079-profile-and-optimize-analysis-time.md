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

## To do

- [ ] A benchmark: the view chain above at several depths, and one wide
      project, timed in CI or a script, so regressions show.
- [ ] Profile at 200 and 1000 views (an in-process sampler; py-spy needs root
      on macOS) and record the top inclusive and leaf functions.
- [ ] Remove the quadratic term, then re-time.
- [ ] Lowering handles a chain of 1000 views.
