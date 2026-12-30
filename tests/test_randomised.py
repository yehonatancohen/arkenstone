from collections import Counter

import pytest

from geo.estimator.randomised import CONTROL, TREATED, assign, group_rates, p_value, verdict

G = [f"g{i}" for i in range(12)]


def rows(rates: dict[str, int], n: int = 10):
    return [(g, f"{g}-q", i < hits) for g, hits in rates.items() for i in range(n)]


def test_assign_is_reproducible_balanced_and_depends_on_the_seed():
    a = assign(G, "seed-1")
    assert a == assign(reversed(G), "seed-1")
    assert Counter(a.values()) == {TREATED: 6, CONTROL: 6}
    assert len({tuple(sorted(assign(G, f"s{i}").items())) for i in range(20)}) > 10


def test_assign_balances_each_stratum_and_the_odd_group_goes_either_way():
    strata = {g: ("a" if i < 4 else "b") for i, g in enumerate(G)}
    a = assign(G, "x", strata)
    assert sum(a[g] == TREATED for g in G[:4]) == 2
    assert sum(a[g] == TREATED for g in G[4:]) == 4
    sizes = {sum(v == TREATED for v in assign(G[:5], f"s{i}").values()) for i in range(30)}
    assert sizes == {2, 3}


def test_exact_p_matches_the_count_of_assignments():
    a = {g: TREATED if i < 3 else CONTROL for i, g in enumerate(G[:6])}
    rates = {g: 0.5 if a[g] == TREATED else 0.0 for g in a}
    assert p_value(rates, a) == (1 / 20, True)
    assert p_value(rates, a, side="two-sided") == (2 / 20, True)


def test_large_design_is_sampled():
    groups = [f"g{i}" for i in range(40)]
    a = assign(groups, "big")
    p, exact = p_value({g: float(a[g] == TREATED) for g in groups}, a)
    assert not exact and p < 0.001


def test_unknown_answers_are_left_out_and_questions_weigh_equally():
    data = [("g", "q1", True)] * 9 + [("g", "q2", False), ("g", "q2", None)]
    assert group_rates(data) == {"g": 0.5}


def test_verdicts():
    a = assign(G, "v")
    treated = [g for g in G if a[g] == TREATED]
    won = verdict(rows({g: 3 if g in treated[:5] else 0 for g in G}), a, treated[:5], seed="v")
    assert won["verdict"] == "adds_citations" and won["picked_up"] == 5
    nothing = verdict(rows(dict.fromkeys(G, 0)), a, [], seed="v")
    assert nothing["p"] == 1
    assert nothing["verdict"] == "cannot_tell"          # 0 of 6: the upper bound is still 39%
    few = verdict(rows({g: 3 if g in treated[:2] else 0 for g in G}), a, treated[:2], seed="v")
    assert few["verdict"] == "cannot_tell"
    wide = assign([f"g{i}" for i in range(24)], "w")
    assert verdict(rows(dict.fromkeys(wide, 0)), wide, [], seed="w")["verdict"] == "rarely_picked_up"


def test_verdict_refuses_a_missing_group_or_a_control_named_as_picked_up():
    a = assign(G, "v")
    control = next(g for g in G if a[g] == CONTROL)
    with pytest.raises(ValueError):
        verdict(rows(dict.fromkeys(G[1:], 0)), a, [], seed="v")
    with pytest.raises(ValueError):
        verdict(rows(dict.fromkeys(G, 0)), a, [control], seed="v")


def test_verdict_refuses_arms_the_registered_seed_did_not_draw():
    a = assign(G, "v")
    data = rows(dict.fromkeys(G, 0))
    assert verdict(data, a, [], seed="v")["seed"] == "v"
    with pytest.raises(ValueError, match="registered seed"):
        verdict(data, {g: CONTROL if x == TREATED else TREATED for g, x in a.items()}, [], seed="v")


def test_strata_must_name_every_group_and_allow_two_arms():
    with pytest.raises(ValueError, match="differ"):
        assign(G, "v", {"typo": "a"})
    with pytest.raises(ValueError, match="empty"):
        assign(["a", "b"], "v", {"a": "1", "b": "2"})
