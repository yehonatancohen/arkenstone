"""The before/after verdict on a site change, and read counts that must not pool across provider reporting breaks."""
from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from geo.core import db
from geo.core.schema import RunRequest
from geo.estimator import clustered
from geo.report import breaks, calibration, funnel, site_loop

SHIP = "2026-12-01"
PM = {"questions": {"i": {"page": "/a/"}}}
CHANGE = [{"id": "c", "description": "d", "page": "/a/", "shippedAt": SHIP + " 07:00:00"}]


def _runs(hit, questions=12, span=14):
    """One answer per question per day; hit(k, offset from the ship day) -> pages of ours that were cited."""
    out = []
    for o in [*range(-span, 0), *range(1, span + 1)]:
        day = str(date.fromisoformat(SHIP) + timedelta(o))
        for k in range(questions):
            pages = set(hit(k, o))
            out.append({"intent": "i", "prompt": f"i-{k}", "day": day, "read": pages, "cited": bool(pages),
                        "cited_pages": pages, "others": set()})
    return out


def _one(runs, **kw):
    return site_loop.evaluate(runs, PM, CHANGE, **kw)[0]


def test_one_question_repeated_daily_is_not_a_rise():
    # after the change one question of twelve cites us every day: 14 answers, but one fact
    row = _one(_runs(lambda k, o: {"/a/"} if k == 0 and o > 0 else ()))
    x0, n0, x1, n1 = (row["cited"][s][f] for s in ("before", "after") for f in ("hits", "n"))
    assert (x0, n0, x1, n1) == (0, 168, 14, 168)
    assert clustered.newcombe(x0, n0, x1, n1)[0] > 0              # the old interval said up
    assert row["cited"]["diff"]["verdict"] == "unclear" and row["cited"]["diff"]["lo"] <= 0


def test_a_rise_across_questions_is_up_and_a_fall_is_down():
    up = _one(_runs(lambda k, o: {"/a/"} if k < 8 and o > 0 and o % 2 else ()))
    down = _one(_runs(lambda k, o: {"/a/"} if k < 8 and o < 0 and o % 2 else ()))
    assert up["cited"]["diff"]["verdict"] == "up" and down["cited"]["diff"]["verdict"] == "down"


def test_changed_page_and_any_page_are_separate():
    row = _one(_runs(lambda k, o: {"/b/"} if o > 0 else ()))
    assert row["cited"]["after"]["hits"] == 0 and row["cited"]["diff"]["verdict"] == "unclear"
    assert row["cited_site"]["after"]["hits"] == 168 and row["cited_site"]["diff"]["verdict"] == "up"


def test_main_result_uses_all_questions_and_any_page_only_the_mapped_ones():
    runs = _runs(lambda k, o: {"/a/"} if o > 0 else ())
    runs += [{**r, "intent": "j", "prompt": "j" + r["prompt"], "read": set(), "cited": False, "cited_pages": set()}
             for r in runs]
    pm = {"questions": {"i": {"page": "/a/"}, "j": {"page": "/b/"}}}
    row = site_loop.evaluate(runs, pm, CHANGE)[0]
    assert row["cited"]["after"]["n"] == row["read"]["after"]["n"] == 336 and row["cited"]["questions"] == 24
    assert row["cited_site"]["after"]["n"] == 168 and row["cited_site"]["questions"] == 12


@pytest.mark.parametrize("mapped, shipped", [({"page": "/a"}, "/a/"), ({"page": "/a/"}, "/a"),
                                             ({"page": "/z/", "alt_pages": ["/a"]}, "/a")])
def test_configured_page_without_final_slash_still_matches(mapped, shipped):
    runs = _runs(lambda k, o: {"/a/"} if o > 0 else ())
    row = site_loop.evaluate(runs, {"questions": {"i": mapped}}, [{**CHANGE[0], "page": shipped}])[0]
    assert row["page"] == "/a/" and row["status"] == "measured" and row["cited"]["after"]["hits"] == 168


def test_site_page_uses_the_read_breaks_of_a_project_without_monitoring(tmp_path, monkeypatch):
    from geo.web import data
    seen = []
    monkeypatch.setattr(data.site_loop, "questions", lambda *a: seen.append(a[5]) or [])
    p = {"id": "x", "cfg": {"domain": "x.co.il"}, "bank": {}, "page_map": {}, "monitor": None,
         "plan": {"engines": {"chatgpt": {"provider": "b", "read_breaks": ["2026-11-18"]}}}}
    data._cache.clear()
    conn = db.connect(str(tmp_path / "s.db"))
    data.site_report(conn, p)
    conn.close()
    data._cache.clear()
    assert seen == [["2026-11-18"]]


