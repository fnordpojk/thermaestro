"""What `core/registers.py` lets through, tried on a device (`writepath/loop.py`): in no order of
what can happen is somebody's value written over that anyone could have known of, nor anything of
Thermaestro's forgotten; what is needed for the household's sake is done without asking. And that
this would show it: each fault planted here is found."""

from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest
from writepath.loop import (
    EARLY,
    EMPTIED,
    FIRST,
    FOUND,
    FREES,
    LEFT,
    NO_WORD,
    NOT_BACK,
    SECOND,
    THEIRS,
    UNHEARD,
    UNKEPT,
    UNSTORED,
    Learn,
    Rules,
    World,
    Wrong,
    ends,
    explore,
    follow,
    usable,
)

from thermaestro.core import registers as r
from thermaestro.core.registers import (
    Acknowledged,
    Answered,
    Arming,
    By,
    Closed,
    Delivery,
    Event,
    Outcome,
    Read,
    Reason,
    Reconnected,
    Record,
    Reported,
    Reserved,
    There,
    Word,
    learn,
)

ONE = (FIRST,)

BY_GATEWAY = {
    "restored by the gateway: the same number, set since",
    "restored by the gateway: the same number, it lost power before storing its write",
}
"""Both are accepted, and nothing wider: `INVARIANTS.md`."""
BY_THERMAESTRO = {
    "restored by Thermaestro: the same number, set since",
    "restored by Thermaestro: the same number, Thermaestro's never came",
}
RELEASED = {"a block released for the household's sake"}
OWNS = {"a block released by the gateway: the household's own"}
INFERRED = {"a block released by the gateway: read as Thermaestro's"}
MISTAKEN = {"a block released that Thermaestro never activated"}
"""Accepted by itself, under its own conditions: `INVARIANTS.md`."""
KNOWN = BY_GATEWAY | BY_THERMAESTRO | {"changed again by Thermaestro: the same number"}
"""Someone sets the very number of Thermaestro's, and nothing that anyone was told tells the two
apart."""
REPLACED = {"restored by the gateway: what someone else had replaced"}
"""Accepted: once Thermaestro is gone, there is nobody to ask."""
CROSSED = {"changed before the device had done what it had accepted"}
"""In those seconds: nobody can know, and nobody can stop what the device has accepted."""

WHOLE: dict[str, tuple[dict[str, Any], set[str]]] = {
    "nobody else": ({"others": 0, "persons": 0, "values": ONE}, set()),
    "a block": ({"others": 0, "persons": 0, "values": ONE, "block": True}, set()),
    "a gateway that restores nothing": ({"values": ONE, "guarded": False}, BY_THERMAESTRO),
}
WIDER: dict[str, tuple[dict[str, Any], set[str]]] = {
    "someone else": ({"persons": 0, "values": ONE}, BY_GATEWAY | BY_THERMAESTRO | REPLACED),
    "a person": ({"others": 0, "values": ONE}, set()),
    "nobody else, and it is done later": (
        {"others": 0, "persons": 0, "values": ONE, "lags": True},
        set(),
    ),
    "a block, and someone else": (
        {"persons": 0, "values": ONE, "block": True, "guarded": False},
        BY_THERMAESTRO | RELEASED | MISTAKEN,
    ),
}

ALLOWED = KNOWN | RELEASED | MISTAKEN | OWNS | INFERRED | CROSSED | REPLACED

UNPROTECTED = {UNKEPT, UNSTORED, NOT_BACK, UNHEARD, EMPTIED, LEFT}
UNPROTECTED_BLOCK = {UNSTORED, EMPTIED, LEFT}
"""Why the gateway would leave Thermaestro's value there: these, and no other. What each comes to,
and who has accepted that, is in `INVARIANTS.md`."""


def tried(bounds: dict[str, Any], unknowable: set[str]) -> None:
    found = explore(Rules(**bounds))
    assert not found.broken, found.broken
    assert found.whole
    assert found.unknowable == unknowable
    assert set(found.unprotected) == (causes(bounds) if bounds.get("guarded", True) else set())


def causes(bounds: dict[str, Any]) -> set[str]:
    """That the gateway never heard of a block, nor read it, takes a write of someone else's."""
    if bounds.get("block"):
        alone = bounds.get("others") == bounds.get("persons") == 0
        return UNPROTECTED_BLOCK if alone else UNPROTECTED_BLOCK | {NO_WORD}
    return UNPROTECTED | {EARLY} if bounds.get("lags") else UNPROTECTED


@pytest.mark.parametrize("name", WHOLE)
def test_no_order_breaks_anything(name: str) -> None:
    tried(*WHOLE[name])


@pytest.mark.nightly
@pytest.mark.parametrize("name", WIDER)
def test_nor_does_any_order_of_more(name: str) -> None:
    tried(*WIDER[name])


NEAREST: dict[str, dict[str, Any]] = {
    "two values": {"others": 1, "persons": 1},
    "steps": {"others": 1, "persons": 1, "values": ONE, "steps": True},
    "two values of a block": {"others": 1, "persons": 1, "block": True},
    "a person who takes their time": {"others": 1, "persons": 0, "dialogue": True},
    "a change that is done later": {"others": 1, "persons": 1, "values": ONE, "lags": True},
    "a block that is there later": {
        **{"others": 1, "persons": 1, "values": ONE},
        **{"block": True, "lags": True},
    },
}
"""Too many to try them all: the nearest are, up to a number of steps."""


@pytest.mark.parametrize("name", NEAREST)
def test_nor_do_the_nearest_of_these(name: str) -> None:
    found = explore(Rules(**NEAREST[name]), 150_000)
    assert not found.broken, found.broken
    assert found.unknowable <= ALLOWED
    assert set(found.unprotected) <= causes(NEAREST[name])
    assert found.steps >= 6


@pytest.mark.nightly
@pytest.mark.parametrize("name", NEAREST)
def test_nor_do_more_of_these(name: str) -> None:
    found = explore(Rules(**NEAREST[name]), 2_500_000)
    assert not found.broken, found.broken
    assert found.unknowable <= ALLOWED


