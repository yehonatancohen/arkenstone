"""Daily ChatGPT fan-out round on cloro (see geo/orchestrator/fanout.py).

  python scripts/fanout.py --project tachles-mashkanta --dry   # what today would sample, no calls
  python scripts/fanout.py --project tachles-mashkanta         # run or resume today's round
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from geo.core import db  # noqa: E402
from geo.orchestrator.fanout import choose, plan_day  # noqa: E402
from geo.orchestrator.run import collect_planned, run_until_done  # noqa: E402


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv(ROOT / ".env")
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", required=True)
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--day", default=date.today().isoformat())
    args = ap.parse_args()

    pdir = ROOT / "projects" / args.project
    load = lambda f: yaml.safe_load((pdir / f).read_text(encoding="utf-8"))  # noqa: E731
    cfg, bank, page_map, plan = load("project.yaml"), load("intents.yaml"), load("page_map.yaml"), load("fanout.yaml")
    conn = db.connect(str(ROOT / "data" / "geo.db"))

    if args.dry:
        _, notes = choose(conn, args.project, bank, page_map, plan, args.day)
        print("\n".join(notes))
        return
    batch, notes = plan_day(conn, args.project, cfg, bank, page_map, plan, args.day)
    print("\n".join(notes), flush=True)
    if not batch:
        return
    print(f"{batch}: submitted {collect_planned(conn, args.project, batch, workers=1)}", flush=True)
    out = run_until_done(conn, cfg, args.project, batch, workers=1, poll_every=20,
                         progress=lambda row, err: err and print(f"  fail: {str(err)[:160]}", flush=True))
    print(f"{batch}: {json.dumps(out)}", flush=True)
    for r in conn.execute("SELECT r.prompt, q.query FROM run r JOIN search_query q ON q.run_id = r.id "
                          "WHERE r.batch_id = ? ORDER BY r.prompt, q.position", (batch,)):
        print(f"  {r['prompt']}  ->  {r['query']}")


if __name__ == "__main__":
    main()
