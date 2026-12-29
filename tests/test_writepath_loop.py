"""What `core/registers.py` lets through, tried on a device (`writepath/loop.py`): in no order of
what can happen is somebody's value written over that anyone could have known of, nor anything of
Thermaestro's forgotten; what is needed for the household's sake is done without asking. And that
this would show it: each fault planted here is found."""

from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest
from writepath.loop import (
    FIRST,
    FOUND,
    FREES,
    SECOND,
    Learn,
    Rules,
    World,
    ends,
    explore,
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
"""The first is accepted. The second is **open, and holds a release up**: `INVARIANTS.md`."""
BY_THERMAESTRO = {
    "restored by Thermaestro: the same number, set since",
    "restored by Thermaestro: the same number, Thermaestro's never came",
}
RELEASED = {"a block released for the household's sake"}
KNOWN = BY_GATEWAY | BY_THERMAESTRO | {"changed again by Thermaestro: the same number"}
"""Someone sets the very number of Thermaestro's, and nothing that anyone was told tells the two
apart."""

WHOLE: dict[str, tuple[dict[str, Any], set[str]]] = {
    "nobody else": ({"others": 0, "persons": 0, "values": ONE}, set()),
    "a block": ({"others": 0, "persons": 0, "values": ONE, "block": True}, set()),
    "a gateway that restores nothing": ({"values": ONE, "guarded": False}, BY_THERMAESTRO),
}
WIDER: dict[str, tuple[dict[str, Any], set[str]]] = {
    "someone else": ({"persons": 0, "values": ONE}, BY_GATEWAY | BY_THERMAESTRO),
    "a person": ({"others": 0, "values": ONE}, BY_GATEWAY),
    "a block, and someone else": (
        {"persons": 0, "values": ONE, "block": True, "guarded": False},
        BY_THERMAESTRO | RELEASED,
    ),
}


def tried(bounds: dict[str, Any], unknowable: set[str]) -> None:
    found = explore(Rules(**bounds))
    assert not found.broken, found.broken
    assert found.whole
    assert found.unknowable == unknowable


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
}
"""Too many to try them all: the nearest are, up to a number of steps."""


@pytest.mark.parametrize("name", NEAREST)
def test_nor_do_the_nearest_of_these(name: str) -> None:
    found = explore(Rules(**NEAREST[name]), 150_000)
    assert not found.broken, found.broken
    assert found.unknowable <= KNOWN | RELEASED
    assert found.steps >= 6


@pytest.mark.nightly
@pytest.mark.parametrize("name", NEAREST)
def test_nor_do_more_of_these(name: str) -> None:
    found = explore(Rules(**NEAREST[name]), 2_500_000)
    assert not found.broken, found.broken
    assert found.unknowable <= KNOWN | RELEASED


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
    for w in explore(rules).states[::41]:
        if w.whose != "Thermaestro's":
            continue
        end = ends(rules, w)
        if end.whose == "Thermaestro's":
            assert end.record.ask, (w, end)
            assert end.record.owed is not None
            assert not end.record.owed.activated, (w, end)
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
        return replace(then, owed=replace(then.owed, ours=frozenset({sent.value})))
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
        now = replace(now, value=event.restore, read_at=1.0, settled_at=0.0)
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
    return replace(then, owed=replace(then.owed, another_at=float("-inf")))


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


@pytest.mark.parametrize(("fault", "bounds"), FAULTS, ids=[f.__name__ for f, _ in FAULTS])
def test_each_of_these_is_found(
    fault: Callable[[Record, Event], Record], bounds: dict[str, Any]
) -> None:
    found = explore(Rules(fault, **bounds), 600_000, all_of_it=False)
    assert found.broken, len(found.states)


def test_a_gateway_that_doesnt_remember_what_it_passed_on_is_found() -> None:
    """It restores the number someone set where Thermaestro's own never was, or was restored."""
    found = explore(Rules(others=1, persons=0, values=ONE, remembers=False), 300_000)
    assert "restored by the gateway: the same number, Thermaestro's wasn't sent last" in (
        found.unknowable
    )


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
                *("offset", frozenset({FIRST}), FOUND, r.Owner.AS_FOUND),
                block=True,
                due=frozenset({Reason.MINIMUM}),
                activated=True,
                since=0.0,
            ),
            entries=(r.Held(1, FIRST, FOUND),),
            ask=True,
            settled_at=0.0,
        ),
        holds=FIRST,
        whose="Thermaestro's",
        entries=(),
        due=frozenset({Reason.MINIMUM}),
        bare=True,
    )
    bounds: dict[str, Any] = {"others": 0, "persons": 0, "values": ONE, "block": True}
    assert ends(Rules(**bounds), asks).whose == "found"
    assert ends(Rules(never, **bounds), asks).whose == "Thermaestro's"