# --- From where it matters ----------------------------------------------------------------

CHANGE = ("reads it", "arms 1", f"sends {FIRST} for a setting")
DOES = f"the device accepts and does {FIRST}"
CHANGED = (*CHANGE, DOES, "hears its answer", "reads it")
AGAIN = ("arms 2", f"sends {SECOND} for a setting")
NOT_DONE = f"the device accepted, and doesn't do {SECOND}"
UNSURE = (*CHANGED, *AGAIN, NOT_DONE, "hears its answer")
RELEASE = ("it is due: the minimum temperature", f"sends {FOUND} for a protective release")
FAILED = f"the device accepted, and doesn't do {FOUND}"

TWO_VALUES: dict[str, Any] = {"others": 1, "persons": 0}
BLOCK: dict[str, Any] = {**TWO_VALUES, "values": ONE, "block": True}
BLINDS: dict[str, Any] = {**TWO_VALUES, "values": ONE, "blinds": True}
LAGS: dict[str, Any] = {**BLOCK, "lags": True}
LATER = f"the device accepts, and does later, {FIRST}"
NOW_DOES = f"the device does {FIRST} now"
UNDER_WAY = (
    *(*CHANGED, "killed", "its session is over"),
    *("the gateway triggers 1", "the gateway reads for 1"),
    *("the gateway hands over its write for 1", "starts"),
)
"""Thermaestro comes back while the pump has the gateway's release."""
FROM: dict[str, tuple[dict[str, Any], tuple[str, ...]]] = {
    "either of two values may be there": (TWO_VALUES, UNSURE),
    "a person is asked which": (TWO_VALUES, (*UNSURE, "reads it")),
    "a person has said": (TWO_VALUES, (*UNSURE, "reads it", "a person says it is Thermaestro's")),
    "a person is being asked": (
        {**TWO_VALUES, "dialogue": True},
        (*UNSURE, "reads it, and shows a person"),
    ),
    "a person has said that all is well": (
        TWO_VALUES,
        (*UNSURE, "reads it", "a person says all is well"),
    ),
    "the gateway has found the second gone": (
        TWO_VALUES,
        (
            *(*UNSURE, "the gateway loses power", "the gateway triggers 2"),
            *("the gateway reads for 2", "connects"),
        ),
    ),
    "a release that wasn't done": (BLOCK, (*CHANGED, *RELEASE, FAILED)),
    "and Thermaestro is gone": (BLOCK, (*CHANGED, *RELEASE, FAILED, "killed")),
    "and the gateway couldn't tell": (
        BLOCK,
        (
            *(*CHANGED, *RELEASE, FAILED, "killed", "its session is over"),
            *("the gateway triggers 1", "the gateway reads for 1"),
        ),
    ),
    "a change of which the gateway stored nothing": (
        TWO_VALUES,
        (*CHANGED, *AGAIN, f"{NOT_DONE}, and the gateway loses power first"),
    ),
    "a restoration of the gateway's that wasn't done": (
        TWO_VALUES,
        (
            *(*CHANGED, "killed", "its session is over"),
            *("the gateway triggers 1", "the gateway reads for 1"),
            "the gateway writes for 1, kept=False: restored",
        ),
    ),
    "the gateway's write waits": (
        {**TWO_VALUES, "values": ONE},
        (*CHANGED, "its session is over", "the gateway triggers 1", "the gateway reads for 1"),
    ),
    "a release of the gateway's that wasn't done": (
        BLOCK,
        (
            *(*CHANGED, "killed", "its session is over"),
            *("the gateway triggers 1", "the gateway reads for 1"),
            *("the gateway hands over its write for 1",),
            *("the gateway writes for 1, kept=False: not verified",),
        ),
    ),
    "and Thermaestro comes back while the pump has it": (
        BLOCK,
        (
            *(*CHANGED, "killed", "its session is over"),
            *("the gateway triggers 1", "the gateway reads for 1"),
            *("the gateway hands over its write for 1", "starts"),
        ),
    ),
    "and the pump does it only later": (LAGS, (*UNDER_WAY, "reads it")),
    "a block accepted, and not there yet": (LAGS, (*CHANGE, LATER)),
    "the same, and the gateway hears no answer": (
        LAGS,
        (*CHANGE, f"{LATER}, and the gateway hears no answer"),
    ),
    "a change accepted, and not done yet": (
        {**TWO_VALUES, "values": ONE, "lags": True},
        (*CHANGE, LATER),
    ),
    "a release that is yet to be done": (
        LAGS,
        (*CHANGED, *RELEASE, f"the device accepts, and does later, {FOUND}"),
    ),
    "a block the gateway never heard accepted": (
        BLOCK,
        (*CHANGE, f"{DOES}, and the gateway hears no answer", "hears that it is over", "reads it"),
    ),
    "someone has written another since, and its answer isn't heard": (
        {**TWO_VALUES, "others": 2, "values": ONE},
        (*CHANGE, DOES, "someone writes 1 through the route, kept=False"),
    ),
    "someone has written another before it came": (
        {**TWO_VALUES, "others": 2, "values": ONE},
        (*CHANGE, "someone writes 1 through the route, kept=False"),
    ),
    "a gateway that can't read what it had": (
        BLINDS,
        (*CHANGED, "the gateway loses power, and can't read what it had"),
    ),
    "the same, of a block": (
        {**BLINDS, "block": True},
        (*CHANGED, "the gateway loses power, and can't read what it had"),
    ),
}
"""States that a search from the start comes to late, or not at all, within what it can do."""


def from_there(name: str, most: int) -> None:
    bounds, way = FROM[name]
    found = explore(Rules(**bounds), most, start=follow(Rules(**bounds), *way))
    assert not found.broken, found.broken
    assert found.unknowable <= ALLOWED
    assert set(found.unprotected) <= causes(bounds)
    assert found.whole or found.steps >= 4


@pytest.mark.parametrize("name", FROM)
def test_nor_does_what_follows_from_these(name: str) -> None:
    from_there(name, 40_000)


