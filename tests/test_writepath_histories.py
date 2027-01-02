"""`core/registers.py` over every small history there is (`writepath/histories.py`): in whatever
order it is learned the same may be done, and with a time left out no more. And each fault of that
kind, planted, is found."""

from collections.abc import Callable, Iterator
from dataclasses import replace
from itertools import islice, product

import pytest
from test_writepath_timed import at_the_latest, too_old_says_nothing
from writepath import histories as h
from writepath.histories import ELSE, FOUND, LAG, MICRO, OURS, OWN, Fact, May

from thermaestro.core import registers as r
from thermaestro.core.registers import Record, Word, learn

NOTHING = May(False, False)
OWNS = Fact("own", OWN, word=Word.ACCEPTED)


# --- One by one --------------------------------------------------------------------------------


@pytest.mark.parametrize("another", [ELSE, FOUND])
@pytest.mark.parametrize("own_timed", [True, False])
@pytest.mark.parametrize("write_timed", [True, False])
def test_another_value_read_once_ends_it_in_whatever_order_that_is_learned(
    another: int, own_timed: bool, write_timed: bool
) -> None:
    """The block shows, something else is read, and then another program sets the same number. All
    24 orders of those four, with the readings at both limits and right beside them."""
    write = Fact("write", 14.0, OURS, timed=write_timed)
    for first, second in product((-MICRO, 0, MICRO), (-MICRO, 0, MICRO, 1)):
        read = Fact("read", OWN + LAG + first, another)
        again = Fact("read", write.at + LAG + second, OURS)
        facts = (OWNS._replace(timed=own_timed), read, write, again)
        assert len(list(h.Start().learned(facts, learn))) == 24
        found = h.ends(facts, learn)
        assert len(found) == 1, found
        assert not any(may.restore for may in found)  # it may be the other program's
        if first >= 0:
            assert set(found) == {NOTHING}, facts


def test_a_change_at_no_known_time_isnt_the_last() -> None:
    """Over by 20, at the latest, says nothing of whether it was after another's."""
    own, write = OWNS._replace(timed=False), Fact("write", 6.0, ELSE)
    for facts in ((own, write, Fact("read", 29.0, OURS)),):
        assert not any(may.restore for may in h.ends(facts, learn))
    other = (own, Fact("read", 17.0, ELSE), Fact("read", 23.0, OURS))
    assert set(h.ends(other, learn)) == {NOTHING}


def test_the_same_as_it_was_told_of() -> None:
    now = Record()
    for e in (
        *h.CHANGING,
        r.Answered("a", Word.ACCEPTED, r.when_over(None, 5, LAG)),
        r.Written(ELSE, r.when_over(6, 7, LAG)),
        r.Read(OURS, 29),
    ):
        now = learn(now, e)
    assert now.ask
    assert not h.allowed(now, learn).restore


# --- Every one there is -----------------------------------------------------------------------


def every(writes: int, reads: int) -> Iterator[tuple[h.Start | None, tuple[Fact, ...]]]:
    yield from ((None, facts) for facts in h.small(writes, reads))


def each_further(writes: int, reads: int) -> Iterator[tuple[h.Start | None, tuple[Fact, ...]]]:
    for name in h.STARTS:
        yield from h.further(name, writes, reads)


def none_is_wrong(
    cases: Iterator[tuple[h.Start | None, tuple[Fact, ...]]], part: int = 0, parts: int = 1
) -> None:
    tried = 0
    for start, facts in islice(cases, part, None, parts):
        tried += 1
        assert (why := h.wrong(facts, learn, start)) is None, (why, start)
    assert tried > 50  # it did look


@pytest.mark.parametrize(("writes", "reads"), [(0, 1), (0, 2), (1, 0), (1, 1)])
def test_neither_the_order_nor_a_time_left_out_allows_more(writes: int, reads: int) -> None:
    if (writes, reads) == (1, 0):
        assert all(h.wrong(facts, learn) is None for _, facts in every(writes, reads))
    else:
        none_is_wrong(every(writes, reads))


@pytest.mark.parametrize("part", range(4))
def test_nor_further_on(part: int) -> None:
    """After a second change, a restoration, a new session, and each thing the gateway says."""
    none_is_wrong(each_further(0, 1), part, 4)
    none_is_wrong(each_further(1, 1), part, 4)


