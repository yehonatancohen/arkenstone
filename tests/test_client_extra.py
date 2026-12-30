"""Client page: seasonal rounds, ambiguous brand names, pages cited where we are not. No project names."""
import json

from geo.core import db
from geo.core.schema import RunRequest
from geo.parser.normalize import brand_entities, find_mentions
from geo.report import client_extra
from geo.web import data
from geo.web.app import create_app

CFG = {"name": "Us", "domain": "us.example", "aliases": ["Us Ltd"],
       "competitors": [{"name": "Where", "domain": "where.co.il", "aliases": ["Where"], "ambiguous_aliases": ["לאן"]}]}


def named(text, cited=None):
    return [n for n, _ in find_mentions(text, brand_entities(CFG), cited)]


def test_ambiguous_alias_counts_only_with_a_stronger_sign():
    assert named("לאן כדאי ללכת?") == []
    assert named("לאן (Where) מוכרים") == ["Where"]
    assert named("כרטיסים: לאן, where.co.il") == ["Where"]
    assert named("כרטיסים אפשר בלאן", {"where.co.il"}) == ["Where"]
    assert named("כרטיסים אפשר בלאן", {"other.co.il"}) == []
    assert named("אין כאן את השם", {"where.co.il"}) == []   # a citation alone is not a mention
    assert find_mentions("לאן, ואחר כך Where", brand_entities(CFG)) == [("Where", 0)]


def answer(**kw):
    return {"bank": "b1", "question": "q1", "prompt": "שאלה", "engine": "chatgpt", "provider": "p", "surface": "ui",
            "day": "2026-12-14", "cited": {"other.il"}, "named": False, "pages": {"https://other.il/a"}, **kw}


def test_rounds_are_never_pooled():
    out = client_extra.rounds([answer(), answer(day="2026-12-25", cited={"us.example"}), answer(engine="gemini"),
                               answer(bank="b2", cited=None, named=None)], "us.example", {"b1": "חג"})
    assert [(b["name"], sorted(b["days"])) for b in out] == [("חג", ["2026-12-14", "2026-12-25"]), ("b2", ["2026-12-14"])]
    first = out[0]["days"]["2026-12-14"]
    assert [(r["engine"], r["cited"]["n"]) for r in first] == [("chatgpt", 1), ("gemini", 1)]
    assert out[0]["days"]["2026-12-25"][0]["cited"]["hits"] == 1
    unknown = out[1]["days"]["2026-12-14"][0]["cited"]
    assert unknown["n"] == 0 and unknown["p"] is None   # unknown, not 0%


def test_pages_instead_only_where_an_engine_never_cited_us():
    rows = [answer(pages={"https://other.il/a?utm_source=x", "https://other.il/a#:~:text=y", "javascript:alert(1)"}),
            answer(day="2026-12-25"),
            answer(cited=None, pages=None),
            answer(day="2026-11-01", pages={"https://other.il/"}),   # before page addresses were reported
            answer(engine="gemini", cited={"us.example"}, pages={"https://us.example/x"}),
            answer(question="q2", cited={"us.example"})]
    [bank] = client_extra.instead(rows, "us.example", {("chatgpt", "p"): "2026-11-18"}, {})
    [q] = bank["questions"]
    assert q["engines"] == {"chatgpt": {"n": 3, "with_pages": 2}} and q["unknown"] == 1
    assert q["cited_us"] == {"gemini": {"hits": 1, "n": 1}}
    [page] = q["pages"]
    assert page["url"] == "https://other.il/a" and page["by"] == {"chatgpt": 2}
    assert page["days"] == ["2026-12-14", "2026-12-25"]


def test_only_whole_seasonal_rounds_reach_the_client_page(tmp_path):
    data._cache.clear()
    path = tmp_path / "geo.db"
    conn = db.connect(str(path))
    proj = {"id": "x", "cfg": {**CFG, "bank_names": {"s1": "חג"}}, "bank": {}, "plan": None, "monitor": None,
            "page_map": None}

    def smoke(bank_file, limit, prompt):
        b = db.create_batch(conn, "x", "smoke", {"intents_file": bank_file, "limit": limit})
        conn.execute("UPDATE batch SET label = 'smoke' WHERE id = ?", (b,))
        rid = db.plan_run(conn, RunRequest(project="x", intent_id="i", prompt_id=prompt, prompt=prompt, engine="gemini"),
                          "p", "s1", b)
        url = "https://other.il/page"
        db.set_status(conn, rid, "parsed", normalized_json=json.dumps(
            {"answer_text": "לאן", "sources": [{"url": url}], "retrieved": None}))

    smoke("intents_season.yaml", 0, "שאלת עונה")
    smoke("intents_season.yaml", 5, "ניסוי קטוע")
    smoke("intents.yaml", 0, "שאלה כללית")
    conn.commit()
    conn.close()

    rep = data.client_report(data.connect_ro(path), proj)
    [bank] = rep["rounds"]
    [row] = next(iter(bank["days"].values()))
    assert row["n"] == 1 and row["named"]["hits"] == 0
    assert [q["prompt"] for b in rep["instead"] for q in b["questions"]] == ["שאלת עונה"]

    app = create_app(path)
    with app.test_request_context():
        page = app.jinja_env.get_template("_m.html").module
        assert "שני ימים אינם מגמה" in page.season_rounds(rep["rounds"])
        body = page.pages_instead(rep["instead"])
        assert 'href="https://other.il/page"' in body and "לא המלצה" in body
