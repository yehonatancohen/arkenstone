"""Sudden changes in the engine or in the provider's reporting, found day by day in the daily rounds of one series.

Nothing here looks at our own site: it is removed from every signal, so what we do cannot raise an alarm. A break is
only proposed; a person adds it to monitor.yaml.
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from datetime import date
from statistics import fmean as mean

MIN_BEFORE, MAX_BEFORE = 3, 14   # measured days on each side of a possible break
MIN_AFTER, MAX_AFTER = 2, 7      # one odd day is never a break
MIN_PROMPTS = 8                  # a day with fewer questions is not used
Z = 3.0                          # standard errors, set on shuffled days (false-alarm target: 1 per 90 days)
FLOOR = 0.02                     # least variance of one answer: "always the same so far" is not proof of no noise
SAME_EVENT_DAYS = 2

SHARE, COUNT = "share", "count"
SIGNALS = {  # name -> (scale, smallest change reported: points for a share, part of the old level for a count)
    "cites_any": (SHARE, .10), "sites_per_answer": (COUNT, .25), "uncited_reads": (COUNT, .25), "searched": (SHARE, .10),
    "failed": (SHARE, .10), "page_addresses": (SHARE, .10), "reads_reported": (SHARE, .10),
    "citations_reported": (SHARE, .10), "turnover": (SHARE, .07),   # was .05: slow drift alone passed it (skeptic, 2026-12-26)
}
CITED = {"cites_any", "sites_per_answer", "turnover"}
REPORTING = {"page_addresses", "reads_reported", "failed"}
READ_SIGNALS = {"page_addresses", "reads_reported", "uncited_reads"}   # these make reads incomparable (read_breaks)


def load(conn, project: str, me: str) -> dict[tuple, list[dict]]:
    """(engine, provider, surface, question version) -> one row per finished run of the daily rounds. None = unknown."""
    rounds = "b.project = ? AND (b.label LIKE 'calib-%' OR b.label LIKE 'monitor-%')"
    cited, read = defaultdict(list), defaultdict(list)
    for rid, dom, url in conn.execute(f"""SELECT c.run_id, c.domain, c.url FROM batch b CROSS JOIN run r ON r.batch_id = b.id
                                          CROSS JOIN citation c ON c.run_id = r.id WHERE {rounds}""", (project,)):
        cited[rid].append((dom, url))
    for rid, dom, url, c in conn.execute(f"""SELECT t.run_id, t.domain, t.url, t.cited FROM batch b CROSS JOIN run r
                                             ON r.batch_id = b.id CROSS JOIN retrieval t ON t.run_id = r.id
                                             WHERE {rounds}""", (project,)):
        read[rid].append((dom, url, c))
    out, copies = defaultdict(list), Counter()
    latest = conn.execute(f"SELECT max(substr(b.label, -10)) FROM batch b WHERE {rounds}", (project,)).fetchone()[0]
    for rid, label, prompt, engine, provider, surface, version, status, model, sources, searched, forced in conn.execute(
            f"""SELECT r.id, b.label, r.prompt_id, r.engine, r.provider, r.surface, r.intent_version, r.status,
                json_extract(r.normalized_json, '$.model'), json_type(r.normalized_json, '$.sources'), json_extract(r.normalized_json, '$.web_search_triggered'),
                json_extract(r.normalized_json, '$.web_search_forced')
                FROM batch b CROSS JOIN run r ON r.batch_id = b.id
                WHERE {rounds} ORDER BY r.id""", (project,)):
        key, day = (engine, provider, surface, version), label[-10:]
        unfinished = status not in ("parsed", "failed")
        if unfinished and day == latest:
            continue   # may still be running
        if unfinished:
            status = "failed"   # a past day's run that never finished
        copies[key, day, prompt] += 1
        row = {"day": day, "prompt": prompt, "unit": (prompt, copies[key, day, prompt]), "failed": int(status == "failed"),
               "model": (model or "").replace("\u200e", "").strip() or None, "sites": None}
        out[key].append(row)
        if status == "failed":
            continue
        got = read.get(rid)
        shown = cited[rid] if sources == "array" else [(d, u) for d, u, c in got or [] if c] or None   # nothing cited and no list = unknown (rule 2)
        row["citations_reported"] = int(shown is not None)
        row["searched"] = None if searched is None or forced else int(searched)
        if shown is not None:
            others = [(d, u) for d, u in shown if d != me]
            row["sites"] = frozenset(d for d, _ in others)
            row["cites_any"], row["sites_per_answer"] = int(bool(others)), len(row["sites"])
            if others:
                row["reads_reported"] = int(bool(got))
                with_url = [u for _, u in others if u]
                row["page_addresses"] = mean(int(not _homepage(u)) for u in with_url) if with_url else None
        if got:
            row["uncited_reads"] = len({u or d for d, u, c in got if not c and d != me})
    return dict(out)


def _homepage(url: str) -> bool:
    return url.split("#")[0].split("?")[0].split("://")[-1].strip("/").count("/") == 0


def usable_days(rows: list[dict]) -> list[str]:
    asked = defaultdict(set)
    for r in rows:
        asked[r["day"]].add(r["prompt"])
    return sorted(d for d, qs in asked.items() if len(qs) >= MIN_PROMPTS)


def _variance(xs: list[float]) -> float:
    m = mean(xs)
    return sum((x - m) ** 2 for x in xs) / (len(xs) - 1)


def _test(table: dict, before: list, after: list, scale: str, least: float) -> dict | None:
    """table = unit -> {day: value}. Each question is compared with itself; the day is the unit of noise."""
    dev, sizes = defaultdict(float), Counter()
    raw, squares = [[0.0, 0], [0.0, 0]], [[0.0, 0], [0.0, 0]]
    for by_day in table.values():
        sides = [[(d, by_day[d]) for d in side if d in by_day] for side in (before, after)]
        if not sides[0] or not sides[1]:
            continue
        centre = sum(v for s in sides for _, v in s) / (len(sides[0]) + len(sides[1]))
        for i, s in enumerate(sides):
            total = sum(v for _, v in s)
            raw[i][0] += total
            raw[i][1] += len(s)
            squares[i][0] += sum(v * v for _, v in s) - total * total / len(s)
            squares[i][1] += len(s) - 1
            for d, v in s:
                dev[d] += v - centre
                sizes[d] += 1
    days = [[d for d in side if sizes[d]] for side in (before, after)]
    if len(days[0]) < MIN_BEFORE or len(days[1]) < MIN_AFTER:
        return None
    daily = [[dev[d] / sizes[d] for d in side] for side in days]
    diff = mean(daily[1]) - mean(daily[0])
    was, now = (total / n for total, n in raw)
    if abs(diff) < (least if scale == SHARE else least * max(was, 0.2)):
        return None
    noise = []
    for i, side in enumerate(days):
        answers = max(FLOOR, squares[i][0] / squares[i][1] if squares[i][1] else 0) / mean(sizes[d] for d in side)
        noise.append(max(_variance(daily[i]), answers))
    z = diff / math.sqrt(noise[0] / len(days[0]) + max(noise) / len(days[1]))
    return {"z": z, "before": was, "after": now}


def _distance(a: frozenset, b: frozenset) -> float:
    return 1 - len(a & b) / len(a | b) if a or b else 0.0


def _turnover(sites: dict, before: list, after: list) -> dict:
    """How far each answer's cited sites are from the same question's answers on the days before (never from itself)."""
    out = {}
    for unit, by_day in sites.items():
        base = [d for d in before if d in by_day]
        if len(base) > 1:
            out[unit] = {d: mean(_distance(by_day[d], by_day[b]) for b in base if b != d)
                         for d in (*base, *(x for x in after if x in by_day))}
    return out


def _movers(rows: list[dict], before: list, after: list, top: int = 4) -> list[dict]:
    """The other sites whose share of answers moved most."""
    counts, n = [Counter(), Counter()], [0, 0]
    for r in rows:
        i = 0 if r["day"] in before else 1 if r["day"] in after else None
        if i is not None and r["sites"] is not None:
            counts[i].update(r["sites"])
            n[i] += 1
    moved = [{"domain": d, "before": counts[0][d] / n[0], "after": counts[1][d] / n[1]}
             for d in counts[0] | counts[1]] if all(n) else []
    return sorted(moved, key=lambda m: (-abs(m["after"] - m["before"]), m["domain"]))[:top]


def scan(rows: list[dict], z: float | None = None, memo: dict | None = None) -> list[dict]:
    """Every break, as it would have been reported: `day` = first day of the new state, `seen` = the day it was found.
    memo: shared between calls on the same rows with another z, to test each split once."""
    limit, days, found = Z if z is None else z, usable_days(rows), []
    memo = {} if memo is None else memo
    ok = set(days)
    for name, (scale, least) in SIGNALS.items():
        field, table = "sites" if name == "turnover" else name, defaultdict(dict)
        for r in rows:
            if r["day"] in ok and r.get(field) is not None:
                table[r["unit"]][r["day"]] = r[field]
        start = 0
        have = [d for d in days if any(d in t for t in table.values())]
        for last in range(len(have)):
            best = None
            for first in range(max(start + MIN_BEFORE, last - MAX_AFTER + 1), last - MIN_AFTER + 2):
                low = max(start, first - MAX_BEFORE)
                before, after = have[low:first], have[first:last + 1]
                if (name, low, first, last) not in memo:
                    values = table
                    if name == "turnover":
                        if (low, first) not in memo:
                            memo[low, first] = _turnover(table, before, have[first:first + MAX_AFTER])
                        values = memo[low, first]
                    memo[name, low, first, last] = _test(values, before, after, scale, least)
                t = memo[name, low, first, last]
                if t and abs(t["z"]) >= limit and (name != "turnover" or t["z"] > 0) and (
                        best is None or abs(t["z"]) > abs(best["z"])):
                    best = {"signal": name, "day": have[first], "seen": have[last], **t, "at": first}
                    if name == "turnover":
                        best["movers"] = _movers(rows, before, have[first:first + MAX_AFTER])
            if best:
                start = best.pop("at")
                found.append(best)
    return sorted(found + _model_breaks(rows, days), key=lambda b: (b["day"], b["signal"]))


def _model_breaks(rows: list[dict], days: list[str]) -> list[dict]:
    labels = defaultdict(Counter)
    for r in rows:
        if r["model"]:
            labels[r["day"]][r["model"]] += 1
    top = [(d, labels[d].most_common(1)[0][0]) for d in days if d in labels]
    out, now = [], top[0][1] if top else None
    for (d, a), (seen, b) in zip(top, top[1:]):
        if a == b != now:
            out.append({"signal": "model", "day": d, "seen": seen, "z": None, "before": now, "after": a})
            now = a
    return out


def verdict(signals: set[str]) -> str:
    """'provider' (how it reports), 'engine' (what it cites) or 'unknown'."""
    cited, reporting = signals & CITED, signals & (REPORTING | {"uncited_reads"})
    if cited:
        return "unknown" if reporting else "engine"
    return "provider" if reporting or "searched" in signals else "unknown"


def events(found: list[dict]) -> list[dict]:
    """Signals that broke within SAME_EVENT_DAYS of each other are one event."""
    out = []
    for b in found:
        if out and (date.fromisoformat(b["day"]) - date.fromisoformat(out[-1]["breaks"][-1]["day"])).days <= SAME_EVENT_DAYS:
            out[-1]["breaks"].append(b)
        else:
            out.append({"breaks": [b]})
    for e in out:
        signals = {b["signal"] for b in e["breaks"]}
        strongest = max(e["breaks"], key=lambda b: abs(b["z"] or 0))
        e.update(day=strongest["day"], seen=min(b["seen"] for b in e["breaks"]), looks_like=verdict(signals),
                 affects_reads=bool(signals & READ_SIGNALS))
    return out
