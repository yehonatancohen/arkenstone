"""Daily rounds: the extra engines wait for their switch and a raised call guard, and the configured plans fit inside the free quota."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from geo.core import db
from geo.orchestrator.monitor import chosen_prompts, plan_round

ROOT = Path(__file__).resolve().parents[1]
FREE_RECORDS = 5000      # Bright Data, per month
SEASONAL = 300           # one-off seasonal runs on the same account, as seen in December 2026
BANK = {"version": "1", "intents": [{"id": "i", "prompts": ["a", "b"]}]}
PLAN = {"max_runs_per_month": 100, "engines": {
    "chatgpt": {"provider": "brightdata", "reps": 1},
    "ai_mode": {"provider": "brightdata", "reps": 1, "min_call_guard": 4500}}}


@pytest.mark.parametrize("switch, guard, engines", [(None, None, 1), (None, "5000", 1), ("1", "3000", 1), ("1", "4500", 2)])
def test_extra_engine_waits_for_the_switch_and_the_guard(tmp_path, monkeypatch, switch, guard, engines):
    monkeypatch.delenv("BRIGHTDATA_MAX_CALLS", raising=False)
    monkeypatch.delenv("MEASURE_MORE_ENGINES", raising=False)
    if switch:
        monkeypatch.setenv("MEASURE_MORE_ENGINES", switch)
    if guard:
        monkeypatch.setenv("BRIGHTDATA_MAX_CALLS", guard)
    batches, notes = plan_round(db.connect(str(tmp_path / "t.db")), "p", {}, BANK, PLAN, "2027-01-01")
    assert len(batches) == engines and len(notes) == 2


def _month(guard: int) -> int:
    total = 0
    for plan_file in ROOT.glob("projects/*/monitor.yaml"):
        plan = yaml.safe_load(plan_file.read_text(encoding="utf-8"))
        bank = yaml.safe_load((plan_file.parent / "intents.yaml").read_text(encoding="utf-8"))
        project, all_engines = 0, 0
        for spec in plan["engines"].values():
            n = 31 * spec["reps"] * len(chosen_prompts(bank, spec["variants"]))
            all_engines += n
            if spec.get("min_call_guard", 0) <= guard:
                project += n
        assert all_engines <= plan["max_runs_per_month"]   # else the last days of a month are dropped
        total += project
    return total


def test_configured_plans_fit_the_guard_and_the_free_quota():
    assert _month(3000) + SEASONAL <= 3000                  # as merged, with nothing else changed
    assert _month(4500) + SEASONAL <= 4500 < FREE_RECORDS   # with the guard raised
    assert _month(3000) == 1860 and _month(4500) == 3658
