"""Dashboard smoke tests: every page renders on an empty database and on a small fake one, and never shows 'nan'."""
from __future__ import annotations

import json

import pytest

flask = pytest.importorskip("flask")

from geo.core import db  # noqa: E402
from geo.core.schema import RunRequest  # noqa: E402
from geo.web import data  # noqa: E402
from geo.web.app import create_app  # noqa: E402
from geo.web.roadmap import parse, where_am_i  # noqa: E402


def _pages(client, pids):
    urls = ["/", "/v0", "/tables", "/tables/run", "/tables/batch?f_project=x&order=label&desc=0"]
    urls += [f"/client/{p}" for p in pids]
    for u in urls:
        r = client.get(u)
        assert r.status_code == 200, (u, r.status_code)
        body = r.get_data(as_text=True)
        assert "nan%" not in body and ">nan<" not in body, u
    return urls


@pytest.fixture
def empty_db(tmp_path):
    p = tmp_path / "geo.db"
    db.connect(str(p)).close()
    return p


def test_empty_db(empty_db):
    data._cache.clear()
    client = create_app(empty_db).test_client()
    _pages(client, [p["id"] for p in data.projects()])
    assert client.get("/tables/nope").status_code == 404
    assert client.get("/run/nope").status_code == 404


def test_with_calibration_runs(tmp_path):
    data._cache.clear()
    path = tmp_path / "geo.db"
    conn = db.connect(str(path))
    proj = data.projects()[0]
    pid, cfg = proj["id"], proj["cfg"]
    engine = next(iter(proj["plan"]["engines"]))
    provider = proj["plan"]["engines"][engine]["provider"]
    for day in ("2026-11-15", "2026-11-16"):
        b = db.create_batch(conn, pid, f"calib-{engine}-{day}", {})
        conn.execute("UPDATE batch SET label = ? WHERE id = ?", (f"calib-{engine}-{day}", b))
        for i in range(4):
            req = RunRequest(project=pid, intent_id=f"i{i % 2}", prompt_id=f"i{i % 2}-0", prompt="שאלה", engine=engine)
            rid = db.plan_run(conn, req, provider, intent_version="2", batch_id=b)
            cited = cfg["domain"] if i == 0 else "other.co.il"
            norm = {"answer_text": cfg["name"] if i == 0 else "תשובה", "web_search_triggered": True,
                    "sources": [{"url": f"https://{cited}/a", "domain": cited, "cited_inline": True}],
                    "retrieved": None, "model": None}
            db.set_status(conn, rid, "parsed", normalized_json=json.dumps(norm, ensure_ascii=False))
            conn.execute("INSERT INTO citation VALUES (?,?,?,?,?)", (rid, cited, f"https://{cited}/a", 1, int(i == 0)))
            if i == 0:
                conn.execute("INSERT INTO mention VALUES (?,?,?,?)", (rid, cfg["name"], 1, 0))
    conn.commit()
    conn.close()

    client = create_app(path).test_client()
    _pages(client, [pid])
    rep = data.client_report(data.connect_ro(path), proj)
    e = next(x for x in rep["engines"] if x["engine"] == engine)
    assert e["runs"] == 8 and e["rank"] == 2          # other.co.il is cited 6/8, we are cited 2/8
    me = next(d for d in rep["domains"] if d["me"])
    assert me["by"][engine]["cited"]["hits"] == 2
    assert me["by"][engine]["read"] is None           # read not exposed -> unknown, never 0
    run_id, batch_id = data.connect_ro(path).execute("SELECT id, batch_id FROM run LIMIT 1").fetchone()
    assert client.get(f"/run/{run_id}").status_code == 200
    assert f"/run/{run_id}" in client.get(f"/tables/run?f_batch_id={batch_id}").get_data(as_text=True)
    us = next(b for b in rep["brand_matrix"] if b["me"])
    assert us["by"][engine]["hits"] == 2              # matched from answer text with the current aliases
    assert client.get("/stage/v1").status_code == 200
    assert client.get("/stage/v99").status_code == 404


def test_roadmap_parse():
    text = """# Roadmap
## V0 – measurement (current)
intro
### Step 1 – a
- [x] done one
- [ ] Owner: do a thing
      that continues
- Done when: it works
### Step 2 – b
- [ ] later
## V1 – next
### Step 1
- [ ] x
"""
    phases = parse(text)
    assert [p["current"] for p in phases] == [True, False]
    s = phases[0]["steps"][0]
    assert s["closed"] == 1 and s["total"] == 2 and s["done_when"] == "it works"
    assert s["tasks"][1] == {"done": False, "text": "do a thing that continues", "owner": True}
    here = where_am_i(phases)
    assert here["step"]["title"] == "Step 1 – a" and here["next"][0]["owner"]


