"""Joins the site's own data (Google, visits, leads, change log) with what ChatGPT does on each question.

For every question: where it breaks, and the one fix that follows. For every shipped change: did ChatGPT read or cite
the page more afterwards. Only ChatGPT is used because it is the one engine that exposes what it read (rule 8), and only
one provider per engine (rule 4). The admin's agent keeps evaluating Google and visits; this adds the AI side.
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from datetime import date, timedelta
from urllib.parse import urlparse

from geo.estimator.clustered import compare
from geo.estimator.rates import wilson
from geo.report import breaks
from geo.report.calibration import cited_known, most_common

ENGINE = "chatgpt"
MIN_DAYS = 8         # least days per side. The calibration asks for 8.25 (shown as 9) for 80% power; 8 days give 79%
WINDOW_DAYS = 14     # most days per side; further away other changes and engine shifts mix in
NEAR_POSITION = 20   # worth sharpening the title; further away the page needs authority first
OVERLAP_DAYS = 8
PEER_MIN_CITED = 5   # answers citing a site in both windows together; a rule that favours neither rises nor falls
PEER_LEVEL = 0.05    # unusual = at most this share of sites moved as much (needs 19 sites)

STAGES = {  # order = how early the chain breaks
    "no_page": ("אין דף", "לכתוב דף שעונה ישירות על השאלה."),
    "google_unknown": ("גוגל: לא ידוע", "לחבר את נתוני האתר כדי לדעת אם הדף מופיע בגוגל."),
    "not_in_google": ("אין חשיפות בגוגל", "לבדוק שהדף מאונדקס, ולהוסיף אליו קישורים מדפים אחרים באתר."),
    "far": ("רחוק בגוגל", "להשיג קישורים מאתרים חיצוניים. עוד טקסט כנראה לא יעזור כאן."),
    "near": ("קרוב בגוגל", "לחדד כותרת ותיאור לפי החיפוש המדויק."),
    "wrong_page": ("נקרא דף אחר", "ChatGPT מגיע לדף אחר באתר. לקשר ממנו לדף הזה ולחזק את הדף."),
    "read_not_cited": ("נקרא ולא צוטט", "לפתוח את הדף בתשובה ישירה, עם מספר, מקור ותאריך."),
    "cited": ("מצוטט", "לשמור על הדף מעודכן."),
}


def path_of(url: str) -> str:
    p = urlparse(url).path or "/"
    return p if p.endswith("/") else p + "/"


def metric_path(metric: str | None) -> str | None:
    """'gsc:impressions:/guides/x/' -> '/guides/x/'. Funnel metrics have no page."""
    tail = (metric or "").rsplit(":", 1)[-1]
    return tail if tail.startswith("/") else None


def _is_tracker(query: str) -> bool:
    """Rank-tracking tools search with exact-match syntax; those are not people."""
    q = query.strip()
    return (q.startswith('"') and q.endswith('"')) or (q.startswith("[") and q.endswith("]"))


def google_by_page(metrics: dict | None) -> dict[str, dict]:
    sums: dict[str, list[float]] = defaultdict(lambda: [0, 0, 0.0])
    for g in (metrics or {}).get("gsc") or []:
        if _is_tracker(g.get("query") or ""):
            continue
        s = sums[path_of(g["page"])]
        s[0] += g["impressions"]
        s[1] += g["clicks"]
        s[2] += g["impressions"] * (g.get("avg_position") or 0)
    return {k: {"impressions": int(v[0]), "clicks": int(v[1]), "position": round(v[2] / v[0], 1) if v[0] else None}
            for k, v in sums.items()}


def ai_runs(conn, project: str, domain: str) -> list[dict]:
    """One row per ChatGPT run where the engine exposed what it read. Runs with no retrieval rows are unknown, not 0.
    cited = None: no source list and nothing marked cited, so whom it cited is unknown (rule 2)."""
    rows = conn.execute(
        """SELECT r.id, r.intent_id, r.prompt_id, b.label, json_type(r.normalized_json, '$.sources') sources
           FROM batch b CROSS JOIN run r ON r.batch_id = b.id
           WHERE b.project = ? AND (b.label LIKE ? OR b.label LIKE ?) AND r.status = 'parsed'""",
        (project, f"calib-{ENGINE}-%", f"monitor-{ENGINE}-%")).fetchall()
    by_run = defaultdict(list)
    for x in conn.execute(
            """SELECT t.run_id, t.domain, t.url, t.cited FROM batch b CROSS JOIN run r ON r.batch_id = b.id
               CROSS JOIN retrieval t ON t.run_id = r.id WHERE b.project = ? AND (b.label LIKE ? OR b.label LIKE ?)""",
            (project, f"calib-{ENGINE}-%", f"monitor-{ENGINE}-%")):
        by_run[x["run_id"]].append(x)
    out = []
    for r in rows:
        got = by_run.get(r["id"])
        if not got:
            continue
        mine = [x for x in got if x["domain"] == domain]
        known = cited_known(r["sources"] == "array", got)
        out.append({"intent": r["intent_id"], "prompt": r["prompt_id"], "day": r["label"][-10:],
                    "read": {path_of(x["url"]) for x in mine if x["url"]},
                    "cited": any(x["cited"] for x in mine) if known else None,
                    "cited_pages": {path_of(x["url"]) for x in mine if x["url"] and x["cited"]},
                    "others": {x["domain"] for x in got if x["cited"] and x["domain"] != domain}})
    return out


def _rate(hits: int, n: int) -> dict:
    p, lo, hi = wilson(hits, n)
    ok = n > 0 and not math.isnan(p)
    return {"hits": hits, "n": n, "p": p if ok else None, "lo": lo if ok else None, "hi": hi if ok else None}


def diagnose(page: str | None, google: dict | None, read_here: int, read_any: int, cited: int,
             google_known: bool = True) -> str:
    if cited:
        return "cited"
    if read_here:
        return "read_not_cited"
    if read_any and page:
        return "wrong_page"
    if not page:
        return "no_page"
    if not google_known:  # no site data yet is not the same as "Google does not show the page" (rule 2)
        return "google_unknown"
    if not google or not google["impressions"]:
        return "not_in_google"
    return "near" if google["position"] <= NEAR_POSITION else "far"


def questions(runs: list[dict], page_map: dict, bank: dict, metrics: dict | None, changes: list[dict],
              read_breaks: list[str] | None = None, citation_breaks: list[str] | None = None) -> list[dict]:
    """Reads count only from read_since on, the latest day the provider changed how it reports them. None = all days.
    The cited rate and the rival count only from cite_since on. The stage "cited" means cited at least once, on any day."""
    read_since = breaks.since((r["day"] for r in runs), read_breaks)
    cite_since = breaks.since((r["day"] for r in runs), citation_breaks)
    google = google_by_page(metrics)
    visits = {x["path"]: x for x in (metrics or {}).get("pages") or []}
    open_pr = {metric_path(c.get("metric")): c["prUrl"] for c in changes
               if c.get("prUrl") and not c.get("shippedAt") and not c.get("evaluatedAt")}
    by_intent = defaultdict(list)
    for r in runs:
        by_intent[r["intent"]].append(r)
    out = []
    for it in bank.get("intents") or []:
        m = (page_map.get("questions") or {}).get(it["id"])
        if m is None:
            continue
        page, rs = m.get("page"), by_intent.get(it["id"], [])
        alts = [a for a in (m.get("alt_pages") or []) if a]
        targets = {x for x in (page, *alts) if x}
        g = google.get(page) if page else None
        readable = [r for r in rs if not read_since or r["day"] >= read_since]
        here = sum(bool(targets & r["read"]) for r in readable) if targets else 0
        anyr = sum(bool(r["read"]) for r in readable)
        answered = [r for r in rs if r["cited"] is not None and (not cite_since or r["day"] >= cite_since)]
        cited = sum(r["cited"] for r in answered)
        stage = diagnose(page, g, here, anyr, sum(bool(r["cited"]) for r in rs), google_known=metrics is not None)
        rival = most_common(Counter(d for r in answered for d in r["others"]), 1)
        out.append({"id": it["id"], "question": it["prompts"][min(1, len(it["prompts"]) - 1)], "page": page,
                    "alt_pages": alts, "value": m.get("value", 1), "stage": stage, "label": STAGES[stage][0],
                    "fix": STAGES[stage][1], "google": g,
                    "visits": (visits.get(page) or {}).get("sessions", 0) if page else 0,
                    "read": _rate(anyr, len(readable)), "read_since": read_since, "cited": _rate(cited, len(answered)), "cite_since": cite_since,
                    "rival": rival[0][0] if rival else None, "pr": open_pr.get(page)})
    order = list(STAGES)
    out.sort(key=lambda x: (x["stage"] == "cited", -x["value"], order.index(x["stage"]),
                            -(x["google"] or {}).get("impressions", 0)))
    return out


def against_others(rows: list[dict], day: str) -> dict:
    """Our change in answers citing us, against the change of every other cited site on the same questions and days.
    Give it every tracked question: the page map was partly written after seeing which pages were cited. It shows whether ours stands out from what sites do anyway, not why: other sites may have changed themselves, and a
    citation we gain can be one they lose."""
    rows = [r for r in rows if r["cited"] is not None]
    both = {r["prompt"] for r in rows if r["day"] < day} & {r["prompt"] for r in rows if r["day"] > day}
    sides = [[r for r in rows if r["prompt"] in both and (r["day"] < day if i == 0 else r["day"] > day)] for i in (0, 1)]
    hits = [Counter(d for r in side for d in r["others"]) for side in sides]
    ours = [sum(r["cited"] for r in side) for side in sides]
    out = {"sites": 0, "as_much": None, "needed": None, "verdict": "cannot_tell",
           "ours": [(ours[i], len(sides[i])) for i in (0, 1)]}
    if not both:
        return out

    def move(x):
        return x[1] / len(sides[1]) - x[0] / len(sides[0])
    others = sorted((abs(move((hits[0][d], hits[1][d]))) for d in hits[0] | hits[1]
                     if hits[0][d] + hits[1][d] >= PEER_MIN_CITED), reverse=True)
    out["sites"] = len(others)
    allowed = int(PEER_LEVEL * (len(others) + 1) + 1e-9) - 1   # sites that may move as much while ours is still unusual
    if allowed < 0:
        return out
    out["needed"] = others[allowed]                             # ours has to move more than this
    if sum(ours) < PEER_MIN_CITED:
        return out
    out["as_much"] = sum(x >= abs(move(ours)) - 1e-12 for x in others)
    out["verdict"] = "unusual" if out["as_much"] <= allowed else "usual"
    return out


def _days(rows: list[dict], day: str) -> tuple[int, int]:
    """Measured days before and after the ship day."""
    return len({r["day"] for r in rows if r["day"] < day}), len({r["day"] for r in rows if r["day"] > day})


def evaluate(runs: list[dict], page_map: dict, changes: list[dict], read_breaks: list[str] | None = None,
             pages_from: str | None = None, citation_breaks: list[str] | None = None) -> list[dict]:
    """Up to WINDOW_DAYS on each side of the ship day, the ship day itself left out.
    cited = the changed page was cited (the main result); read = the changed page was read. Both over every tracked
    question, so editing the page map does not move them. cited_site = any page of ours was cited, over the questions
    the map ties to the changed page. others = any page of ours, over every tracked question, against other sites.
    read_breaks: days (YYYY-MM-DD) from which the provider reports pages read differently. A comparison that crosses
    one has read = None (unknown, rules 2 and 7).
    citation_breaks: days from which the mix of cited sites is another one. A citation window (cited, cited_site, others)
    never crosses one: it starts or ends there, and `cut` names it. A side left with under MIN_DAYS makes the row
    cannot_tell, with no citation numbers. Reads keep the whole window.
    pages_from: first day the provider reports page addresses and not only sites. A window that starts earlier has
    cited = None: which page was cited is unknown there."""
    qs = page_map.get("questions") or {}
    combined = list(changes)
    seen_ids = {c.get("id") for c in combined if c.get("id")}
    for mc in page_map.get("manual_changes") or []:
        if mc.get("id") not in seen_ids:
            combined.append(mc)
            seen_ids.add(mc.get("id"))
    shipped = [c for c in combined if c.get("shippedAt")]
    ship_day = {c["id"]: c["shippedAt"][:10] for c in shipped}
    out = []
    for c in sorted(shipped, key=lambda x: x["shippedAt"], reverse=True):
        page, day = c.get("page") or metric_path(c.get("metric")), ship_day[c["id"]]
        page = path_of(page) if page else None
        ids = ({k for k, v in qs.items() if page in {path_of(x) for x in (v.get("page"), *(v.get("alt_pages") or [])) if x}}
               if page else set())
        row = {"id": c["id"], "description": c["description"], "page": page, "shipped": day, "pr": c.get("prUrl"),
               "admin_result": c.get("result"), "status": "no_question", "read": None, "cited": None, "cited_site": None,
               "others": None, "cut": []}
        row["overlap"] = sum(1 for o in shipped if o["id"] != c["id"] and
                             abs((date.fromisoformat(ship_day[o["id"]]) - date.fromisoformat(day)).days) <= OVERLAP_DAYS)
        if ids:
            shipped_on = date.fromisoformat(day)
            first, last = (str(shipped_on + timedelta(k)) for k in (-WINDOW_DAYS, WINDOW_DAYS))
            window = [r for r in runs if first <= r["day"] <= last and r["day"] != day]
            since = max([first, *(x for x in citation_breaks or [] if x <= day)])
            until = min([last, *(str(date.fromisoformat(x) - timedelta(1)) for x in citation_breaks or [] if x > day)])
            row["cut"] = sorted(x for x in citation_breaks or [] if first < x <= last)
            cites = [r for r in window if since <= r["day"] <= until]
            rs = [r for r in cites if r["intent"] in ids]
            row["days_before"], row["days_after"] = _days(rs, day)
            if (since > first and row["days_before"] < MIN_DAYS) or (until < last and row["days_after"] < MIN_DAYS):
                row["status"] = "cannot_tell"   # the break leaves too few days, and waiting will not add any
            elif min(row["days_before"], row["days_after"]) < MIN_DAYS:
                row["status"] = "waiting"
            else:
                row["status"] = "measured"

            def side_by_side(hit, rows):
                return compare([(r["prompt"], hit(r)) for r in rows if r["day"] < day],
                               [(r["prompt"], hit(r)) for r in rows if r["day"] > day])

            def known(rows):
                return [r for r in rows if r["cited"] is not None]
            if row["status"] == "measured":
                row["cited_site"] = side_by_side(lambda r: r["cited"], known(rs))
                row["others"] = against_others(cites, day)
                if not pages_from or min(r["day"] for r in cites) >= pages_from:
                    row["cited"] = side_by_side(lambda r: page in r["cited_pages"], known(cites))
            if (min(_days([r for r in window if r["intent"] in ids], day)) >= MIN_DAYS
                    and not breaks.crosses({r["day"] for r in window}, read_breaks)):
                row["read"] = side_by_side(lambda r: page in r["read"], window)
        out.append(row)
    return out