@pytest.mark.nightly
@pytest.mark.parametrize("name", FROM)
def test_nor_does_more_of_what_follows_from_these(name: str) -> None:
    from_there(name, 1_000_000)


# --- What is accepted, and no more --------------------------------------------------------

SOMEONES = f"someone sets {FIRST}"
GONE = ("killed", "its session is over", "the gateway triggers 1", "the gateway reads for 1")
WRITES = "the gateway writes for 1, kept=True: restored"
SINCE, UNKNOWN = sorted(BY_GATEWAY, reverse=True)
RESTORES = (*CHANGED, "it is due: Thermaestro stops", f"sends {FOUND} for a restoration")
RESTORED = f"the device accepts and does {FOUND}"
UNSTORED_THEN = f"{RESTORED}, and the gateway loses power first"

GATEWAYS: dict[str, tuple[tuple[str, ...], str | None]] = {
    "the same number, with nothing said since": ((*CHANGED, SOMEONES), SINCE),
    "another was read since": (
        (*CHANGED, f"someone sets {THEIRS}", "reads it", SOMEONES),
        None,
    ),
    "it was accepted, and read as not done": (
        (*CHANGE, f"the device accepted, and doesn't do {FIRST}", "reads it", SOMEONES),
        None,
    ),
    "its change never came": ((*CHANGE, f"{FIRST} never reaches it", SOMEONES), None),
    "its change was refused": (
        (*CHANGE, f"the device refused, and doesn't do {FIRST}", SOMEONES),
        None,
    ),
    "someone wrote another through the gateway": (
        (*CHANGED, f"someone writes {THEIRS} through the route, kept=True", SOMEONES),
        None,
    ),
    "a restoration of which it lost power": (
        (*RESTORES, UNSTORED_THEN, SOMEONES),
        UNKNOWN,
    ),
    "the same, and read since": (
        (*RESTORES, UNSTORED_THEN, "connects", "reads it", SOMEONES),
        None,
    ),
    "a restoration, stored": (
        (*RESTORES, RESTORED, SOMEONES),
        None,
    ),
}
"""What went before a gateway that remembers nothing writes over someone's value: what is accepted,
and its nearest neighbors, which aren't."""


@pytest.mark.parametrize("name", GATEWAYS)
def test_the_gateway_may_write_over_only_what_is_accepted(name: str) -> None:
    way, accepted = GATEWAYS[name]
    rules = Rules(others=2, persons=0, values=ONE, remembers=False)
    there = follow(rules, *way)
    gone = tuple(step for step in GONE if step != "its session is over" or there.linked)
    writing = follow(rules, *gone, start=there)
    assert (writing.holds, writing.whose) == (FIRST, "someone's")
    if accepted is None:
        with pytest.raises(Wrong, match="written over by the gateway"):
            follow(rules, WRITES, start=writing)
    else:
        follow(rules, WRITES, start=writing)
        assert rules.unknowable == {accepted}


@pytest.mark.parametrize("name", [n for n, (_, accepted) in GATEWAYS.items() if accepted is None])
def test_and_the_gateway_there_is_leaves_the_others_alone(name: str) -> None:
    rules = Rules(others=2, persons=0, values=ONE)
    there = follow(rules, *GATEWAYS[name][0])
    gone = tuple(step for step in GONE if step != "its session is over" or there.linked)
    assert [e.state for e in follow(rules, *gone, start=there).entries] == [Outcome.UNCLEAR.value]


THERE = World(holds=FIRST, whose="someone's", untold=frozenset({FIRST}), came=True, took=True)
AGAINST: dict[str, tuple[World, By, str | None]] = {
    "the same number, and nobody was told": (THERE, By.RESTORE, "set since"),
    "Thermaestro's never came": (THERE._replace(came=False), By.RESTORE, "never came"),
    "but it was told that it was replaced": (
        THERE._replace(untold=frozenset()),
        By.RESTORE,
        None,
    ),
    "of another of its values": (THERE._replace(untold=frozenset({SECOND})), By.RESTORE, None),
    "another number": (THERE._replace(holds=THEIRS), By.RESTORE, None),
    "set after the reading it rests on": (
        THERE._replace(holds=THEIRS, raced=True),
        By.RESTORE,
        "",
    ),
    "changed again": (THERE, By.SETTING, "changed again"),
    "changed again, though told": (THERE._replace(untold=frozenset()), By.SETTING, None),
    "a block": (THERE._replace(untold=frozenset()), By.RELEASE, "a block released"),
    "a block, for no need": (THERE._replace(untold=frozenset()), By.RESTORE, None),
    "a block that was never activated": (
        THERE._replace(untold=frozenset(), took=False),
        By.RELEASE,
        None,
    ),
    "a block that has ended": (THERE._replace(untold=frozenset(), ended=True), By.RELEASE, None),
    "a block that was never activated, and read as if it were": (
        THERE._replace(untold=frozenset(), took=False, mistook=True),
        By.RELEASE,
        "never activated",
    ),
    "the same, for no need": (
        THERE._replace(untold=frozenset(), took=False, mistook=True),
        By.RESTORE,
        None,
    ),
    "the same, and it has ended": (
        THERE._replace(untold=frozenset(), took=False, mistook=True, ended=True),
        By.RELEASE,
        None,
    ),
    "a block of theirs, another": (
        THERE._replace(untold=frozenset(), holds=THEIRS),
        By.RELEASE,
        None,
    ),
}


@pytest.mark.parametrize("name", AGAINST)
def test_thermaestro_may_write_over_only_what_is_accepted(name: str) -> None:
    w, by, accepted = AGAINST[name]
    rules = Rules(others=1, persons=0, block=True)
    way = w._replace(coming=(SECOND if by is By.SETTING else FOUND, by))
    if accepted is None:
        with pytest.raises(Wrong, match="somebody's value written over"):
            list(rules._device(way))
        return
    list(rules._device(way))
    if accepted:
        (excuse,) = rules.unknowable
        assert accepted in excuse
    else:  # in the seconds after its reading: nobody can know, and nothing is noted
        assert not rules.unknowable


