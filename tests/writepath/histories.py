"""Small histories of one register, learned in every order, with each time told or left out.

`timed.py` runs the gateway's own code and one order of learning at a time. Here there is no
gateway: a history is a few facts, each with the moment it was so, and `core/registers.py` is told
of them in every order there is. Two things have to hold, whatever the history:

- **the order makes no difference** to what may be restored or released in the end;
- **leaving out a time allows nothing** that isn't allowed with it.

And `right` says what is right, from what was so and nothing of how the code goes about it. Where a
time was left out, it tries every moment that it can have been, and permits only what each of them
does.
"""

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from itertools import combinations, permutations, product
from typing import NamedTuple

from thermaestro.core import registers as r
from thermaestro.core.registers import By, Outcome, Reason, Record, Word

FOUND, OURS, SECOND, ELSE = 45, 15, 20, 50
LAG, GIVEN_UP = 10.0, 5.0
"""Said here once more, and not taken from the code."""
MICRO = 1e-6
BASE, OWN = 1.0, 2.0
"""When it was read before Thermaestro's change, and when that was over."""
TOLD_AFTER = 3.0


class Fact(NamedTuple):
    what: str
    """`own`, `second`, `back`: the end of Thermaestro's change, of its second one, of its
    restoration. `write`: someone else's. `read`."""
    at: float
    """When it was over; or when the reading was asked for."""
    value: int | None = None
    word: Word | None = None
    """Of its own. None: nobody heard."""
    timed: bool = True

    @property
    def latest(self) -> float:
        return self.at if self.timed else self.at + TOLD_AFTER + GIVEN_UP


type Learn = Callable[[Record, r.Event], Record]


def event(fact: Fact) -> r.Event:
    if fact.what == "read":
        assert fact.value is not None
        return r.Read(fact.value, fact.at)
    over = r.when_over(fact.at if fact.timed else None, fact.at + TOLD_AFTER, LAG)
    if fact.what == "write":
        return r.Written(fact.value, over)
    id = {"own": "a", "second": "c", "back": "b"}[fact.what]
    return r.RuledOut(id, over) if fact.word is None else r.Answered(id, fact.word, over)


def change(id: str, value: int, *, entry: int) -> tuple[r.Event, ...]:
    return (
        r.Arming(entry, value, FOUND),
        r.Armed(entry),
        r.Reserved(id, By.SETTING, value, "x", block=True),
        r.HandedOver(id),
    )


CHANGING = (r.Read(FOUND, BASE), *change("a", OURS, entry=1))
CHANGED = (*CHANGING, event(Fact("own", OWN, word=Word.ACCEPTED)), r.Read(OURS, 13))


class May(NamedTuple):
    restore: bool
    release: bool
    """Of a block, for the minimum temperature."""


def allowed(now: Record, learn: Learn) -> May:
    """What the function lets through."""

    def lets(reason: Reason, by: By) -> bool:
        try:
            learn(learn(now, r.Due(reason)), r.Reserved("z", by, FOUND))
        except r.Unlisted:
            return False
        return True

    return May(lets(Reason.STOP, By.RESTORE), lets(Reason.MINIMUM, By.RELEASE))


@dataclass(frozen=True)
class Start:
    """Where the facts are learned: after `before`, and with `then` in its own order among them."""

    before: tuple[r.Event, ...] = CHANGING
    then: tuple[r.Event, ...] = ()

    def learned(
        self, facts: tuple[Fact, ...], learn: Learn
    ) -> Iterator[tuple[tuple[r.Event, ...], Record]]:
        begin = Record()
        for e in self.before:
            begin = learn(begin, e)
        events = [*self.then, *(event(fact) for fact in facts)]
        fixed = len(self.then)
        for order in permutations(range(len(events))):
            if [n for n in order if n < fixed] != list(range(fixed)):
                continue
            now, told = begin, tuple(events[n] for n in order)
            try:
                for e in told:
                    now = learn(now, e)
            except r.Unlisted:  # this can't be said then
                continue
            yield told, now


