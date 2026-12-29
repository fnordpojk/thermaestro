"""What is learned of a register (`core/registers.py`): each event in each situation, listed or
refused; and the same as the model of `writepath/delivery.py` in everything that one can come to
know. Nothing uses it yet."""

import random
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from writepath import delivery as model

import thermaestro
from thermaestro.core import registers as r
from thermaestro.core.registers import (
    Acknowledged,
    AllArmed,
    Answered,
    Armed,
    Arming,
    By,
    Closed,
    Confirmed,
    Disarmed,
    Disarming,
    Due,
    Entry,
    Event,
    HandedOver,
    Known,
    NotDue,
    Outcome,
    Owner,
    Phase,
    Read,
    Reconnected,
    Record,
    Reported,
    Reserved,
    RuledOut,
    Started,
    Unlisted,
    Vouched,
    Waits,
    Word,
    Written,
    learn,
)

FOUND, OURS, THEIRS, PERSONS = -4, -2, 1, 3


def after(*events: Event, start: Record | None = None) -> Record:
    now = start or Record()
    for event in events:
        now = learn(now, event)
    return now


CHANGING: tuple[Event, ...] = (
    Read(FOUND, 1),
    Arming(OURS),
    Armed(OURS),
    Reserved("a", By.SETTING, OURS, "offset"),
    HandedOver("a"),
)
CHANGED = (*CHANGING, Answered("a", Word.ACCEPTED, 2), Read(OURS, 3))
RESTORING = (*CHANGED, Due("stop"), Reserved("b", By.RESTORE, FOUND), HandedOver("b"))
RESTORED = (*RESTORING, Answered("b", Word.ACCEPTED, 4))
PERSON = (Read(FOUND, 1), Reserved("p", By.PERSON, PERSONS), HandedOver("p"))

SITUATIONS: dict[str, tuple[Event, ...]] = {
    "never read": (),
    "as found": (Read(FOUND, 1),),
    "armed": CHANGING[:3],
    "reserved": CHANGING[:4],
    "outstanding": CHANGING,
    "changed": CHANGED,
    "restoring": RESTORING,
    "accepted back": RESTORED,
    "restored": (*RESTORED, Read(FOUND, 5)),
    "started again": (*CHANGED, Started(5)),
    "left to a person": (*CHANGED, Started(5), Read(OURS, 6)),
    "said to be well": (*CHANGED, Confirmed()),
    "reported": (*CHANGED, Reconnected(), Reported(Outcome.RESTORED, 4, 4)),
    "a person's under way": PERSON,
    "a person's": (*PERSON, Answered("p", Word.ACCEPTED, 2)),
}

EVENTS: dict[str, Event] = {
    "a setting's": Reserved("n", By.SETTING, OURS, "offset"),
    "a person's": Reserved("n", By.PERSON, PERSONS),
    "a person's, the same": Reserved("n", By.PERSON, OURS),
    "a restoration": Reserved("n", By.RESTORE, FOUND),
    "handed over": HandedOver("a"),
    "accepted": Answered("a", Word.ACCEPTED, 7),
    "refused": Answered("a", Word.REFUSED, 7),
    "ruled out": RuledOut("a", 7),
    "b accepted": Answered("b", Word.ACCEPTED, 7),
    "b refused": Answered("b", Word.REFUSED, 7),
    "b ruled out": RuledOut("b", 7),
    "p accepted": Answered("p", Word.ACCEPTED, 7),
    "p ruled out": RuledOut("p", 7),
    "started": Started(7),
    "reconnected": Reconnected(),
    "arming": Arming(OURS),
    "armed": Armed(OURS),
    "all armed": AllArmed(7),
    "disarming": Disarming(),
    "disarmed": Disarmed(),
    "acknowledged": Acknowledged(),
    "gateway restored": Reported(Outcome.RESTORED, 7, 7),
    "gateway skipped": Reported(Outcome.SKIPPED, 7, 7),
    "gateway unclear": Reported(Outcome.UNCLEAR, 7, 7),
    "reads found": Read(FOUND, 8),
    "reads ours": Read(OURS, 8),
    "reads theirs": Read(THEIRS, 8),
    "reads old": Read(THEIRS, 0.5),
    "written": Written(THEIRS, 8, 8),
    "ours written, no time": Written(OURS, None, 7),
    "written, no time": Written(THEIRS, None, 7),
    "confirmed": Confirmed(),
    "vouched": Vouched(),
    "due": Due("pause"),
    "not due": NotDue("stop"),
}


