"""The gateway's own code and `core/registers.py` by the clock (`writepath/timed.py`): at each
limit, a microsecond to either side of it, with others' writes there, beside it and elsewhere, some
told of with no time. And each fault of that kind, planted, is found."""

import os
from collections.abc import Callable, Iterator
from dataclasses import replace
from itertools import permutations, product
from pathlib import Path

import pytest
from test_failsafe import OFFSET, S
from test_releasing import BLOCK, BLOCKED, ELSE, FREE
from thermaestro_gateway.engine import DEFAULT_ANSWER_TIMEOUT_US, Passed, Queued
from thermaestro_gateway.failsafe import FailsafeTimeout
from writepath import timed as t
from writepath.timed import NEVER, SHOWS_US, SILENCE_US, Broken, Step, fewest, run, tried

from thermaestro.core import registers as r

RUNS = Path(__file__).parents[1] / "testvectors" / "failsafe-runs.txt"
"""Runs that the C++ gateway replays, with what this one had after each step."""
FIRST = (
    Step(S + 1, "writes", "own", BLOCK, BLOCKED),
    Step(2 * S, "answers", value=1, shows=2 * S),
)
GONE = S + 1 + SILENCE_US
"""Thermaestro hasn't been heard for its timeout: the gateway begins."""


# --- The gateway: what is read while something is written ------------------------------------


def while_it_reads() -> Iterator[tuple[tuple[Step, ...], int]]:
    """Another program's change to the block or beside it; the gateway's reading, asked for right
    at the time that shows or beside it; and a second write meanwhile, or none. With how long after
    that time it was asked for."""
    over = GONE - 5 * S  # else it reads again, whatever it is told
    shows = over + SHOWS_US
    for beside, asked, register, meanwhile in product(
        (-1, 0, 1), (-S, -1, 0, 1), (None, BLOCK - 2, BLOCK + 2, OFFSET), (1, 2, S)
    ):
        if register is None and meanwhile != 1:
            continue
        other = (
            ()
            if register is None
            else (
                Step(shows + asked + 1, "writes", "rig", register, 1),
                Step(shows + asked + 1 + meanwhile, "answers", value=1, shows=NEVER),
            )
        )
        yield (
            (
                *FIRST,
                Step(over - S, "writes", "rig", BLOCK + beside, ELSE),
                Step(over, "answers", value=1, shows=NEVER),
                Step(GONE, "nothing"),
                Step(shows + asked, "gateway asks"),
                *other,
                Step(shows + asked + 2 * S, "says", "", BLOCK, shows=shows + asked),
            ),
            asked,
        )


def test_nothing_written_elsewhere_makes_a_reading_count() -> None:
    for steps, asked in while_it_reads():
        timed = run(list(steps), block_=True)
        assert timed.waits(t.WRITE) == (asked >= 0), steps
        assert timed.waits(t.READ) == (asked < 0), steps
        if asked >= 0:
            timed.take(Step(timed.now + 1, "gateway writes"))


# --- Both: another value at the very time --------------------------------------------------------