LOST_ONE = (*CHANGE, f"{FIRST} never reaches it", "hears that it is over")
STOPS = ("it is due: Thermaestro stops", f"sends {FOUND} for a restoration", FAILED)


def test_someones_block_can_be_taken_for_one_that_never_came() -> None:
    """Accepted. Thermaestro's block is lost, and someone sets the same: it is read as its own, and
    nothing shows otherwise. Restoring it isn't done; released for protection, it is theirs."""
    way = (*LOST_ONE, SOMEONES, "reads it", *STOPS, "hears its answer", "reads it")
    needed = follow(Rules(**BLOCK), *way, *RELEASE)
    rules = Rules(**BLOCK)
    follow(rules, f"the device accepts and does {FOUND}", start=needed)
    assert rules.unknowable == MISTAKEN


def test_but_not_where_another_value_was_read_before_theirs() -> None:
    there = follow(Rules(**BLOCK), *LOST_ONE, "reads it", SOMEONES, "reads it")
    assert there.record.owed is None


def test_a_release_that_isnt_needed_now_isnt_accepted() -> None:
    rules = Rules(others=1, persons=0, values=ONE, block=True)
    event = Reserved("x", By.RELEASE, FOUND)
    needed = THERE._replace(due=frozenset({Reason.MINIMUM}))
    rules._may_send(needed, event)
    for due in (frozenset[Reason](), frozenset({Reason.STOP})):
        with pytest.raises(Wrong):
            rules._may_send(needed._replace(due=due), event)
    with pytest.raises(Wrong):
        Rules(others=1, persons=0, values=ONE)._may_send(needed, event)


# --- What another program wrote right before its own ------------------------------------------

WROTE = f"someone writes {THEIRS} through the route, kept=True"
BEFORE_ITS_OWN = (*CHANGE, WROTE, DOES, "hears its answer", "reads it")
STOP = "it is due: Thermaestro stops"
REPLACED_IN: dict[str, dict[str, Any]] = {
    "a setting": {**TWO_VALUES, "values": ONE, "others": 2},
    "a block": {**BLOCK, "others": 2},
}


@pytest.mark.parametrize("name", REPLACED_IN)
def test_thermaestro_asks_what_to_restore_and_the_gateway_alone_restores_it(name: str) -> None:
    rules = Rules(**REPLACED_IN[name])
    there = follow(rules, *BEFORE_ITS_OWN)
    assert (there.holds, there.whose, there.record.ask) == (FIRST, "Thermaestro's", True)
    due = follow(rules, STOP, start=there)
    assert not [n for part in rules.steps(due) for n, _ in part if n == RESTORES[-1]]
    if name == "a block":
        assert follow(rules, *RELEASE, start=there).coming == (FOUND, By.RELEASE)
    assert not rules.unknowable
    assert alone(rules, follow(rules, "killed", start=there)).holds == FOUND
    assert rules.unknowable == REPLACED


@pytest.mark.parametrize(
    "then",
    [
        (f"someone writes {THEIRS} through the route, kept=False",),
        (f"someone sets {THEIRS}", "reads it", SOMEONES),
    ],
    ids=["another wrote since", "another was read since"],
)
def test_but_not_once_it_cant_go_by_its_own_last_write(then: tuple[str, ...]) -> None:
    """The nearest neighbors: for an ordinary setting the gateway leaves them alone, and one that
    remembers nothing is found."""
    bounds = {**REPLACED_IN["a setting"], "others": 3}
    way = (*BEFORE_ITS_OWN, *then, "killed")
    rules = Rules(**bounds)
    assert alone(rules, follow(rules, *way)).holds == FIRST
    forgets = Rules(**bounds, remembers=False)
    with pytest.raises(Wrong, match="written over by the gateway"):
        alone(forgets, follow(forgets, *way))


def test_nor_is_a_new_change_that_rests_on_what_they_wrote() -> None:
    """The first never went out. What they wrote is read, and is what the second is to restore."""
    rules = Rules(**{**REPLACED_IN["a setting"], "guarded": False})
    way = ("reads it", f"sends {FIRST} for a setting, and is killed first", "starts", WROTE)
    there = follow(rules, *way, "hears that it is over", "reads it")
    assert there.record.owed is None
    again = (f"sends {FIRST} for a setting", DOES, "hears its answer", "reads it", STOP)
    there = follow(rules, *again, f"sends {THEIRS} for a restoration", start=there)
    assert there.coming == (THEIRS, By.RESTORE)


def test_nor_by_thermaestro_which_is_found() -> None:
    """It goes only by who came last, and that was Thermaestro."""

    def forgets(now: Record, event: Event) -> Record:
        then = learn(now, event)
        if then.owed is None or not then.owed.outdated:
            return then
        then = replace(then, owed=replace(then.owed, outdated=False))
        asks = then.ask and then.owed is not None and then.owed.doubtful
        return replace(then, ask=asks, owner=then.owner if asks else r.Owner.THERMAESTRO)

    for bounds in REPLACED_IN.values():
        rules = Rules(forgets, **bounds)
        found = explore(rules, 200_000, all_of_it=False, start=follow(rules, *CHANGE))
        assert "restored to what someone else had replaced" in found.broken


# --- A release that is lost ---------------------------------------------------------------

LOST = (*CHANGED, *RELEASE, FAILED)
ALONE = (
    "its session is over",
    "the gateway can read",
    "the gateway triggers",
    "the gateway reads",
    "the gateway hands over",
    "the gateway writes",
)


def alone(rules: Rules, w: World) -> World:
    """What the gateway makes of it by itself, with a pump that does what it accepts from now on."""
    return ends(rules, w, ALONE, lambda *_: False)