def short(s: Record) -> str:
    """What the design's tables speak of."""
    owed = "" if s.owed is None else f" owed:{(s.owed.due and 'due') or 'standing'}"
    owed += "?" if s.owed is not None and s.owed.doubt else ""
    sent = "" if s.delivery is None else f" {s.delivery.id}{'' if s.delivery.handed_over else '-'}"
    entry = "" if s.entry is Entry.NONE else f" [{s.entry.value}]"
    left = (" ask" if s.ask else "") + (" said" if s.said else "")
    closed = "" if s.closed is None else f" ({s.closed.value})"
    return f"{s.owner.value}{sent}{owed}{entry}{left}{closed}"


TABLE = Path(__file__).parent / "core_registers.txt"


def table() -> str:
    """Every event in every situation. Read and approved as a text; a change of it is a change of
    what the function promises."""
    lines = []
    for situation, events in SITUATIONS.items():
        now = after(*events)
        lines.append(f"{situation}: {short(now)}")
        for name, event in EVENTS.items():
            try:
                then = learn(now, event)
            except Unlisted as e:
                lines.append(f"    {name}: REFUSED, {e}")
                continue
            said = "-" if then == now else short(then)
            lines.append(f"    {name}: {said if said != short(now) else said + ' *'}")
    return "\n".join(lines) + "\n"


def test_each_event_in_each_situation_is_as_listed() -> None:
    assert table() == TABLE.read_text()


def test_every_kind_of_event_is_in_the_table() -> None:
    assert {type(e) for e in EVENTS.values()} == set(r.Event.__value__.__args__)


def test_nothing_in_production_uses_it() -> None:
    root = Path(thermaestro.__file__).parent
    users = [
        f.relative_to(root).as_posix()
        for f in root.rglob("*.py")
        if "registers import" in f.read_text() or "import registers" in f.read_text()
    ]
    assert users == []


# --- The same as the model ----------------------------------------------------------------

BY = {
    model.OURS: By.SETTING,
    model.FOUND: By.RESTORE,
    model.PERSONS: By.PERSON,
    model.PERSONS_SAME: By.PERSON,
}


def as_record(core: model.Core) -> Record:
    """What the model knows, put as a record."""
    out = core.out or core.earlier
    entry = Entry.NONE
    if core.armed:
        entry = Entry.THERE if core.there else Entry.UNSURE
    owed = None
    if core.owed:
        ours = frozenset[r.Value]({model.OURS})
        owed = r.Obligation("offset", ours, model.FOUND, Owner.AS_FOUND, doubt=core.back)
    return Record(
        owner=Owner.UNCLEAR if core.ask else Owner.AS_FOUND,
        delivery=None if out is None else r.Delivery("x", BY[out], out, handed_over=True),
        owed=owed,
        entry=Entry.REPORTED if core.reported else entry,
        armed_for=frozenset({model.OURS}) if core.armed else frozenset(),
        ask=core.ask,
        said=core.said,
        read_at=1,
        settled_at=2,
    )


def told_apart(record: Record) -> tuple[Any, ...]:
    """What both say, and no more."""
    doubt = record.owed is not None and record.owed.doubt
    out = record.delivery and record.delivery.value
    return record.owed is not None, out, doubt, record.ask, record.said, record.entry


class Heard(model.Rules):
    """Notes everything the model's Thermaestro learns, and what it makes of it."""

    def __init__(self, **bounds: int) -> None:
        super().__init__(**bounds)
        self.each = dict[tuple[model.Core, tuple[Event, ...]], model.Core]()


EACH: dict[str, Callable[..., tuple[Event, ...]]] = {
    "is_over": lambda *_: (RuledOut("x", 3),),
    "accepted": lambda *_: (Answered("x", Word.ACCEPTED, 3),),
    "reads": lambda _, value: (Read(value, 3),),
    "reports": lambda _, outcome: (
        Reported(Outcome.UNCLEAR if outcome == "unclear" else Outcome.RESTORED, 3, 3),
    ),
    "hears_a_person": lambda *_: (Confirmed(),),
    "comes": lambda _, address, told: (Reconnected(),),
}


