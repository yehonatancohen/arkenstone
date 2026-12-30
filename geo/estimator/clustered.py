"""Before/after difference with the question as the unit.

The same question asked every day gives similar answers, so 14 answers to one question are not 14 facts. Whole questions
are resampled (both sides together).
"""
from __future__ import annotations

import math
import random
from collections import defaultdict

from geo.estimator.rates import wilson

# With 5 questions, all moving the same way by luck alone happens in 2 / 2**5 = 6% of cases, above ALPHA; with 6 it is 3%.
# The minimum counts questions asked on both sides, not questions whose answers moved: a verdict can rest on fewer.
MIN_QUESTIONS = 6
RESAMPLES = 4000
SEED = 20261225


def newcombe(x0: int, n0: int, x1: int, n1: int) -> tuple[float, float]:
    """Interval for x1/n1 - x0/n0 when every answer is independent. Stays valid near 0%."""
    p0, lo0, hi0 = wilson(x0, n0)
    p1, lo1, hi1 = wilson(x1, n1)
    d = p1 - p0
    return d - math.sqrt((p1 - lo1) ** 2 + (hi0 - p0) ** 2), d + math.sqrt((hi1 - p1) ** 2 + (p0 - lo0) ** 2)


def rate(rows: list[tuple[str, bool]]) -> dict:
    """One rate from (question, hit) rows: the wider of Wilson and a resample of whole questions, so repeats of one
    question do not pass for separate facts. No rows = no rate."""
    cells: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for q, hit in rows:
        cells[q][0] += int(hit)
        cells[q][1] += 1
    hits, n = sum(c[0] for c in cells.values()), len(rows)
    if not n:
        return {"hits": 0, "n": 0, "p": None, "lo": None, "hi": None}
    p, lo, hi = wilson(hits, n)
    rng, units = random.Random(SEED), [cells[q] for q in sorted(cells)]
    if len(units) > 1:
        boot = sorted(h / m for h, m in (map(sum, zip(*rng.choices(units, k=len(units)))) for _ in range(RESAMPLES)))
        lo, hi = min(lo, boot[int(.025 * RESAMPLES)]), max(hi, boot[int(.975 * RESAMPLES) - 1])
        if hits in (0, n):  # resampling cannot widen "none" or "all", so count each question as one fact
            _, lo, hi = wilson(len(units) if hits else 0, len(units))
    return {"hits": hits, "n": n, "p": p, "lo": lo, "hi": hi}


def compare(before: list[tuple[str, bool]], after: list[tuple[str, bool]]) -> dict:
    """Rows = (question, hit). Only questions asked on both sides count, so each is compared with itself.
    Under MIN_QUESTIONS there is no interval and the verdict is "cannot_tell". The interval is never narrower than the
    independent one: with no hits at all, resampling alone would claim [0, 0]."""
    asked = {q for q, _ in before} & {q for q, _ in after}
    cells: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0, 0])
    for side, rows in ((0, before), (2, after)):
        for q, hit in rows:
            if q in asked:
                cells[q][side] += int(hit)
                cells[q][side + 1] += 1
    x0, n0, x1, n1 = (sum(c[i] for c in cells.values()) for i in range(4))
    out = {"questions": len(asked),
           "before": {"hits": x0, "n": n0, "p": x0 / n0 if n0 else None},
           "after": {"hits": x1, "n": n1, "p": x1 / n1 if n1 else None},
           "diff": {"d": x1 / n1 - x0 / n0 if asked else None, "lo": None, "hi": None, "verdict": "cannot_tell"}}
    if len(asked) < MIN_QUESTIONS:
        return out
    rng, units, diffs = random.Random(SEED), [cells[q] for q in sorted(asked)], []
    for _ in range(RESAMPLES):
        a, b, c, d = map(sum, zip(*rng.choices(units, k=len(units))))
        diffs.append(c / d - a / b)
    diffs.sort()
    lo, hi = newcombe(x0, n0, x1, n1)
    lo, hi = min(lo, diffs[int(.025 * RESAMPLES)]), max(hi, diffs[int(.975 * RESAMPLES) - 1])
    out["diff"].update(lo=lo, hi=hi, verdict="up" if lo > 0 else ("down" if hi < 0 else "unclear"))
    return out
