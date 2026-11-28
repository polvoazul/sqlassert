# Issues

How to work on issues. The issues themselves are in [list.md](list.md).

## Opening an issue

- One file per issue, `NNNN-short-title.md`, starting `# N. Title`, then header
  bullets:
  - **State:** `open`, `not planned` or `done`, with an optional note:
    `open (deferred)`, `done (2026-11-12)`.
  - **Priority:** `P<n> (<status>): <why>`, e.g. `P3 (ready): Each loses a few
    proofs.` The why holds the reasoning.
  - **Theme**, **Blocked by** (keys, comma-separated, each bare or a link:
    `[69](0069-real-world-sql-corpora.md), M11`): place it on the local tracker.
  - **Created**, and **Split from** or **Source** when it has one.
- Add a line for it to [list.md](list.md), and to its priority in "Order".
- Marketing issues go in `mkt/`, client issues in `pvt/`; both are gitignored
  and never committed (AGENTS.md, "Before pushing").

## Closing an issue

- Move the file to [`done/`](done/) instead of deleting it; set **State:** `done (<date>)`.
  In [list.md](list.md), move its line to "Done" and add it to the "Done:" line.
- If it changes what users see (a marker, Diagnostic code, CLI option or
  dialect fact), document it in the same commit, on the docs site
  (`docs/site/`, built by `zensical build --strict`).
- After pushing, update the local tracker (AGENTS.md, "Testing workflow").