def test_it_learns_what_the_model_learns(monkeypatch: pytest.MonkeyPatch) -> None:
    """In all that the model's Thermaestro can come to know, in any order, however often it is
    started again."""
    came = set[tuple[str, model.Core, tuple[Any, ...], model.Core]]()

    def noted(name: str) -> Callable[..., model.Core]:
        real = getattr(model.Core, name)

        def method(core: model.Core, *args: Any) -> model.Core:
            then: model.Core = real(core, *args)
            came.add((name, core, args[1:], then))
            return then

        return method

    for name in EACH:
        monkeypatch.setattr(model.Core, name, noted(name))
    found = model.explore(model.Rules(others=1, waiting=1))
    assert not found.broken
    heard = dict[tuple[str, Record, tuple[Event, ...]], set[tuple[Any, ...]]]()
    for name, core, args, then in came:
        events = EACH[name](None, *args)
        if name == "comes" and then.there:
            events = (*events, AllArmed(3))
        if name == "hears_a_person" and then.said and not core.armed:
            then = then.closed()  # with no entry to wait for, that is one step here
        key = name, as_record(core), events
        heard.setdefault(key, set()).add(told_apart(as_record(then)))
    assert {name for name, *_ in heard} == set(EACH)
    assert len(heard) > 100
    for (name, record, events), expected in heard.items():
        assert expected == {told_apart(after(*events, start=record))}, (name, record, events)


# --- What the table can't show ------------------------------------------------------------


def test_the_latest_reading_counts_by_when_it_was_taken() -> None:
    now = after(*CHANGED, Read(THEIRS, 9))
    assert learn(now, Read(OURS, 8)) == now
    assert learn(now, Read(OURS, 9)) == now


def test_a_reading_from_before_the_last_word_settles_nothing() -> None:
    now = after(*CHANGING, Answered("a", Word.ACCEPTED, 5), Read(FOUND, 4))
    assert now.owed is not None
    assert now.waits_for is Waits.READING
    assert after(Read(FOUND, 5), start=now).owed is not None  # nor from the very moment of it
    assert after(Read(FOUND, 6), start=now).closed is Closed.VERIFIED


def test_the_four_ways_a_restoration_is_known() -> None:
    assert after(*RESTORED, Read(FOUND, 5)).known is Known.VERIFIED
    assert after(*RESTORED).known is Known.ASSUMED
    assert after(*CHANGED, Confirmed(), Disarmed()).known is Known.CONFIRMED
    assert after(*CHANGED).known is Known.UNKNOWN
    assert after(*RESTORED, Read(OURS, 5)).known is Known.UNKNOWN
    assert after(Read(FOUND, 1)).known is None


def test_a_persons_word_is_never_a_reading() -> None:
    now = after(*CHANGED, Confirmed(), Disarmed())
    assert (now.value, now.read_at) == (OURS, 3)
    assert now.owner is Owner.PERSON


def test_a_persons_word_ends_no_request_and_is_asked_for_again() -> None:
    now = after(*CHANGING, Confirmed())
    assert now.delivery is not None
    assert now.owed is not None
    assert now.entry is Entry.THERE
    now = after(RuledOut("a", 5), Read(OURS, 6), start=now)
    assert now.ask
    assert now.waits_for is Waits.PERSON


def test_a_refused_change_to_a_value_that_may_be_there_ends_nothing() -> None:
    """Changed to 0, and it isn't known whether that came; then back to -2, which is refused."""
    now = after(*CHANGED, Arming(0), Armed(0), Reserved("c", By.SETTING, 0, "offset"))
    now = after(HandedOver("c"), Answered("c", Word.ACCEPTED, 5), Read(0, 6), start=now)
    again = after(Reserved("d", By.SETTING, OURS, "offset"), HandedOver("d"), start=now)
    refused = learn(again, Answered("d", Word.REFUSED, 7))
    assert refused.owed is not None
    assert refused.owed.ours == {0}


def test_while_it_is_changed_again_the_gateway_would_restore_either_value() -> None:
    now = after(*CHANGED)
    with pytest.raises(Unlisted, match="no entry is armed for that value"):
        learn(now, Reserved("c", By.SETTING, 0, "offset"))
    now = after(Arming(0), Armed(0), start=now)
    assert now.armed_for == {OURS, 0}
    with pytest.raises(Unlisted, match="to restore it yet"):
        learn(now, Disarming(OURS))
    now = after(Reserved("c", By.SETTING, 0, "offset"), HandedOver("c"), start=now)
    now = after(Answered("c", Word.ACCEPTED, 5), Read(0, 6), start=now)
    now = after(Disarming(OURS), Disarmed(OURS), start=now)
    assert now.armed_for == {0}
    assert now.entry is Entry.THERE


def test_changed_twice_either_value_may_be_there() -> None:
    now = after(
        *CHANGED, Arming(0), Armed(0), Reserved("c", By.SETTING, 0, "offset"), HandedOver("c")
    )
    unknown = learn(now, RuledOut("c", 5))
    for value in (OURS, 0):
        read = learn(unknown, Read(value, 6))
        assert read.owed is not None
        assert read.owed.ours == {value}
        assert read.owed.restore == FOUND
    refused = learn(now, Answered("c", Word.REFUSED, 5))
    assert refused.owed is not None
    assert refused.owed.ours == {OURS}


