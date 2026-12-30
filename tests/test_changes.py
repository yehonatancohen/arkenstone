"""The detector of engine and provider changes, and our change against other sites."""
from __future__ import annotations

import json
import random
from datetime import date, timedelta

from geo.core import db
from geo.core.schema import RunRequest
from geo.report import changes, site_loop


def _rows(days=20, questions=20, edit=lambda k, d, r: r, seed=1):
    """Noisy but steady answers: each question has its own four sites and cites two of them each day."""
    rng, out = random.Random(seed), []
    for d in range(days):
        for k in range(questions):
            sites = frozenset(rng.sample([f"s{k}-{i}.co.il" for i in range(4)], 2))
            r = {"day": str(date(2026, 11, 1) + timedelta(d)), "prompt": f"q{k}", "unit": (f"q{k}", 1), "failed": 0,
                 "model": "a", "sites": sites, "cites_any": 1, "sites_per_answer": 2, "uncited_reads": rng.randint(0, 2),
                 "searched": int(rng.random() < .7), "page_addresses": 1, "reads_reported": 1, "citations_reported": 1}
            out.append(edit(k, d, r))
    return out


def _events(edit, **kw):
    return changes.events(changes.scan(_rows(edit=edit, **kw)))


def test_steady_days_raise_nothing():
    assert changes.scan(_rows()) == []


def test_reads_alone_are_the_providers_reporting_and_found_on_the_second_day():
    [e] = _events(lambda k, d, r: {**r, "uncited_reads": r["uncited_reads"] + 4} if d >= 12 else r)
    assert (e["day"], e["seen"], e["looks_like"], e["affects_reads"]) == ("2026-11-13", "2026-11-14", "provider", True)


def test_new_cited_sites_are_the_engine_and_both_together_are_unknown():
    swap = lambda r: {**r, "sites": frozenset("new" + s for s in r["sites"])}  # noqa: E731
    [e] = _events(lambda k, d, r: swap(r) if d >= 12 else r)
    assert e["day"] == "2026-11-13" and e["looks_like"] == "engine" and not e["affects_reads"]
    [b] = [b for b in e["breaks"] if b["signal"] == "turnover"]
    assert b["movers"]
    [e] = _events(lambda k, d, r: {**swap(r), "uncited_reads": 9} if d >= 12 else r)
    assert e["looks_like"] == "unknown"


def test_one_bad_day_or_too_little_data_is_not_a_break():
    fail = lambda r: {**{k: r[k] for k in ("day", "prompt", "unit")}, "failed": 1, "model": None, "sites": None}  # noqa: E731
    assert _events(lambda k, d, r: fail(r) if d == 12 and k < 8 else r) == []
    assert _events(lambda k, d, r: {**r, "uncited_reads": 9} if d >= 2 else r, days=4) == []     # 2 days before
    assert _events(lambda k, d, r: {**r, "uncited_reads": 9} if d >= 12 else r, questions=7) == []


def test_a_model_label_must_hold_two_days():
    assert _events(lambda k, d, r: {**r, "model": "b"} if d == 12 else r) == []
    [e] = _events(lambda k, d, r: {**r, "model": "b"} if d >= 12 else r)
    assert e["day"] == "2026-11-13" and e["looks_like"] == "unknown"


def test_load_leaves_our_site_out_and_keeps_unknown_apart_from_zero(tmp_path):
    conn = db.connect(str(tmp_path / "c.db"))
    b = db.create_batch(conn, "p", "x", {})
    conn.execute("UPDATE batch SET label = 'monitor-chatgpt-2026-12-01' WHERE id = ?", (b,))
    other = db.create_batch(conn, "p", "smoke", {})
    for i, (batch, sources) in enumerate([(b, ["me.co.il", "a.co.il"]), (b, []), (b, None), (other, ["a.co.il"])]):
        rid = db.plan_run(conn, RunRequest(project="p", intent_id="i", prompt_id=f"i-{i}", prompt="ש", engine="chatgpt"),
                          "brightdata", "2", batch)
        db.set_status(conn, rid, "parsed", normalized_json=json.dumps(
            {"sources": None if sources is None else [{"url": s} for s in sources], "web_search_triggered": None}))
        for s in sources or []:
            conn.execute("INSERT INTO citation VALUES (?,?,?,?,?)", (rid, s, f"https://{s}/x", 1, 0))
        if sources is None:   # read something, but what was cited was not reported
            conn.execute("INSERT INTO retrieval (run_id, domain, url, cited, is_target) VALUES (?, 'a.co.il', 'https://a.co.il/', 0, 0)", (rid,))
    conn.commit()
    [(key, rows)] = changes.load(conn, "p", "me.co.il").items()
    conn.close()
    got = {r["prompt"]: r for r in rows}
    assert key == ("chatgpt", "brightdata", "ui", "2") and set(got) == {"i-0", "i-1", "i-2"}   # a smoke test is not a series
    assert got["i-0"]["sites"] == {"a.co.il"} and got["i-0"]["page_addresses"] == 1
    assert got["i-1"]["cites_any"] == 0 and got["i-1"]["citations_reported"] == 1
    assert got["i-2"].get("cites_any") is None and got["i-2"]["citations_reported"] == 0 and got["i-2"]["searched"] is None