def test_window_stops_at_14_days():
    # everything was cited until 15 days before, and again from 15 days after: outside the comparison
    row = _one(_runs(lambda k, o: {"/a/"} if abs(o) > 14 else (), span=25))
    assert (row["days_before"], row["days_after"]) == (14, 14)
    assert row["cited"]["before"]["hits"] == row["cited"]["after"]["hits"] == 0
    assert _one(_runs(lambda k, o: (), span=7))["status"] == "waiting"


def test_too_few_questions_never_gives_a_direction():
    hit = lambda k, o: {"/a/"} if o > 0 else ()  # noqa: E731
    few, enough = _one(_runs(hit, clustered.MIN_QUESTIONS - 1)), _one(_runs(hit, clustered.MIN_QUESTIONS))
    assert few["cited"]["diff"] == {"d": 1.0, "lo": None, "hi": None, "verdict": "cannot_tell"}
    assert enough["cited"]["diff"]["verdict"] == "up"


def test_interval_repeats_and_is_never_narrower_than_the_independent_one():
    runs = _runs(lambda k, o: {"/a/"} if (k * 7 + o) % 5 == 0 and o > 0 else ())
    assert _one(runs) == _one(list(reversed(runs)))
    none = _one(_runs(lambda k, o: ()))["cited"]["diff"]
    assert none["lo"] < 0 < none["hi"]                            # no hits at all is not proof of exactly no change


def test_question_asked_on_one_side_only_is_left_out():
    got = clustered.compare([("a", False), ("old", True)], [("a", False), ("new", True)])
    assert got["questions"] == 1 and got["before"]["hits"] == got["after"]["hits"] == 0


def test_cited_page_is_unknown_when_only_sites_were_reported():
    runs = _runs(lambda k, o: {"/a/"} if o > 0 else ())
    assert _one(runs, pages_from="2026-11-17")["cited"]           # the window starts on 17 Nov
    row = _one(runs, pages_from="2026-11-18")
    assert row["cited"] is None and row["cited_site"]["diff"]["verdict"] == "up"


def test_question_reads_count_only_since_the_latest_break():
    bank = {"intents": [{"id": "i", "prompts": ["ש"]}, {"id": "j", "prompts": ["ת"]}]}
    pm = {"questions": {"i": {"page": "/a/"}, "j": {"page": "/b/"}}}
    runs = _runs(lambda k, o: {"/a/"}, questions=1)
    runs += [{**r, "intent": "j", "prompt": "j-0"} for r in runs if r["day"] < "2026-12-05"]
    q = {x["id"]: x for x in site_loop.questions(runs, pm, bank, None, [], ["2026-11-20", "2026-12-05", "2027-01-01"])}
    assert q["i"]["read_since"] == "2026-12-05" and (q["i"]["read"]["hits"], q["i"]["read"]["n"]) == (11, 11)
    assert q["i"]["cited"]["n"] == 28                             # citations are not affected
    assert q["j"]["read"]["n"] == 0 and q["j"]["read"]["p"] is None   # nothing since the break: unknown, not zero


def test_breaks():
    plan = {"engines": {"chatgpt": {"provider": "b", "read_breaks": ["2026-11-18"]}, "gemini": {"provider": "b"}}}
    assert breaks.by_series(plan, None) == {("chatgpt", "b"): ["2026-11-18"]}
    assert breaks.since([], ["2026-12-16"]) is None
    assert breaks.since(["2026-12-15"], ["2026-11-18", "2026-12-16"]) == "2026-11-18"
    assert breaks.since(["2026-12-16"], ["2026-11-18", "2026-12-16"]) == "2026-12-16"
    assert breaks.crosses(["2026-12-15", "2026-12-16"], ["2026-12-16"])
    assert not breaks.crosses(["2026-12-16", "2026-12-17"], ["2026-12-16"])


