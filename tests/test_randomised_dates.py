from collections import Counter
from dataclasses import replace
from datetime import date, timedelta

import pytest

from geo.estimator import randomised as rz
from geo.estimator.randomised import Answer, Page, Registration, address_report, schedule, verdict_dates

G = tuple(f"g{i}" for i in range(8))
REG = Registration(groups=G, pages=4, seed="s1", first_day=date(2027, 1, 11))
DRAWN = schedule(REG)
TREATED = sorted((d, g) for g, d in DRAWN.items() if d)


def url(g):
    return f"https://site.example/{g}/"


PAGES = [Page(g, url(g), d, "new") for d, g in TREATED]


def data(cited=lambda g, day: (), reg=REG, groups=G):
    """One question per group, one answer a day over the whole test."""
    days = (reg.last_day - reg.start).days + 1
    return [Answer(g, f"{g}-q", day, cited(g, day))
            for g in groups for day in (reg.start + timedelta(i) for i in range(days))]


def after_date(groups, lag=5):
    """Each of these groups is cited, on its own new page, from `lag` days after its drawn day."""
    return lambda g, day: (url(g),) if g in groups and day >= DRAWN[g] + timedelta(lag) else ()


def run(answers, reg=REG, recorded=None, pages=PAGES, breaks=None):
    return verdict_dates(answers, reg, schedule(reg) if recorded is None else recorded, pages, citation_breaks=breaks)


def test_schedule_is_reproducible_one_page_a_week_and_depends_on_the_seed():
    assert DRAWN == schedule(replace(REG, groups=tuple(reversed(G))))
    assert [d for d, _ in TREATED] == [REG.first_day + timedelta(7 * w) for w in range(4)]
    assert sum(d is None for d in DRAWN.values()) == 4
    assert len({tuple(schedule(replace(REG, seed=f"x{i}")).items()) for i in range(30)}) > 25


def test_every_group_is_as_likely_to_be_first():
    first = Counter(next(g for g, d in schedule(replace(REG, seed=str(i))).items() if d == REG.first_day)
                    for i in range(1600))
    assert set(first) == set(G) and min(first.values()) > 140


@pytest.mark.parametrize("score", ["onset", "difference"])
def test_citations_that_follow_the_drawn_dates_are_found(score):
    reg = replace(REG, score=score)
    r = run(data(after_date({g for _, g in TREATED})), reg)
    assert r["verdict"] == "adds_citations" and r["p"] <= 1 / 100 and r["exact"] and r["rise"] > 0.5
    assert (r["pages"]["cited"], r["pages"]["of"]) == (4, 4)


@pytest.mark.parametrize("score", ["onset", "difference"])
def test_nothing_cited_is_all_ties_and_p_is_one(score):
    r = run(data(), replace(REG, score=score))
    assert r["p"] == 1 and r["rise"] == 0 and r["verdict"] == "cannot_tell"


def test_unequal_unknowns_without_any_citation_cannot_say_yes():
    r = run(data(lambda g, day: None if DRAWN[g] and day.day % 2 else ()))
    assert r["rise"] == 0 and r["verdict"] == "cannot_tell"


def test_equal_scores_count_against_us():
    scores = [[1.0, 0.0], [1.0, 0.0], [0.0, 0.0], [0.0, 0.0]]
    # 12 ordered draws; week 0 goes to group 0 or 1 in 6 of them
    assert rz._date_p(scores, [0, 1], "greater", "s") == (0.5, True)
    # 0.1 + 0.2 and 0.0 + 0.3 differ only by rounding: still a tie
    assert rz._date_p([[0.1, 0.3], [0.0, 0.2]], [0, 1], "greater", "s") == (1.0, True)


def test_a_cited_page_can_still_end_as_cannot_tell():
    one = TREATED[-1][1]
    r = run(data(lambda g, day: (url(g),) if g == one and day == REG.last_day else ()))
    assert r["pages"]["cited"] == 1 and r["verdict"] == "cannot_tell"


def test_refuses_a_tampered_schedule_or_seed():
    answers = data()
    weeks = [g for _, g in TREATED]
    swapped = {**DRAWN, weeks[0]: DRAWN[weeks[1]], weeks[1]: DRAWN[weeks[0]]}
    other = next(g for g, d in DRAWN.items() if not d)
    moved = {**DRAWN, weeks[0]: None, other: DRAWN[weeks[0]]}
    for recorded in (swapped, moved, {**DRAWN, weeks[0]: DRAWN[weeks[0]] + timedelta(1)}):
        with pytest.raises(ValueError, match="registered seed"):
            run(answers, recorded=recorded)
    with pytest.raises(ValueError, match="registered seed"):
        run(answers, replace(REG, seed="chosen-later"), recorded=DRAWN)


def test_refuses_an_early_look_an_early_page_and_an_unregistered_group():
    with pytest.raises(ValueError, match="once"):
        run([a for a in data() if a.day < REG.last_day])
    early = [PAGES[0]._replace(published=PAGES[0].published - timedelta(1)), *PAGES[1:]]
    with pytest.raises(ValueError, match="before its drawn day"):
        run(data(), pages=early)
    with pytest.raises(ValueError, match="not registered"):
        run(data() + [Answer("zz", "q", REG.first_day, ())])
    with pytest.raises(ValueError, match="exactly one page"):
        run(data(), pages=PAGES[1:])