def test_roadmap_parse_hebrew():
    text = """# מפת דרכים
<!-- הערה
שלא נקראת -->
## V0 – מדידה (נוכחי)
### צעד 1 – בדיקה
- [x] סגור
### צעד 3 – כיול
- [ ] עליך: להריץ
- [ ] לחשב
- סגור כש: יש מספר
## V1 – אבחון
"""
    phases = parse(text)
    assert phases[0]["current"] and phases[0]["title"] == "V0 – מדידה" and phases[1]["slug"] == "v1"
    s = phases[0]["steps"][1]
    assert s["num"] == 3 and s["name"] == "כיול" and s["done_when"] == "יש מספר"
    here = where_am_i(phases, focus="Step 3")
    assert here["from_focus"] and here["next"][0] == {"done": False, "text": "להריץ", "owner": True}


def test_variance_components_recovered():
    import random

    from geo.estimator import variance as v
    rng = random.Random(7)
    days = [f"d{i}" for i in range(40)]
    shift = {d: rng.gauss(0, 0.05) for d in days}          # day variance 0.0025
    rows = [(f"q{q}", d, int(rng.random() < 0.4 + shift[d])) for q in range(60) for d in days for _ in range(2)]
    c = v.components(rows)
    assert c["K"] == 60 and c["D"] == 40
    assert c["day"] == pytest.approx(0.0025, abs=0.0012)
    assert c["repeat"] == pytest.approx(0.24, abs=0.015)   # p(1-p) at p = 0.4
    assert c["question_day"] < 0.01
    assert v.components([("q", "d1", 1), ("q", "d2", 0)]) is None
    assert v.per_day_variance(c, 60, 1) > v.per_day_variance(c, 60, 2)


def _admin_transport(calls):
    import httpx

    state = {"sources": [{"label": "GA4", "lastRun": {"status": "ok"}}], "changes": [
        {"id": "c1", "description": "דף", "metric": "gsc:impressions:/a/", "shippedAt": "2026-11-10 07:00:00",
         "prUrl": "https://example.test/1", "evaluatedAt": None, "result": None}]}
    metrics = {"totals": {"sessions": 5, "leads": 0}, "pages": [], "events": [{"name": "result_view", "sessions": 1}],
               "gsc": [{"page": "https://x.test/a/", "query": "שאלה", "clicks": 0, "impressions": 10, "avg_position": 50},
                       {"page": "https://x.test/a/", "query": "[שאלה]", "clicks": 0, "impressions": 90, "avg_position": 3}]}

    def handler(req):
        calls.append(req)
        return httpx.Response(200, json=state if "state" in req.url.path else metrics)
    return httpx.MockTransport(handler)


def test_site_connector_is_read_only_and_refuses_login_page(tmp_path):
    import httpx

    from geo.connectors.site_admin import ConnectorError, sync
    conn = db.connect(str(tmp_path / "s.db"))
    cfg = {"connectors": {"admin_api": "https://admin.test"}}
    env = {"CF_ACCESS_CLIENT_ID": "id", "CF_ACCESS_CLIENT_SECRET": "secret"}
    calls = []
    sync(conn, "p", cfg, env=env, transport=_admin_transport(calls))
    assert {c.method for c in calls} == {"GET"} and not any("export" in c.url.path for c in calls)
    assert calls[0].headers["CF-Access-Client-Id"] == "id"
    assert conn.execute("SELECT COUNT(*) FROM site_snapshot").fetchone()[0] == 2

    login = httpx.MockTransport(lambda r: httpx.Response(302, headers={"location": "https://login.test"}))
    with pytest.raises(ConnectorError):
        sync(conn, "p", cfg, env=env, transport=login)
    assert conn.execute("SELECT COUNT(*) FROM site_snapshot").fetchone()[0] == 2  # nothing stored on failure
    with pytest.raises(ConnectorError):
        sync(conn, "p", cfg, env={}, transport=login)