def test_funnel_and_domain_share_use_reads_since_the_break(tmp_path):
    from geo.web import data
    conn = db.connect(str(tmp_path / "f.db"))
    ids = []
    for day in ("2026-12-14", "2026-12-15", "2026-12-16"):
        b = db.create_batch(conn, "p", f"monitor-chatgpt-{day}", {})
        ids.append(b)
        rid = db.plan_run(conn, RunRequest(project="p", intent_id="i", prompt_id="i-0", prompt="ש", engine="chatgpt"),
                          "brightdata", "2", b)
        page = [{"url": "https://x.co.il/a/", "domain": "x.co.il"}]
        db.set_status(conn, rid, "parsed", normalized_json=json.dumps(
            {"answer_text": "ת", "web_search_triggered": True, "sources": page, "retrieved": page}))
        conn.execute("INSERT INTO retrieval VALUES (?,?,?,?,?,?,?,?)", (rid, "x.co.il", page[0]["url"], 1, 1, 1, "", None))
    conn.commit()
    got = funnel.build(conn, ids, "x.co.il", {("chatgpt", "brightdata"): ["2026-12-16"]})["chatgpt"]
    assert got.read_since == "2026-12-16"
    assert (got.stages["read"].hits, got.stages["read"].known, got.stages["read"].unknown) == (1, 1, 2)
    assert got.stages["cited"].known == 3 and got.top_read["x.co.il"] == 1
    assert "רק מ־2026-12-16" in funnel.render({"chatgpt": got}, "X")
    assert next(r for r in data.funnel_rows(got) if r["stage"] == "read")["since"] == "2026-12-16"
    other = funnel.build(conn, ids, "x.co.il", {("chatgpt", "cloro"): ["2026-12-16"]})["chatgpt"]
    assert other.read_since is None and other.stages["read"].known == 3   # a break belongs to one provider

    per = [{"day": d, "cited": {"x.co.il"}, "read": {"x.co.il"}} for d in ("2026-12-15", "2026-12-16")]
    cell = data._domain_matrix([{"engine": "chatgpt", "_per": per, "read_since": "2026-12-16"}], "x.co.il", ["x.co.il"])
    assert cell[0]["by"]["chatgpt"]["read"]["n"] == 1 and cell[0]["by"]["chatgpt"]["cited"]["n"] == 2
    assert cell[0]["by"]["chatgpt"]["read_since"] == "2026-12-16"
    conn.close()


# SHIP is 1 Dec; _runs gives 14 days each side, 17 Nov to 15 Dec.
@pytest.mark.parametrize("brk, days, status", [
    ("2026-12-10", (14, 8), "measured"),     # ends the day before the break: exactly MIN_DAYS left
    ("2026-12-09", (14, 7), "cannot_tell"),
    ("2026-11-23", (8, 14), "measured"),     # starts at a break before the ship day
    ("2026-11-24", (7, 14), "cannot_tell"),
    (SHIP, (0, 14), "cannot_tell"),          # the break is the ship day itself: nothing comparable before
    ("2026-12-16", (14, 14), "measured"),    # first day after the window
])
def test_a_citation_window_never_crosses_a_citation_break(brk, days, status):
    # cited only on the far side of the break: a window that crossed it would count those answers
    b = (date.fromisoformat(brk) - date.fromisoformat(SHIP)).days
    row = _one(_runs(lambda k, o: {"/a/"} if (o >= b if b > 0 else o < b) else ()), citation_breaks=[brk])
    assert ((row["days_before"], row["days_after"]), row["status"]) == (days, status)
    if status == "cannot_tell":
        assert row["cited"] is row["cited_site"] is row["others"] is None
    else:
        assert row["cited"]["before"]["hits"] == row["cited"]["after"]["hits"] == 0
        assert row["others"]["ours"] == [(0, 12 * days[0]), (0, 12 * days[1])]
    assert row["read"]["before"]["n"] == row["read"]["after"]["n"] == 168      # reads keep the whole window


def test_a_recent_change_beside_a_break_is_waiting_only_if_waiting_can_help():
    runs = [r for r in _runs(lambda k, o: ()) if r["day"] <= "2026-12-04"]
    assert _one(runs)["status"] == _one(runs, citation_breaks=["2026-11-18"])["status"] == "waiting"
    assert _one(runs, citation_breaks=["2026-11-28"])["status"] == "cannot_tell"


def test_other_sites_are_compared_over_every_question():
    runs = _runs(lambda k, o: {"/a/"} if o > 0 else ())
    runs += [{**r, "intent": "j", "prompt": "j" + r["prompt"], "cited": False} for r in runs]
    row = site_loop.evaluate(runs, PM, CHANGE)[0]
    assert row["cited_site"]["after"]["n"] == 168 and row["others"]["ours"] == [(0, 336), (168, 336)]


