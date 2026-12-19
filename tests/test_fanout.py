"""The fan-out picker: mapping before repeats, value order, budget cap, settled prompts rest."""
from geo.core import db
from geo.orchestrator.fanout import choose, jaccard, tokens

BANK = {"version": 2, "intents": [
    {"id": "hi", "prompts": ["a0", "a1"]},
    {"id": "lo", "prompts": ["b0"]},
]}
PAGE_MAP = {"questions": {"hi": {"value": 3}, "lo": {"value": 1}}}
PLAN = {"runs_per_day": 2, "est_credits_per_run": 7, "month_credit_cap": 480, "repeat_min_value": 2,
        "stable_jaccard": 0.6, "rest_days": 30}


def _sample(conn, pid, iid, day, query, credits=5):
    conn.execute("INSERT INTO run (id, project, intent_id, prompt_id, prompt, engine, surface, country, language, "
                 "web_search, provider, status, credits, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 (f"{pid}-{day}", "p", iid, pid, "x", "chatgpt", "web", "IL", "he", "auto", "cloro", "parsed",
                  credits, f"{day} 10:00:00"))
    conn.execute("INSERT INTO search_query (run_id, position, query) VALUES (?,?,?)", (f"{pid}-{day}", 1, query))
    conn.commit()


def test_tokens_drop_country_and_year():
    assert tokens("מחשבון מחזור משכנתא בישראל 2026") == {"מחשבון", "מחזור", "משכנתא"}
    assert jaccard({"a", "b"}, {"a", "b"}) == 1.0


def test_mapping_first_by_value():
    conn = db.connect(":memory:")
    picked, _ = choose(conn, "p", BANK, PAGE_MAP, PLAN, "2026-12-20")
    assert [p[1] for p in picked] == ["hi-0", "hi-1"]


def test_budget_cap_stops_runs():
    conn = db.connect(":memory:")
    _sample(conn, "lo-0", "lo", "2026-12-02", "q", credits=475)
    picked, notes = choose(conn, "p", BANK, PAGE_MAP, PLAN, "2026-12-20")
    assert picked == [] and "0 runs today" in notes[0]


def test_settled_prompt_rests_and_low_value_not_repeated():
    conn = db.connect(":memory:")
    for pid in ("hi-0", "hi-1"):
        _sample(conn, pid, "hi", "2026-12-10", "מחשבון מחזור משכנתא")
    _sample(conn, "hi-0", "hi", "2026-12-11", "מחשבון מחזור משכנתא")  # same words twice -> settled
    _sample(conn, "lo-0", "lo", "2026-12-10", "something")
    picked, _ = choose(conn, "p", BANK, PAGE_MAP, PLAN, "2026-12-20")
    assert [p[1] for p in picked] == ["hi-1"]
