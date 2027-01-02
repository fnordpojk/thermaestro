"""The rules for sending to a register, as a model (`writepath/delivery.py`): with all of them, no
order of what can happen breaks anything; without any one of them, some order does. Nothing uses
them yet."""

import pytest
from writepath.delivery import (
    FOUND,
    OURS,
    PERSONS_SAME,
    RULES,
    Broken,
    Core,
    Real,
    Rules,
    State,
    Told,
    explore,
    follow,
    may_land,
    settles,
    wrong,
)

CHANGED = (
    "comes, from address 0",
    "hears that it is alone",
    "reads it",
    "asks to arm: done",
    "changes it",
)
EXCUSED = {
    "Thermaestro: changed since it was read",
    "Thermaestro: the same number",
    "the gateway: the same number",
}
"""What is written over all the same, as nobody could have known. `test_writepath_loop.py` tells the
ways to it apart."""
LANDED = (*CHANGED, "comes: ours", "the pump takes ours")


def test_with_every_rule_no_order_breaks_anything() -> None:
    """However often either starts again. Nor is anything left that never comes to an end."""
    rules = Rules(others=1, waiting=2)
    found = explore(rules)
    assert not found.broken, found.broken
    assert rules.excused == EXCUSED
    assert len(found.states) > 1_000_000  # it did look
    never = {why: s for s in found.states[::97] if (why := settles(s)) is not None}
    assert not never


@pytest.mark.parametrize("rule", RULES)
def test_no_rule_can_be_left_out(rule: str) -> None:
    assert explore(Rules(rule, others=1, waiting=2), all_of_it=False).broken


def test_what_no_rule_prevents_is_a_change_during_the_gateways_own_restore() -> None:
    """Between its reading and its write. Only the gateway could, and at the pump's own display not
    even that."""
    rules = Rules(others=1, waiting=2)
    rules.gateway_races = True
    ways = explore(rules, all_of_it=False).broken
    assert set(ways) == {"someone else's value written over"}
    assert ways["someone else's value written over"][-2:] == [
        "the gateway reads it",
        "someone else changes it",
    ]


@pytest.mark.nightly
def test_nor_does_any_order_of_more() -> None:
    for others, waiting in ((1, 3), (2, 2)):  # one at a time: each takes gigabytes
        broken = explore(Rules(others=others, waiting=waiting)).broken
        assert not broken, (others, waiting, broken)


# --- A person's word ----------------------------------------------------------------------


def test_a_word_said_before_the_change_lands_ends_nothing() -> None:
    """What is owed, the request and the entry each stay, also once Thermaestro is gone."""
    said = follow(Rules(), *CHANGED, "a person says")
    gone = follow(Rules(), *CHANGED, "a person says", "comes: ours", "the pump takes", "killed")
    for s in (said, gone):
        assert (s.row.owed, s.row.out, s.row.armed, s.row.ask) == (True, OURS, True, True)
        assert (s.real.entry, s.real.kept) == ("armed", "armed")
        assert wrong(s) is None
    assert gone.real.holds == OURS


@pytest.mark.parametrize(
    ("kept", "why"),
    [
        ({"owed": False}, "what is to be restored is forgotten"),
        ({"out": None}, "a request that may still arrive is forgotten"),
        ({"entry": "none"}, "the gateway wouldn't restore it"),
        ({"kept": "none"}, "the gateway wouldn't restore it"),
    ],
)
@pytest.mark.parametrize("killed", [False, True])
def test_each_of_the_three_is_judged_by_itself(
    kept: dict[str, object], why: str, killed: bool
) -> None:
    """Any one of them gone is wrong, whatever the two others say."""
    s = follow(Rules(), *CHANGED, *(["killed"] if killed else []))
    assert wrong(s) is None
    row = s.row._replace(**{k: v for k, v in kept.items() if k in s.row._fields})  # type: ignore[arg-type]
    real = s.real._replace(**{k: v for k, v in kept.items() if k in s.real._fields})  # type: ignore[arg-type]
    assert wrong(s._replace(row=row, real=real)) == why


def test_a_word_with_nothing_on_its_way_ends_it_once_the_entry_is_gone() -> None:
    steps = (*LANDED, "hears its answer", "a person says")
    waits = follow(Rules(), *steps)
    assert waits.row.owed
    done = follow(Rules(), *steps, "asks to disarm: done")
    assert (done.row.owed, done.row.armed, done.real.kept) == (False, False, "none")
    assert done.real.holds == PERSONS_SAME
    unsaid = follow(Rules(), *steps, "asks to disarm: it can't be stored")
    assert unsaid.row.owed


# --- The gateway's power ------------------------------------------------------------------


def chosen_again(rules: Rules) -> State:
    """Restored and disarmed; then a person chooses the very value Thermaestro had set, and the
    gateway loses power."""
    return follow(
        rules,
        *LANDED,
        "hears its answer",
        "reads it",
        "restores it",
        "comes: found",
        "the pump takes",
        "hears its answer",
        "reads it",
        "asks to disarm: done",
        "a person writes the same",
        "comes: a person's, the same",
        "the pump takes",
        "hears its answer",
        "the gateway loses power",
    )


def test_a_persons_choice_of_the_same_value_outlasts_a_loss_of_power() -> None:
    s = chosen_again(Rules())
    assert (s.real.holds, s.real.entry) == (PERSONS_SAME, "none")


def test_with_a_disarm_confirmed_before_it_is_stored_it_doesnt() -> None:
    rules = Rules("durable")
    s = chosen_again(rules)
    assert s.real.entry == "armed"
    after = dict(step for part in rules.steps(s) for step in part)["the gateway starts to restore"]
    after = dict(step for part in rules.steps(after) for step in part)["the gateway reads it"]
    with pytest.raises(Broken, match="a person's value written over"):
        [step for part in rules.steps(after) for step in part]


# --- What it can tell ---------------------------------------------------------------------


@pytest.mark.parametrize("asks", ["count", "comes again"])
def test_which_of_two_entries_is_gone_isnt_known(asks: str) -> None:
    """Its own or the other: it is told the same, so it knows the same, and restores nothing."""
    core = Core(alive=True, alone=True, armed=True, owed=True, read=OURS)
    if asks == "count":
        core = core._replace(there=1)
    after = core.comes(Rules(), 0, Told(armed=1))
    assert after.there == 0
    assert not after._replace(read=OURS).may_restore(Rules())
    assert after.reads(Rules(), OURS).unsure


def test_only_the_word_and_what_it_knows_reach_what_it_decides() -> None:
    """The gateway tells how many, and nothing else of the entry."""
    assert Told._fields == ("armed",)
    assert not set(Core._fields) & (set(Real._fields) - {"answers"})


def test_all_there_is_known_and_restored() -> None:
    core = Core(alive=True, alone=True, armed=True, owed=True).comes(Rules(), 0, Told(armed=2))
    assert core.reads(Rules(), OURS).may_restore(Rules())
    assert not core.reads(Rules(), FOUND).owed


def test_a_request_may_land_from_any_session_or_the_gateways_queue() -> None:
    assert may_land(Real(sessions=(None, ("cancel", OURS))))
    assert may_land(Real(queued=(1, OURS)), OURS)
    assert not may_land(Real(queued=(1, OURS)), FOUND)
    assert not may_land(Real(sessions=(("cancel", "arm"), None)))