def _pairs(ours, other):
    """20 questions, 10 days a side. ours/other(k, after) -> cited / set of other sites."""
    return [{"prompt": f"q{k}", "day": f"2026-12-{d:02}", "cited": ours(k, d > 11), "others": other(k, d > 11)}
            for k in range(20) for d in [*range(1, 11), *range(12, 22)]]


def test_ours_against_other_sites():
    steady = lambda k, after: {f"s{i}" for i in range(25) if (k + i) % 4 == 0}  # noqa: E731
    rise = lambda k, after: after and k < 8  # noqa: E731
    got = site_loop.against_others(_pairs(rise, steady), "2026-12-11")
    assert (got["verdict"], got["sites"], got["as_much"], got["needed"]) == ("unusual", 25, 0, 0)
    churn = lambda k, after: {f"s{i}" for i in range(25) if (k + i) % 4 == 0 and after == (i % 2 == 0)}  # noqa: E731
    got = site_loop.against_others(_pairs(lambda k, after: after and k < 4, churn), "2026-12-11")
    assert got["verdict"] == "usual" and got["as_much"] == 25


def test_ours_against_other_sites_can_be_unknown():
    few = site_loop.against_others(_pairs(lambda k, a: a, lambda k, a: {"s1", "s2"}), "2026-12-11")
    assert few["verdict"] == "cannot_tell" and few["needed"] is None
    many = lambda k, after: {f"s{i}" for i in range(25)}  # noqa: E731
    assert site_loop.against_others(_pairs(lambda k, a: False, many), "2026-12-11")["verdict"] == "cannot_tell"
    assert site_loop.against_others([], "2026-12-11")["verdict"] == "cannot_tell"


def test_a_past_run_that_never_finished_counts_as_failed(tmp_path):
    conn = db.connect(str(tmp_path / "n.db"))
    for day in ("2026-12-01", "2026-12-02"):
        b = db.create_batch(conn, "p", "x", {})
        conn.execute("UPDATE batch SET label = ? WHERE id = ?", (f"monitor-chatgpt-{day}", b))
        db.plan_run(conn, RunRequest(project="p", intent_id="i", prompt_id=f"i-{day}", prompt="ש", engine="chatgpt"),
                    "brightdata", "2", b)
    conn.commit()
    [rows] = changes.load(conn, "p", "me.co.il").values()
    conn.close()
    assert [(r["day"], r["failed"]) for r in rows] == [("2026-12-01", 1)]   # the latest day may still be running


def test_slow_drift_is_under_the_turnover_threshold():
    assert changes.SIGNALS["turnover"][1] == .07


def test_a_series_that_was_not_checked_is_said_so(monkeypatch):
    from geo.web import data
    today = date.today()
    event = {"engine": "chatgpt", "day": str(today - timedelta(data.ALERT_DAYS))}
    series = [{"engine": "chatgpt", "provider": "b", "days": 40, "last": str(today)},
              {"engine": "gemini", "provider": "b", "days": 5, "last": str(today - timedelta(30))},
              {"engine": "copilot", "provider": "b", "days": 4, "last": str(today)},
              {"engine": "perplexity", "provider": "s", "days": 0, "last": None}]
    monkeypatch.setattr(data, "_detected", lambda conn, p: ([event], series))
    got = data.engine_checks(None, {})
    assert got["checked"] == 1 and [u["engine"] for u in got["unchecked"]] == ["gemini", "copilot", "perplexity"]
    assert data.engine_breaks(None, {})[0]["recent"] and "recent" not in event   # worked out on every call, not cached

    from geo.web.app import create_app
    app = create_app()
    with app.test_request_context():
        html = app.jinja_env.get_template("_m.html").module.engine_alerts([], got)
        clean = app.jinja_env.get_template("_m.html").module.engine_alerts([], {"checked": 1, "unchecked": []})
    assert html.count("לא נבדק<") == 3 and "יש 4." in html and "בסדרות שנבדקו" in html
    assert not clean.strip()