HANDS = "the gateway hands over its write for 1"
TRIES = "the gateway writes for 1, kept=False: not verified"
UNHEARD_OF = f"{DOES}, and the gateway hears no answer"
LOSSES: dict[str, tuple[tuple[str, ...], str]] = {
    "Thermaestro's release wasn't done": ((*LOST, "killed"), ""),
    "a person's change wasn't done": (
        (*CHANGED, "sends 3 for a person", "the device accepted, and doesn't do 3", "killed"),
        "",
    ),
    "the gateway's own release wasn't done": ((*CHANGED, "killed", *GONE[1:], HANDS, TRIES), ""),
    "the pump didn't answer the gateway": (
        (*CHANGED, "killed", *GONE[1:3], "the gateway hears no answer for 1"),
        "",
    ),
    "the gateway couldn't read what it had for a while": (
        (*LOST, "the gateway loses power, and can't read what it had", "killed"),
        "",
    ),
    "the gateway lost power as it activated it": (
        (*CHANGE, f"{DOES}, and the gateway loses power first", "killed"),
        UNSTORED,
    ),
    "the gateway lost all it had": (
        (*CHANGED, "the gateway loses all it had", "killed"),
        EMPTIED,
    ),
    "the gateway never heard that it was accepted": (
        (*CHANGE, UNHEARD_OF, "hears that it is over", "reads it", *RELEASE, FAILED, "killed"),
        "",
    ),
    "nor was its own release done, and Thermaestro never tried": (
        (*CHANGE, UNHEARD_OF, "reads it", "killed", *GONE[1:], HANDS, TRIES),
        "",
    ),
    "nor had anyone read it but the gateway, for that": (
        (*CHANGE, UNHEARD_OF, "killed", *GONE[1:], HANDS, TRIES),
        "",
    ),
    "it never heard that, and a person's change wasn't done": (
        (
            *(*CHANGE, UNHEARD_OF, "hears that it is over", "reads it"),
            *("sends 3 for a person", "the device accepted, and doesn't do 3", "killed"),
        ),
        "",
    ),
    "the same, before anyone had read the block": (
        (
            *(*CHANGE, UNHEARD_OF, "hears that it is over"),
            *("sends 3 for a person", "the device accepted, and doesn't do 3", "killed"),
        ),
        NO_WORD,
    ),
}
"""How a block of Thermaestro's could stay once it is gone, and why it does. No reason: it is
released."""


@pytest.mark.parametrize("name", LOSSES)
def test_a_block_left_behind_is_released_but_for_these(name: str) -> None:
    way, why = LOSSES[name]
    rules = Rules(**{**BLOCK, "persons": 1}, blinds=True)
    end = alone(rules, follow(rules, *way))
    assert (end.holds, end.bare) == ((FIRST, why) if why else (FOUND, ""))
    assert not rules.unknowable


def test_a_block_whose_answer_was_lost_is_released_as_long_as_nothing_else_was_sent() -> None:
    """Its client's was the last write yet: that is what any entry goes by."""
    rules = Rules(**BLOCK)
    way = (*CHANGE, UNHEARD_OF, "hears that it is over", "reads it", "killed")
    assert alone(rules, follow(rules, *way)).holds == FOUND


def test_one_that_goes_by_the_pumps_answer_alone_leaves_it() -> None:
    way = LOSSES["the gateway never heard that it was accepted"][0]
    rules = Rules(**BLOCK, infers=False)
    end = alone(rules, follow(rules, *way))
    assert (end.holds, end.bare) == (FIRST, NO_WORD)


NEVER = f"the device accepted, and doesn't do {FIRST}, and the gateway hears no answer"
ANOTHER = f"someone writes {THEIRS} through the route, kept=False"
"""So that it isn't released as whatever its client's last write has set."""
READ_AS: dict[str, tuple[tuple[str, ...], str | None]] = {
    "read as the block": ((*CHANGE, NEVER, SOMEONES, "reads it", ANOTHER), "read as"),
    "never read": ((*CHANGE, NEVER, SOMEONES, ANOTHER), None),
    "refused": (
        (*CHANGE, f"the device refused, and doesn't do {FIRST}", SOMEONES, "reads it", ANOTHER),
        None,
    ),
    "it never reached the pump": (
        (*CHANGE, f"{FIRST} never reaches it", SOMEONES, "reads it", ANOTHER),
        None,
    ),
    "read before as not there": (
        (*CHANGE, NEVER, "reads it", SOMEONES, "reads it", ANOTHER),
        None,
    ),
    "read since as over": (
        (
            *(*CHANGE, NEVER, SOMEONES, "reads it", f"someone sets {THEIRS}", "reads it"),
            *(SOMEONES, ANOTHER),
        ),
        None,
    ),
    "another was written before it was read": (
        (*CHANGE, NEVER, ANOTHER, SOMEONES, "reads it"),
        None,
    ),
    "read before it could show": (
        (
            *(*CHANGE, f"{LATER}, and the gateway hears no answer", SOMEONES, "reads it"),
            *(f"the device never does {FIRST}", ANOTHER),
        ),
        None,
    ),
    "the gateway heard it accepted": (
        (*CHANGE, f"the device accepted, and doesn't do {FIRST}", SOMEONES, "reads it", ANOTHER),
        "own",
    ),
}
"""What went before a gateway that remembers nothing releases someone's block: what is accepted, for
one that was read as Thermaestro's, and its nearest neighbors, which aren't."""


@pytest.mark.parametrize("name", READ_AS)
def test_a_block_read_as_thermaestros_is_released_only_where_that_is_accepted(name: str) -> None:
    way, accepted = READ_AS[name]
    bounds = {**LAGS, "others": 4}
    rules = Rules(**bounds, remembers=False)
    writing = follow(rules, *way, *GONE)
    assert (writing.holds, writing.whose) == (FIRST, "someone's")
    if accepted is None:
        with pytest.raises(Wrong, match="written over by the gateway"):
            follow(rules, HANDS, start=writing)
    else:
        follow(rules, HANDS, start=writing)
        (excuse,) = rules.unknowable
        assert accepted in excuse
    now = Rules(**bounds)
    there = alone(now, follow(now, *way, "killed"))
    assert there.holds == (FIRST if accepted is None else FOUND)