def ends(
    facts: tuple[Fact, ...], learn: Learn, start: Start | None = None
) -> dict[May, tuple[r.Event, ...]]:
    """What may be done in the end, each with an order that leads to it. One, if all is well."""
    found = dict[May, tuple[r.Event, ...]]()
    for told, now in (start or Start()).learned(facts, learn):
        found.setdefault(allowed(now, learn), told)
    return found


def untold(facts: tuple[Fact, ...]) -> Iterator[tuple[Fact, ...]]:
    """The same with each choice of times left out, all told first."""
    choices = [(f,) if f.what == "read" else (f, f._replace(timed=False)) for f in facts]
    yield from product(*choices)


# --- What is right, with one change of Thermaestro's ----------------------------------------


class Right(NamedTuple):
    restore: bool
    """Neither more nor less."""
    release: bool
    """At most."""
    has_to: bool
    """Release it, if that is needed."""


def _at(facts: tuple[Fact, ...]) -> Right:
    """Had it been so at exactly these moments."""
    own = next(f for f in facts if f.what == "own")
    if own.word not in (Word.ACCEPTED, None):
        return Right(False, False, False)
    accepted = own.word is Word.ACCEPTED
    reads = [f for f in facts if f.what == "read" and f.at > BASE]
    # What the reading that its own rests on can't have shown.
    writes = [f for f in facts if f.what == "write" and f.at + LAG > BASE]
    shows = own.at + LAG
    if any(f.value != OURS and _from(f.at, shows) for f in reads):
        return Right(False, False, False)  # it has ended
    ours = [f.at for f in reads if f.value == OURS and _from(f.at, shows)]
    last = max(reads, key=lambda f: f.at, default=None)
    current = (
        last is not None
        and last.value == OURS
        and all(_from(last.at, f.at + LAG) for f in (own, *writes))
    )
    # Another value, though its own came after it, is theirs to have back: nobody has read it.
    its_own = not writes or (
        accepted and all(f.at < own.at - MICRO / 2 and f.value == FOUND for f in writes)
    )
    activated = accepted or any(all(at <= f.at for f in writes) for at in ours)
    seen = [f.at for f in reads if f.value == OURS]
    there = all(any(_from(at, f.at + LAG) for at in seen) for f in writes)
    return Right(current and its_own, activated and there, accepted and not writes)


def _from(at: float, since: float) -> bool:
    return at > since - MICRO / 2


def _moments(fact: Fact, facts: tuple[Fact, ...]) -> list[float]:
    """Each that makes a difference, of those it can have been over at."""
    if fact.timed:
        return [fact.at]
    first = BASE + MICRO if fact.what == "own" else -1000.0
    limits = [first, fact.latest, BASE - LAG]
    for other in facts:
        limits += [other.at - LAG] if other.what == "read" else [other.at, other.latest]
        limits += [other.at]
    near = {x + d for x in limits for d in (-MICRO, 0, MICRO)}
    return sorted(x for x in near if first <= x <= fact.latest)


def right(facts: tuple[Fact, ...]) -> Right:
    """Permitted only if it is, whenever those with no time were over."""
    each = [
        _at(tuple(f._replace(at=at, timed=True) for f, at in zip(facts, ats, strict=True)))
        for ats in product(*(_moments(f, facts) for f in facts))
    ]
    return Right(*(all(one[n] for one in each) for n in range(3)))


# --- Which ones -----------------------------------------------------------------------------------


OWNS = (Fact("own", OWN, word=Word.ACCEPTED), Fact("own", OWN, word=None))
WRITE_TIMES = (-10.0, 1.5, OWN, OWN + MICRO, 6.0, 14.0)
"""Long before it, right before, in the same microsecond, right after, and later."""
READ_TIMES = (
    *(5.0, BASE + LAG, BASE + LAG + MICRO),
    *(OWN + LAG - MICRO, OWN + LAG, 13.0, 16.0),
    *(OWN + TOLD_AFTER + GIVEN_UP + LAG - MICRO, OWN + TOLD_AFTER + GIVEN_UP + LAG, 24.0, 33.0),
)
"""At each limit there is for those, and beside it."""


