# 85. Rename the Fan Trap and Chasm Trap hazards: they fire on one join, the textbook traps need two

- **State:** done (2026-12-20)
- **Priority:** P3 (needs decision): Naming only, but a user who knows the textbook terms reads the hazard wrong.
- **Theme:** suggestions
- **Labels:** naming, ux
- **Created:** 2026-12-06
- **Related:** [68: name suggestion types by what they mean to the user](../0068-name-suggestion-types-by-severity.md), [70: hidden join fanout](../0070-decide-whether-to-warn-on-hidden-join-fanout-by-default.md)

## Why

In data modelling, a **fan trap** is a chain of one-to-many relationships
(A to B to C): a measure of A or B repeats once the join reaches C. A **chasm
trap** is a fork: two one-to-many branches off one table, which multiply each
other. Both need two joins.

Our hazards of the same names fire on a single join
([CONTEXT.md](../../../CONTEXT.md), [cli.md](../../site/cli.md)):

- **Fan Trap**: an aggregate whose argument comes from rows a join may repeat,
  through a join not proved to be a Unique Join. Example: `sum(p.amount)` over
  `orders JOIN payments USING (customer_id)`.
- **Chasm Trap**: the same, through a join proved One To Many, with the argument
  on the side with one row per key. Example: `sum(c.credit)` over
  `customers JOIN orders`.

What both detect is one name's worth: an aggregate inflated by the rows a join
repeats. The textbook two-join traps have no hazard of their own. A repeat in
the first join shows up as one of the two single-join hazards on the aggregate.
Someone who reads "Fan Trap" and looks for a chain finds one join.

## Proposal

Name the hazards by what they say about the result, not by the textbook shape.
Candidate: **Inflated Aggregate**, with the two cases told apart by what is
known about the join:

- not proved a Unique Join (today's Fan Trap), which says the aggregate *may* be
  inflated;
- proved One To Many, argument on the repeated side (today's Chasm Trap), which
  says it *is* inflated by one row per match.

Open choices, each with alternatives:

- One concern with two messages, or two concerns? Today they are two `Concern`
  values (`FAN_TRAP`, `CHASM_TRAP`) with separate silence rules.
- Keep the **Many-to-many join** hazard (the join alone, no aggregate needed)
  next to them. A many-to-many join with an aggregate above it fires both.
- Whether to add true two-join (chain and fork) hazards later, once the
  single-join ones have the new names.

Rename in the same change, no old names kept (AGENTS.md: no backwards
compatibility in alpha): `sqlassert/hazards.py` (`Concern`), the hazards table in
`docs/site/cli.md` and the other docs-site mentions, `CONTEXT.md` (Fan Trap,
Chasm Trap), `sqlassert-dbt suggest` output, and the tests that name them.

## Resolution

Two concerns, named by what is known about the join:

- **Possibly inflated aggregate** (was Fan Trap): the join is not proved a
  Unique Join, so which input repeats is not known; the aggregate may count a
  value more than once.
- **Inflated aggregate** (was Chasm Trap): the join is proved One To Many and
  the argument is on the side with one row per key, so that side is known to
  repeat once per match.

Kept as two `Concern` values (`POSSIBLY_INFLATED_AGGREGATE`,
`INFLATED_AGGREGATE`): the name alone tells the reader how much is proved.
The Many-to-many join hazard stays as is. True two-join (chain, fork) hazards
are not added. CONTEXT.md lists fan trap and chasm trap under _Avoid_.
