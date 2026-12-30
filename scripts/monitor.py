"""Daily measurement for a project with a monitor.yaml.

  python scripts/monitor.py --project tachles-mashkanta --dry   # what today's round would do, no calls
  python scripts/monitor.py --project tachles-mashkanta         # run or resume today's round
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("BRIGHTDATA_LEDGER", str(ROOT / "data" / "brightdata_calls.jsonl"))

from geo.core import db  # noqa: E402
from geo.orchestrator.monitor import chosen_prompts, guard_note, month_runs, plan_round  # noqa: E402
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
    cfg = yaml.safe_load((pdir / "project.yaml").read_text(encoding="utf-8"))
    plan = yaml.safe_load((pdir / "monitor.yaml").read_text(encoding="utf-8"))
    bank = yaml.safe_load((pdir / "intents.yaml").read_text(encoding="utf-8"))
    conn = db.connect(str(ROOT / "data" / "geo.db"))

    if args.dry:
        used = month_runs(conn, args.project, args.day[:7])
        for e, spec in plan["engines"].items():
            n = len(chosen_prompts(bank, spec.get("variants", "all"))) * spec["reps"]
            if waits := guard_note(e, spec):
                print(waits)
                continue
            print(f"{e} via {spec['provider']}: {n} runs a day. Used this month: {used}/{plan['max_runs_per_month']}")
        return

    batches, notes = plan_round(conn, args.project, cfg, bank, plan, args.day)
    for note in notes:
        print(note, flush=True)
    for b in batches:
        print(f"{b}: submitted {collect_planned(conn, args.project, b, workers=4)}", flush=True)
    for b in batches:
        out = run_until_done(conn, cfg, args.project, b, workers=4, poll_every=20,
                             progress=lambda row, err: err and print(f"  {row['engine']} fail: {str(err)[:120]}",
                                                                     flush=True))
        print(f"{b}: {json.dumps(out)}", flush=True)


if __name__ == "__main__":
    main()
