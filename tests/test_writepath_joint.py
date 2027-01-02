"""The model of a register, its gateway and Thermaestro (`writepath/loop.py`) against the gateway's
own code and `core/registers.py`, step by step (`writepath/joint.py`). The model is explored whole,
or nearly; here it is held to what it is a model of. And each fault planted in either is found."""

from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest
from test_writepath_loop import (
    CHANGE,
    CHANGED,
    GONE,
    HANDS,
    LATER,
    LOSSES,
    NOW_DOES,
    READ_AS,
    RELEASE,
    TRIES,
    UNDER_WAY,
    UNHEARD_OF,
)
from thermaestro_gateway import failsafe
from thermaestro_gateway.failsafe import FailsafeTimeout
from writepath.joint import CANT, Differ, Joint, names, taken, tried
from writepath.loop import FOUND, NO_WORD

from thermaestro.core import registers as r

DUE = "it is due: the minimum temperature"
OVER = (TRIES, "hears the report of 1", DUE, "acknowledges 1")
STARTS: tuple[tuple[str, ...], ...] = (
    (),
    CHANGE,
    CHANGED,
    UNDER_WAY,
    (*CHANGE, LATER),
    (*CHANGE, UNHEARD_OF),
    (*CHANGED, *RELEASE),
)


def permits(joint: Joint) -> tuple[bool, bool]:
    """Whether a protective release may be sent: by the model, and in fact."""
    sends = RELEASE[1] in names(joint)
    try:
        r.learn(joint.record, r.Reserved("z", r.By.RELEASE, FOUND))
    except r.Unlisted:
        return sends, False
    return sends, True


def test_a_reading_taken_during_the_gateways_release_permits_none_in_either() -> None:
    """The pump has the gateway's release; Thermaestro comes back and reads the block; then that is
    over, told and acknowledged. Only a reading from after it could show permits another."""
    joint = taken(*UNDER_WAY, "reads it", *OVER)
    assert permits(joint) == (False, False)
    assert joint.record.release_waits_for is r.Waits.READING
    joint.step("reads it")
    assert permits(joint) == (True, True)


def test_nor_does_one_taken_before_what_it_accepted_shows() -> None:
    later = "the gateway writes for 1, kept=None: not verified"
    joint = taken(*UNDER_WAY, "reads it", later, *OVER[1:], "reads it")
    assert permits(joint) == (False, False)
    for name in (f"the device does {FOUND} now", "reads it"):
        joint.step(name)
    assert joint.record.owed is None


@pytest.mark.parametrize("name", [n for n in LOSSES if "couldn't read" not in n])
def test_what_becomes_of_a_block_left_behind_is_so_in_both(name: str) -> None:
    """The steps after which a gateway by itself releases it, or leaves it for a named reason."""
    way, why = LOSSES[name]
    joint = taken(*way)
    alone = ("the gateway triggers 1", "the gateway reads for 1")
    does = "the gateway writes for 1, kept=True: not verified"
    if joint.w.linked:
        joint.step("its session is over")
    for step in (*alone, HANDS, does, *alone):
        if step not in names(joint):
            break
        joint.step(step)
    assert (joint.w.holds != FOUND) == bool(why)
    if why == NO_WORD:
        assert joint.failsafe.clients


@pytest.mark.parametrize("name", READ_AS)
def test_what_counts_as_activated_is_the_same_in_both(name: str) -> None:
    joint = Joint(others=4)
    for step in (*READ_AS[name][0], *GONE):
        joint.step(step)


@pytest.mark.parametrize("part", range(10))
def test_whatever_happens_the_two_agree(part: int) -> None:
    several(part, 40)


@pytest.mark.nightly
@pytest.mark.parametrize("part", range(10, 30))
def test_nor_do_they_differ_in_many_more(part: int) -> None:
    several(part, 1500)


def several(part: int, runs: int) -> None:
    for n in range(runs):
        found = tried(part * 100_000 + n, STARTS[n % len(STARTS)], 30)
        assert found is None, found


# --- That it would show it ----------------------------------------------------------------


def of_when_it_was_taken(m: pytest.MonkeyPatch) -> None:
    """The report of a release says when the pump took it, not when that was over."""
    real = FailsafeTimeout._now_written
    m.setattr(
        FailsafeTimeout,
        "_now_written",
        lambda self, now_us, *, over: not over and real(self, now_us, over=False),
    )


def as_soon_as_it_is_over(m: pytest.MonkeyPatch) -> None:
    m.setattr(failsafe, "SHOWS_US", 0)


def never_by_a_reading(m: pytest.MonkeyPatch) -> None:
    m.setattr(failsafe, "_read_there", lambda entry: entry)


def told_is_enough(m: pytest.MonkeyPatch) -> None:
    """What Thermaestro is told of is taken to show at once."""
    m.setattr(
        "writepath.joint.when_over",
        lambda at, told, _: r.when_over(told if at is None else at, told, 0),
    )


def needs_no_reading(m: pytest.MonkeyPatch) -> None:
    real = r.learn

    def learned(now: r.Record, event: r.Event) -> r.Record:
        then = real(now, event)
        if isinstance(event, r.Acknowledged) and then.owed is not None:
            return replace(then, owed=replace(then.owed, others=()))
        return then

    m.setattr("writepath.joint.learn", learned)


SOON = (*CHANGE, LATER, "reads it", NOW_DOES)
FAULTS: list[tuple[Callable[[pytest.MonkeyPatch], None], tuple[str, ...]]] = [
    (of_when_it_was_taken, (*UNDER_WAY, *OVER[:1], "hears the report of 1")),
    (as_soon_as_it_is_over, SOON),
    (never_by_a_reading, (*CHANGE, UNHEARD_OF, "reads it")),
    (told_is_enough, (*CHANGE, LATER, "hears its answer", "reads it")),
    (needs_no_reading, (*UNDER_WAY, *OVER)),
]


@pytest.mark.parametrize(("fault", "way"), FAULTS, ids=[f.__name__ for f, _ in FAULTS])
def test_a_fault_in_either_is_found(
    monkeypatch: pytest.MonkeyPatch, fault: Callable[..., Any], way: tuple[str, ...]
) -> None:
    """Without being told where to look; and by the fewest steps there are."""
    taken(*way)
    fault(monkeypatch)
    for seed in range(1500):
        found = tried(seed, STARTS[seed % len(STARTS)], 30)
        if found is not None:
            break
    else:
        pytest.fail("not found")
    steps, why = found
    with pytest.raises(Differ):
        taken(*steps)
    assert why
    assert not any(x in step for step in steps for x in CANT)
