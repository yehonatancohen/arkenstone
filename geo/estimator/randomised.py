"""Randomised tests of a change applied to question groups (for example: a new page per group). Two designs.

Same day: half of the groups get the change at once (assign / verdict).
Random dates: the seed draws which groups get a page and in which week, one a week (schedule / verdict_dates).

The unit is the group, never the question or the answer: one page can serve several related questions, so they are
assigned together.
Same day: both arms are measured in the same days, so a shift of the engine hits both, and nothing is compared with an
earlier period. Random dates: a group is also compared with its own earlier days, which the drawn dates make fair.

assign()   draws the arms from a recorded seed; the same groups, strata and seed always give the same arms.
verdict()  randomisation test: how often would another draw of the same design show a difference this large?
schedule() / address_report() / verdict_dates(): the same for random dates; citations of each new address come first.
No project names, pages or dates live here.
"""
from __future__ import annotations

import hashlib
import itertools
import math
import random
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import NamedTuple
from urllib.parse import unquote, urlsplit

from geo.estimator.rates import ALPHA, wilson
from geo.report import breaks

TREATED, CONTROL = "treated", "control"
EXACT_LIMIT = 200_000    # more possible assignments than this: sample them instead
SAMPLES = 20_000
PICKUP_FLOOR = 0.30      # "rarely picked up": even the upper bound of the share of treated groups cited is under this


def _strata(groups: Iterable[str], strata: dict[str, str] | None) -> list[list[str]]:
    groups = set(groups)
    if strata is not None and set(strata) != groups:
        raise ValueError(f"strata and groups differ: {sorted(set(strata) ^ groups)}")
    out: dict[str, list[str]] = defaultdict(list)
    for g in sorted(groups):
        out[str((strata or {}).get(g, ""))].append(g)
    if groups and all(len(m) == 1 for m in out.values()):
        raise ValueError("every stratum has one group: a draw could leave an arm empty")
    return [out[k] for k in sorted(out)]


def _rng(seed: str, salt: str) -> random.Random:
    return random.Random(int.from_bytes(hashlib.sha256(f"{seed}|{salt}".encode()).digest()[:8], "big"))


def assign(groups: Iterable[str], seed: str, strata: dict[str, str] | None = None) -> dict[str, str]:
    """group -> "treated" | "control". Half of each stratum is treated; in an odd stratum the seed decides which arm
    gets the extra group. Record the groups, strata and seed before anything is published."""
    out = {}
    for i, members in enumerate(_strata(groups, strata)):
        rng = _rng(seed, str(i))
        k = len(members) // 2 + (rng.randrange(2) if len(members) % 2 else 0)
        chosen = set(rng.sample(members, k))
        out.update({g: TREATED if g in chosen else CONTROL for g in members})
    return out