@pytest.mark.parametrize("off", [-1, 0, 1])
@pytest.mark.parametrize("other", [FREE, ELSE])
@pytest.mark.parametrize("own", ["answers", "gives up"])
def test_from_the_same_microsecond_on_another_value_ends_it_for_both(
    off: int, other: int, own: str
) -> None:
    """The block is accepted, or nobody heard; something else is read, and a second later the block
    again. What the gateway may release by itself, Thermaestro may too, and no more than that."""
    over = 2 * S if own == "answers" else S + 1 + DEFAULT_ANSWER_TIMEOUT_US
    read = over + SHOWS_US + off
    ends = Step(over, own, value=1, shows=over) if own == "answers" else Step(over, own)
    steps = [
        *(FIRST[0], ends, Step(read - 2, "sets", value=other), Step(read, "asks", "own", BLOCK)),
        Step(read + 1, "says", "", BLOCK, shows=read),
        *(Step(read + S // 2, "sets", value=BLOCKED), Step(read + S, "asks", "own", BLOCK)),
        Step(read + S + 1, "says", "", BLOCK, shows=read + S),
    ]
    news = ("answer", f"reading {read}", f"reading {read + S}")
    for order in permutations(news):
        timed = run(steps, block_=True)
        for what in order:
            timed.take(Step(timed.now, "learns", what, value=1))  # judged after each
        thermaestro = timed._allowed(r.Reason.MINIMUM, r.By.RELEASE)
        gone = timed.gone
        timed.take(Step(gone, "nothing"))
        timed.take(Step(gone + 1, "gateway asks"))
        timed.take(Step(gone + 2, "says", "", BLOCK, shows=gone + 1))
        gateway = timed.waits(t.WRITE)
        assert (thermaestro, gateway) == (off < 0, off < 0), order


# --- What Thermaestro is told of with no time -----------------------------------------------------


@pytest.mark.parametrize("theirs", [ELSE, FREE, BLOCKED])
@pytest.mark.parametrize("timed_too", [False, True])
@pytest.mark.parametrize("late", [0, 3 * S, 9 * S])
def test_others_writes_with_no_time_in_any_order(theirs: int, timed_too: bool, late: int) -> None:
    """Told of `late`; and the readings are from right before and right after what it may be at the
    latest, and from what it would be if it were over as it was told of."""
    told = 4 * S + late
    at_most = told + DEFAULT_ANSWER_TIMEOUT_US + SHOWS_US
    asked = sorted({told, told + SHOWS_US - 1, told + SHOWS_US, at_most - 1, at_most, at_most + 1})
    for at in (x for x in asked if x > 4 * S):
        steps = [
            *(*FIRST, Step(3 * S, "writes", "rig", BLOCK, theirs)),
            Step(4 * S, "answers", value=1, shows=NEVER),
            *(Step(at, "asks", "own", BLOCK), Step(at + 1, "says", "", BLOCK, shows=at)),
        ]
        wrote, read = f"write {3 * S}", f"reading {at}"
        for order in permutations(("answer", wrote, read)):
            timed = run(steps, block_=True)
            for what in order:
                timed.now = told + 1 if what == wrote else at + 1  # when that is told of
                timed_now = timed_too or what != wrote
                timed.take(Step(timed.now, "learns", what, value=int(timed_now)))


# --- Any of them ------------------------------------------------------------------------------


@pytest.mark.parametrize("part", range(10))
def test_whatever_happens_neither_does_what_it_mustnt(part: int) -> None:
    several(part, 400)


@pytest.mark.nightly
@pytest.mark.parametrize("part", range(10, 30))
def test_nor_in_many_more(part: int) -> None:
    several(part, 15_000)


def several(part: int, runs: int) -> None:
    for n in range(runs):
        timed, why = tried(part * 1_000_000 + n)
        assert why is None, (why, fewest(timed.steps, why or "", block_=timed.facts.block))


# --- And each fault is found ------------------------------------------------------------------


def forgets_by_the_time(m: pytest.MonkeyPatch) -> None:
    """Another write has the gateway drop what was over long enough ago by then, whatever it has
    asked the pump before that."""
    real = FailsafeTimeout._passed

    def passed(self: FailsafeTimeout, write: Queued, what: Passed, now_us: int) -> None:
        real(self, write, what, now_us)
        if write.client is not self and what in (Passed.ACCEPTED, Passed.OVER):
            self._others = {x: at for x, at in self._others.items() if now_us < at + SHOWS_US}

    m.setattr(FailsafeTimeout, "_passed", passed)


def told_is_over(m: pytest.MonkeyPatch) -> None:
    """A write at no known time shows from when it was told of."""
    real = r.when_over
    m.setattr(
        r,
        "when_over",
        lambda at, told, late: real(told, told, 0) if at is None else real(at, told, late),
    )


def told_is_over_and_it_shows_later(m: pytest.MonkeyPatch) -> None:
    real = r.when_over
    m.setattr(
        r,
        "when_over",
        lambda at, told, applies_in: real(told if at is None else at, told, applies_in),
    )


def at_the_latest(m: pytest.MonkeyPatch) -> None:
    """Of a write at no known time, the latest it can have been over is taken for when it was."""
    real = r.when_over

    def over(at: float | None, told: float, applies_in: float) -> r.Over:
        return replace(out := real(at, told, applies_in), first=out.last)

    m.setattr(r, "when_over", over)


def too_old_says_nothing(m: pytest.MonkeyPatch) -> None:
    """A reading from before all that was sent must have shown is passed over."""
    real = r._read

    def read(now: r.Record, value: r.Value, at: float) -> r.Record:
        return now if at < now.current_from else real(now, value, at)

    m.setattr(r, "_read", read)


def only_after_it(m: pytest.MonkeyPatch) -> None:
    """Thermaestro has no reading count that was taken at the very time."""
    real = r.when_over
    m.setattr(r, "when_over", lambda at, told, applies_in: real(at, told, applies_in + 1e-6))


def before_it_too(m: pytest.MonkeyPatch) -> None:
    real = r.when_over
    m.setattr(r, "when_over", lambda at, told, applies_in: real(at, told, applies_in - 1e-6))


def only_after_it_for_the_gateway(m: pytest.MonkeyPatch) -> None:
    m.setattr("thermaestro_gateway.failsafe.SHOWS_US", SHOWS_US + 1)


def before_it_too_for_the_gateway(m: pytest.MonkeyPatch) -> None:
    m.setattr("thermaestro_gateway.failsafe.SHOWS_US", SHOWS_US - 1)


FAULTS: dict[Callable[[pytest.MonkeyPatch], None], str] = {
    forgets_by_the_time: "the gateway writes on a reading that may not show",
    told_is_over: "Thermaestro releases",
    told_is_over_and_it_shows_later: "Thermaestro releases",
    at_the_latest: "Thermaestro re",
    too_old_says_nothing: "Thermaestro releases",
    only_after_it: "Thermaestro leaves",
    before_it_too: "Thermaestro re",
    before_it_too_for_the_gateway: "the gateway writes",
}


@pytest.mark.parametrize("fault", FAULTS, ids=lambda f: f.__name__)
def test_a_fault_is_found_at_random(
    monkeypatch: pytest.MonkeyPatch, fault: Callable[[pytest.MonkeyPatch], None]
) -> None:
    """Without being told where to look; and by few steps."""
    fault(monkeypatch)
    for seed in range(60_000):
        timed, why = tried(
            seed, hurry=fault in (forgets_by_the_time, before_it_too_for_the_gateway)
        )
        if why is not None and why.startswith(FAULTS[fault]):
            break
    else:
        pytest.fail("not found")
    block = timed.facts.block
    steps = fewest(timed.steps, why, block_=block)
    assert len(steps) <= 14, steps
    with pytest.raises(Broken):
        run(steps, block_=block)
    monkeypatch.undo()
    run(steps, block_=block)  # and it is that fault's


@pytest.mark.parametrize(
    ("fault", "test"),
    [
        (forgets_by_the_time, test_nothing_written_elsewhere_makes_a_reading_count),
        (only_after_it_for_the_gateway, test_nothing_written_elsewhere_makes_a_reading_count),
        (before_it_too_for_the_gateway, test_nothing_written_elsewhere_makes_a_reading_count),
        *(
            (fault, lambda: test_others_writes_with_no_time_in_any_order(ELSE, False, 0))
            for fault in (told_is_over, told_is_over_and_it_shows_later)
        ),
        *(
            (fault, lambda: ends_it_for_both())
            for fault in (
                *(only_after_it, before_it_too),
                *(only_after_it_for_the_gateway, before_it_too_for_the_gateway),
            )
        ),
    ],
)
def test_and_in_order(
    monkeypatch: pytest.MonkeyPatch,
    fault: Callable[[pytest.MonkeyPatch], None],
    test: Callable[[], None],
) -> None:
    test()
    fault(monkeypatch)
    with pytest.raises(AssertionError):
        test()


def ends_it_for_both() -> None:
    for off in (-1, 0, 1):
        test_from_the_same_microsecond_on_another_value_ends_it_for_both(off, ELSE, "answers")


# --- For the other gateway --------------------------------------------------------------------


def runs() -> str:
    """Those above, and some at random."""
    those = [run(list(steps), block_=True) for steps, _ in while_it_reads()]
    those += [tried(seed, hurry=True)[0] for seed in range(int(os.environ.get("RUNS", "150")))]
    return "\n".join(line for timed in those for line in t.lines(timed)) + "\n"


def test_what_the_other_gateway_is_given_is_what_this_one_does() -> None:
    """Written anew with `RUNS_TO=testvectors/failsafe-runs.txt`."""
    if to := os.environ.get("RUNS_TO"):
        Path(to).write_text(runs())
    assert RUNS.read_text() == runs()


# --- What another program wrote right before Thermaestro's own --------------------------------


@pytest.mark.parametrize("block_", [False, True])
@pytest.mark.parametrize("timed", [0, 1])
def test_thermaestro_asks_what_to_restore_and_the_gateway_alone_restores_it(
    block_: bool, timed: int
) -> None:
    """Both through the gateway's own code: another program's write, and then Thermaestro's, sent
    before it was told of that. In every order in which it learns of them."""
    steps = [
        Step(S + 1, "writes", "rig", BLOCK, ELSE),
        Step(2 * S, "answers", value=1, shows=2 * S),
        Step(2 * S + 1, "writes", "own", BLOCK, BLOCKED),
        Step(3 * S, "answers", value=1, shows=3 * S),
        Step(30 * S, "asks", "own", BLOCK),
        Step(31 * S, "says", "", BLOCK, shows=31 * S),
    ]
    for order in permutations(("answer", f"write {S + 1}", f"reading {30 * S}")):
        one = t.Timed(block_=block_)
        for step in steps:
            one.take(step)
        for who in order:
            one.take(Step(one.now, "learns", who, value=timed if who.startswith("write") else 1))
        assert not one._allowed(r.Reason.STOP, r.By.RESTORE)
        # Told of with no time, it may show only after that reading: another is to be taken.
        one.take(Step(60 * S, "asks", "own", BLOCK))
        one.take(Step(61 * S, "says", "", BLOCK, shows=61 * S))
        one.take(Step(one.now, "learns", f"reading {60 * S}"))
        assert one.record.ask, order
        assert not one._allowed(r.Reason.STOP, r.By.RESTORE)
        assert one._allowed(r.Reason.MINIMUM, r.By.RELEASE) == block_
        for what in ("gateway asks", "says", "gateway writes"):
            at = max(one.now, one.gone) + S
            one.take(Step(at, what, "", BLOCK if what == "says" else 0, shows=at))
            assert one.steps[-1].what == what
        assert one.over  # it wrote, and nothing is broken by that