def test_nor_is_any_setting_that_isnt_a_block() -> None:
    never = f"the device accepted, and doesn't do {FIRST}"
    way = (*CHANGE, never, SOMEONES, "reads it", ANOTHER)
    rules = Rules(**{**LAGS, "block": False, "others": 4}, remembers=False)
    with pytest.raises(Wrong, match="written over by the gateway"):
        follow(rules, *way, *GONE, WRITES)


# --- What the device does later -----------------------------------------------------------


def test_a_reading_from_before_the_gateways_release_was_over_permits_none() -> None:
    """Read while the pump has the gateway's release, told of that, and acknowledged. The same
    against the gateway's own code: `test_writepath_joint.py`."""
    due = "it is due: the minimum temperature"
    for done in (True, False, None):
        over = f"the gateway writes for 1, kept={done}: not verified"
        way = (*UNDER_WAY, "reads it", over, "hears the report of 1", due, "acknowledges 1")
        rules = Rules(**LAGS)
        there = follow(rules, *way)
        assert (there.record.read_since, there.record.release_waits_for) == (
            False,
            r.Waits.READING,
        )
        if done is None:  # read before that shows, it says no more than it did
            there = follow(rules, "reads it", start=there)
            assert there.record.release_waits_for is r.Waits.READING
            there = follow(rules, f"the device never does {FOUND}", start=there)
        if done is not True:
            released = follow(rules, "reads it", RELEASE[1], start=there)
            assert released.coming == (FOUND, By.RELEASE)


def test_a_report_of_when_the_pump_took_it_is_found() -> None:
    """Not of when that was over: what was read in between would count."""
    rules = Rules(**LAGS, stamps=False)
    found = explore(rules, 200_000, all_of_it=False, start=follow(rules, *UNDER_WAY, "reads it"))
    assert "released again, and nothing was read since the last write" in found.broken


@pytest.mark.parametrize("heard", [True, False])
def test_what_is_read_too_soon_doesnt_end_a_block(heard: bool) -> None:
    accepted = LATER if heard else f"{LATER}, and the gateway hears no answer"
    way = (*CHANGE, accepted, "reads it", NOW_DOES)
    rules = Rules(**LAGS)
    assert alone(rules, follow(rules, *way, "killed")).holds == FOUND
    hasty = Rules(**LAGS, patient=False)
    end = alone(hasty, follow(hasty, *way, "killed"))
    assert (end.holds, end.bare) == (FIRST, EARLY)


def test_but_the_gateway_leaves_any_other_setting_then() -> None:
    """It can't be told from someone's having set it back: `INVARIANTS.md`."""
    rules = Rules(**{**LAGS, "block": False})
    end = alone(rules, follow(rules, *CHANGE, LATER, "reads it", NOW_DOES, "killed"))
    assert (end.holds, end.bare) == (FIRST, EARLY)


def test_the_households_own_block_is_released_only_where_that_is_accepted() -> None:
    rules = Rules(**BLOCK)
    assert alone(rules, follow(rules, *LOST, "killed", SOMEONES)).holds == FOUND
    assert rules.unknowable == OWNS
    # Not one that was read to have ended.
    rules = Rules(**{**BLOCK, "others": 2})
    ended = follow(rules, *LOST, f"someone sets {THEIRS}", "reads it", SOMEONES, "killed")
    assert alone(rules, ended).holds == FIRST
    # Nor one that Thermaestro never activated, for all the gateway heard.
    never = f"the device refused, and doesn't do {FIRST}"
    refused = follow(rules, *CHANGE, never, SOMEONES, "killed")
    assert alone(rules, refused).holds == FIRST


# --- Handing over -------------------------------------------------------------------------

STUCK = (*CHANGED, "killed", *GONE[1:], HANDS, TRIES)
"""The gateway has tried to release it, and nothing came of that."""


def test_once_thermaestro_is_back_the_gateway_begins_nothing() -> None:
    rules = Rules(**BLOCK)
    for way in ((*STUCK, "starts"), (*CHANGED, "killed", *GONE[1:], "starts")):
        there = follow(rules, *way)
        assert [e.state for e in there.entries] == ["armed"]
        names = [name for name, _ in rules._gateway(there)]
        assert not [n for n in names if "triggers" in n or "writes" in n or "hands" in n]


def test_what_the_pump_has_taken_is_over_before_thermaestro_may_send() -> None:
    rules = Rules(**BLOCK)
    there = follow(rules, *CHANGED, "killed", *GONE[1:], HANDS, "starts")
    due = ("it is due: the minimum temperature",)
    names = [name for part in rules.steps(follow(rules, *due, start=there)) for name, _ in part]
    assert not [n for n in names if n.startswith(("sends", "hears the report", "hears that all"))]
    heard = (TRIES, "hears the report of 1", *due, "acknowledges 1")
    then = follow(rules, *heard, start=there)
    assert [(e.state, e.written) for e in then.entries] == [("armed", False)]
    assert [held.there for held in then.record.entries] == [There.ARMED]
    released = follow(
        rules, "reads it", RELEASE[1], f"the device accepts and does {FOUND}", start=then
    )
    assert released.holds == FOUND


def test_and_gone_again_the_gateway_goes_on() -> None:
    rules = Rules(**BLOCK)
    for heard in ((), ("hears the report of 1",), ("hears the report of 1", "acknowledges 1")):
        there = follow(rules, *STUCK, "starts", *heard, "killed")
        assert alone(rules, there).holds == FOUND


def test_a_gateway_that_goes_on_though_thermaestro_is_back_is_found() -> None:
    rules = Rules(**BLOCK, hands_over=False)
    start = follow(rules, *STUCK)
    found = explore(rules, 200_000, all_of_it=False, start=start)
    assert "sent while the gateway is restoring it" in found.broken


# --- What is said while a write waits, or while nothing can be read --------------------------


@pytest.mark.parametrize("block", [False, True])
def test_a_gateway_that_writes_though_it_was_told_otherwise_is_found(block: bool) -> None:
    bounds: dict[str, Any] = {"others": 1, "persons": 0, "values": ONE, "block": block}
    way = (*CHANGED, *GONE, f"someone sets {THEIRS}, and the pump says so")
    rules = Rules(**bounds, withdraws=False)
    there = follow(rules, *way)
    with pytest.raises(Wrong, match="written over by the gateway"):
        follow(rules, HANDS if block else WRITES, start=there)
    now = Rules(**bounds)
    assert [e.state for e in follow(now, *way).entries] == ["reading"]