@pytest.mark.parametrize("origin", ["renamed", "merged", "redirected", "moved_text"])
def test_pages_that_are_not_new_are_not_counted_by_address(origin):
    pages = [PAGES[0]._replace(origin=origin), *PAGES[1:]]
    r = address_report(data(after_date({g for _, g in TREATED})), REG, pages)
    assert (r["cited"], r["of"]) == (3, 3)
    assert [p["excluded"] for p in r["pages"]].count(origin) == 1


def test_an_address_cited_before_publication_already_existed():
    g = TREATED[0][1]
    r = address_report(data(lambda x, day: (url(g),) if x == g else ()), REG, PAGES)
    assert next(p for p in r["pages"] if p["group"] == g)["excluded"] == "cited_before_publication"
    assert (r["cited"], r["of"]) == (0, 3)


def test_address_matching_and_citations_from_other_questions():
    g, day = TREATED[0][1], REG.last_day
    pages = [Page(x, "https://www.site.example/מחזור/" if x == g else url(x), DRAWN[x], "new") for _, x in TREATED]
    cited = "http://site.example/%D7%9E%D7%97%D7%96%D7%95%D7%A8?utm_source=chatgpt.com#top"
    answers = [Answer(None, "other", day, (cited,)), Answer(g, "q", day, None), Answer(g, "q", day, ())]
    p = next(p for p in address_report(answers, REG, pages)["pages"] if p["group"] == g)
    assert (p["answers_citing"], p["answers"], p["on_other_groups"], p["first_cited"]) == (1, 2, 1, day)
    assert 0 < p["lo"] < p["share"] == 0.5 < p["hi"]


def test_a_question_asked_twice_a_day_weighs_once():
    days = rz._daily([Answer("g0", "q", REG.start, ("u",)), Answer("g0", "q", REG.start, ()),
                      Answer("g0", "r", REG.start, None)], REG, ["g0"])
    assert days[0][0] == (0.5, 1)


def test_two_sided_difference_sees_a_loss():
    reg = replace(REG, score="difference", side="two-sided")
    treated = {g for _, g in TREATED}
    r = run(data(lambda g, day: () if g in treated and day > DRAWN[g] else ("https://site.example/old/",)), reg)
    assert r["verdict"] == "removes_citations" and r["rise"] < -0.5


def test_pages_rarely_picked_up():
    groups = tuple(f"g{i:02}" for i in range(12))
    reg = Registration(groups=groups, pages=12, seed="s", first_day=date(2027, 1, 11))
    pages = [Page(g, url(g), d, "new") for g, d in schedule(reg).items()]
    r = verdict_dates(data(reg=reg, groups=groups), reg, schedule(reg), pages, citation_breaks=None)
    assert r["verdict"] == "rarely_picked_up" and not r["exact"]


def test_a_move_of_the_whole_engine_is_removed_from_the_rise():
    jump = REG.first_day + timedelta(12)
    r = run(data(lambda g, day: ("https://site.example/old/",) if day >= jump else ()), replace(REG, score="difference"))
    assert r["rise"] == pytest.approx(0) and r["verdict"] == "cannot_tell"


@pytest.mark.parametrize("change", [{"side": "two-sided"}, {"score": "best"}, {"pages": 9}, {"groups": ("a", "a")},
                                    {"follow_days": 27}, {"baseline_days": 0}])
def test_registration_refuses_what_cannot_be_tested(change):
    with pytest.raises(ValueError):
        replace(REG, **change)


def test_a_citation_break_inside_the_measured_days_refuses_a_verdict():
    answers = data(after_date({g for _, g in TREATED}))
    for day in (REG.start + timedelta(1), REG.last_day):
        r = run(answers, breaks=[day.isoformat()])
        assert (r["verdict"], r["p"], r["rise"], r["breaks"]) == ("series_broken", None, None, [day.isoformat()])
        assert r["pages"]["cited"] == 4
    for day in (REG.start, REG.last_day + timedelta(1)):
        assert run(answers, breaks=[day])["verdict"] == "adds_citations"


def test_a_page_never_published_keeps_its_slot_and_is_not_counted_as_uncited():
    answers = data(after_date({g for _, g in TREATED}))
    for published in (None, REG.last_day + timedelta(1)):
        r = run(answers, pages=[PAGES[0]._replace(published=published), *PAGES[1:]])
        first = next(p for p in r["pages"]["pages"] if p["group"] == PAGES[0].group)
        assert first["excluded"] == "not_published" and first["share"] is None
        assert (r["pages"]["published"], r["pages"]["scheduled"], r["pages"]["of"]) == (3, 4, 3)
        assert r["p"] == run(answers)["p"]
    none = run(answers, pages=[p._replace(published=None) for p in PAGES])
    assert none["verdict"] == "cannot_tell" and none["pages"]["of"] == 0


@pytest.mark.parametrize("case", ["unknown", "published_on_the_last_day", "not_published"])
def test_no_evidence_is_not_rarely_picked_up(case):
    groups = tuple(f"g{i:02}" for i in range(12))
    reg = Registration(groups=groups, pages=12, seed="s", first_day=date(2027, 1, 11))
    drawn = schedule(reg)
    published = {"unknown": drawn, "published_on_the_last_day": dict.fromkeys(drawn, reg.last_day),
                 "not_published": dict.fromkeys(drawn)}[case]
    answers = data(reg=reg, groups=groups)
    if case == "unknown":       # nothing known after the first publication, except the last day
        answers = [a if a.day < reg.first_day or a.day == reg.last_day
                   else a._replace(ours=None) for a in answers]
    r = verdict_dates(answers, reg, drawn, [Page(g, url(g), published[g], "new") for g in groups],
                      citation_breaks=[])
    assert r["verdict"] == "cannot_tell"