def test_citation_breaks_reach_the_verdicts(monkeypatch):
    from geo.web import data
    seen = []
    monkeypatch.setattr(data.site_loop, "evaluate", lambda *a: seen.append(a[-1]) or [])
    p = data.project("tachles-mashkanta")
    spec = p["monitor"]["engines"]["chatgpt"]
    assert breaks.by_series(p["plan"], p["monitor"], key="citation_breaks")[("chatgpt", spec["provider"])] == spec["citation_breaks"]
    data._cache.clear()
    conn = db.connect(":memory:")
    data.site_report(conn, p)
    conn.close()
    data._cache.clear()
    assert seen == [spec["citation_breaks"]] and "2026-12-18" in seen[0]


def test_an_answer_without_a_source_list_is_unknown_not_uncited(tmp_path):
    conn = db.connect(str(tmp_path / "t.db"))
    batch = db.create_batch(conn, "p", "x", {})
    conn.execute("UPDATE batch SET label = 'monitor-chatgpt-2026-12-01' WHERE id = ?", (batch,))
    cases = {"none": (None, 0), "listed": ([], 0), "marked": (None, 1)}   # prompt -> (sources, a page marked cited)
    for name, (sources, cited) in cases.items():
        run = db.plan_run(conn, RunRequest(project="p", intent_id="i", prompt_id=name, prompt=name, engine="chatgpt"),
                          "b", batch_id=batch)
        conn.execute("UPDATE run SET status = 'parsed', normalized_json = ? WHERE id = ?",
                     (json.dumps({"sources": sources}), run))
        conn.execute("INSERT INTO retrieval (run_id, domain, url, cited, is_target) VALUES (?, 'o.com', NULL, ?, 0)",
                     (run, cited))
    conn.commit()
    runs = site_loop.ai_runs(conn, "p", "me.com")
    assert {r["prompt"]: r["cited"] for r in runs} == {"none": None, "listed": False, "marked": False}
    q = site_loop.questions(runs, PM, {"intents": [{"id": "i", "prompts": ["q"]}]}, None, [])[0]
    assert q["cited"]["n"] == 2 and q["read"]["n"] == 3


def test_unknown_citations_leave_the_verdict_counts():
    runs = _runs(lambda k, o: {"/a/"} if o > 0 else ())
    for r in runs:
        if r["prompt"] == "i-0":
            r.update(cited=None, cited_pages=set())
    row = _one(runs)
    assert row["cited"]["after"]["n"] == row["cited_site"]["after"]["n"] == 154 and row["read"]["after"]["n"] == 168
    assert row["others"]["ours"][1] == (154, 154)


def _cite_db(path, days, sources="listed"):
    conn = db.connect(str(path))
    ids = []
    for day, domain in days:
        b = db.create_batch(conn, "p", "x", {})
        conn.execute("UPDATE batch SET label = ? WHERE id = ?", (f"monitor-chatgpt-{day}", b))
        ids.append(b)
        rid = db.plan_run(conn, RunRequest(project="p", intent_id="i", prompt_id="i-0", prompt="ש", engine="chatgpt"),
                          "brightdata", "2", b)
        page = {"url": f"https://{domain}/a/", "domain": domain} if domain else None
        db.set_status(conn, rid, "parsed", normalized_json=json.dumps(
            {"answer_text": "ת", "sources": [page] if domain else None, "retrieved": [page] if domain else []}))
        if domain:
            conn.execute("INSERT INTO retrieval VALUES (?,?,?,?,?,?,?,?)", (rid, domain, page["url"], 1, 1, 1, "", None))
    conn.commit()
    return conn, ids


def test_the_funnel_reports_no_read_position(tmp_path):
    conn, ids = _cite_db(tmp_path / "f.db", [("2026-12-20", "me.com")])
    text = funnel.render(funnel.build(conn, ids, "me.com"), "X")
    assert "מקום ממוצע" not in text and "1/1" in text


