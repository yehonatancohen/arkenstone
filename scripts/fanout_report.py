"""Weekly fan-out report: what ChatGPT searches for each intent, and whether our page can be found for it.

For each intent with cloro samples:
- the searches (deduplicated, with how often each was seen) and the words that recur in most samples;
- the page that should answer (page_map.yaml) and which recurring words are missing from its title, meta
  description, H1 and first paragraphs (fetched live);
- Google: the closest Search Console query we already get impressions for, and its position. No impressions at all
  means Google does not show us for anything like that search, so ChatGPT (which reads search results) cannot find us.
Pages changed in the last 8 days are marked LOCKED: their measurement window is still open.

  python scripts/fanout_report.py --project tachles-mashkanta [--days 60]
Writes projects/<project>/findings/fanout-<date>.md and prints the path.
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sys
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from geo.core import db  # noqa: E402
from geo.orchestrator.fanout import cited_rate, jaccard, tokens  # noqa: E402

PREFIX = "הבלמוכש"


def present(tok: str, text: str) -> bool:
    if tok in text:
        return True
    return len(tok) > 3 and tok[0] in PREFIX and tok[1:] in text


def page_text(url: str) -> dict:
    try:
        r = httpx.get(url, timeout=30, follow_redirects=True, headers={"User-Agent": "arkenstone-report"})
        h = r.text
    except httpx.HTTPError as e:
        return {"error": str(e)}
    pick = lambda pat: html.unescape(re.sub(r"<[^>]+>", " ", (re.search(pat, h, re.S | re.I) or [None, ""])[1])).strip()  # noqa: E731
    body = re.sub(r"<(script|style|nav|header|footer)[^>]*>.*?</\1>", " ", h, flags=re.S | re.I)
    paras = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", p)) for p in re.findall(r"<p[^>]*>(.*?)</p>", body, re.S)[:4])
    return {"status": r.status_code, "title": pick(r"<title>(.*?)</title>"),
            "description": pick(r'<meta name="description" content="([^"]*)"'),
            "h1": pick(r"<h1[^>]*>(.*?)</h1>"), "lead": re.sub(r"\s+", " ", paras)[:700]}


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", required=True)
    ap.add_argument("--days", type=int, default=60)
    args = ap.parse_args()
    pdir = ROOT / "projects" / args.project
    load = lambda f: yaml.safe_load((pdir / f).read_text(encoding="utf-8"))  # noqa: E731
    cfg, page_map = load("project.yaml"), load("page_map.yaml")
    site = "https://" + cfg.get("domain", cfg.get("target_domain", "tachles-mashkanta.co.il")).strip("/")
    conn = db.connect(str(ROOT / "data" / "geo.db"))
    today = date.today()
    since = (today - timedelta(days=args.days)).isoformat()

    rows = conn.execute(
        "SELECT r.id, r.intent_id, r.prompt, substr(r.created_at,1,10) d, q.query FROM run r "
        "JOIN search_query q ON q.run_id = r.id WHERE r.project = ? AND r.provider = 'cloro' AND r.engine = 'chatgpt' "
        "AND r.status = 'parsed' AND r.created_at >= ? ORDER BY r.created_at, q.position", (args.project, since)).fetchall()
    by_intent: dict[str, dict] = {}
    for r in rows:
        it = by_intent.setdefault(r["intent_id"], {"runs": {}, "queries": Counter()})
        it["runs"].setdefault(r["id"], set()).update(tokens(r["query"]))
        it["queries"][r["query"]] += 1

    snap = conn.execute("SELECT raw_json FROM site_snapshot WHERE project = ? AND kind = 'metrics' "
                        "ORDER BY rowid DESC LIMIT 1", (args.project,)).fetchone()
    gsc = json.loads(snap["raw_json"]).get("gsc", []) if snap else []
    cited = cited_rate(conn, args.project, (today - timedelta(days=30)).isoformat())
    locked_after = datetime.now() - timedelta(days=8)
    locked = {c["page"]: c["shippedAt"] for c in page_map.get("manual_changes") or []
              if datetime.fromisoformat(str(c["shippedAt"])) > locked_after}
    value = {k: (v or {}).get("value", 1) for k, v in page_map["questions"].items()}

    out = [f"# Fan-out report, {today.isoformat()}", "",
           f"cloro ChatGPT samples from the last {args.days} days: {sum(len(v['runs']) for v in by_intent.values())} "
           f"answers with searches, {len(by_intent)} of {len(value)} intents. Cited share = daily Bright Data monitor, "
           "last 30 days. Words = tokens that appear in at least half of an intent's samples.", ""]
    order = sorted(by_intent, key=lambda i: (-value.get(i, 1), cited.get(i, 0)))
    for iid in order:
        it = by_intent[iid]
        n = len(it["runs"])
        freq = Counter(t for toks in it["runs"].values() for t in toks)
        recurring = [t for t, c in freq.most_common() if c >= max(1, n / 2)][:12]
        pm = page_map["questions"].get(iid) or {}
        page = pm.get("page")
        out += [f"## {iid}  (value {value.get(iid, 1)}, cited {cited.get(iid, 0):.0%}, {n} samples)", ""]
        out += [f"- `{q}`" + (f" ×{c}" if c > 1 else "") for q, c in it["queries"].most_common(8)]
        english = sum(c for q, c in it["queries"].items() if not re.search(r"[֐-׿]", q))
        if english:
            out.append(f"- {english} of {sum(it['queries'].values())} searches are in English: "
                       f"alt pages {pm.get('alt_pages') or 'none'}")
        out += ["", f"Recurring words: {', '.join(recurring) or '-'}"]
        if not page:
            out += ["", "**No Hebrew page answers this intent.** Candidate for a new page.", ""]
            continue
        p = page_text(site + page)
        if "error" in p:
            out += ["", f"Page {page}: fetch failed ({p['error']})", ""]
            continue
        text = " ".join([p["title"], p["description"], p["h1"], p["lead"]]).lower()
        missing = [t for t in recurring if not present(t, text)]
        out += ["", f"Page `{page}`" + (f" **LOCKED** (changed {locked[page]})" if page in locked else ""),
                f"- title: {p['title']}", f"- h1: {p['h1']}", f"- description: {p['description']}",
                f"- recurring words missing from title/description/h1/first paragraphs: **{', '.join(missing) or 'none'}**"]
        best = []
        for q in it["queries"]:
            qt = tokens(q)
            for g in gsc:
                s = jaccard(qt, tokens(g["query"]))
                if s > 0:
                    best.append((s, g))
        best.sort(key=lambda x: (-x[0], x[1]["avg_position"]))
        if best:
            s, g = best[0]
            out.append(f"- Google: closest query we get impressions for: `{g['query']}` on {g['page'].replace(site, '')}, "
                       f"position {g['avg_position']}, {g['impressions']} impressions (overlap {s:.0%})")
        else:
            out.append("- Google: **no impressions for anything like these searches**: ChatGPT cannot find us here")
        out.append("")
    if locked:
        out += ["## Locked pages (changed in the last 8 days, do not touch)", ""] + [f"- {k} ({v})" for k, v in locked.items()]
    dest = pdir / "findings" / f"fanout-{today.isoformat()}.md"
    dest.parent.mkdir(exist_ok=True)
    dest.write_text("\n".join(out) + "\n", encoding="utf-8")
    print(dest)


if __name__ == "__main__":
    main()