def test_the_entry_outlasts_the_obligation_and_so_does_what_it_takes_for_thermaestros() -> None:
    """A person chooses the very value, once it has been restored and before it is disarmed."""
    now = after(*RESTORED, Read(FOUND, 5))
    assert now.owed is None
    with pytest.raises(Unlisted, match="disarmed first"):
        learn(now, Reserved("p", By.PERSON, OURS))
    assert learn(now, Reserved("p", By.PERSON, PERSONS)).delivery
    after(Disarming(), Disarmed(), Reserved("p", By.PERSON, OURS), start=now)


def test_a_disarm_not_confirmed_leaves_the_entry_unsure() -> None:
    now = after(*RESTORED, Read(FOUND, 5), Disarming())
    with pytest.raises(Unlisted, match="may be restoring"):
        learn(now, Reserved("c", By.SETTING, OURS, "offset"))
    after(Arming(OURS), Armed(OURS), Reserved("c", By.SETTING, OURS, "offset"), start=now)


def test_an_entry_not_known_to_have_been_there_isnt_armed_again() -> None:
    """Armed anew, one that was missing would restore what someone else has set since."""
    now = after(*CHANGED, Started(5))
    with pytest.raises(Unlisted):
        learn(now, Armed(OURS))
    assert after(AllArmed(6), Armed(OURS), start=now).entry is Entry.THERE


def test_a_reading_that_came_before_an_earlier_report_stands() -> None:
    now = after(*CHANGED, Reconnected(), Read(OURS, 9), Reported(Outcome.RESTORED, 5, 9))
    assert now.owed is None
    assert now.owner is Owner.OTHER  # the same value, and set after the gateway had restored it
    now = after(*CHANGED, Reconnected(), Read(FOUND, 9), Reported(Outcome.RESTORED, 5, 9))
    assert now.known is Known.VERIFIED


def test_what_isnt_what_the_gateway_restored_is_someone_elses() -> None:
    now = after(*CHANGED, Reconnected(), Reported(Outcome.RESTORED, 4, 4), Acknowledged())
    for value in (OURS, THEIRS):
        read = learn(now, Read(value, 5))
        assert (read.owner, read.closed) == (Owner.OTHER, Closed.THEIRS)
    persons = after(
        Reserved("p", By.PERSON, PERSONS),
        HandedOver("p"),
        Answered("p", Word.ACCEPTED, 5),
        start=now,
    )
    assert after(Read(PERSONS, 6), Read(PERSONS, 7), start=persons).owner is Owner.PERSON


def test_a_report_without_a_time_wants_a_new_reading() -> None:
    now = after(*CHANGED, Reconnected(), Reported(Outcome.RESTORED, None, 4))
    assert now.owed is None
    assert not now.read_since
    assert after(Read(FOUND, 5), start=now).known is Known.VERIFIED


def restorable(now: Record) -> bool:
    try:
        learn(learn(now, Due("stop")), Reserved("z", By.RESTORE, FOUND))
    except Unlisted:
        return False
    return True


def test_a_reading_learned_before_the_word_it_follows_is_judged_when_that_comes() -> None:
    words = (Answered("a", Word.ACCEPTED, 2), RuledOut("a", 2))
    for word in words:
        assert restorable(after(*CHANGING, Read(OURS, 3), word))
        assert after(*CHANGING, Read(FOUND, 3), word).known is Known.VERIFIED
        now = after(*CHANGING, Read(THEIRS, 3), word)
        assert (now.owner, now.closed) == (Owner.OTHER, Closed.THEIRS)
    now = after(*RESTORING, Read(OURS, 5), Answered("b", Word.ACCEPTED, 4))
    assert now.ask  # accepted, and Thermaestro's value there again


def test_someone_elses_write_during_ones_own_is_unclear() -> None:
    """Which of the two came last isn't known. If they differ, a reading tells."""
    accepted = Answered("a", Word.ACCEPTED, 3)
    for theirs in (OURS, None):
        now = after(*CHANGING, Written(theirs, 2, 2), accepted)
        assert now.owner is Owner.UNCLEAR
        now = learn(now, Read(OURS, 4))
        assert (now.owner, now.ask) == (Owner.UNCLEAR, True)
        assert not restorable(now)
    now = after(*CHANGING, Written(THEIRS, 2, 2), accepted)
    assert restorable(learn(now, Read(OURS, 4)))
    assert learn(now, Read(THEIRS, 4)).closed is Closed.THEIRS


