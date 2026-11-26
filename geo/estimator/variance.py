"""How many runs a before/after test needs, from the noise measured in calibration.

Design: the SAME questions are asked before and after a site change, on the same provider and engine. Each question is
compared with itself, so differences between questions cancel. Three kinds of noise remain:
  day       the whole engine shifts on a given day      shrinks only with more days
  question  one question shifts on one day              shrinks with more days or more questions
  repeat    same question, same day, different answer   shrinks with anything

Method of moments on 0/1 outcomes (two-way layout question x day, with repeats inside each cell). Questions missing
from any day are dropped so the layout is balanced at cell level. Components that come out negative are set to 0.
"""
from __future__ import annotations

import math
from collections import defaultdict
from statistics import NormalDist, mean, pvariance, variance

from geo.estimator.rates import ALPHA, MDE, POWER


def z_total(alpha: float = ALPHA, power: float = POWER) -> float:
    n = NormalDist()
    return n.inv_cdf(1 - alpha / 2) + n.inv_cdf(power)


def _chi2(q: float, df: int) -> float:
    """Wilson-Hilferty approximation of the chi-square quantile (no scipy dependency)."""
    a = 2 / (9 * df)
    return df * (1 - a + NormalDist().inv_cdf(q) * math.sqrt(a)) ** 3


def components(rows: list[tuple[str, str, int]]) -> dict | None:
    """rows = (question id, day, 0/1). None when the layout cannot separate anything (under 2 questions or 2 days)."""
    cells: dict[tuple[str, str], list[int]] = defaultdict(list)
    for q, d, y in rows:
        cells[(q, d)].append(y)
    days = sorted({d for _, d in cells})
    qs = sorted(q for q in {q for q, _ in cells} if all((q, d) in cells for d in days))
    K, D = len(qs), len(days)
    if K < 2 or D < 2:
        return None
    used = [cells[(q, d)] for q in qs for d in days]
    multi = [c for c in used if len(c) > 1]
    df_e = sum(len(c) - 1 for c in multi)
    repeat = sum(sum((y - mean(c)) ** 2 for y in c) for c in multi) / df_e if df_e else None
    reps_h = len(used) / sum(1 / len(c) for c in used)  # harmonic mean of the repeats per cell

    m = {(q, d): mean(cells[(q, d)]) for q in qs for d in days}
    by_q = {q: mean(m[(q, d)] for d in days) for q in qs}
    by_d = {d: mean(m[(q, d)] for q in qs) for d in days}
    grand = mean(by_d.values())
    ms_res = sum((m[(q, d)] - by_q[q] - by_d[d] + grand) ** 2 for q in qs for d in days) / ((K - 1) * (D - 1))
    ms_day = K * sum((x - grand) ** 2 for x in by_d.values()) / (D - 1)
    question_day = None if repeat is None else max(0.0, ms_res - repeat / reps_h)
    return {"K": K, "D": D, "reps": reps_h, "p": grand, "repeat": repeat, "question_day": question_day,
            "day": max(0.0, (ms_day - ms_res) / K), "residual": ms_res,  # residual = question_day + repeat / reps
            "between_questions": pvariance(list(by_q.values())), "daily": [by_d[d] for d in days]}


def per_day_variance(c: dict, K: int, R: int) -> float | None:
    """Variance of one day's bank-level rate for a design of K questions and R repeats."""
    if c["repeat"] is None:
        return None
    return c["day"] + c["question_day"] / K + c["repeat"] / (K * R)


def days_needed(var_per_day: float, mde: float = MDE) -> int:
    """Days per side so that a change of `mde` is detected at the configured alpha and power."""
    return max(1, math.ceil(2 * z_total() ** 2 * var_per_day / mde ** 2))


def observed_days(c: dict, mde: float = MDE) -> dict:
    """Model-free check: the spread of the daily rates at the design that actually ran, with a 95% interval."""
    s2 = variance(c["daily"])
    df = c["D"] - 1
    lo, hi = s2 * df / _chi2(0.975, df), s2 * df / _chi2(0.025, df)
    return {"sd": math.sqrt(s2), "days": days_needed(s2, mde), "days_lo": days_needed(lo, mde),
            "days_hi": days_needed(hi, mde)}
