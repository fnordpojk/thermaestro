"""The rules for sending to a register, as a model (`writepath/delivery.py`): with all of them, no
order of what can happen breaks anything; without any one of them, some order does. Nothing uses
them yet."""

import os
import random
from concurrent.futures import ProcessPoolExecutor
from functools import partial

import pytest
from writepath.delivery import RULES, Rules, explore, settles, wander


def test_with_every_rule_no_order_breaks_anything() -> None:
    """Nor leaves anything that never comes to an end."""
    found = explore(Rules(runs=2, messages=3, others=1))
    assert not found.broken, found.broken
    assert len(found.states) > 500_000  # it did look
    never = {why: s for s in found.states[::97] if (why := settles(s)) is not None}
    assert not never


@pytest.mark.parametrize("rule", RULES)
def test_no_rule_can_be_left_out(rule: str) -> None:
    others = 2 if rule == "at once" else 1
    found = explore(Rules(rule, runs=2, messages=3, others=others), all_of_it=False)
    assert found.broken


def test_what_no_rule_prevents_is_a_change_during_the_gateways_own_restore() -> None:
    """Between its reading and its write. Only the gateway could."""
    rules = Rules(runs=2, messages=3, others=1)
    rules.gateway_races = True
    ways = explore(rules).broken
    assert set(ways) == {"someone else's value written over"}
    assert ways["someone else's value written over"][-2:] == [
        "the gateway reads it",
        "someone else changes it",
    ]


@pytest.mark.nightly
def test_nor_does_any_order_of_more() -> None:
    found = explore(Rules(runs=2, messages=3, others=2))
    assert not found.broken, found.broken


@pytest.mark.nightly
def test_nor_does_any_long_one_by_chance() -> None:
    first = random.SystemRandom().randrange(10**6, 10**9)
    far = partial(wander, Rules(runs=4, messages=6, others=3), walks=10_000)
    with ProcessPoolExecutor(os.cpu_count()) as pool:
        for seed, broken in enumerate(pool.map(far, range(first, first + 50)), start=first):
            assert not broken, (seed, broken)


def test_one_by_chance_does_find_what_is_missing() -> None:
    assert wander(Rules("answered", runs=4, messages=6, others=3), seed=1, walks=200)