def _sizes(n: int) -> list[int]:
    return sorted({n // 2, n - n // 2})


def _draws(layers: list[list[str]], seed: str):
    """(treated sets, exact?). Every assignment assign() can produce, all equally likely."""
    total = math.prod(sum(math.comb(len(m), k) for k in _sizes(len(m))) for m in layers)
    if total <= EXACT_LIMIT:
        per = [[c for k in _sizes(len(m)) for c in itertools.combinations(m, k)] for m in layers]
        return (set(itertools.chain(*p)) for p in itertools.product(*per)), True
    rng = _rng(seed, "test")
    return (set(itertools.chain(*(rng.sample(m, rng.choice(_sizes(len(m)))) for m in layers)))
            for _ in range(SAMPLES)), False


def _difference(rates: dict[str, float], treated: set[str]) -> float:
    a = [v for g, v in rates.items() if g in treated]
    b = [v for g, v in rates.items() if g not in treated]
    return sum(a) / len(a) - sum(b) / len(b)


def p_value(rates: dict[str, float], assignment: dict[str, str], strata: dict[str, str] | None = None,
            side: str = "greater", seed: str = "0") -> tuple[float, bool]:
    """(p, exact). side "greater": the change can only help; "two-sided": either direction."""
    if side not in ("greater", "two-sided"):
        raise ValueError(f"unknown side: {side}")
    size = (lambda d: d) if side == "greater" else abs
    seen = size(_difference(rates, {g for g, a in assignment.items() if a == TREATED}))
    draws, exact = _draws(_strata(rates, strata), seed)
    hits = n = 0
    for treated in draws:
        hits += size(_difference(rates, treated)) >= seen - 1e-12
        n += 1
    return (hits / n if exact else (hits + 1) / (n + 1)), exact


def group_rates(rows: Iterable[tuple[str, str, bool | None]]) -> dict[str, float]:
    """rows = (group, question, hit). The mean over the group's questions of each question's rate, so a question asked
    or answered more often does not weigh more. hit None = unknown, left out (never counted as a miss)."""
    cells: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
    for g, q, hit in rows:
        if hit is not None:
            cells[(g, q)][0] += bool(hit)
            cells[(g, q)][1] += 1
    per: dict[str, list[float]] = defaultdict(list)
    for (g, _), (h, n) in cells.items():
        per[g].append(h / n)
    return {g: sum(v) / len(v) for g, v in per.items()}


def verdict(rows: Iterable[tuple[str, str, bool | None]], assignment: dict[str, str], picked_up: Iterable[str],
            strata: dict[str, str] | None = None, alpha: float = ALPHA, side: str = "greater",
            floor: float = PICKUP_FLOOR, *, seed: str) -> dict:
    """rows: the primary metric, one per answer, over the whole measurement window.
    seed: the registered seed. The arms must be the ones it draws, or the randomisation test means nothing.
    picked_up: treated groups whose new page was cited at least once, on any question.
    Verdict, first that applies:
      adds_citations    treated groups are ahead and p <= alpha
      rarely_picked_up  the 95% upper bound of the share of treated groups picked up is under `floor`
      cannot_tell       anything else
    Every assigned group stays in the arm it was drawn into (also a page that never got indexed). A group with no known
    answer is an error: dropping it silently would change the design."""
    if assignment != assign(assignment, seed, strata):
        raise ValueError("the arms are not the ones the registered seed draws")
    rates = group_rates(rows)
    missing = sorted(set(assignment) - set(rates))
    if missing:
        raise ValueError(f"no known answers for groups: {missing}")
    rates = {g: rates[g] for g in assignment}
    treated = {g for g, a in assignment.items() if a == TREATED}
    if not treated or len(treated) == len(assignment):
        raise ValueError("both arms need at least one group")
    stray = set(picked_up) - treated
    if stray:
        raise ValueError(f"picked_up names groups that are not treated: {sorted(stray)}")
    p, exact = p_value(rates, assignment, strata, side, seed)
    diff = _difference(rates, treated)
    k = len(set(picked_up))
    _, lo, hi = wilson(k, len(treated))
    out = "adds_citations" if p <= alpha and diff > 0 else "rarely_picked_up" if hi < floor else "cannot_tell"
    return {"verdict": out, "difference": diff, "p": p, "exact": exact, "side": side, "alpha": alpha, "seed": seed,
            "treated": sum(rates[g] for g in treated) / len(treated),
            "control": sum(rates[g] for g in rates if g not in treated) / (len(rates) - len(treated)),
            "picked_up": k, "of": len(treated), "picked_up_lo": lo, "picked_up_hi": hi}


# ---- Random publication dates -------------------------------------------------------------------------------------

NEW = "new"
ORIGINS = (NEW, "renamed", "merged", "redirected", "moved_text")    # only "new" could not be cited without publishing
SCORES = ("onset", "difference")


@dataclass(frozen=True)
class Registration:
    """Everything fixed before the draw. Commit it before publishing: code cannot tell when a value was chosen.

    score "onset" (one-sided only): how much better does "citations of this group started some days after its drawn
    date" explain its daily answers than "nothing changed"? Days after publication in lag_days are possible starts;
    those up to full_weight_days weigh 1, later ones late_weight. rates / stray_rate / pickup are the assumed citation
    rate of a picked-up group, of any other group, and the share picked up. They change power, never the false-alarm rate.
    score "difference": share cited from lag_days[0] after the drawn date minus share cited before it, minus the same
    for the other groups. Weaker, but works in both directions (groups that were already cited)."""
    groups: tuple[str, ...]
    pages: int
    seed: str
    first_day: date                  # week 0 publication day; week w is 7*w days later
    score: str = "onset"
    side: str = "greater"
    lag_days: tuple[int, int] = (1, 28)
    full_weight_days: int = 14
    late_weight: float = 0.4
    rates: tuple[float, ...] = (0.03, 0.07, 0.15, 0.30)
    stray_rate: float = 0.01
    pickup: float = 0.35
    baseline_days: int = 10
    follow_days: int = 28            # days measured from the last publication day
    alpha: float = ALPHA

    def __post_init__(self):
        if len(set(self.groups)) != len(self.groups):
            raise ValueError("a group is listed twice")
        if not 1 <= self.pages <= len(self.groups):
            raise ValueError("pages must be between 1 and the number of groups")
        if self.score not in SCORES:
            raise ValueError(f"unknown score: {self.score}")
        if self.side not in ("greater", "two-sided") or (self.side == "two-sided" and self.score != "difference"):
            raise ValueError("side is greater, or two-sided with score difference")
        a, b = self.lag_days
        if not (1 <= a <= b <= self.follow_days and a < self.follow_days) or self.baseline_days < 1:
            raise ValueError("need baseline days, and a lag window inside follow_days")

    def week_day(self, week: int) -> date:
        return self.first_day + timedelta(days=7 * week)

    @property
    def start(self) -> date:
        return self.first_day - timedelta(days=self.baseline_days)

    @property
    def last_day(self) -> date:
        return self.week_day(self.pages - 1) + timedelta(days=self.follow_days - 1)


class Answer(NamedTuple):
    group: str | None                 # None: a question outside the test (still counts for a new page's address)
    question: str
    day: date
    ours: Sequence[str] | None        # our site's cited addresses; empty = none of ours; None = unknown


class Page(NamedTuple):
    group: str
    url: str
    published: date | None            # None: never published. The group keeps its drawn slot in the test
    origin: str                       # one of ORIGINS; declared by whoever published it


def schedule(reg: Registration) -> dict[str, date | None]:
    """group -> drawn publication day, or None (no page during the test). Every order is equally likely."""
    out: dict[str, date | None] = dict.fromkeys(sorted(reg.groups))
    for week, g in enumerate(_rng(reg.seed, "schedule").sample(sorted(reg.groups), reg.pages)):
        out[g] = reg.week_day(week)
    return out


def _address(url: str) -> str:
    """Host and path only: scheme, www, tracking parameters, fragment, encoding and a final slash do not matter."""
    u = urlsplit(url if "//" in url else f"//{url}")
    return (u.hostname or "").removeprefix("www.") + (unquote(u.path).rstrip("/") or "/")


def address_report(answers: Iterable[Answer], reg: Registration, pages: Iterable[Page]) -> dict:
    """Citations of each new page's own address, on any question, from its publication to the last day of the test.
    This needs no randomisation: an address that did not exist cannot be cited without publishing. It does not say
    that the site gained citations. Excluded from the count, first that applies: "not_published" (never, or only after
    the last day), any origin but "new", "cited_before_publication", "no_known_answers" (unknown is not a miss).
    One record for every scheduled group, so that a page that failed cannot be left out.
    judged: the counted pages that were cited, or whose own group had known answers on at least full_weight_days days
    since publication (days_observed). Only these can show that pages are rarely picked up."""
    drawn = schedule(reg)
    pages = sorted(pages, key=lambda p: p.group)
    want = sorted(g for g, d in drawn.items() if d)
    if [p.group for p in pages] != want:
        raise ValueError(f"need exactly one page for each scheduled group: {want}")
    live = [p for p in pages if p.published is not None and p.published <= reg.last_day]
    if len({_address(p.url) for p in live}) != len(live):
        raise ValueError("two pages have the same address")
    known = [(a, {_address(u) for u in a.ours}) for a in answers if a.ours is not None and a.day <= reg.last_day]
    out = []
    for p in pages:
        if p.origin not in ORIGINS:
            raise ValueError(f"unknown origin: {p.origin}")
        if p.published is not None and p.published < drawn[p.group]:
            raise ValueError(f"page of {p.group} was published before its drawn day {drawn[p.group]}")
        address = _address(p.url)
        published = p in live
        since = [(a, urls) for a, urls in known if published and a.day >= p.published]
        hits = [a for a, urls in since if address in urls]
        early = published and any(address in urls for a, urls in known if a.day < p.published)
        excluded = ("not_published" if not published else p.origin if p.origin != NEW else
                    "cited_before_publication" if early else None if since else "no_known_answers")
        share, lo, hi = wilson(len(hits), len(since)) if since else (None, None, None)
        out.append({"group": p.group, "url": p.url, "published": p.published,
                    "days_late": None if p.published is None else (p.published - drawn[p.group]).days,
                    "excluded": excluded, "days_observed": len({a.day for a, _ in since if a.group == p.group}),
                    "answers_citing": len(hits), "answers": len(since), "share": share, "lo": lo, "hi": hi,
                    "first_cited": min((a.day for a in hits), default=None),
                    "days_cited": len({a.day for a in hits}),
                    "on_other_groups": sum(a.group != p.group for a in hits)})
    counted = [r for r in out if not r["excluded"]]
    k = sum(r["answers_citing"] > 0 for r in counted)
    _, lo, hi = wilson(k, len(counted)) if counted else (None, None, None)
    judged = sum(r["answers_citing"] > 0 or r["days_observed"] >= reg.full_weight_days for r in counted)
    return {"pages": out, "published": len(live), "scheduled": len(pages),
            "cited": k, "of": len(counted), "cited_lo": lo, "cited_hi": hi,
            "judged": judged, "judged_hi": wilson(k, judged)[2] if judged else None}


def _daily(answers: Iterable[Answer], reg: Registration, groups: list[str]) -> list[list[tuple[float, int]]]:
    """Per group and day: (sum of the questions' shares citing us, questions with a known answer). A question asked
    twice on a day still counts once."""
    cells: dict[tuple[str, int, str], list[int]] = defaultdict(lambda: [0, 0])
    days = (reg.last_day - reg.start).days + 1
    for a in answers:
        if a.group is None:
            continue
        if a.group not in reg.groups:
            raise ValueError(f"group not registered: {a.group}")
        t = (a.day - reg.start).days
        if a.ours is not None and 0 <= t < days:
            cells[(a.group, t, a.question)][0] += bool(a.ours)
            cells[(a.group, t, a.question)][1] += 1
    out = {g: [[0.0, 0] for _ in range(days)] for g in groups}
    for (g, t, _), (h, n) in cells.items():
        out[g][t][0] += h / n
        out[g][t][1] += 1
    return [[(k, n) for k, n in out[g]] for g in groups]


def _difference_scores(series: list, reg: Registration) -> list[list[float]]:
    """[group][week]: share cited after minus before, had the group's page been drawn into that week. Each week's mean
    over all groups is removed, so a move of the whole engine drops out."""
    def share(days):
        n = sum(n for _, n in days)
        if not n:
            raise ValueError("a group has no known answers before or after a possible publication day")
        return sum(k for k, _ in days) / n

    weeks = [reg.baseline_days + 7 * w for w in range(reg.pages)]
    raw = [[share(s[u + reg.lag_days[0]:]) - share(s[:u]) for u in weeks] for s in series]
    means = [sum(col) / len(col) for col in zip(*raw)]
    return [[v - m for v, m in zip(row, means)] for row in raw]


def _onset_scores(series: list, reg: Registration) -> list[list[float]]:
    """[group][week]: log of the likelihood ratio described in Registration, had the page been drawn into that week."""
    first, last = reg.lag_days
    lags = [(d, 1.0 if d <= reg.full_weight_days else reg.late_weight) for d in range(first, last + 1)]
    total = sum(w for _, w in lags)
    out = []
    for s in series:
        days = len(s)
        gain = [0.0] * (days + 1)                 # gain[o]: likelihood ratio if citations started on day o
        gain[days] = 1.0
        logs = [(math.log(r / reg.stray_rate), math.log((1 - r) / (1 - reg.stray_rate))) for r in reg.rates]
        acc = [0.0] * len(logs)
        for t in range(days - 1, -1, -1):
            k, n = s[t]
            acc = [a + k * hit + (n - k) * miss for a, (hit, miss) in zip(acc, logs)]
            gain[t] = sum(math.exp(min(a, 200.0)) for a in acc) / len(acc)
        row = []
        for w in range(reg.pages):
            u = reg.baseline_days + 7 * w
            after = sum(weight * gain[min(u + d, days)] for d, weight in lags) / total
            row.append(math.log(1 - reg.pickup + reg.pickup * after))
        out.append(row)
    return out


def _date_p(scores: list[list[float]], taken: list[int], side: str, seed: str) -> tuple[float, bool]:
    """(p, exact). taken[w] = index of the group whose page went up in week w. Ties count against us."""
    n, k = len(scores), len(taken)
    size = (lambda x: x) if side == "greater" else abs
    seen = size(sum(scores[g][w] for w, g in enumerate(taken)))
    exact = math.perm(n, k) <= EXACT_LIMIT
    if exact:
        draws = itertools.permutations(range(n), k)
    else:
        rng = _rng(seed, "test")
        draws = (rng.sample(range(n), k) for _ in range(SAMPLES))
    hits = total = 0
    for d in draws:
        hits += size(sum(scores[g][w] for w, g in enumerate(d))) >= seen - 1e-9
        total += 1
    return (hits / total if exact else (hits + 1) / (total + 1)), exact


def verdict_dates(answers: Iterable[Answer], reg: Registration, recorded: Mapping[str, date | None],
                  pages: Iterable[Page], floor: float = PICKUP_FLOOR, *,
                  citation_breaks: Iterable[date | str] | None) -> dict:
    """The one look, after reg.last_day. recorded = the schedule written down before publishing.
    citation_breaks: the list for this engine and provider in monitor.yaml, plus any provider change; required, so
    that it is not forgotten (None or empty: there is none).
    result["pages"] (address_report) is reported first and stands whatever the test says.
    result["verdict"] is about citations of the whole site, first that applies:
      series_broken      a break falls inside the measured days: no p, no rise, no claim (rule 7)
      adds_citations     p <= alpha, the share cited rose against the other groups, and at least one page was published
      removes_citations  two-sided only: p <= alpha and it fell
      rarely_picked_up   the 95% upper bound of the share of judged new addresses cited is under `floor`
      cannot_tell        anything else
    A group keeps its drawn date and slot also when its page went up late, never, or was never indexed (intention to
    treat): the result is the effect of scheduling a page."""
    drawn = schedule(reg)
    if dict(recorded) != drawn:
        raise ValueError("the recorded schedule is not the one the registered seed draws")
    answers = list(answers)
    if not any(a.group is not None and a.ours is not None and a.day >= reg.last_day for a in answers):
        raise ValueError(f"no answers yet for the last day, {reg.last_day}: the test is computed once, after it")
    report = address_report(answers, reg, pages)
    common = {"pages": report, "score": reg.score, "side": reg.side, "alpha": reg.alpha, "seed": reg.seed}
    cut = sorted(str(b) for b in citation_breaks or [])
    cut = [b for b in cut if breaks.crosses([reg.start.isoformat(), reg.last_day.isoformat()], [b])]
    if cut:
        return {**common, "verdict": "series_broken", "breaks": cut, "rise": None, "p": None, "exact": None}
    groups = sorted(reg.groups)
    series = _daily(answers, reg, groups)
    difference = _difference_scores(series, reg)
    taken = [groups.index(g) for _, g in sorted((d, g) for g, d in drawn.items() if d)]
    scores = difference if reg.score == "difference" else _onset_scores(series, reg)
    p, exact = _date_p(scores, taken, reg.side, reg.seed)
    rise = sum(difference[g][w] for w, g in enumerate(taken)) / len(taken)
    significant = p <= reg.alpha
    out = ("adds_citations" if significant and rise > 1e-12 and report["published"] else
           "removes_citations" if significant and reg.side == "two-sided" and rise < -1e-12 else
           "rarely_picked_up" if report["judged"] and report["judged_hi"] < floor else "cannot_tell")
    return {**common, "verdict": out, "breaks": [], "rise": rise, "p": p, "exact": exact}