def test_someone_elses_write_at_no_known_time_wants_a_new_reading() -> None:
    for theirs in (OURS, THEIRS):
        now = after(*CHANGED, Written(theirs, None, 4))
        assert now.owner is Owner.UNCLEAR
        assert now.waits_for is Waits.READING
        assert after(Read(THEIRS, 5), start=now).closed is Closed.THEIRS
        assert restorable(learn(now, Read(OURS, 5))) is (theirs == THEIRS)


def test_a_write_told_of_late_counts_by_when_it_was() -> None:
    """Told of once Thermaestro's own has been accepted and read."""
    now = after(*CHANGING, Answered("a", Word.ACCEPTED, 3), Read(OURS, 4))
    assert learn(now, Written(THEIRS, 2, 5)) == now  # its own came after that
    same = learn(now, Written(OURS, 2, 5))
    assert same.ask
    assert not restorable(same)


def test_a_reading_from_before_a_start_restores_nothing() -> None:
    bare = (Read(FOUND, 1), Reserved("a", By.SETTING, OURS, "offset"), HandedOver("a"))
    changed = after(*bare, Answered("a", Word.ACCEPTED, 2), Read(OURS, 3))
    assert restorable(changed)
    now = learn(changed, Started(5))
    assert now.waits_for is Waits.READING
    assert learn(now, Read(OURS, 6)).ask  # it had no entry: who has set it isn't known
    now = after(*CHANGED, Started(5), AllArmed(6))
    assert not restorable(now)
    assert not restorable(learn(now, Read(OURS, 6)))  # nor from before it was counted
    assert restorable(learn(now, Read(OURS, 7)))


def test_a_word_from_before_a_start_makes_no_older_reading_count() -> None:
    for word in (Answered("a", Word.ACCEPTED, 4), RuledOut("a", 4)):
        now = after(*CHANGING, Started(6), word, Read(OURS, 5))
        assert now.waits_for is Waits.READING


def test_what_a_person_vouches_for_is_restored() -> None:
    now = after(*CHANGED, Started(5), Read(OURS, 6), Vouched(), Due("stop"))
    assert now.waits_for is Waits.ENTRY
    now = after(Armed(OURS), start=now)
    assert now.phase is Phase.DUE
    assert learn(now, Reserved("b", By.RESTORE, FOUND)).phase is Phase.SENDING


def test_a_request_never_handed_over_changed_nothing() -> None:
    now = after(*CHANGING[:4], Answered("a", Word.NOT_SENT, 2))
    assert (now.owed, now.closed) == (None, Closed.UNCHANGED)
    killed = after(*CHANGING[:4], Started(5))
    assert killed.delivery is not None
    assert killed.delivery.handed_over


SECOND = (
    Reserved("n", By.SETTING, 0, "offset"),
    Arming(0),
    Armed(0),
    Read(0, 8),
    Disarming(OURS),
    Disarmed(OURS),
    Disarmed(0),
)


def test_whatever_comes_nothing_is_forgotten() -> None:
    """In any order: an obligation ends only with how it ended, a delivery only by a word on it, and
    what is refused changes nothing."""
    ends = (Answered, RuledOut, Reported)
    for seed in range(3000):
        rng, now, at = random.Random(seed), Record(), 0.0
        for _ in range(40):
            at += 1
            event = rng.choice([*EVENTS.values(), *SECOND])
            if isinstance(event, Reserved):
                event = replace(event, id=rng.choice("abp"))
            elif isinstance(event, Answered | RuledOut | Read | Written | Reported):
                event = replace(event, at=at - rng.choice((0, 0, 0, 1.5, 3.5)))
            if isinstance(event, Reported | Written):
                event = replace(event, told=at, at=rng.choice((None, event.at)))
            if isinstance(event, Started | AllArmed):
                event = replace(event, at=at)
            try:
                then = learn(now, event)
            except Unlisted:
                continue
            if then.owed is not None and then.read_since:  # judged, whatever came first
                assert then.value in then.owed.ours, (seed, event)
                assert then.ask or then.owner is Owner.THERMAESTRO, (seed, event)
            if then.owed is not None and then.entry is Entry.THERE:
                assert then.owed.ours <= then.armed_for, (seed, event)
            if now.owed is not None and then.owed is None:
                assert then.closed is not None, (seed, event)
            if now.delivery is not None and then.delivery is None:
                assert isinstance(event, ends), (seed, event)
            if now.entry is not Entry.NONE and then.entry is Entry.NONE:
                assert isinstance(event, Disarmed | Acknowledged), (seed, event)
            now = then