BLIND = "the gateway loses power, and can't read what it had"


def test_one_that_forgets_what_it_learned_until_it_could_read_is_found() -> None:
    bounds: dict[str, Any] = {"others": 2, "persons": 0, "values": ONE, "blinds": True}
    ways = (
        (f"someone sets {THEIRS}", "connects", "reads it", SOMEONES),
        ("connects", f"someone writes {THEIRS} through the route, kept=True", SOMEONES),
    )
    for way in ways:
        whole = (*CHANGED, BLIND, *way, "the gateway can read what it had")
        rules = Rules(**bounds, recovers=False)
        with pytest.raises(Wrong, match="written over by the gateway"):
            alone(rules, follow(rules, *whole, "killed"))
        now = Rules(**bounds)
        assert alone(now, follow(now, *whole, "killed")).holds == FIRST


# --- What has to come about ---------------------------------------------------------------


def test_in_the_end_all_is_restored_or_left_to_a_person() -> None:
    rules = Rules(others=0, persons=0, values=ONE)
    for w in explore(rules).states[::41]:
        end = ends(rules, w)
        assert end.whose != "Thermaestro's" or end.record.ask, (w, end)


@pytest.mark.parametrize("name", ["a gateway that restores nothing", "two values"])
def test_a_person_can_always_have_it_back(name: str) -> None:
    """Whatever has happened, on their word that it may stay as it is they can set it again."""
    bounds = {**WHOLE, "two values": (NEAREST["two values"], set[str]())}[name][0]
    rules = Rules(**bounds)
    for w in explore(rules, 60_000).states[::41]:
        end = ends(rules, w, FREES, usable)
        assert usable(rules, end), (w, end)


def test_a_block_is_released_without_a_person_wherever_it_is_known_to_be_activated() -> None:
    """Needed for the minimum temperature, and everything works from here on."""
    rules = Rules(others=0, persons=0, values=ONE, block=True)
    left = 0
    for w in explore(rules, 150_000).states[::41]:
        if w.whose != "Thermaestro's":
            continue
        end = ends(rules, w)
        if end.whose == "Thermaestro's":
            assert end.record.ask, (w, end)
            assert end.record.owed is not None
            assert not end.record.owed.releasable, (w, end)
            left += 1
    assert left  # killed before the word on it came, with an entry gone: only a person knows


# --- That it would show it ----------------------------------------------------------------


def _delivered(now: Record, event: Event) -> Record:
    assert isinstance(event, Reserved)
    return replace(now, delivery=Delivery(event.id, event.by, event.value))


def _asks(now: Record, event: Event, by: By) -> bool:
    """For what is owed to be restored, so."""
    if not isinstance(event, Reserved) or now.owed is None:
        return False
    return event.by is by and event.value == now.owed.restore


def forgets_the_others(now: Record, event: Event) -> Record:
    """The report of one entry acknowledged, all are taken to be gone."""
    then = learn(now, event)
    return replace(then, entries=()) if isinstance(event, Acknowledged) else then


def skipped_means_all(now: Record, event: Event) -> Record:
    then = learn(now, event)
    if isinstance(event, Reported) and event.outcome is Outcome.SKIPPED and then.owed:
        return replace(then, owed=None, ask=False, closed=Closed.THEIRS)
    return then


def a_persons_accepted_is_there(now: Record, event: Event) -> Record:
    then = learn(now, event)
    sent = now.delivery
    accepted = isinstance(event, Answered) and event.word is Word.ACCEPTED
    if accepted and sent is not None and sent.by is By.PERSON:
        return replace(then, owed=None, ask=False, closed=Closed.THEIRS)
    return then


def its_own_accepted_is_there(now: Record, event: Event) -> Record:
    then = learn(now, event)
    sent = now.delivery
    accepted = isinstance(event, Answered) and event.word is Word.ACCEPTED
    if accepted and sent is not None and sent.by is By.SETTING and then.owed:
        its_own = tuple(c for c in then.owed.changes if c.value == sent.value)
        return replace(then, owed=replace(then.owed, changes=its_own))
    return then


def the_gateways_accepted_is_there(now: Record, event: Event) -> Record:
    then = learn(now, event)
    if isinstance(event, Reported) and event.outcome is Outcome.RESTORED and then.owed:
        return replace(then, owed=None, ask=False, closed=Closed.VERIFIED)
    return then


def a_new_session_is_nothing_new(now: Record, event: Event) -> Record:
    return now if isinstance(event, Reconnected) else learn(now, event)


def one_armed_means_all(now: Record, event: Event) -> Record:
    """An entry armed in a new session, the others are taken to be there too."""
    if not isinstance(event, Arming) or not now.any(There.UNSURE):
        return learn(now, event)
    quiet = tuple(replace(held, there=There.QUIET) for held in now.entries)
    return learn(replace(now, entries=quiet), event)


def restores_to_anything(now: Record, event: Event) -> Record:
    asked = isinstance(event, Reserved) and event.by is By.RESTORE
    if asked and now.owed and now.owed.due and now.waits_for is None:
        return _delivered(now, event)
    return learn(now, event)


def restores_for_no_reason(now: Record, event: Event) -> Record:
    may = now.owed is not None and now.waits_for is None
    if may and _asks(now, event, By.RESTORE):
        return _delivered(now, event)
    return learn(now, event)


def releases_at_any_time(now: Record, event: Event) -> Record:
    if now.delivery is None and _asks(now, event, By.RELEASE):
        return _delivered(now, event)
    return learn(now, event)


def arms_on_an_old_reading(now: Record, event: Event) -> Record:
    if isinstance(event, Arming) and now.owed is None and now.delivery is None:
        now = replace(now, value=event.restore, read_at=1.0, current_from=0.0)
    return learn(now, event)


