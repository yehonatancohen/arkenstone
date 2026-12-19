"""Daily ChatGPT fan-out collection on cloro: which searches ChatGPT runs for our questions.

Owner decision 2026-12-19: cloro's ~500 credits a month are spent ONLY on this. Bright Data never returns the
searches (web_search_query is always null), cloro does (search_query table).

Choosing today's prompts (fanout.yaml has the numbers):
1. Mapping first: prompts never sampled on cloro, most valuable intents first (page_map value), and inside a value
   the intents where we are cited least on the daily Bright Data monitor (biggest gap first).
2. Then repeats, only for intents with value >= repeat_min_value. A prompt is "settled" when its last two samples
   searched for nearly the same words (token Jaccard >= stable_jaccard); a settled prompt rests rest_days.
   Unsettled prompts with the fewest samples go first.
Budget: credits already charged this calendar month (all projects share the key) plus est_credits per planned run
must stay within month_credit_cap. A day that would pass it plans fewer runs, or none.
"""
from __future__ import annotations

import re
from datetime import date, timedelta

from geo.core import db
from geo.core.schema import RunRequest

ENGINE, PROVIDER = "chatgpt", "cloro"
STOP = {"ישראל", "2026", "2025", "2027", "של", "על", "עם", "את", "או", "in", "the", "of", "and", "for", "israel"}


def _stop(t: str) -> bool:
    return t in STOP or (len(t) > 3 and t[0] in "הבלמוכש" and t[1:] in STOP)  # בישראל, לישראל


def tokens(q: str) -> set[str]:
    return {t for t in re.findall(r"[\w\"'״׳-]+", q.lower()) if len(t) > 1 and not _stop(t)}


def jaccard(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if a | b else 1.0


def month_credits(conn, month: str) -> int:
    row = conn.execute("SELECT COALESCE(SUM(credits), 0) c FROM run WHERE provider = ? AND substr(created_at, 1, 7) = ?",
                       (PROVIDER, month)).fetchone()
    return int(row["c"])


def month_pending(conn, month: str) -> int:
    """Planned/submitted cloro runs of this month: not charged yet, but they will be."""
    return conn.execute("SELECT COUNT(*) n FROM run WHERE provider = ? AND status IN ('planned', 'submitted') "
                        "AND substr(created_at, 1, 7) = ?", (PROVIDER, month)).fetchone()["n"]


def samples(conn, project: str) -> dict[str, list[tuple[str, set]]]:
    """prompt_id -> [(day, tokens of all its searches)] for parsed cloro ChatGPT runs, oldest first."""
    out: dict[str, list] = {}
    rows = conn.execute(
        "SELECT r.id, r.prompt_id, substr(r.created_at, 1, 10) d, q.query FROM run r "
        "LEFT JOIN search_query q ON q.run_id = r.id "
        "WHERE r.project = ? AND r.provider = ? AND r.engine = ? AND r.status = 'parsed' ORDER BY r.created_at",
        (project, PROVIDER, ENGINE)).fetchall()
    by_run: dict[str, tuple] = {}
    for r in rows:
        pid, d, toks = by_run.get(r["id"], (r["prompt_id"], r["d"], set()))
        if r["query"]:
            toks |= tokens(r["query"])
        by_run[r["id"]] = (pid, d, toks)
    for pid, d, toks in by_run.values():
        if toks:  # a run where ChatGPT did not search tells us nothing about its searches
            out.setdefault(pid, []).append((d, toks))
    return out


def cited_rate(conn, project: str, since: str) -> dict[str, float]:
    """intent -> share of daily-monitor (Bright Data) ChatGPT answers that cite our site."""
    rows = conn.execute(
        "SELECT r.intent_id i, COUNT(DISTINCT r.id) n, "
        "COUNT(DISTINCT CASE WHEN c.is_target = 1 THEN r.id END) k FROM run r "
        "LEFT JOIN citation c ON c.run_id = r.id WHERE r.project = ? AND r.provider = 'brightdata' "
        "AND r.engine = ? AND r.status = 'parsed' AND r.created_at >= ? GROUP BY r.intent_id",
        (project, ENGINE, since)).fetchall()
    return {r["i"]: r["k"] / r["n"] for r in rows if r["n"]}


def choose(conn, project: str, bank: dict, page_map: dict, plan: dict, day: str) -> tuple[list, list[str]]:
    """-> ([(intent_id, prompt_id, prompt)], notes). Never more than the budget allows."""
    month, notes = day[:7], []
    spent, pending = month_credits(conn, month), month_pending(conn, month)
    est, cap = int(plan["est_credits_per_run"]), int(plan["month_credit_cap"])
    room = max(0, (cap - spent - pending * est) // est)
    n = min(int(plan["runs_per_day"]), room)
    notes.append(f"cloro credits this month: {spent} charged + {pending} pending runs, cap {cap}: {n} runs today")
    if n == 0:
        return [], notes

    value = {k: (v or {}).get("value", 1) for k, v in (page_map.get("questions") or {}).items()}
    gap = cited_rate(conn, project, (date.fromisoformat(day) - timedelta(days=30)).isoformat())
    seen = samples(conn, project)
    today_done = {r["prompt_id"] for r in conn.execute(
        "SELECT prompt_id FROM run WHERE project = ? AND provider = ? AND substr(created_at, 1, 10) = ?",
        (project, PROVIDER, day))}
    rest_after = (date.fromisoformat(day) - timedelta(days=int(plan["rest_days"]))).isoformat()

    fresh, repeat = [], []
    for it in bank["intents"]:
        iid, v = it["id"], value.get(it["id"], 1)
        for idx, prompt in enumerate(it["prompts"]):
            pid = f"{iid}-{idx}"
            if pid in today_done:
                continue
            s = seen.get(pid, [])
            key = (-v, gap.get(iid, 0.0), idx)
            if not s:
                fresh.append((key, (iid, pid, prompt)))
            elif v >= int(plan["repeat_min_value"]):
                settled = len(s) >= 2 and jaccard(s[-1][1], s[-2][1]) >= float(plan["stable_jaccard"])
                if settled and s[-1][0] > rest_after:
                    continue
                repeat.append(((len(s), -v, gap.get(iid, 0.0), idx), (iid, pid, prompt)))
    picked = [p for _, p in sorted(fresh)][:n]
    picked += [p for _, p in sorted(repeat)][: n - len(picked)]
    notes.append(f"{len(fresh)} prompts never sampled, {len(repeat)} open for repeats; today: "
                 + ", ".join(p[1] for p in picked))
    return picked, notes


def plan_day(conn, project: str, cfg: dict, bank: dict, page_map: dict, plan: dict, day: str) -> tuple[str | None, list]:
    picked, notes = choose(conn, project, bank, page_map, plan, day)
    if not picked:
        return None, notes
    label = f"fanout-{ENGINE}-{day}"
    old = conn.execute("SELECT id FROM batch WHERE project = ? AND label = ?", (project, label)).fetchone()
    batch = old["id"] if old else db.create_batch(conn, project, label, {
        "provider": PROVIDER, "engine": ENGINE, "kind": "fanout", "intent_version": str(bank.get("version"))})
    if not old:
        conn.execute("UPDATE batch SET label = ? WHERE id = ?", (label, batch))
        conn.commit()
    for iid, pid, prompt in picked:
        req = RunRequest(project=project, intent_id=iid, prompt_id=pid, prompt=prompt, engine=ENGINE,
                         country=cfg.get("country", "IL"), language=cfg.get("language", "he"))
        db.plan_run(conn, req, PROVIDER, intent_version=str(bank.get("version")), batch_id=batch)
    return batch, notes