@pytest.mark.nightly
@pytest.mark.parametrize("part", range(24))
@pytest.mark.parametrize(("writes", "reads"), [(1, 2), (2, 1)])
def test_nor_with_more(writes: int, reads: int, part: int) -> None:
    none_is_wrong(every(writes, reads), part, 24)


@pytest.mark.nightly
@pytest.mark.parametrize("part", range(24))
def test_nor_further_on_with_more(part: int) -> None:
    none_is_wrong(each_further(0, 2), part, 24)
    none_is_wrong(each_further(2, 1), part, 24)
    none_is_wrong(each_further(1, 2), part, 24 * 5)  # some of them: there are 60,480


# --- What is no longer kept ---------------------------------------------------------------------


def test_what_isnt_kept_would_change_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same with every reading and every write kept for good."""
    cases = [*every(1, 1), *islice(every(1, 2), 0, None, 97)]
    cases += islice(each_further(1, 1), 0, None, 7)
    kept = [h.ends(facts, learn, start) for start, facts in cases]
    monkeypatch.setattr(r, "_pruned", lambda owed: owed)
    for (start, facts), before in zip(cases, kept, strict=True):
        assert set(h.ends(facts, learn, start)) == set(before), facts


def test_little_is_kept_however_much_is_learned() -> None:
    now = Record()
    for e in h.CHANGED:
        now = learn(now, e)
    for n in range(300):
        now = learn(now, r.Written(ELSE if n % 3 else OURS, r.when_over(20 + n, 20 + n, LAG)))
        now = learn(now, r.Read(OURS, 20.5 + n))
    assert now.owed is not None
    assert len(now.owed.others) + len(now.owed.reads) < 20
    assert not h.allowed(now, learn).restore


# --- And each fault is found ------------------------------------------------------------------


def who_came_last_by_the_latest(m: pytest.MonkeyPatch) -> None:
    """Its own is taken for the last if the latest it can have been over is later."""
    real = r._casts_doubt

    def casts(other: r.Other, change: r.Change) -> bool:
        if change.over is not None and change.accepted and not change.said:
            at = change.over.last
            change = replace(change, over=r.Over(at, at, change.over.applies_in))
        return real(other, change)

    m.setattr(r, "_casts_doubt", casts)


def what_ended_it_is_dropped(m: pytest.MonkeyPatch) -> None:
    """Another value is forgotten once its own has been read again."""
    real = r._pruned

    def pruned(owed: r.Obligation) -> r.Obligation:
        owed = real(owed)
        last = max(owed.reads, key=lambda x: x[1], default=None)
        if last is None or last[0] not in owed.ours:
            return owed
        return replace(owed, reads=tuple(x for x in owed.reads if x[0] in owed.ours))

    m.setattr(r, "_pruned", pruned)


def what_came_before_its_own_is_nothing(m: pytest.MonkeyPatch) -> None:
    """Thermaestro came last, so what it had read before is restored, whatever was written since."""
    real = r._weighed

    def weighed(now: Record) -> Record:
        return real(
            now if now.owed is None else replace(now, owed=replace(now.owed, outdated=False))
        )

    m.setattr(r, "_weighed", weighed)


FAULTS: tuple[Callable[[pytest.MonkeyPatch], None], ...] = (
    what_came_before_its_own_is_nothing,
    at_the_latest,
    too_old_says_nothing,
    who_came_last_by_the_latest,
    what_ended_it_is_dropped,
)


@pytest.mark.parametrize("fault", FAULTS, ids=lambda f: f.__name__)
def test_a_fault_is_found(
    monkeypatch: pytest.MonkeyPatch, fault: Callable[[pytest.MonkeyPatch], None]
) -> None:
    """In the histories that are tried each time, without being told where to look."""
    fault(monkeypatch)
    cases = [*every(0, 2), *every(1, 1), *each_further(1, 1)]
    found = next(((s, f) for s, f in cases if h.wrong(f, learn, s) is not None), None)
    assert found is not None
    start, facts = found
    monkeypatch.undo()
    assert h.wrong(facts, learn, start) is None  # and it is that fault's