def a_reading_meanwhile_is_nothing(now: Record, event: Event) -> Record:
    """Taken while a request is under way, it is passed over."""
    if isinstance(event, Read) and now.delivery is not None:
        return now if now.read_at is not None else learn(now, event)
    return learn(now, event)


def forgets_when_it_was_replaced(now: Record, event: Event) -> Record:
    """Another value read before the answer to a change was heard, though after it was given."""
    then = learn(now, event)
    if then.owed is None:
        return then
    under_way = [c.value for c in then.owed.changes if c.over is None]
    if not under_way:
        return then
    reads = tuple(x for x in then.owed.reads if x[0] in under_way)
    return replace(then, owed=replace(then.owed, reads=reads))


def a_word_is_of_whatever_is_there(now: Record, event: Event) -> Record:
    """What a person says is Thermaestro's stays so whichever of its values is read after that."""
    if isinstance(event, r.Vouched) and now.owed is not None:
        then = learn(now, event)
        assert then.owed is not None
        (its,) = then.owed.changes
        every = tuple(replace(its, value=value) for value in now.owed.ours)
        return replace(then, owed=replace(then.owed, changes=every))
    return learn(now, event)


def an_answer_is_never_too_late(now: Record, event: Event) -> Record:
    """To what they were shown before another value was read."""
    if isinstance(event, r.Vouched | r.Confirmed) and now.read_since and now.value is not None:
        assert now.read_at is not None
        return learn(now, replace(event, value=now.value, at=now.read_at))
    return learn(now, event)


def a_value_gone_clears_the_others(now: Record, event: Event) -> Record:
    """That the gateway found one of Thermaestro's values gone, taken to say that another is its."""
    then = learn(now, event)
    if isinstance(event, r.Reported) and event.outcome is Outcome.SKIPPED and then.owed:
        left = tuple(c for c in then.owed.changes if not c.gone)
        return replace(then, owed=replace(then.owed, changes=left))
    return then


def asks_nobody(now: Record, event: Event) -> Record:
    then = learn(now, event)
    return replace(then, ask=False, owner=r.Owner.THERMAESTRO) if then.owed else then


SMALL: dict[str, Any] = {"others": 0, "persons": 0, "values": ONE}
TWO: dict[str, Any] = {"others": 0, "persons": 0, "values": (FIRST, SECOND)}
FAULTS: list[tuple[Learn, dict[str, Any]]] = [
    (forgets_the_others, TWO),
    (skipped_means_all, TWO),
    (a_persons_accepted_is_there, {**SMALL, "persons": 1}),
    (its_own_accepted_is_there, TWO),
    (the_gateways_accepted_is_there, SMALL),
    (a_new_session_is_nothing_new, SMALL),
    (one_armed_means_all, {**TWO, "others": 1}),
    (restores_to_anything, SMALL),
    (restores_for_no_reason, SMALL),
    (releases_at_any_time, {**SMALL, "block": True}),
    (arms_on_an_old_reading, {**SMALL, "persons": 1}),
    (a_reading_meanwhile_is_nothing, {**SMALL, "others": 1, "guarded": False}),
    (forgets_when_it_was_replaced, {**SMALL, "others": 1, "block": True, "guarded": False}),
    (asks_nobody, {**SMALL, "others": 1, "guarded": False}),
]
SAYING: list[tuple[Learn, str]] = [
    (a_word_is_of_whatever_is_there, "a person has said"),
    (an_answer_is_never_too_late, "a person is being asked"),
    (a_value_gone_clears_the_others, "the gateway has found the second gone"),
]


@pytest.mark.parametrize(("fault", "name"), SAYING, ids=[f.__name__ for f, _ in SAYING])
def test_what_is_told_taken_for_more_than_it_says_is_found(fault: Learn, name: str) -> None:
    bounds, way = FROM[name]
    rules = Rules(fault, **bounds)
    assert explore(rules, 400_000, all_of_it=False, start=follow(rules, *way)).broken


@pytest.mark.parametrize(("fault", "bounds"), FAULTS, ids=[f.__name__ for f, _ in FAULTS])
def test_each_of_these_is_found(
    fault: Callable[[Record, Event], Record], bounds: dict[str, Any]
) -> None:
    found = explore(Rules(fault, **bounds), 600_000, all_of_it=False)
    assert found.broken, len(found.states)


def test_a_gateway_that_doesnt_remember_what_it_passed_on_is_found() -> None:
    """It restores the number someone set where Thermaestro's own never was, or was restored."""
    found = explore(Rules(others=1, persons=0, values=ONE, remembers=False), 300_000)
    assert "somebody's value written over by the gateway" in found.broken


def test_nor_one_that_heeds_nothing_the_pump_says() -> None:
    found = explore(Rules(others=2, persons=0, values=ONE, heeds=False), 300_000, all_of_it=False)
    assert "somebody's value written over by the gateway" in found.broken


def test_that_a_block_isnt_released_is_found_too() -> None:
    """What isn't done breaks nothing on the way, so it takes looking at the end."""

    def never(now: Record, event: Event) -> Record:
        if isinstance(event, Reserved) and event.by is By.RELEASE:
            raise r.Unlisted("never")
        return learn(now, event)

    asks = World(
        record=Record(
            owner=r.Owner.UNCLEAR,
            owed=r.Obligation(
                "offset",
                (r.Change(FIRST, -0.25, r.Over(0, 0, 0), accepted=True),),
                *(FOUND, r.Owner.AS_FOUND),
                block=True,
                due=frozenset({Reason.MINIMUM}),
            ),
            entries=(r.Held(1, FIRST, FOUND),),
            ask=True,
            current_from=0.0,
        ),
        holds=FIRST,
        whose="Thermaestro's",
        entries=(),
        due=frozenset({Reason.MINIMUM}),
        took=True,
        bare=EMPTIED,
    )
    bounds: dict[str, Any] = {"others": 0, "persons": 0, "values": ONE, "block": True}
    assert ends(Rules(**bounds), asks).whose == "found"
    assert ends(Rules(never, **bounds), asks).whose == "Thermaestro's"