@pytest.mark.parametrize(("run", "expected_stale"), [
    ({"status": "skipped", "error": "already ran successfully today — quota guard"}, False),
    ({"status": "skipped", "error": "missing credentials"}, True),
    ({"status": "error", "error": "Clarity export failed: 504"}, True),
    (None, True),
])
def test_site_report_clarity_freshness(empty_db, run, expected_stale):
    project = data.project("tachles-mashkanta")
    state = {"sources": [
        {"id": "clarity", "label": "Microsoft Clarity", "lastRun": run},
        {"id": "ga4", "label": "GA4", "lastRun": {"status": "ok"}},
        {"id": "gsc", "label": "Search Console", "lastRun": {"status": "skipped"}},
    ]}
    conn = db.connect(str(empty_db))
    conn.execute("INSERT INTO site_snapshot (project, kind, raw_json) VALUES (?, 'state', ?)",
                 (project["id"], json.dumps(state)))
    conn.commit()
    try:
        report = data.site_report(conn, project)
        assert report["stale"] == (["Microsoft Clarity"] if expected_stale else []) + ["Search Console"]
    finally:
        conn.close()


def _run(intent, prompt, day, pages):
    """One ChatGPT answer that read and cited these pages of ours."""
    return {"intent": intent, "prompt": prompt, "day": day, "read": set(pages), "cited": bool(pages),
            "cited_pages": set(pages), "others": set()}


def test_site_loop_diagnosis_and_evaluation():
    from geo.report import site_loop as s
    assert s.diagnose(None, None, 0, 0, 0) == "no_page"
    assert s.diagnose("/a/", None, 0, 0, 0) == "not_in_google"
    assert s.diagnose("/a/", None, 0, 0, 0, google_known=False) == "google_unknown"  # unknown is never "not there"
    assert s.diagnose("/a/", {"impressions": 5, "position": 60}, 0, 0, 0) == "far"
    assert s.diagnose("/a/", {"impressions": 5, "position": 12}, 0, 0, 0) == "near"
    assert s.diagnose("/a/", {"impressions": 5, "position": 60}, 0, 2, 0) == "wrong_page"
    assert s.diagnose("/a/", None, 2, 2, 0) == "read_not_cited"
    assert s.diagnose("/a/", None, 2, 2, 1) == "cited"
    m = {"gsc": [{"page": "https://x/a/", "query": "q", "clicks": 0, "impressions": 10, "avg_position": 50},
                 {"page": "https://x/a/", "query": "[q]", "clicks": 0, "impressions": 90, "avg_position": 3}]}
    assert s.google_by_page(m)["/a/"] == {"impressions": 10, "clicks": 0, "position": 50.0}  # rank trackers ignored

    pm = {"questions": {"i": {"page": "/a/", "value": 3}}}  # one intent, asked in six wordings
    ch = [{"id": "c", "description": "d", "metric": "gsc:clicks:/a/", "shippedAt": "2026-11-10 07:00:00"}]
    days = lambda start, n: [f"2026-11-{start + k:02d}" for k in range(n)]
    def run(d, hit, k=0):
        return _run("i", f"i-{k}", d, {"/a/"} if hit else set())
    assert s.evaluate([run(d, False) for d in days(1, 8)], pm, ch)[0]["status"] == "waiting"
    runs = [run(d, False, k) for d in days(1, 9) for k in range(6)] + [run(d, True, k) for d in days(11, 8) for k in range(6)]
    e = s.evaluate(runs, pm, ch)[0]
    assert e["status"] == "measured" and e["read"]["diff"]["verdict"] == "up" and e["cited"]["after"]["hits"] == 48
    assert s.evaluate(runs, pm, [{**ch[0], "metric": "funnel:a->b"}])[0]["status"] == "no_question"


@pytest.mark.parametrize("ship, first, last, known", [
    ("2026-11-29", "2026-11-19", "2026-12-09", True),    # between the breaks
    ("2026-11-28", "2026-11-18", "2026-12-15", True),    # touches both edges: a break day belongs to the new period
    ("2026-12-26", "2026-12-16", "2027-01-05", True),    # after both
    ("2026-11-07", "2026-10-28", "2026-11-17", True),    # before both
    ("2026-11-27", "2026-11-17", "2026-12-07", False),   # first break, inside the "before" side
    ("2026-12-08", "2026-11-28", "2026-12-16", False),   # second break, one day inside the "after" side
    ("2026-12-16", "2026-12-06", "2026-12-26", False),   # shipped on the break day
    ("2026-12-01", "2026-11-15", "2026-12-25", False),   # both
])
def test_read_is_unknown_when_the_window_crosses_a_reporting_break(ship, first, last, known):
    from datetime import date, timedelta
    from geo.report import site_loop as s
    a, b = date.fromisoformat(first), date.fromisoformat(last)
    days = [(a + timedelta(k)).isoformat() for k in range((b - a).days + 1)]
    runs = [_run("i", f"i-{k}", d, {"/a/"} if d > ship else set()) for d in days for k in range(6)]
    pm = {"questions": {"i": {"page": "/a/"}}}
    ch = [{"id": "c", "description": "d", "page": "/a/", "shippedAt": ship + " 07:00:00"}]
    plain = s.evaluate(runs, pm, ch)[0]
    row = s.evaluate(runs, pm, ch, ["2026-11-18", "2026-12-16"])[0]
    assert row["status"] == "measured"
    assert row["cited"] == plain["cited"] and row["cited"]["diff"]["verdict"] == "up"  # read breaks never touch citations
    assert row["read"] == (plain["read"] if known else None)


