# Pre-registration: do new pages make AI engines cite a site?

Two designs. **A, same day:** half of the groups get a page at once. **B, random dates:** pages go up one a week on
groups and dates drawn from the seed; it needs fewer groups and pages. Pick one before registering.

Fill every `<...>`, commit, and only then publish anything. After that the text changes only by dated additions.
Code: `geo/estimator/randomised.py`.

## Before registering
1. **Groups.** A group is the set of questions that one page could be cited for. If one planned page could answer two
   groups, merge them. Keep only groups where the site was not cited in the last `<N days, at least 10>` and other sites
   were. Do not reach back across a known citation break.
2. **Power.** Estimate the share of earlier new pages of this site that were cited at all. Simulate with that share and
   with measured question and day noise. If power is under 80%, do not run, or register it as a pilot that decides
   nothing.
3. **Budget.** `<groups x questions x days>` records, inside the quota.

## Registration (A, same day; for B see the end)
- **Question:** does publishing a new page for a group of questions make `<engine, surface, provider, country, language>`
  cite `<domain>` more often on those questions?
- **Unit:** the group. Groups and their questions (bank version `<v>`, never edited during the test): `<list>`.
- **Strata:** `<none, or e.g. site, batch, topic already covered by a page>`.
- **Assignment:** `assign(groups, seed="<seed>", strata)`. Seed: a string fixed before the draw and not chosen after
  seeing arms, e.g. the hash of the commit that lists the groups. Arms: `<list>`.
- **Treatment:** one new page per treated group, all published on `<date>`, linked and submitted for indexing the same
  way. Control groups get no new page until at least day 35
  after publication, the last day measured. No other content change on pages that cover any of the groups, in either arm
  (a required data update is applied to both and logged).
- **Window:** days `<8>` to `<35>` after publication, one run per question per day.
- **Primary metric:** share of answers with a known source list that cite any page of `<domain>`; per question, then the
  mean of the group's questions. Unknown answers are left out, not counted as misses.
- **Comparison:** treated groups against control groups on the same days. No before/after.
- **Test:** randomisation test over every draw the design allows, one-sided (the baseline is at zero, so a page cannot
  lower it), alpha `0.05`. One-sided is only for groups never cited before; if any
  group already cites the site, use two-sided.

## Report first: citations of each new address (both designs)
For every new page: answers citing its address, out of answers with a known source list since publication, on any
question, with a 95% interval; then how many of the pages were cited at all. An address that did not exist cannot be
cited without publishing, so this needs no comparison. It does **not** say that the site gained citations.
Not counted: renamed, merged or redirected pages, pages whose text moved from an old page of ours, and any address
cited before publication.

## Decision rule for site citations (the first that applies)
This is a second, separate line. A page can be cited under "report first" while the result here is "cannot tell".

| Result | Condition | Meaning | Then |
|---|---|---|---|
| Pages add citations | treated ahead and p <= 0.05 | New pages caused citations for this site, engine and period | Offer pages as a lever, with the pickup share and its interval |
| Rarely picked up | 95% upper bound of the share of treated groups whose page was cited is under 30% | Most new pages are not cited | Stop publishing for citations alone |
| Cannot tell | anything else | No claim in either direction | Say so |

## Fixed in advance
- **Never indexed, or never cited:** the group stays treated. The result is the effect of publishing, not of being indexed.
  Index status is reported beside it.
- **Spillover:** count answers where a new page is cited on a control group's question. Groups are never moved or
  dropped. It makes the difference smaller than the true effect; report it.
- **Engine or provider break inside the window.** A: the window starts again after the break day; a provider change
  ends it. Apply by hand: `verdict` sees no dates. B: the window cannot restart, because the dates are drawn.
  `verdict_dates` takes `citation_breaks` (from `monitor.yaml`, plus any provider change) and returns `series_broken`:
  no claim about site citations. The citations of each new address are still reported, with the break named.
- **A group with no known answers:** the test is invalid as designed; report it and do not drop the group.
- **One look.** The test is computed once, after the last day.
- **Claims:** only for this engine, surface, country, language, period and kind of page. Citations are not visits or leads.

## Registration (B, random dates)
Question, unit, primary metric and "Fixed in advance" as above. Replace the rest with the values of
`Registration(...)` in `geo/estimator/randomised.py`, all written into this file before the draw:

- **Groups** `<list>`, **pages** `<number>`, **seed** `<string>`, **first publication day** `<date>`.
- **Score** `onset` (never-cited groups) or `difference` (groups already cited). **Side** `greater`; `two-sided` only
  with `difference`, and required if any group already cites the site. **Alpha** `0.05`.
- **Lag window** `1-28` days, full weight up to day `14`, then `0.4`. Assumed rates `0.03, 0.07, 0.15, 0.30`, stray
  `0.01`, pickup `0.35` (they change power, not the false-alarm rate).
- **Baseline** `10` days before the first publication; **end** `28` days counted from the last publication day.
- **Schedule:** the output of `schedule(registration)`, committed before the first page goes up. `verdict_dates`
  refuses any other. A late page keeps its drawn date and is reported as late; an early one ends the test.
- **Runs:** one per question per day, every group, the whole period.
- **One look**, after the last day.
- **A page never published** (or only after the last day): record it with `published=None`. Its group keeps the drawn
  slot in the test (intention to treat, so the result is the effect of scheduling a page). It is listed as
  `not_published` and is not counted as an uncited page.
- **How the scores use the metric:** `onset` takes each day's mean over questions; `difference` pools question-days, so
  a question with fewer known days weighs less.
- **Checked by hand, not by the code:** one engine, surface, provider, country and language in all answers; `two-sided`
  if any group was already cited.
- **No other change** on pages that cover any of the groups until the last day.

| Result | Condition (the first that applies) |
|---|---|
| Series broken | a citation break or provider change inside the measured days; no other row applies |
| Pages add citations | p <= 0.05, the share cited rose against the other groups, and a page was published |
| Pages remove citations | two-sided only: p <= 0.05 and it fell |
| Rarely picked up | 95% upper bound of the share of new addresses cited is under 30%, over pages cited, or with known answers on their own group on at least 14 days since publication |
| Cannot tell | anything else |
