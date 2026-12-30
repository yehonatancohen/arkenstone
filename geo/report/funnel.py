"""Visibility funnel per engine: searched -> target read -> target cited -> target named (rule 8).

Each stage is a rate over the runs where that stage is KNOWN, with a Wilson interval; runs where it is
unknown (engine does not expose it) are counted separately, never assumed. Also lists who wins each stage.
"""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from geo.estimator.rates import wilson
from geo.report import breaks
from geo.report.calibration import most_common, stage_sets
from geo.report.site_loop import MIN_DAYS


@dataclass
class Stage:
    name: str
    hits: int = 0
    known: int = 0
    unknown: int = 0

    def rate(self):
        return wilson(self.hits, self.known)


@dataclass
class EngineFunnel:
    engine: str
    runs: int = 0
    stages: dict[str, Stage] = field(default_factory=dict)
    params: set[str] = field(default_factory=set)
    read_since: str | None = None  # reads count only from this day; None = from every run
    cited_since: str | None = None  # citations count only from this day (citation break); None = from every run
    cited_short: bool = False  # too few days since that break: cannot tell
    read_pages: list[int] = field(default_factory=list)
    top_read: Counter = field(default_factory=Counter)
    top_cited: Counter = field(default_factory=Counter)
    top_named: Counter = field(default_factory=Counter)


STAGES = ("searched", "read", "cited", "named")


def build(conn, batch_ids: list[str], target_domain: str,
          read_breaks: dict[tuple[str, str], list[str]] | None = None,
          citation_breaks: dict[tuple[str, str], list[str]] | None = None) -> dict[str, EngineFunnel]:
    """read_breaks: (engine, provider) -> days its report of pages read changed (breaks.by_series). Reads from before the
    latest one are a different measurement and count as unknown. citation_breaks does the same for the cited stage, which
    is left empty (cited_short) with under MIN_DAYS days since the break. The other stages use every run."""
    q = ",".join("?" * len(batch_ids))
    rows = conn.execute(f"SELECT id, batch_id, engine, provider, surface, country, intent_version, params_json, "
                        f"created_at, normalized_json "
                        f"FROM run WHERE batch_id IN ({q}) AND status = 'parsed'", batch_ids).fetchall()
    labels = dict(conn.execute(f"SELECT id, label FROM batch WHERE id IN ({q})", batch_ids).fetchall())

    def day(r):  # daily batches end with their day; others (explore, smoke) have only the time the run was made
        tail = (labels.get(r["batch_id"]) or "")[-10:]
        return tail if re.fullmatch(r"\d{4}-\d\d-\d\d", tail) else (r["created_at"] or "")[:10]

    days = defaultdict(set)
    for r in rows:
        days[(r["engine"], r["provider"])].add(day(r))
    since = {k: breaks.since(v, (read_breaks or {}).get(k)) for k, v in days.items()}
    cite = {k: breaks.citation_window(v, (citation_breaks or {}).get(k), MIN_DAYS) for k, v in days.items()}
    out: dict[str, EngineFunnel] = {}
    for r in rows:
        f = out.setdefault(r["engine"], EngineFunnel(r["engine"], stages={s: Stage(s) for s in STAGES}))
        f.runs += 1
        f.params.add(f"{r['provider']} {r['surface']} {r['country']} {r['intent_version']} {r['params_json'] or '{}'}")
        n = json.loads(r["normalized_json"])
        rid = r["id"]
        start = since[(r["engine"], r["provider"])]
        if start:
            f.read_since = max(f.read_since or "", start)
        readable = not start or day(r) >= start
        cite_start, short = cite[(r["engine"], r["provider"])]
        if cite_start:
            f.cited_since = max(f.cited_since or "", cite_start)
            f.cited_short = f.cited_short or short
        citable = not short and (not cite_start or day(r) >= cite_start)

        def add(stage, value):
            st = f.stages[stage]
            if value is None:
                st.unknown += 1
            else:
                st.known += 1
                st.hits += int(bool(value))

        add("searched", n.get("web_search_triggered"))

        # Never use retrieval.position as a reading order (no "average position"): the provider lists cited pages
        # first (396 of 396 answers with both kinds since 2026-12-16), so it only restates whether a page was cited.
        ret = conn.execute("SELECT domain FROM retrieval WHERE run_id = ?", (rid,)).fetchall()
        if n.get("retrieved") is not None:
            add("read", any(x["domain"] == target_domain for x in ret) if readable else None)
            if readable:
                f.read_pages.append(len(ret))
                for d in {x["domain"] for x in ret}:
                    f.top_read[d] += 1
        else:
            add("read", None)
        cited = stage_sets(conn, r)["cited"] if citable else None
        add("cited", None if cited is None else target_domain in cited)
        for d in cited or ():
            f.top_cited[d] += 1

        named_alias = conn.execute("SELECT entity, is_target FROM mention WHERE run_id = ?", (rid,)).fetchall()
        named_engine = conn.execute("SELECT name, is_target FROM engine_entity WHERE run_id = ?", (rid,)).fetchall()
        add("named", n.get("answer_text") is not None and
            (any(x["is_target"] for x in named_alias) or any(x["is_target"] for x in named_engine)))
        for name in {x["entity"] for x in named_alias} | {x["name"] for x in named_engine}:
            f.top_named[name] += 1
    return out


LABEL = {"searched": "חיפש באינטרנט", "read": "קרא את האתר", "cited": "ציטט (קישר)", "named": "הזכיר בשם"}


def render(funnels: dict[str, EngineFunnel], target_name: str) -> str:
    lines = []
    for f in funnels.values():
        lines.append(f"\n{target_name} | {f.engine} | {f.runs} ריצות")
        if len(f.params) > 1:
            lines.append("  ⚠ מעורבבות ריצות עם הגדרות שונות, לא להשוות כמדידה אחת:")
            lines.extend(f"     {p}" for p in sorted(f.params))
        prev = None
        drops = []
        for s in STAGES:
            st = f.stages[s]
            if s == "cited" and f.cited_short:
                lines.append(f"  {LABEL[s]:<14} אי אפשר לדעת (פחות מ־{MIN_DAYS} ימים מאז {f.cited_since})")
                prev = None
                continue
            if st.known == 0:
                lines.append(f"  {LABEL[s]:<14} לא ידוע (הצ'אט לא חושף)")
                continue
            p, lo, hi = st.rate()
            extra = f"  +{st.unknown} לא ידוע" if st.unknown else ""
            if s == "read" and f.read_since:
                extra += f"  (רק מ־{f.read_since})"
            if s == "cited" and f.cited_since:
                extra += f"  (רק מ־{f.cited_since})"
            lines.append(f"  {LABEL[s]:<14} {st.hits}/{st.known}  {p:4.0%}  ({lo:.0%}–{hi:.0%}){extra}")
            if prev is not None and not (f.read_since or f.cited_since):  # with them, the stages cover different days: no drop to compare
                drops.append((prev - p, s))
            prev = p
        if drops:
            d, s = max(drops)
            if d > 0:
                lines.append(f"  → הנפילה הגדולה: לפני '{LABEL[s]}' (ירידה של {d:.0%})")
        for label, c in (("נקראו הכי הרבה", f.top_read), ("צוטטו הכי הרבה", f.top_cited),
                         ("הוזכרו בשם", f.top_named)):
            if c:
                n = len(f.read_pages) if c is f.top_read else f.stages["cited"].known if c is f.top_cited else f.runs
                lines.append(f"  {label}: " + ", ".join(f"{k} {v}/{n}" for k, v in most_common(c, 6)))
    return "\n".join(lines)