def test_site_page_uses_the_read_breaks_in_monitor_yaml(empty_db, monkeypatch):
    p = next(x for x in data.projects() if x["id"] == "tachles-mashkanta")
    page = "/en/mortgage-rates-israel/"  # shipped 2026-12-08 in page_map.yaml
    iid = next(k for k, v in p["page_map"]["questions"].items() if page in [v.get("page"), *(v.get("alt_pages") or [])])
    runs = [_run(iid, f"{iid}-{k}", f"2026-12-{d:02d}", {page}) for d in range(1, 21) if d != 8 for k in range(2)]
    runs += [_run(iid, f"{iid}-0", "2026-11-30", set())]
    monkeypatch.setattr(data.site_loop, "ai_runs", lambda *a: runs)
    data._cache.clear()
    body = create_app(empty_db).test_client().get(f"/site/{p['id']}").get_data(as_text=True)
    data._cache.clear()
    conn = data.connect_ro(empty_db)
    row = next(c for c in data.site_report(conn, p)["changes"] if c["id"] == "manual-2026-12-08-en-rates")
    conn.close()
    data._cache.clear()
    assert row["status"] == "measured" and row["read"] is None and row["cited"]["after"]["hits"] == 18   # 9-17 Dec: ends at the break
    assert row["cut"] == ["2026-12-18"] and "החלון נחתך ב־18/12" in body
    assert row["cited"]["diff"]["verdict"] == "cannot_tell" and "אי אפשר לדעת" in body  # two questions are too few
    assert "הספק שינה את הדיווח" in body


def test_site_page_says_cannot_tell_when_a_citation_break_leaves_too_few_days(empty_db, monkeypatch):
    runs = [_run("current-rates", f"q{k}", f"2026-12-{d:02d}", set()) for d in range(1, 29) for k in range(6)]
    monkeypatch.setattr(data.site_loop, "ai_runs", lambda *a: runs)
    change = {"id": "late", "description": "d", "page": "/ribit-mashkanta-hayom/", "shippedAt": "2026-12-20 07:00:00"}
    monkeypatch.setattr(data, "_snapshot", lambda conn, pid, kind: {"changes": [change]} if kind == "state" else None)
    data._cache.clear()
    body = create_app(empty_db).test_client().get("/site/tachles-mashkanta").get_data(as_text=True)
    data._cache.clear()
    row = body[body.index("2026-12-20"):]
    row = row[:row.index("</tr>")]
    assert row.count("אי אפשר לדעת") == 4 and "(2 לפני · 8 אחרי)" in row and "0/" not in row


def test_site_page(tmp_path):
    from geo.connectors.site_admin import sync
    data._cache.clear()
    p = next(x for x in data.projects() if x["page_map"])
    path = tmp_path / "geo.db"
    conn = db.connect(str(path))
    conn.close()
    client = create_app(path).test_client()
    assert "חסר מפתח" in client.get(f"/site/{p['id']}").get_data(as_text=True)
    conn = db.connect(str(path))
    sync(conn, p["id"], {"connectors": {"admin_api": "https://a.test"}},
         env={"CF_ACCESS_CLIENT_ID": "i", "CF_ACCESS_CLIENT_SECRET": "s"}, transport=_admin_transport([]))
    conn.close()
    body = client.get(f"/site/{p['id']}").get_data(as_text=True)
    assert "חסר מפתח" not in body and "האם השינויים עבדו" in body
    assert client.get("/site/nope").status_code == 404