def test_an_unknown_citation_list_is_not_counted_as_not_citing_us(tmp_path):
    conn, ids = _cite_db(tmp_path / "f.db", [("2026-12-20", "me.com"), ("2026-12-21", None)])
    got = funnel.build(conn, ids, "me.com")["chatgpt"]
    cited = got.stages["cited"]
    assert (cited.hits, cited.known, cited.unknown) == (1, 1, 1)
    assert "me.com 1/1" in funnel.render({"chatgpt": got}, "X").split("צוטטו הכי הרבה")[1]
    rows = conn.execute("SELECT id, normalized_json FROM run ORDER BY rowid").fetchall()
    assert sorted((calibration.stage_sets(conn, r)["cited"] for r in rows), key=str) == [None, {"me.com"}]


def test_pooled_citations_start_at_the_latest_citation_break(tmp_path):
    old = [(f"2026-12-{d:02}", "other.com") for d in range(10, 18)]
    new = [(f"2026-12-{d:02}", "me.com") for d in range(18, 26)]
    conn, ids = _cite_db(tmp_path / "f.db", old + new)
    brk = {("chatgpt", "brightdata"): ["2026-12-18"]}
    got = funnel.build(conn, ids, "me.com", citation_breaks=brk)["chatgpt"]
    assert got.cited_since == "2026-12-18" and not got.cited_short
    assert (got.stages["cited"].hits, got.stages["cited"].known) == (8, 8) and "other.com" not in got.top_cited
    short = funnel.build(conn, ids[:-1], "me.com", citation_breaks=brk)["chatgpt"]
    assert short.cited_short and short.stages["cited"].known == 0 and not short.top_cited
    assert "אי אפשר לדעת" in funnel.render({"chatgpt": short}, "X")
    # a break no measured day has reached yet hides nothing: the older days are all there is
    later = funnel.build(conn, ids, "me.com", citation_breaks={("chatgpt", "brightdata"): ["2026-12-30"]})["chatgpt"]
    assert not later.cited_short and later.stages["cited"].known == 16


@pytest.mark.parametrize("days_since", [7, 8])
def test_client_page_counts_citations_since_the_break(tmp_path, days_since):
    from geo.web import data
    from geo.web.app import create_app
    p = data.project("tachles-mashkanta")
    me = p["cfg"]["domain"]
    days = [("2026-12-16", "other.com"), ("2026-12-17", "other.com")]
    days += [(f"2026-12-{18 + i}", me) for i in range(days_since)]
    conn, _ = _cite_db(tmp_path / "c.db", days)
    conn.execute("UPDATE run SET project = ?", (p["id"],))
    conn.execute("UPDATE batch SET project = ?", (p["id"],))
    conn.commit()
    conn.close()
    data._cache.clear()
    e = next(x for x in data.client_report(data.connect_ro(tmp_path / "c.db"), p)["engines"] if x["engine"] == "chatgpt")
    html = create_app(tmp_path / "c.db").test_client().get(f"/client/{p['id']}").get_data(as_text=True)
    data._cache.clear()
    assert e["cite_since"] == "2026-12-18" and "מאז" in html
    if days_since < 8:
        assert e["cite_short"] and e["rank"] is None and not e["top_cited"] and e["recent_cited"]["n"] == 0
        assert "אי אפשר לדעת" in html
    else:
        assert e["top_cited"] == [(me, 8)] and e["rank"] == 1
        assert e["recent_cited"]["hits"] == e["recent_cited"]["n"] == 7
        assert e["grid"][0]["cited"]["n"] == 8 and e["grid"][0]["best"] is None


def test_question_citations_start_at_the_break_but_a_citation_is_never_forgotten():
    runs = [{**r, "others": {"old.com"} if r["day"] < "2026-12-05" else {"b.com", "a.com"},
             "cited": r["cited"] and r["day"] < "2026-12-05"} for r in _runs(lambda k, o: {"/a/"})]
    bank = {"intents": [{"id": "i", "prompts": ["ש"]}]}
    q = site_loop.questions(runs, PM, bank, None, [], citation_breaks=["2026-12-05"])[0]
    assert q["cited"]["hits"] == 0 < q["cited"]["n"] < len(runs) and q["stage"] == "cited"
    assert q["rival"] == "a.com" and q["cite_since"] == "2026-12-05"   # a tie goes by name


def test_a_break_nobody_measured_after_hides_nothing():
    assert breaks.citation_window(["2026-11-15", "2026-11-19"], ["2026-12-26"], 8) == (None, False)
    assert breaks.citation_window(["2026-11-19", "2026-12-26"], ["2026-12-26"], 8) == ("2026-12-26", True)
