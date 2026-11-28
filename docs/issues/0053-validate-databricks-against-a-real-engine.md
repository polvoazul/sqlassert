# 53. Validate Databricks against a real engine

- **State:** not planned
- **Priority:** P4 (not planned): Implemented (#44) but checked against docs and
  scripted fakes only. Needs warehouse credentials.
- **Theme:** integrations
- **Labels:** dialects, soundness, P4
- **Created:** 2026-11-08
- **Parent:** [43. External integrations](0043-external-integrations.md)
- **Related:** [46. Certify dialect facts against real engines](0046-certify-dialect-facts.md)

Databricks SQL's semantics, Builtin flags, catalog fetcher and `.sqltest` cases are
implemented ([44](done/0044-v1-external-integrations.md)), but nothing has run
on a real Databricks SQL: its facts have `doc` provenance, and the fetcher is tested
only against scripted fakes (`tests/test_warehouse_catalogs.py`). A wrong
fact is a false proof. This needs an account with credentials.

- [ ] Certify the facts: `python scripts/certify_dialects.py databricks --driver ...
  --connect ...` under the engine's defaults (ADR 0006). A failing
  probe weakens its fact in `sqlassert/dialects.py`, with a `.sqltest` case.
- [ ] A live catalog test, as `tests/test_postgres_catalog.py`: create
  tables with keys, NOT NULL, Foreign Keys and a view; fetch; check the
  Knowledge and Declarations (unenforced keys under `trust_unenforced_keys`,
  on and off). Skips unless an env var names a connection.
- [ ] Document the setup (driver, connect arguments, env var) in
  `docs/dialects.md`, "Certifying facts".
- [ ] Check `RELY` on Unity Catalog keys and that NOT NULL and CHECK are enforced.
- [ ] Probe the fetcher's CHECK reading: a Delta table's `SHOW TBLPROPERTIES` lists each CHECK as `delta.constraints.<name>` with its condition's text, and Unity Catalog's `CHECK_CONSTRAINTS` stays empty.
- [ ] Confirm on the engine the ANSI-mode facts issue 70 took from the docs (`checked_arithmetic`, `checked_division`, `casts_raise`; ANSI mode is the default, ADR 0006). Local Spark (`spark`) stays in 46.

## Done when

Every fact of this dialect in `docs/dialect-provenance.json` is `engine`
provenance (or turned off by a failing probe, with a `.sqltest` case), and the
fetcher has a live test that skips without credentials.