def test_monitor_round_is_idempotent_and_capped(tmp_path):
    from geo.orchestrator.monitor import month_runs, plan_round
    conn = db.connect(str(tmp_path / "m.db"))
    bank = {"version": 2, "intents": [{"id": "a", "prompts": ["א", "ב"]}, {"id": "b", "prompts": ["ג"]}]}
    plan = {"max_runs_per_month": 5, "engines": {"chatgpt": {"provider": "brightdata", "reps": 1, "variants": "all"}}}
    first, _ = plan_round(conn, "p", {}, bank, plan, "2026-11-21")
    again, _ = plan_round(conn, "p", {}, bank, plan, "2026-11-21")
    assert first == again and month_runs(conn, "p", "2026-11") == 3   # a rerun plans nothing new
    assert conn.execute("SELECT label FROM batch").fetchone()["label"] == "monitor-chatgpt-2026-11-21"
    blocked, notes = plan_round(conn, "p", {}, bank, plan, "2026-11-22")
    assert blocked == [] and "cap" in notes[0] and month_runs(conn, "p", "2026-11") == 3   # no partial round
    assert plan_round(conn, "p", {}, bank, plan, "2026-12-01")[0]                          # the cap renews monthly


def test_brightdata_cap_counts_this_month_only(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    from geo.collector.adapters import brightdata as bd
    now = datetime.now(timezone.utc).isoformat()
    led = tmp_path / "calls.jsonl"
    led.write_text(f'{{"at": "2020-01-01T00:00:00", "method": "POST"}}\n{{"at": "{now}", "method": "POST"}}\n'
                   f'{{"at": "{now}", "method": "GET"}}\n', encoding="utf-8")
    monkeypatch.setenv("BRIGHTDATA_LEDGER", str(led))
    assert bd.paid_calls() == 1


def test_questions_pages(empty_db):
    client = create_app(empty_db).test_client()
    for p in data.projects():
        assert client.get(f"/questions/{p['id']}").status_code == 200
        assert client.get(f"/questions/{p['id']}/answers?q=x").status_code == 200


def test_client_report_includes_monitor_runs_on_primary_provider_only(tmp_path):
    data._cache.clear()
    path = tmp_path / "geo.db"
    conn = db.connect(str(path))
    proj = data.project("tachles-mashkanta")
    # No citation break here: this test is about which batches are counted.
    proj = {**proj, "monitor": {**proj["monitor"], "engines": {
        k: {x: y for x, y in v.items() if x != "citation_breaks"} for k, v in proj["monitor"]["engines"].items()}}}
    pid, cfg = proj["id"], proj["cfg"]
    engine = "chatgpt"
    primary = proj["plan"]["engines"][engine]["provider"]

    # 1 calibration day (0 hits) + 1 monitor day on primary provider (1 hit) + 1 monitor day on foreign provider (ignored)
    b_cal = db.create_batch(conn, pid, f"calib-{engine}-2026-11-15", {})
    conn.execute("UPDATE batch SET label = ? WHERE id = ?", (f"calib-{engine}-2026-11-15", b_cal))
    r1 = db.plan_run(conn, RunRequest(project=pid, intent_id="current-rates", prompt_id="cr-0", prompt="ריבית", engine=engine), primary, "2", b_cal)
    db.set_status(conn, r1, "parsed", normalized_json=json.dumps({"answer_text": "תשובה", "web_search_triggered": True, "sources": [], "retrieved": []}))

    b_mon = db.create_batch(conn, pid, f"monitor-{engine}-2026-12-09", {})
    conn.execute("UPDATE batch SET label = ? WHERE id = ?", (f"monitor-{engine}-2026-12-09", b_mon))
    r2 = db.plan_run(conn, RunRequest(project=pid, intent_id="current-rates", prompt_id="cr-0", prompt="ריבית", engine=engine), primary, "2", b_mon)
    norm_hit = {"answer_text": cfg["name"], "web_search_triggered": True, "sources": [{"url": f"https://{cfg['domain']}/ribit-mashkanta-hayom/", "domain": cfg["domain"]}], "retrieved": [{"url": f"https://{cfg['domain']}/ribit-mashkanta-hayom/", "domain": cfg["domain"]}]}
    db.set_status(conn, r2, "parsed", normalized_json=json.dumps(norm_hit, ensure_ascii=False))
    conn.execute("INSERT INTO retrieval VALUES (?,?,?,?,?,?,?,?)", (r2, cfg["domain"], f"https://{cfg['domain']}/ribit-mashkanta-hayom/", 1, 1, 1, "ריבית", None))
    conn.execute("INSERT INTO citation VALUES (?,?,?,?,?)", (r2, cfg["domain"], f"https://{cfg['domain']}/ribit-mashkanta-hayom/", 1, 1))

    b_foreign = db.create_batch(conn, pid, f"monitor-{engine}-2026-12-10", {})
    conn.execute("UPDATE batch SET label = ? WHERE id = ?", (f"monitor-{engine}-2026-12-10", b_foreign))
    r3 = db.plan_run(conn, RunRequest(project=pid, intent_id="current-rates", prompt_id="cr-0", prompt="ריבית", engine=engine), "other_provider", "2", b_foreign)
    db.set_status(conn, r3, "parsed", normalized_json=json.dumps(norm_hit, ensure_ascii=False))
    conn.commit()
    conn.close()

    rep = data.client_report(data.connect_ro(path), proj)
    e = next(x for x in rep["engines"] if x["engine"] == engine)
    assert e["runs"] == 2 and e["calib_days"] == 1 and e["monitor_days"] == 1
    assert e["recent_cited"]["hits"] == 1 and e["recent_cited"]["n"] == 2

    html = create_app(path).test_client().get(f"/client/{pid}").get_data(as_text=True)
    assert "ימי מעקב יומי" in html and "מגמה יומית" in html


def test_site_loop_alt_pages_and_manual_changes():
    from geo.report import site_loop as s
    bank = {"intents": [{"id": "elig", "prompts": ["כמה משכנתא"]}]}
    pm = {
        "questions": {"elig": {"page": "/calculators/how-much-mortgage/", "alt_pages": ["/en/mortgage-eligibility-israel/"], "value": 2}},
        "manual_changes": [{"id": "m1", "page": "/en/mortgage-eligibility-israel/", "shippedAt": "2026-12-09 22:00:00", "description": "EN page"}],
    }
    runs = [{**_run("elig", "elig-0", "2026-12-10", {"/en/mortgage-eligibility-israel/"}), "cited": False, "cited_pages": set()}]
    qs = s.questions(runs, pm, bank, metrics={"gsc": [], "pages": []}, changes=[])
    assert qs[0]["stage"] == "read_not_cited"   # recognized via alt_pages rather than "wrong_page"
    ev = s.evaluate(runs, pm, changes=[])
    assert len(ev) == 1 and ev[0]["id"] == "m1" and ev[0]["status"] == "waiting"


def test_reports_never_walk_raw_rows(tmp_path):
    """Every heavy report query must be answered from the run_report index; the table itself holds ~2 MB per run."""
    data._cache.clear()
    path = tmp_path / "geo.db"
    db.connect(str(path)).close()
    conn = data.connect_ro(path)
    seen = []
    conn.set_trace_callback(seen.append)
    projs = data.projects()
    data._provider_stats(conn, projs)
    for p in projs:
        for e in (p["plan"] or {}).get("engines") or {}:
            data.calibration._runs(conn, p["id"], e)
            data._client_runs(conn, p["id"], e, "x")
        data.site_loop.ai_runs(conn, p["id"], p["cfg"]["domain"])
        data._monitor_days(conn, p["id"])
        data.engine_changes.load(conn, p["id"], p["cfg"]["domain"])
    data.funnel.build(conn, ["a", "b"], "x.co.il")
    conn.set_trace_callback(None)
    queries = [q for q in seen if q.startswith("SELECT") and "run" in q]
    assert len(queries) > 5
    for q in queries:
        for step in conn.execute("EXPLAIN QUERY PLAN " + q):
            d = step["detail"]
            if d.startswith(("SCAN r", "SEARCH r ", "SEARCH run ")) and "retrieval" not in d:
                assert "COVERING INDEX" in d, (q, d)


def test_a_detected_break_is_shown_as_a_proposal_only(empty_db):
    e = {"engine": "chatgpt", "provider": "brightdata", "day": "2026-12-16", "seen": "2026-12-17", "looks_like": "provider",
         "affects_reads": True, "listed": False, "recent": True, "breaks": [
             {"signal": "uncited_reads", "day": "2026-12-16", "z": 9.0, "before": .4, "after": 3.7},
             {"signal": "model", "day": "2026-12-16", "z": None, "before": "a", "after": "b"}]}
    app = create_app(empty_db)
    with app.test_request_context():
        alerts = app.jinja_env.get_template("_m.html").module.engine_alerts
        body = alerts([e])
        assert "נראה כמו שינוי בדיווח של הספק" in body and "0.4 ← 3.7" in body and "שום דבר לא נרשם לבד" in body
        assert "שום דבר לא נרשם לבד" not in alerts([{**e, "listed": True}])
        assert "אין שינוי חדש" in alerts([{**e, "recent": False}])
