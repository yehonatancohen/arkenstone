"""Joins the site's own data (Google, visits, leads, change log) with what ChatGPT does on each question.

For every question: where it breaks, and the one fix that follows. For every shipped change: did ChatGPT read or cite
the page more afterwards. Only ChatGPT is used because it is the one engine that exposes what it read (rule 8), and only
one provider per engine (rule 4). The admin's agent keeps evaluating Google and visits; this adds the AI side.
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from urllib.parse import urlparse

from geo.estimator.rates import wilson

ENGINE = "chatgpt"
MIN_DAYS = 8         # days per side, from calibration (docs/providers.md)
NEAR_POSITION = 20   # worth sharpening the title; further away the page needs authority first
OVERLAP_DAYS = 8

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
    """One row per ChatGPT run where the engine exposed what it read. Runs with no retrieval rows are unknown, not 0."""
    rows = conn.execute(
        """SELECT r.id, r.intent_id, b.label FROM batch b JOIN run r ON r.batch_id = b.id
           WHERE b.project = ? AND (b.label LIKE ? OR b.label LIKE ?) AND r.status = 'parsed'""",
        (project, f"calib-{ENGINE}-%", f"monitor-{ENGINE}-%")).fetchall()
    by_run = defaultdict(list)
    for x in conn.execute(
            """SELECT t.run_id, t.domain, t.url, t.cited FROM retrieval t JOIN run r ON r.id = t.run_id
               JOIN batch b ON b.id = r.batch_id WHERE b.project = ? AND (b.label LIKE ? OR b.label LIKE ?)""",
            (project, f"calib-{ENGINE}-%", f"monitor-{ENGINE}-%")):
        by_run[x["run_id"]].append(x)
    out = []
    for r in rows:
        got = by_run.get(r["id"])
        if not got:
            continue
        mine = [x for x in got if x["domain"] == domain]
        out.append({"intent": r["intent_id"], "day": r["label"][-10:], "read": {path_of(x["url"]) for x in mine if x["url"]},
                    "cited": any(x["cited"] for x in mine),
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


def questions(runs: list[dict], page_map: dict, bank: dict, metrics: dict | None, changes: list[dict]) -> list[dict]:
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
        here = sum(bool(targets & r["read"]) for r in rs) if targets else 0
        anyr = sum(bool(r["read"]) for r in rs)
        cited = sum(r["cited"] for r in rs)
        stage = diagnose(page, g, here, anyr, cited, google_known=metrics is not None)
        rival = Counter(d for r in rs for d in r["others"]).most_common(1)
        out.append({"id": it["id"], "question": it["prompts"][min(1, len(it["prompts"]) - 1)], "page": page,
                    "alt_pages": alts, "value": m.get("value", 1), "stage": stage, "label": STAGES[stage][0],
                    "fix": STAGES[stage][1], "google": g,
                    "visits": (visits.get(page) or {}).get("sessions", 0) if page else 0,
                    "read": _rate(anyr, len(rs)), "cited": _rate(cited, len(rs)),
                    "rival": rival[0][0] if rival else None, "pr": open_pr.get(page)})
    order = list(STAGES)
    out.sort(key=lambda x: (x["stage"] == "cited", -x["value"], order.index(x["stage"]),
                            -(x["google"] or {}).get("impressions", 0)))
    return out


def _diff(a: dict, b: dict) -> dict | None:
    """After minus before, with a Newcombe interval (stays valid near 0%, where this site starts)."""
    if a["p"] is None or b["p"] is None:
        return None
    d = b["p"] - a["p"]
    lo = d - math.sqrt((b["p"] - b["lo"]) ** 2 + (a["hi"] - a["p"]) ** 2)
    hi = d + math.sqrt((b["hi"] - b["p"]) ** 2 + (a["p"] - a["lo"]) ** 2)
    return {"d": d, "lo": lo, "hi": hi, "verdict": "up" if lo > 0 else ("down" if hi < 0 else "unclear")}


def evaluate(runs: list[dict], page_map: dict, changes: list[dict]) -> list[dict]:
    from datetime import date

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
        ids = ({k for k, v in qs.items() if v.get("page") == page or page in (v.get("alt_pages") or [])}
               if page else set())
        row = {"id": c["id"], "description": c["description"], "page": page, "shipped": day, "pr": c.get("prUrl"),
               "admin_result": c.get("result"), "status": "no_question", "read": None, "cited": None}
        row["overlap"] = sum(1 for o in shipped if o["id"] != c["id"] and
                             abs((date.fromisoformat(ship_day[o["id"]]) - date.fromisoformat(day)).days) <= OVERLAP_DAYS)
        if ids:
            rs = [r for r in runs if r["intent"] in ids]
            before, after = [r for r in rs if r["day"] < day], [r for r in rs if r["day"] > day]
            row["days_before"], row["days_after"] = len({r["day"] for r in before}), len({r["day"] for r in after})
            if row["days_before"] < MIN_DAYS or row["days_after"] < MIN_DAYS:
                row["status"] = "waiting"
            else:
                row["status"] = "measured"
                for key, hit in (("read", lambda r: page in r["read"]), ("cited", lambda r: r["cited"])):
                    a, b = _rate(sum(map(hit, before)), len(before)), _rate(sum(map(hit, after)), len(after))
                    row[key] = {"before": a, "after": b, "diff": _diff(a, b)}
        out.append(row)
    return out
