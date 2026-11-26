"""Regular daily measurement. Calibration measured the noise once; this is the series that changes are judged on.

Each engine gets one batch a day, labelled monitor-<engine>-<YYYY-MM-DD>. Planning is idempotent: a rerun adds only the
prompts missing from today's batch, so a crash mid-way never pays for the same prompt twice.
"""
from __future__ import annotations

from collections import Counter

from geo.core import db
from geo.core.schema import RunRequest


def chosen_prompts(bank: dict, variants) -> list[tuple[str, int, str]]:
    out = []
    for it in bank["intents"]:
        idxs = range(len(it["prompts"])) if variants == "all" else [i for i in variants if i < len(it["prompts"])]
        out += [(it["id"], i, it["prompts"][i]) for i in idxs]
    return out


def month_runs(conn, project: str, month: str) -> int:
    """Runs of this month's rounds that can cost money (failed records are free)."""
    return conn.execute(
        "SELECT COUNT(*) n FROM batch b JOIN run r ON r.batch_id = b.id "
        "WHERE b.project = ? AND b.label LIKE 'monitor-%' AND substr(b.label, -10, 7) = ? AND r.status != 'failed'",
        (project, month)).fetchone()["n"]


def plan_round(conn, project: str, cfg: dict, bank: dict, plan: dict, day: str) -> tuple[list[str], list[str]]:
    """Returns (batch ids to run, notes). A round that would pass the monthly cap is not started at all."""
    version, cap = str(bank.get("version")), int(plan["max_runs_per_month"])
    batches, notes = [], []
    for engine, spec in plan["engines"].items():
        label = f"monitor-{engine}-{day}"
        old = conn.execute("SELECT id FROM batch WHERE project = ? AND label = ?", (project, label)).fetchone()
        have = Counter()
        if old:
            have.update(r["prompt_id"] for r in conn.execute("SELECT prompt_id FROM run WHERE batch_id = ?", (old["id"],)))
        missing = []
        for iid, idx, prompt in chosen_prompts(bank, spec.get("variants", "all")):
            pid = f"{iid}-{idx}"
            missing += [(iid, pid, prompt)] * max(0, spec["reps"] - have[pid])
        used = month_runs(conn, project, day[:7])
        if used + len(missing) > cap:
            notes.append(f"{engine}: skipped, {used} + {len(missing)} runs would pass the monthly cap of {cap}")
            continue
        batch = old["id"] if old else db.create_batch(conn, project, label, {
            "provider": spec["provider"], "engine": engine, "kind": "monitor", "intent_version": version,
            "reps": spec["reps"]})
        if not old:
            conn.execute("UPDATE batch SET label = ? WHERE id = ?", (label, batch))  # drop create_batch's random suffix
            conn.commit()
        for iid, pid, prompt in missing:
            req = RunRequest(project=project, intent_id=iid, prompt_id=pid, prompt=prompt, engine=engine,
                             country=cfg.get("country", "IL"), language=cfg.get("language", "he"))
            db.plan_run(conn, req, spec["provider"], intent_version=version, batch_id=batch)
        batches.append(batch)
        notes.append(f"{engine} via {spec['provider']}: {len(missing)} new runs, {used + len(missing)}/{cap} this month")
    return batches, notes