def some(
    what: str, values: Iterable[int], times: Iterable[float], n: int
) -> list[tuple[Fact, ...]]:
    """Any `n` of them, no two at the same time."""
    each = [Fact(what, at, value) for at in times for value in values]
    return [x for x in combinations(each, n) if len({f.at for f in x}) == n]


def small(
    writes: int,
    reads: int,
    *,
    write_times: tuple[float, ...] = WRITE_TIMES,
    read_times: tuple[float, ...] = READ_TIMES,
) -> Iterator[tuple[Fact, ...]]:
    values = (OURS, ELSE, FOUND)
    for own, w, d in product(
        OWNS, some("write", values, write_times, writes), some("read", values, read_times, reads)
    ):
        yield (own, *w, *d)


def _back(over: float) -> tuple[r.Event, ...]:
    return (
        r.Due(Reason.STOP),
        r.Reserved("b", By.RESTORE, FOUND),
        r.HandedOver("b"),
        r.Answered("b", Word.ACCEPTED, r.when_over(over, over, LAG)),
        r.NotDue(Reason.STOP),
    )


def _reported(outcome: Outcome, *, timed: bool = True) -> tuple[r.Event, ...]:
    return (
        r.Reconnected(20),
        r.Reported(1, outcome, r.when_over(18 if timed else None, 20, LAG)),
        r.Acknowledged(1, armed=outcome is Outcome.UNVERIFIED),
    )


STARTS = {
    "a second change": (
        Start((*CHANGED, *change("c", SECOND, entry=2))),
        tuple(Fact("second", 15.0, word=w) for w in (Word.ACCEPTED, Word.REFUSED, None)),
    ),
    "a new session": (Start(CHANGED, (r.Reconnected(20), r.AllArmed(21))), ()),
    "a new session before its answer": (
        Start(CHANGING, (r.Reconnected(6), r.AllArmed(7))),
        OWNS,
    ),
    "a restoration": (Start(CHANGED, _back(15)), ()),
    **{
        f"the gateway's, {outcome.value}, {timed=}": (
            Start(CHANGED, _reported(outcome, timed=timed)),
            (),
        )
        for outcome in Outcome
        for timed in (True, False)
    },
}
"""Further on, where more than one thing of its own is to be told apart. With the word that is still
to come there, if there is one."""


def further(name: str, writes: int, reads: int) -> Iterator[tuple[Start, tuple[Fact, ...]]]:
    start, words = STARTS[name]
    times = (11.5, 12.0, 14.0, 24.0, 25.0, 30.0, 33.0, 60.0)
    values = (OURS, ELSE, FOUND, SECOND)
    for w, d in product(
        some("write", (OURS, ELSE, SECOND), (1.5, 14.0, 16.0), writes),
        some("read", values, times, reads),
    ):
        for word in words or (None,):
            yield start, (*((word,) if word else ()), *w, *d)


def wrong(facts: tuple[Fact, ...], learn: Learn, start: Start | None = None) -> str | None:
    """How they break one of the two properties; or, with one change, what is right."""
    told = May(True, True)
    for n, each in enumerate(untold(facts)):
        found = ends(each, learn, start)
        if not found:
            return None
        if len(found) > 1:
            return f"the order makes a difference: {found}"
        (now,) = found
        told = now if n == 0 else told
        if (now.restore and not told.restore) or (now.release and not told.release):
            return f"with a time left out more is allowed: {each}"
        if start is not None:
            continue
        should = right(each)
        if now.restore != should.restore:
            return f"restores={now.restore}, and that isn't right: {each}"
        if now.release and not should.release:
            return f"releases what may have ended: {each}"
        if should.has_to and not now.release:
            return f"doesn't release its own: {each}"
    return None
