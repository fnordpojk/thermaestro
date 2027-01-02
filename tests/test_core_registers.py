"""What is learned of a register (`core/registers.py`): each event in each situation, listed or
refused; and the same as the model of `writepath/delivery.py` in everything that one can come to
know. What it lets through is tried on a device in `test_writepath_loop.py`. Nothing uses it yet."""

import contextlib
import itertools
import random
from collections.abc import Callable
from dataclasses import replace
from itertools import permutations
from pathlib import Path
from typing import Any

import pytest
from writepath import delivery as model
from writepath.told import shows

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
    Event,
    HandedOver,
    Held,
    Known,
    NotDue,
    Outcome,
    Over,
    Owner,
    Phase,
    Read,
    Reason,
    Reconnected,
    Record,
    Reported,
    Reserved,
    RuledOut,
    Started,
    There,
    Unlisted,
    Vouched,
    Waits,
    Word,
    Written,
    learn,
    when_over,
)

FOUND, OURS, SECOND, THEIRS, PERSONS = -4, -2, 0, 1, 3


def after(*events: Event, start: Record | None = None) -> Record:
    now = start or Record()
    for event in events:
        now = learn(now, event)
    return now


def refused(now: Record, event: Event) -> bool:
    try:
        learn(now, event)
    except Unlisted:
        return True
    return False


def armed(id: int, value: int, restore: int = FOUND) -> tuple[Event, ...]:
    return Arming(id, value, restore), Armed(id)


def sent(event: Reserved, *then: Event) -> tuple[Event, ...]:
    return event, HandedOver(event.id), *then


CHANGING: tuple[Event, ...] = (
    Read(FOUND, 1),
    *armed(1, OURS),
    *sent(Reserved("a", By.SETTING, OURS, "offset")),
)
CHANGED = (*CHANGING, Answered("a", Word.ACCEPTED, shows(2)), Read(OURS, 3))
RESTORING = (*CHANGED, Due(Reason.STOP), *sent(Reserved("b", By.RESTORE, FOUND)))
RESTORED = (*RESTORING, Answered("b", Word.ACCEPTED, shows(4)))
PERSON = (Read(FOUND, 1), *sent(Reserved("p", By.PERSON, PERSONS)))
TWO = (*CHANGED, *armed(2, SECOND), *sent(Reserved("c", By.SETTING, SECOND, "offset")))
BLOCK = (
    Read(FOUND, 1),
    *armed(1, OURS),
    *sent(
        Reserved("a", By.SETTING, OURS, "block", block=True), Answered("a", Word.ACCEPTED, shows(2))
    ),
)

SITUATIONS: dict[str, tuple[Event, ...]] = {
    "never read": (),
    "as found": (Read(FOUND, 1),),
    "armed": CHANGING[:3],
    "reserved": CHANGING[:4],
    "outstanding": CHANGING,
    "accepted": (*CHANGING, Answered("a", Word.ACCEPTED, shows(2))),
    "changed": CHANGED,
    "changing again": TWO,
    "accepted again": (*TWO, Answered("c", Word.ACCEPTED, shows(5))),
    "restoring": RESTORING,
    "accepted back": RESTORED,
    "restored": (*RESTORED, Read(FOUND, 5)),
    "started again": (*CHANGED, Started(5)),
    "left to a person": (*CHANGED, Started(5), Read(OURS, 6)),
    "said to be well": (*CHANGED, Confirmed(OURS, 3)),
    "vouched for, of two": (
        *(*TWO, Answered("c", Word.ACCEPTED, shows(5)), Read(OURS, 6)),
        Vouched(OURS, 6),
    ),
    "reported": (*CHANGED, Reconnected(4), Reported(1, Outcome.RESTORED, shows(4))),
    "one of two reported": (
        *(*TWO, Answered("c", Word.ACCEPTED, shows(5)), Reconnected(6)),
        Reported(1, Outcome.SKIPPED, shows(6)),
    ),
    "a person's under way": PERSON,
    "a person's": (*PERSON, Answered("p", Word.ACCEPTED, shows(2))),
    "a person's over a change": (
        *(*CHANGED, *sent(Reserved("p", By.PERSON, PERSONS))),
        Answered("p", Word.ACCEPTED, shows(4)),
    ),
    "a block to be released": (*BLOCK, Due(Reason.MINIMUM)),
}

EVENTS: dict[str, Event] = {
    "a setting's": Reserved("n", By.SETTING, OURS, "offset"),
    "a setting's second": Reserved("n", By.SETTING, SECOND, "offset"),
    "a person's": Reserved("n", By.PERSON, PERSONS),
    "a person's, the same": Reserved("n", By.PERSON, OURS),
    "a restoration": Reserved("n", By.RESTORE, FOUND),
    "a restoration elsewhere": Reserved("n", By.RESTORE, PERSONS),
    "a step": Reserved("n", By.STEP, -3),
    "a release": Reserved("n", By.RELEASE, FOUND),
    "handed over": HandedOver("a"),
    "accepted": Answered("a", Word.ACCEPTED, shows(7)),
    "refused": Answered("a", Word.REFUSED, shows(7)),
    "ruled out": RuledOut("a", shows(7)),
    "b accepted": Answered("b", Word.ACCEPTED, shows(7)),
    "b refused": Answered("b", Word.REFUSED, shows(7)),
    "b ruled out": RuledOut("b", shows(7)),
    "c accepted": Answered("c", Word.ACCEPTED, shows(7)),
    "p accepted": Answered("p", Word.ACCEPTED, shows(7)),
    "p ruled out": RuledOut("p", shows(7)),
    "started": Started(7),
    "reconnected": Reconnected(7),
    "arming": Arming(1, OURS, FOUND),
    "arming another": Arming(2, SECOND, FOUND),
    "armed": Armed(1),
    "all armed": AllArmed(7),
    "disarming": Disarming(1),
    "disarmed": Disarmed(1),
    "acknowledged": Acknowledged(1),
    "acknowledged, armed yet": Acknowledged(1, armed=True),
    "gateway restored": Reported(1, Outcome.RESTORED, shows(7)),
    "gateway skipped": Reported(1, Outcome.SKIPPED, shows(7)),
    "gateway unclear": Reported(1, Outcome.UNCLEAR, shows(7)),
    "gateway unverified": Reported(1, Outcome.UNVERIFIED, shows(7)),
    "reads found": Read(FOUND, 8),
    "reads ours": Read(OURS, 8),
    "reads the second": Read(SECOND, 8),
    "reads theirs": Read(THEIRS, 8),
    "reads old": Read(THEIRS, 0.5),
    "written": Written(THEIRS, shows(8)),
    "ours written, no time": Written(OURS, shows(None, 7)),
    "written, no time": Written(THEIRS, shows(None, 7)),
    "confirmed, never read": Confirmed(None, None),
    "confirmed as read at 3": Confirmed(OURS, 3),
    "confirmed as read at 6": Confirmed(OURS, 6),
    "vouched as read at 6": Vouched(OURS, 6),
    "vouched for the second": Vouched(SECOND, 6),
    "due": Due(Reason.PAUSE),
    "not due": NotDue(Reason.STOP),
}


def short(s: Record) -> str:
    """What the design's tables speak of."""
    owed = "" if s.owed is None else f" owed:{(s.owed.due and 'due') or 'standing'}"
    if s.owed is not None:
        owed += "?" if s.owed.doubtful else ""
        owed += "" if s.owed.ours == {OURS} else f"{sorted(s.owed.ours, key=str)}"
    under_way = (
        "" if s.delivery is None else f" {s.delivery.id}{'' if s.delivery.handed_over else '-'}"
    )
    entries = "".join(f" [{held.id} {held.there.value}]" for held in s.entries)
    left = (" ask" if s.ask else "") + (" said" if s.said else "")
    closed = "" if s.closed is None else f" ({s.closed.value})"
    return f"{s.owner.value}{under_way}{owed}{entries}{left}{closed}"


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


def as_record(core: model.Core, shown: r.Value | None = None) -> Record:
    """What the model knows, put as a record. It doesn't say what a person was shown."""
    out = core.out or core.earlier
    there = (There.UNSURE, There.QUIET, There.ARMED)[core.there]
    held = Held(1, model.OURS, model.FOUND, There.REPORTED if core.reported else there)
    owed = None
    if core.owed:
        its = r.Change(model.OURS, 0, r.Over(0.5, 0.5, 0), accepted=True)
        since = (r.Other(model.FOUND, r.Over(0.6, 0.6, 0), 0),) if core.back else ()
        owed = r.Obligation("offset", (its,), model.FOUND, Owner.AS_FOUND, others=since)
    return Record(
        owner=Owner.UNCLEAR if core.ask else Owner.AS_FOUND,
        delivery=None if out is None else r.Delivery("x", BY[out], out, handed_over=True),
        owed=owed,
        entries=(held,) if core.armed or core.reported else (),
        ask=core.ask or core.unsure,
        again=core.ask,
        said=core.said,
        said_of=shown,
        said_at=2 if shown is None else 4,
        read_at=1,
        current_from=2,
    )


def told_apart(record: Record) -> tuple[Any, ...]:
    """What both say, and no more."""
    doubt = record.owed is not None and record.owed.doubtful
    out = record.delivery and record.delivery.value
    there = tuple(held.there for held in record.entries)
    owed = record.owed is not None and bool(record.owed.ours)
    return owed, out, doubt and owed, record.ask, record.said, there


OUTCOMES = {
    "restored": Outcome.RESTORED,
    "skipped": Outcome.SKIPPED,
    "unclear": Outcome.UNCLEAR,
}
EACH: dict[str, Callable[..., tuple[Event, ...]]] = {
    "is_over": lambda *_: (RuledOut("x", shows(3)),),
    "accepted": lambda *_: (Answered("x", Word.ACCEPTED, shows(3)),),
    "reads": lambda _, value: (Read(value, 3),),
    "reports": lambda _, outcome: (Reported(1, OUTCOMES[outcome], shows(3)),),
    "hears_a_person": lambda *_: (Confirmed(None, None),),
    "comes": lambda _, address, told: (Reconnected(3),),
}


def test_it_learns_what_the_model_learns(monkeypatch: pytest.MonkeyPatch) -> None:
    """In all that the model's Thermaestro can come to know, in any order, however often it is
    started again. It shows that both say the same, not that what they say is right."""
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
        # What they were shown is what had been read by then.
        shown = core.read if name == "reads" and core.said else None
        key = name, as_record(core, shown), events
        heard.setdefault(key, set()).add(told_apart(as_record(then)))
    assert {name for name, *_ in heard} == set(EACH)
    assert len(heard) > 100
    for (name, record, events), expected in heard.items():
        assert expected == {told_apart(after(*events, start=record))}, (name, record, events)


# --- Several entries for one register -----------------------------------------------------

LEFT = (*TWO, Answered("c", Word.ACCEPTED, shows(5)), Read(SECOND, 6), Reconnected(7))
"""Changed twice, and both entries are at the gateway yet, which may have triggered them."""


@pytest.mark.parametrize("outcome", Outcome)
@pytest.mark.parametrize(("first", "other"), [(1, 2), (2, 1)])
def test_what_is_said_of_one_entry_says_nothing_of_the_other(
    outcome: Outcome, first: int, other: int
) -> None:
    now = after(*LEFT, Reported(first, outcome, shows(7)))
    for then in (now, after(Acknowledged(first), start=now)):
        left = {held.id: held.there for held in then.entries}
        assert left[other] is There.UNSURE
        assert refused(then, Reserved("p", By.PERSON, SECOND))
        assert refused(then, Reserved("p", By.PERSON, PERSONS))  # it may be restoring it
    # The gateway counts one entry, the other: until it is gone, a person can't have its value.
    counted = after(Acknowledged(first), AllArmed(8), start=now)
    value = {1: OURS, 2: SECOND}[other]
    assert [held.value for held in counted.entries] == [value]
    assert refused(counted, Reserved("p", By.PERSON, value))
    assert not refused(counted, Reserved("p", By.PERSON, PERSONS))


def test_an_entry_skipped_takes_only_its_own_value_along() -> None:
    now = after(*LEFT, Reported(1, Outcome.SKIPPED, shows(7)), Acknowledged(1))
    assert now.owed is not None
    assert now.owed.ours == {SECOND}
    now = after(Reported(2, Outcome.SKIPPED, shows(7)), start=now)
    assert now.owed is not None
    assert now.owed.ours == frozenset()  # and what is there isn't known
    assert after(Read(FOUND, 8), start=now).closed is Closed.VERIFIED
    assert after(Read(SECOND, 8), start=now).closed is Closed.THEIRS


def test_a_number_is_one_entrys_until_that_is_gone() -> None:
    now = after(*CHANGING[:3])
    assert refused(now, Arming(1, SECOND, FOUND))
    assert refused(now, Arming(2, OURS, FOUND))  # nor one value two entries'
    assert refused(now, Arming(2, FOUND, FOUND))  # nor one that restores nothing
    after(Disarming(1), Disarmed(1), Arming(1, SECOND, FOUND), start=now)


def test_an_entry_left_from_before_would_restore_another_value() -> None:
    """Restored, and before it is disarmed someone else sets it to 1, which Thermaestro changes."""
    now = after(*RESTORED, Read(FOUND, 5), Read(THEIRS, 6))
    assert refused(now, Arming(1, OURS, FOUND))
    now = after(*armed(2, SECOND, THEIRS), start=now)
    change = Reserved("d", By.SETTING, SECOND, "offset")
    assert refused(now, change)
    after(Disarming(1), Disarmed(1), change, start=now)


def test_a_report_of_an_entry_not_known_here_is_a_persons() -> None:
    now = after(*CHANGED, Reported(9, Outcome.RESTORED, shows(4)))
    assert now.ask
    assert [held.there for held in now.entries] == [There.UNSURE, There.REPORTED]
    assert after(Read(FOUND, 5), start=now).known is Known.VERIFIED


# --- Accepted isn't applied ---------------------------------------------------------------


def test_a_persons_write_accepted_and_not_kept_forgets_nothing() -> None:
    now = after(*CHANGED, *sent(Reserved("p", By.PERSON, PERSONS)))
    now = after(Answered("p", Word.ACCEPTED, shows(5)), start=now)
    assert now.owed is not None
    assert refused(now, Disarming(1))
    unkept = after(Read(OURS, 6), start=now)
    assert (unkept.ask, unkept.owner, unkept.closed) == (True, Owner.UNCLEAR, None)
    assert refused(unkept, Disarming(1))
    kept = after(Read(PERSONS, 6), start=now)
    assert (kept.owed, kept.owner) == (None, Owner.PERSON)
    assert after(Read(FOUND, 6), start=now).known is Known.VERIFIED


def test_a_second_change_accepted_and_not_kept_forgets_nothing() -> None:
    now = after(*TWO, Answered("c", Word.ACCEPTED, shows(5)))
    assert now.owed is not None
    assert now.owed.ours == {OURS, SECOND}
    assert refused(now, Disarming(1))
    unkept = after(Read(OURS, 6), start=now)
    assert (unkept.ask, unkept.closed) == (True, None)
    assert unkept.owed is not None
    assert unkept.owed.ours == {OURS, SECOND}
    vouched = after(Vouched(OURS, 6), Due(Reason.STOP), start=unkept)
    assert not refused(vouched, Reserved("b", By.RESTORE, FOUND))
    kept = after(Read(SECOND, 6), Disarming(1), Disarmed(1), start=now)
    assert [held.value for held in kept.entries] == [SECOND]


@pytest.mark.parametrize("value", [OURS, FOUND, THEIRS])
def test_what_the_gateway_says_it_restored_is_only_accepted(value: int) -> None:
    now = after(*CHANGED, Reconnected(4), Reported(1, Outcome.RESTORED, shows(4)))
    assert (now.owed is None, now.known) == (False, Known.ASSUMED)
    now = after(Read(value, 5), start=now)
    assert now.ask is (value == OURS)
    assert now.closed is {OURS: None, FOUND: Closed.VERIFIED, THEIRS: Closed.THEIRS}[value]


def test_a_persons_write_that_wasnt_kept_leaves_what_was_there_whose_it_was() -> None:
    now = after(*PERSON, Answered("p", Word.ACCEPTED, shows(2)), Read(FOUND, 3))
    assert now.owner is Owner.AS_FOUND
    assert after(Read(THEIRS, 4), start=now).owner is Owner.OTHER


def test_a_persons_request_ruled_out_over_a_change_leaves_a_question() -> None:
    """It came or not. Theirs, if that is read; Thermaestro's number isn't known to be its own."""
    now = after(*CHANGED, *sent(Reserved("p", By.PERSON, PERSONS)), RuledOut("p", shows(5)))
    assert (now.ask, now.owner) == (True, Owner.UNCLEAR)
    ours = after(Read(OURS, 6), start=now)
    assert (ours.ask, ours.closed) == (True, None)
    theirs = after(Read(PERSONS, 6), start=now)
    assert (theirs.owner, theirs.closed) == (Owner.PERSON, Closed.THEIRS)


def test_a_persons_write_is_theirs_once_it_is_read() -> None:
    for word in (Answered("p", Word.ACCEPTED, shows(2)), RuledOut("p", shows(2))):
        assert after(*PERSON, word, Read(PERSONS, 3)).owner is Owner.PERSON


# --- A new session ------------------------------------------------------------------------


def test_a_new_session_wants_the_entries_counted_and_a_new_reading() -> None:
    now = after(*CHANGED, Reconnected(4), Due(Reason.STOP))
    restoration = Reserved("b", By.RESTORE, FOUND)
    assert refused(now, Arming(2, SECOND, FOUND))
    assert refused(now, Armed(1))
    assert refused(now, restoration)
    assert refused(after(AllArmed(5), start=now), restoration)
    assert refused(after(Read(OURS, 5), start=now), restoration)
    assert not refused(after(AllArmed(5), Read(OURS, 6), start=now), restoration)


def test_a_counted_entry_is_armed_again_before_a_change_rests_on_it() -> None:
    """The gateway has it, and may have failed to store it since."""
    now = after(*CHANGING[:3], Reconnected(4), AllArmed(5), Read(FOUND, 6))
    change = Reserved("a", By.SETTING, OURS, "offset")
    assert refused(now, change)
    after(*armed(1, OURS), change, start=now)


# --- What may be restored, and why --------------------------------------------------------


def test_a_restoration_has_a_reason_and_goes_where_it_is_owed() -> None:
    now = after(*CHANGED)
    assert refused(now, Reserved("b", By.RESTORE, FOUND))
    now = after(Due(Reason.STOP), start=now)
    for value in (PERSONS, OURS, SECOND, THEIRS):
        assert refused(now, Reserved("b", By.RESTORE, value))
    assert not refused(now, Reserved("b", By.RESTORE, FOUND))
    now = after(NotDue(Reason.STOP), start=now)
    assert refused(now, Reserved("b", By.RESTORE, FOUND))


def test_a_step_leads_from_what_is_there_to_what_is_owed() -> None:
    now = after(*CHANGED, Due(Reason.STOP), *armed(3, -3))
    for value in (-2, -4, -5, -1, True, "x"):
        assert refused(now, Reserved("s", By.STEP, value))
    now = after(
        *sent(Reserved("s", By.STEP, -3), Answered("s", Word.ACCEPTED, shows(5))), start=now
    )
    assert now.owed is not None
    assert now.owed.ours == {OURS, -3}
    now = after(Read(-3, 6), start=now)
    assert not refused(now, Reserved("b", By.RESTORE, FOUND))
    assert refused(after(*CHANGED, Due(Reason.STOP)), Reserved("s", By.STEP, -3))  # no entry


@pytest.mark.parametrize("value", [-4, -5, -1, True, "x"])
def test_nor_does_a_step_lead_elsewhere_where_no_entry_is_needed(value: r.Value) -> None:
    bare = Reserved("a", By.SETTING, OURS, "offset", unguarded=True)
    now = after(Read(FOUND, 1), *sent(bare, Answered("a", Word.ACCEPTED, shows(2))), Read(OURS, 3))
    now = after(Due(Reason.STOP), start=now)
    assert refused(now, Reserved("s", By.STEP, value, unguarded=True))
    assert not refused(now, Reserved("s", By.STEP, -3, unguarded=True))


def test_a_second_change_is_the_same_settings_and_no_restoration() -> None:
    now = after(*CHANGED)
    for setting, block, value in (
        ("another", False, SECOND),
        ("offset", True, SECOND),
        ("offset", False, FOUND),
    ):
        change = Reserved("c", By.SETTING, value, setting, block, unguarded=True)
        assert refused(replace(now, entries=()), change)
    change = Reserved("c", By.SETTING, SECOND, "offset", unguarded=True)
    assert not refused(replace(now, entries=()), change)
    assert refused(now, change)  # with an entry there, this one needs its own as well


def test_what_is_to_be_restored_now_isnt_changed_again() -> None:
    now = after(*CHANGED, *armed(2, SECOND), Due(Reason.PAUSE))
    assert refused(now, Reserved("c", By.SETTING, SECOND, "offset"))


RELEASE = Reserved("z", By.RELEASE, FOUND)


def test_a_block_is_released_for_the_minimum_temperature_without_a_reading() -> None:
    now = after(*BLOCK)
    assert refused(now, RELEASE)
    now = after(Due(Reason.STOP), start=now)
    assert refused(now, RELEASE)
    now = after(Due(Reason.MINIMUM), start=now)
    assert now.phase is Phase.DUE
    assert refused(now, Reserved("z", By.RESTORE, FOUND))
    assert refused(now, Reserved("z", By.RELEASE, PERSONS))
    assert after(RELEASE, start=now).phase is Phase.SENDING


def test_nor_does_it_wait_for_a_person() -> None:
    unclear = after(*BLOCK, Read(OURS, 3), Started(4), Read(OURS, 5), Due(Reason.MINIMUM))
    assert unclear.ask
    assert unclear.release_waits_for is Waits.ENTRY
    assert not refused(after(*armed(1, OURS), start=unclear), RELEASE)


def test_but_for_an_earlier_request_and_for_the_gateway() -> None:
    now = after(*BLOCK, Due(Reason.PAUSE))
    assert refused(after(*sent(Reserved("p", By.PERSON, PERSONS)), start=now), RELEASE)
    told = after(Reconnected(3), Reported(1, Outcome.UNCLEAR, shows(3)), start=now)
    assert refused(told, RELEASE)
    assert not refused(after(Acknowledged(1), Read(OURS, 5), start=told), RELEASE)


def test_what_the_gateway_didnt_verify_is_thermaestros_to_release_once_acknowledged() -> None:
    """It has the entry armed all the while: nothing is armed anew, and none of it is forgotten."""
    told = after(
        *BLOCK, Due(Reason.PAUSE), Reconnected(3), Reported(1, Outcome.UNVERIFIED, shows(3))
    )
    assert refused(told, RELEASE)
    assert refused(after(Read(OURS, 5), start=told), RELEASE)
    has = after(Acknowledged(1, armed=True), start=told)
    assert [held.there for held in has.entries] == [There.ARMED]
    assert has.release_waits_for is Waits.READING
    assert after(Read(OURS, 5), RELEASE, start=has).phase is Phase.SENDING
    done = after(Read(FOUND, 5), start=has)
    assert (done.owed, done.known) == (None, Known.VERIFIED)


def test_what_may_have_ended_by_now_is_read_before_it_is_released() -> None:
    now = after(*BLOCK, Due(Reason.PAUSE), Written(THEIRS, shows(3)))
    assert refused(now, RELEASE)
    assert not refused(after(Read(OURS, 4), start=now), RELEASE)
    assert after(Read(THEIRS, 4), start=now).owed is None
    said = after(*BLOCK, Read(OURS, 3), Confirmed(OURS, 3), Due(Reason.PAUSE))
    assert refused(said, RELEASE)


BLOCKED = (*BLOCK, Read(OURS, 3), Due(Reason.MINIMUM))


@pytest.mark.parametrize(
    "events",
    [
        (*sent(Reserved("p", By.PERSON, PERSONS)), Answered("p", Word.ACCEPTED, shows(4))),
        (*sent(Reserved("p", By.PERSON, PERSONS)), RuledOut("p", shows(4))),
        (*sent(RELEASE), Answered("z", Word.ACCEPTED, shows(4))),
        (*sent(RELEASE), RuledOut("z", shows(4))),
        (Reconnected(4), Reported(1, Outcome.UNCLEAR, shows(4)), Acknowledged(1)),
        (Reconnected(4), Reported(1, Outcome.RESTORED, shows(4)), Acknowledged(1)),
        (Written(THEIRS, shows(4)),),
    ],
)
def test_after_any_other_write_a_release_waits_for_a_reading(events: tuple[Event, ...]) -> None:
    now = after(*BLOCKED, *events)
    assert now.release_waits_for is Waits.READING
    assert not refused(after(Read(OURS, 5), start=now), RELEASE)
    assert after(Read(THEIRS, 5), start=now).owed is None


def test_what_isnt_a_block_or_isnt_known_to_be_activated_isnt_released_so() -> None:
    assert refused(after(*CHANGED, Due(Reason.MINIMUM)), RELEASE)
    unknown = after(*BLOCK[:-1], RuledOut("a", shows(2)), Due(Reason.MINIMUM))
    assert refused(unknown, RELEASE)
    assert not refused(after(Read(OURS, 3), start=unknown), RELEASE)


def test_with_a_gateway_that_restores_an_entry_is_armed_first() -> None:
    now = after(Read(FOUND, 1))
    assert refused(now, Reserved("a", By.SETTING, OURS, "offset"))
    assert not refused(now, Reserved("a", By.SETTING, OURS, "offset", unguarded=True))


def test_nothing_is_armed_on_a_reading_that_no_longer_counts() -> None:
    """A person says that what is there is well. What was read before that isn't it."""
    now = after(
        *CHANGING, Answered("a", Word.ACCEPTED, shows(2)), Confirmed(None, None), Disarmed(1)
    )
    assert now.closed is Closed.CONFIRMED
    assert now.value == FOUND
    assert refused(now, Arming(1, OURS, FOUND))
    waits = after(*CHANGED, Confirmed(OURS, 3))
    assert refused(waits, Arming(2, SECOND, FOUND))


# --- What the table can't show ------------------------------------------------------------


def test_the_latest_reading_counts_by_when_it_was_taken() -> None:
    now = after(*CHANGED, Read(THEIRS, 9))
    assert learn(now, Read(OURS, 8)) == now
    assert learn(now, Read(OURS, 9)) == now


def test_another_value_read_once_is_remembered() -> None:
    """While a restoration or a person's request is under way, or read late: it settles nothing yet,
    but Thermaestro's value read after that isn't known to be its own."""
    refusal = Answered("b", Word.REFUSED, shows(8))
    now = after(*RESTORING, Read(FOUND, 5), Read(OURS, 9), refusal)
    assert now.closed is Closed.THEIRS
    asked = after(*CHANGED, *sent(Reserved("b", By.PERSON, PERSONS)), Read(THEIRS, 5))
    assert after(refusal, Read(OURS, 9), start=asked).closed is Closed.THEIRS
    told = (Reconnected(3), Reported(1, Outcome.UNCLEAR, shows(3)), Read(OURS, 4), Vouched(OURS, 4))
    back = after(*CHANGING, *told, Acknowledged(1), Due(Reason.STOP))
    back = after(*sent(Reserved("b", By.RESTORE, FOUND)), Read(FOUND, 5), start=back)
    assert after(RuledOut("b", shows(6)), Read(OURS, 7), start=back).closed is Closed.THEIRS
    late = after(*CHANGED, Read(OURS, 9), Read(THEIRS, 5))
    assert late.closed is Closed.THEIRS
    known = after(*CHANGED, Reconnected(4), Read(OURS, 9), Reported(1, Outcome.UNCLEAR, shows(7)))
    assert after(Read(THEIRS, 5), start=known).closed is Closed.THEIRS
    before = after(*CHANGED, Read(OURS, 9), Read(FOUND, 1.5))  # it hadn't come yet then
    assert before.owed is not None
    assert before.owed.ours == {OURS}


def test_a_block_read_to_be_gone_before_its_answer_was_heard_isnt_released() -> None:
    """Accepted at 2 and replaced at 3, which is read; a new session makes that reading too old, and
    only then is the answer heard."""
    asked = after(*BLOCK[:-1], Read(THEIRS, 3), Reconnected(4), AllArmed(5))
    now = after(BLOCK[-1], Due(Reason.MINIMUM), start=asked)
    assert now.owed is not None
    assert now.owed.ours == frozenset()
    assert not now.protective
    assert after(Read(OURS, 6), start=now).closed is Closed.THEIRS


def test_nor_is_what_was_read_to_be_gone_before_it_was_known_when_it_came() -> None:
    """The same where nothing but the gateway's word says when it had come at the latest."""
    asked = after(*CHANGING, Read(THEIRS, 3), Reconnected(4))
    for word in (RuledOut("a", shows(2)), Reported(1, Outcome.UNCLEAR, shows(2))):
        now = after(word, start=asked)
        assert now.owed is not None
        assert now.owed.ours == frozenset()
        assert not now.ask
    for word in (
        RuledOut("a", shows(5)),
        Reported(1, Outcome.UNCLEAR, shows(5)),
    ):  # it may have come since
        now = after(word, start=asked)
        assert now.owed is not None
        assert now.owed.ours == {OURS}
    again = after(*TWO, Read(THEIRS, 5), Reconnected(6), Reported(1, Outcome.UNCLEAR, shows(4.5)))
    assert again.owed is not None
    assert again.owed.ours == frozenset()


def test_what_was_replaced_before_a_second_change_comes_isnt_there() -> None:
    now = after(*TWO, Read(THEIRS, 5))
    kept = after(Answered("c", Word.ACCEPTED, shows(6)), Read(SECOND, 7), start=now)
    assert restorable(kept)
    refusal = after(Answered("c", Word.REFUSED, shows(6)), start=now)
    assert after(Read(OURS, 7), start=refusal).closed is Closed.THEIRS


def test_a_reading_from_before_the_last_word_settles_nothing() -> None:
    now = after(*CHANGING, Answered("a", Word.ACCEPTED, shows(5)), Read(FOUND, 4))
    assert now.owed is not None
    assert now.waits_for is Waits.READING
    assert after(Read(FOUND, 5 - 1e-6), start=now).owed is not None
    assert after(Read(FOUND, 5), start=now).closed is Closed.VERIFIED  # from then on it shows
    assert after(Read(FOUND, 6), start=now).closed is Closed.VERIFIED


def test_the_four_ways_a_restoration_is_known() -> None:
    assert after(*RESTORED, Read(FOUND, 5)).known is Known.VERIFIED
    assert after(*RESTORED).known is Known.ASSUMED
    assert after(*CHANGED, Confirmed(OURS, 3), Disarmed(1)).known is Known.CONFIRMED
    assert after(*CHANGED).known is Known.UNKNOWN
    assert after(*RESTORED, Read(OURS, 5)).known is Known.UNKNOWN
    assert after(Read(FOUND, 1)).known is None
    # Read as Thermaestro's since, it isn't assumed to be restored any more.
    assert after(*RESTORED, Read(OURS, 5), Reconnected(6)).known is Known.UNKNOWN
    vouched = after(*RESTORED, Read(OURS, 5), Vouched(OURS, 5), Reconnected(6))
    assert vouched.known is Known.UNKNOWN


def test_a_persons_word_is_never_a_reading() -> None:
    now = after(*CHANGED, Confirmed(OURS, 3), Disarmed(1))
    assert (now.value, now.read_at) == (OURS, 3)
    assert now.owner is Owner.PERSON


def test_a_persons_word_ends_no_request_and_is_asked_for_again() -> None:
    now = after(*CHANGING, Confirmed(None, None))
    assert now.delivery is not None
    assert now.owed is not None
    assert [held.there for held in now.entries] == [There.ARMED]
    now = after(RuledOut("a", shows(5)), Read(OURS, 6), start=now)
    assert now.ask
    assert now.waits_for is Waits.PERSON


def test_a_refused_change_to_a_value_that_may_be_there_ends_nothing() -> None:
    """Changed to 0, and then back to -2, which is refused."""
    now = after(*TWO, Answered("c", Word.ACCEPTED, shows(5)), Read(SECOND, 6))
    again = after(*sent(Reserved("d", By.SETTING, OURS, "offset")), start=now)
    refusal = learn(again, Answered("d", Word.REFUSED, shows(7)))
    assert refusal.owed is not None
    assert refusal.owed.ours == {SECOND}


def test_while_it_is_changed_again_the_gateway_would_restore_either_value() -> None:
    now = after(*CHANGED)
    with pytest.raises(Unlisted, match="no entry is armed for that value"):
        learn(now, Reserved("c", By.SETTING, SECOND, "offset"))
    now = after(*armed(2, SECOND), start=now)
    with pytest.raises(Unlisted, match="to restore it yet"):
        learn(now, Disarming(1))
    now = after(*sent(Reserved("c", By.SETTING, SECOND, "offset")), start=now)
    now = after(Answered("c", Word.ACCEPTED, shows(5)), Read(SECOND, 6), start=now)
    now = after(Disarming(1), Disarmed(1), start=now)
    assert now.entries == (Held(2, SECOND, FOUND, There.ARMED),)


def test_changed_twice_either_value_may_be_there() -> None:
    now = after(*TWO)
    unknown = learn(now, RuledOut("c", shows(5)))
    for value in (OURS, SECOND):
        read = learn(unknown, Read(value, 6))
        assert read.owed is not None
        assert read.owed.ours == {value}
        assert read.owed.restore == FOUND
    refusal = learn(now, Answered("c", Word.REFUSED, shows(5)))
    assert refusal.owed is not None
    assert refusal.owed.ours == {OURS}


def test_the_entry_outlasts_the_obligation_and_so_does_what_it_takes_for_thermaestros() -> None:
    """A person chooses the very value, once it has been restored and before it is disarmed."""
    now = after(*RESTORED, Read(FOUND, 5))
    assert now.owed is None
    with pytest.raises(Unlisted, match="disarmed first"):
        learn(now, Reserved("p", By.PERSON, OURS))
    assert learn(now, Reserved("p", By.PERSON, PERSONS)).delivery
    after(Disarming(1), Disarmed(1), Reserved("p", By.PERSON, OURS), start=now)


def test_a_disarm_not_confirmed_leaves_no_entry_to_rest_a_change_on() -> None:
    now = after(*RESTORED, Read(FOUND, 5), Disarming(1))
    change = Reserved("c", By.SETTING, OURS, "offset")
    with pytest.raises(Unlisted, match="no entry is armed"):
        learn(now, change)
    after(*armed(1, OURS), change, start=now)


def test_an_entry_not_known_to_have_been_there_isnt_armed_again() -> None:
    """Armed anew, one that was missing would restore what someone else has set since."""
    now = after(*CHANGED, Started(5))
    for event in (Arming(1, OURS, FOUND), Armed(1)):
        assert refused(now, event)
    counted = after(AllArmed(6), *armed(1, OURS), start=now)
    assert [held.there for held in counted.entries] == [There.ARMED]


def test_a_reading_that_came_before_an_earlier_report_is_judged_with_it() -> None:
    now = after(*CHANGED, Reconnected(4), Read(OURS, 9))
    now = after(Reported(1, Outcome.RESTORED, shows(5)), start=now)
    assert now.ask  # not kept, or set by someone else after the gateway had restored it
    now = after(*CHANGED, Reconnected(4), Read(FOUND, 9))
    assert after(Reported(1, Outcome.RESTORED, shows(5)), start=now).known is Known.VERIFIED


def test_a_report_without_a_time_wants_a_new_reading() -> None:
    now = after(*CHANGED, Reconnected(4), Reported(1, Outcome.RESTORED, shows(None, 4)))
    assert not now.read_since
    assert after(Read(FOUND, 5), start=now).known is Known.ASSUMED  # the pump may have it yet
    assert after(Read(FOUND, 9), start=now).known is Known.VERIFIED


def restorable(now: Record) -> bool:
    return not refused(learn(now, Due(Reason.STOP)), Reserved("z", By.RESTORE, FOUND))


def test_a_reading_learned_before_the_word_it_follows_is_judged_when_that_comes() -> None:
    words = (Answered("a", Word.ACCEPTED, shows(2)), RuledOut("a", shows(2)))
    for word in words:
        assert restorable(after(*CHANGING, Read(OURS, 3), word))
        assert after(*CHANGING, Read(FOUND, 3), word).known is Known.VERIFIED
        now = after(*CHANGING, Read(THEIRS, 3), word)
        assert (now.owner, now.closed) == (Owner.OTHER, Closed.THEIRS)
    now = after(*RESTORING, Read(OURS, 5), Answered("b", Word.ACCEPTED, shows(4)))
    assert now.ask  # accepted, and Thermaestro's value there again


def test_someone_elses_write_during_ones_own_is_unclear() -> None:
    """Which of the two came last isn't known. If they differ, a reading tells."""
    accepted = Answered("a", Word.ACCEPTED, shows(3))
    for theirs in (OURS, None):
        now = after(*CHANGING, Written(theirs, shows(2)), accepted)
        assert now.owner is Owner.UNCLEAR
        now = learn(now, Read(OURS, 4))
        assert (now.owner, now.ask) == (Owner.UNCLEAR, True)
        assert not restorable(now)
    both = after(*CHANGING, Written(OURS, shows(2)), Written(THEIRS, shows(2.5)), accepted)
    assert learn(both, Read(OURS, 4)).ask
    now = after(*CHANGING, Written(THEIRS, shows(2)), accepted)
    assert learn(now, Read(OURS, 4)).ask  # its own, and theirs may be the one to restore
    assert learn(now, Read(THEIRS, 4)).closed is Closed.THEIRS
    now = after(*CHANGING, Written(FOUND, shows(2)), accepted)
    assert restorable(learn(now, Read(OURS, 4)))


@pytest.mark.parametrize("word", [Word.ACCEPTED, None])
@pytest.mark.parametrize("theirs_at", [4, 5, 6, None])
@pytest.mark.parametrize("theirs", [THEIRS, FOUND])
def test_whose_came_last_is_judged_by_when_and_not_by_what_was_learned_first(
    word: Word | None, theirs_at: float | None, theirs: int
) -> None:
    """Thermaestro's number is read after someone wrote another: it is its own only if that is known
    to have been accepted after theirs. Else someone may have set it since. And it is restored only
    if what they wrote is what is to be restored anyway."""
    over: Event = RuledOut("a", shows(5)) if word is None else Answered("a", word, shows(5))
    known = word is Word.ACCEPTED and theirs_at == 4 and theirs == FOUND
    for events in permutations((over, Written(theirs, shows(theirs_at, 2)), Read(OURS, 8))):
        now = after(*CHANGING, *events)
        assert (now.ask, restorable(now)) == (not known, known), events


def test_the_last_of_several_writes_counts_and_not_the_last_told_of() -> None:
    theirs = (Written(THEIRS, shows(4)), Written(THEIRS, shows(6)))
    told: tuple[Event, ...] = (*theirs, Answered("a", Word.ACCEPTED, shows(5)), Read(OURS, 8))
    for events in permutations(told):
        now = after(*CHANGING, *events)
        assert (now.ask, restorable(now)) == (True, False), events


def test_a_persons_word_on_whose_it_is_comes_after_what_was_written_before_it() -> None:
    now = after(*CHANGING, RuledOut("a", shows(5)), Written(THEIRS, shows(6)), Read(OURS, 8))
    assert now.ask
    now = learn(now, Vouched(OURS, 8))
    assert restorable(now)
    assert now.owed is not None
    assert not now.owed.doubtful


def test_what_shows_by_the_reading_they_were_shown_came_before_it() -> None:
    asked = after(*CHANGING, RuledOut("a", shows(5)), Written(THEIRS, shows(6)), Read(OURS, 8))
    vouched = learn(asked, Vouched(OURS, 8))
    assert restorable(learn(vouched, Written(THEIRS, shows(8))))
    later = learn(vouched, Written(THEIRS, shows(8 + 1e-6)))
    assert not restorable(later)
    assert learn(later, Read(OURS, 9)).ask


@pytest.mark.parametrize(("at", "known"), [(2 - 1e-6, True), (2, False), (2 + 1e-6, False)])
def test_one_over_in_the_same_microsecond_as_its_own_may_have_come_last(
    at: float, known: bool
) -> None:
    """Told of only once a later session has read it again."""
    now = after(*CHANGED, Reconnected(4), AllArmed(4), Read(OURS, 5))
    assert restorable(now)
    assert learn(now, Written(THEIRS, shows(at))).ask
    now = learn(now, Written(FOUND, shows(at)))
    assert (now.ask, restorable(now)) == (not known, known)


@pytest.mark.parametrize(("at", "ends"), [(2 - 1e-6, False), (2, True), (2 + 1e-6, True)])
def test_another_value_learned_of_late_ends_the_first_change_while_a_second_is_under_way(
    at: float, ends: bool
) -> None:
    now = after(*TWO, Read(THEIRS, at), Answered("c", Word.REFUSED, shows(5)), Read(OURS, 6))
    assert now.closed is (Closed.THEIRS if ends else None)
    assert ends or restorable(now)


@pytest.mark.parametrize(("over", "since"), [(3, 13), (None, 22)])
def test_from_when_on_a_write_shows(over: float | None, since: float) -> None:
    """Told of at 7. Where nobody knows when it was over, the device may have it yet."""
    assert when_over(over, 7, 10).shows == since


@pytest.mark.parametrize("since", [20, 1_798_000_000])
def test_the_same_microsecond_is_the_same_however_it_is_summed(since: int) -> None:
    """By a clock that counts from a start, and from 1970: sums of the same differ in their last
    digit."""
    for n in range(0, 2_000_000, 997):
        at = since * 1_000_000 + n  # in microseconds
        read, over, told = at / 1e6, (at - 10_000_000) / 1e6, (at - 15_000_000) / 1e6
        shown = (when_over(over, told, 10), when_over(None, told, 10))
        assert {x.shows for x in shown} == {read}
        now = after(*CHANGING, Answered("a", Word.ACCEPTED, when_over(over, told, 10)))
        assert learn(now, Read(OURS, read)).read_since
        assert not learn(now, Read(OURS, (at - 1) / 1e6)).read_since
        started = learn(now, Started(read))
        assert not learn(started, Read(OURS, read)).read_since
        assert learn(started, Read(OURS, (at + 1) / 1e6)).read_since


def test_nor_is_one_there_yet_after_a_restoration_that_was_refused() -> None:
    now = after(
        *RESTORING, Written(THEIRS, shows(4)), Answered("b", Word.REFUSED, shows(5)), Read(OURS, 6)
    )
    assert now.ask


@pytest.mark.parametrize("at", [4, None])
@pytest.mark.parametrize("theirs", [OURS, THEIRS])
def test_someone_elses_write_wants_a_new_reading_and_ends_nothing(
    at: float | None, theirs: int
) -> None:
    """It may not have been kept; and Thermaestro's value there after it may be theirs by now."""
    now = after(*CHANGED, Written(theirs, shows(at, 4)))
    assert now.owed is not None
    assert now.owner is Owner.UNCLEAR
    assert now.waits_for is Waits.READING
    assert after(Read(THEIRS, 9), start=now).closed is Closed.THEIRS
    assert after(Read(OURS, 9), start=now).ask
    early = after(Read(OURS, 5), start=now)
    assert (early.ask, restorable(early)) == (at == 4, False)


def test_a_write_told_of_late_counts_by_when_it_was() -> None:
    """Told of once Thermaestro's own has been accepted and read."""
    now = after(*CHANGING, Answered("a", Word.ACCEPTED, shows(3)), Read(OURS, 4))
    assert learn(now, Written(FOUND, shows(2))) == now  # its own came after that
    assert learn(now, Written(THEIRS, shows(2))).ask  # so did it here: and theirs is lost
    same = learn(now, Written(OURS, shows(2)))
    assert same.ask
    assert not restorable(same)


def test_a_reading_from_before_a_start_restores_nothing() -> None:
    bare = Reserved("a", By.SETTING, OURS, "offset", unguarded=True)
    changed = after(
        Read(FOUND, 1), *sent(bare, Answered("a", Word.ACCEPTED, shows(2))), Read(OURS, 3)
    )
    assert restorable(changed)
    now = learn(changed, Started(5))
    assert now.waits_for is Waits.READING
    assert learn(now, Read(OURS, 6)).ask  # it had no entry: who has set it isn't known
    now = after(*CHANGED, Started(5), AllArmed(6))
    assert not restorable(now)
    assert not restorable(learn(now, Read(OURS, 6)))  # nor from before it was counted
    assert restorable(learn(now, Read(OURS, 7)))


def test_a_word_from_before_a_start_makes_no_older_reading_count() -> None:
    for word in (Answered("a", Word.ACCEPTED, shows(4)), RuledOut("a", shows(4))):
        now = after(*CHANGING, Started(6), word, Read(OURS, 5))
        assert now.waits_for is Waits.READING


def test_what_a_person_vouches_for_is_restored() -> None:
    now = after(*CHANGED, Started(5), Read(OURS, 6), Vouched(OURS, 6), Due(Reason.STOP))
    assert now.waits_for is Waits.ENTRY
    now = after(*armed(1, OURS), start=now)
    assert now.phase is Phase.DUE
    assert learn(now, Reserved("b", By.RESTORE, FOUND)).phase is Phase.SENDING


VOUCHED = (*CHANGED, Started(5), Read(OURS, 6), Vouched(OURS, 6), *armed(1, OURS))


def test_their_word_holds_for_what_is_read_after_it() -> None:
    now = after(*CHANGED, Started(5), Read(OURS, 6), Vouched(OURS, 6), Read(OURS, 7))
    assert (now.ask, now.owner) == (False, Owner.THERMAESTRO)
    assert refused(now, Arming(2, SECOND, FOUND))  # what became of the first isn't known by it
    assert after(Read(THEIRS, 8), start=now).closed is Closed.THEIRS
    assert after(Read(THEIRS, 5.5), Read(OURS, 8), start=now).owed is not None  # it was before that


@pytest.mark.parametrize(
    "events",
    [
        (*sent(Reserved("p", By.PERSON, PERSONS)), Answered("p", Word.ACCEPTED, shows(7))),
        (*sent(Reserved("p", By.PERSON, PERSONS)), RuledOut("p", shows(7))),
        (
            Due(Reason.STOP),
            *sent(Reserved("b", By.RESTORE, FOUND), Answered("b", Word.ACCEPTED, shows(7))),
        ),
        (Reported(1, Outcome.UNCLEAR, shows(7)),),
        (Reported(1, Outcome.RESTORED, shows(7)),),
        (Written(THEIRS, shows(7)),),
    ],
)
def test_but_not_past_another_write(events: tuple[Event, ...]) -> None:
    now = after(*VOUCHED, *events)
    assert after(Read(OURS, 8), start=now).ask


def test_nor_past_a_new_session() -> None:
    """The gateway may have restored it, and someone set it since."""
    for missed in (Reconnected(7), Started(7)):
        now = after(*VOUCHED, missed)
        assert refused(now, Armed(1))
        assert after(Read(OURS, 8), start=now).ask
        assert not after(AllArmed(8), Read(OURS, 9), start=now).ask  # it has it: it hasn't


def test_nor_past_what_the_gateway_says_of_another_entry() -> None:
    """It triggered this one as well: armed anew, it would restore what nobody vouched for."""
    now = after(
        *VOUCHED, *armed(2, SECOND), Reported(1, Outcome.UNCLEAR, shows(7)), Acknowledged(1)
    )
    assert refused(now, Armed(2))
    assert refused(now, Arming(2, SECOND, FOUND))


def test_what_a_person_vouches_for_is_activated() -> None:
    unknown = after(
        *BLOCK[:-1], Started(2), RuledOut("a", shows(3)), Read(OURS, 4), Due(Reason.MINIMUM)
    )
    assert (unknown.ask, unknown.protective) == (True, False)
    assert after(Vouched(OURS, 4), start=unknown).protective


def test_a_person_vouches_only_for_what_they_are_asked_about() -> None:
    assert refused(after(*CHANGED), Vouched(OURS, 3))
    asked = after(*CHANGED, Started(5), Read(OURS, 6))
    meanwhile = after(*CHANGED, *sent(Reserved("p", By.PERSON, PERSONS)), Confirmed(None, None))
    assert meanwhile.ask
    assert refused(meanwhile, Vouched(OURS, 3))
    assert not refused(asked, Vouched(OURS, 6))


# --- A person's word is of what they were shown -------------------------------------------

ASKED = (*TWO, Answered("c", Word.ACCEPTED, shows(5)), Read(OURS, 6))
"""Changed to 0, which was accepted and not kept: -2 is there, and either may be Thermaestro's."""


def test_what_is_vouched_for_is_that_value_and_no_other_of_thermaestros() -> None:
    now = after(*ASKED, Vouched(OURS, 6))
    assert now.owed is not None
    assert now.owed.ours == {OURS}
    assert restorable(now)
    for value in (SECOND, THEIRS):
        then = after(Read(value, 8), start=now)
        assert (then.closed, then.owner) == (Closed.THEIRS, Owner.OTHER)


def test_another_value_read_while_they_are_asked_makes_it_another_question() -> None:
    now = after(*ASKED, Read(SECOND, 7))
    assert now.ask
    for stale in (Vouched(OURS, 6), Confirmed(OURS, 6), Vouched(SECOND, 6), Confirmed(None, None)):
        assert refused(now, stale)
    assert after(Vouched(SECOND, 7), start=now).owner is Owner.THERMAESTRO
    # And so it is where the value they were shown is there again: it may be someone else's by now.
    back = after(Read(OURS, 8), start=now)
    assert refused(back, Vouched(OURS, 6))
    assert not refused(back, Vouched(OURS, 8))
    # The same if that other reading came late.
    late = after(*ASKED, Read(OURS, 8), Read(SECOND, 7))
    assert refused(late, Vouched(OURS, 6))
    assert not refused(late, Vouched(OURS, 8))
    # One of the same value makes no difference, nor one from before what they were shown.
    for same in (Read(OURS, 8), Read(SECOND, 5.5)):
        assert not refused(after(*ASKED, same), Vouched(OURS, 6))


def test_that_the_second_is_gone_doesnt_say_whose_the_first_is() -> None:
    """The second was accepted, and the gateway finds it gone. The first, read then, was there all
    the time, or someone has set it since."""
    second = (*TWO, Answered("c", Word.ACCEPTED, shows(5)), Reconnected(6))
    gone = (Reported(2, Outcome.SKIPPED, shows(7)), AllArmed(9), Read(OURS, 10))
    now = after(*second, *gone)
    assert (now.ask, now.owner) == (True, Owner.UNCLEAR)
    assert not restorable(after(Acknowledged(2), start=now))
    # Whichever comes first.
    assert after(*second, Read(OURS, 7.5), *gone).ask


def test_an_answer_is_of_that_value_as_read_then() -> None:
    asked = after(*ASKED)
    for other in (
        Vouched(SECOND, 6),
        Confirmed(SECOND, 6),
        Confirmed(None, 6),
        Vouched(OURS, 5 - 1e-6),
    ):
        assert refused(asked, other)
    # What came late, and was of the same value, or of before the latest that differed, is no news.
    assert not refused(after(*ASKED, Read(OURS, 8), Read(OURS, 7)), Vouched(OURS, 6))
    back = (Read(SECOND, 7), Read(OURS, 8), Read(OURS, 9), Read(SECOND, 7.5))
    assert not refused(after(*ASKED, *back), Vouched(OURS, 8))


def test_nor_does_an_answer_count_past_what_makes_the_reading_too_old() -> None:
    for missed in (Reconnected(7), Started(7), Written(OURS, shows(7))):
        now = after(*ASKED, missed)
        assert refused(now, Vouched(OURS, 6))
        assert refused(now, Confirmed(OURS, 6))
        assert refused(after(Read(OURS, 8), start=now), Vouched(OURS, 6))


def test_only_what_thermaestro_may_have_set_is_vouched_for() -> None:
    now = after(*CHANGED, *sent(Reserved("p", By.PERSON, PERSONS)), RuledOut("p", shows(5)))
    assert now.ask
    for value in (OURS, THEIRS):
        assert refused(now, Vouched(value, 6))  # which nobody has read
    assert not refused(after(Read(OURS, 6), start=now), Vouched(OURS, 6))


def test_what_is_said_to_be_well_is_that_value_and_no_other() -> None:
    """The word waits for the entries to be gone, and another value is read meanwhile."""
    said = after(*ASKED, Confirmed(OURS, 6))
    assert said.said
    gone = (Disarmed(1), Disarmed(2))
    assert after(Read(OURS, 8), *gone, start=said).closed is Closed.CONFIRMED
    now = after(Read(SECOND, 8), start=said)
    assert (now.said, now.ask, now.closed) == (False, True, None)
    assert refused(now, Disarmed(2))
    # Where nothing had been read, whatever is read first is news to them.
    unread = after(*TWO, Answered("c", Word.ACCEPTED, shows(5)), Confirmed(None, None))
    assert unread.said
    assert not after(Read(SECOND, 6), start=unread).said
    # The same with nothing owed: a person's request that came or not, and an entry left over.
    left = after(*PERSON[:1], *armed(1, OURS), *PERSON[1:], Reconnected(3), RuledOut("p", shows(4)))
    left = after(AllArmed(5), Read(THEIRS, 6), start=replace(left, owner=Owner.UNCLEAR))
    left = after(Confirmed(THEIRS, 6), start=replace(left, owner=Owner.UNCLEAR))
    assert left.said
    assert after(Read(THEIRS, 7), start=left).said
    assert not after(Read(FOUND, 7), start=left).said


LEARNED: dict[str, tuple[Event, bool]] = {
    "the same again": (Read(OURS, 9), True),
    "the same, sooner": (Read(OURS, 6.5), True),
    "another, before what they were shown": (Read(SECOND, 5.5), True),
    "a write before that": (Written(THEIRS, shows(5.5)), True),
    "another of its values since": (Read(SECOND, 7), False),
    "someone else's since": (Read(THEIRS, 8), False),
    "a write since": (Written(SECOND, shows(7)), False),
    "a write since, of the same": (Written(OURS, shows(7.5)), False),
    "a write, no telling when": (Written(THEIRS, shows(None, 8)), False),
    "a write that shows by that very time": (Written(THEIRS, shows(6)), True),
    "a write that shows right after it": (Written(THEIRS, shows(6 + 1e-6)), False),
}
"""What may be learned while a person's word waits for the entries to be gone, and whether what they
were shown, read at 6, is all that is known of the register since."""


def test_their_word_closes_only_what_they_were_shown_in_whatever_order_the_rest_is_learned() -> (
    None
):
    said, gone = after(*ASKED, Confirmed(OURS, 6)), (Disarmed(1), Disarmed(2))
    for size in range(4):
        for names in itertools.permutations(LEARNED, size):
            events = [LEARNED[name][0] for name in names]
            holds = all(LEARNED[name][1] for name in names)
            # The entries may be gone at any time, one before all that is learned, or after it.
            for first in range(size + 1):
                now = said
                for event in (*events[:first], gone[0], *events[first:], gone[1]):
                    with contextlib.suppress(Unlisted):
                        now = learn(now, event)
                assert (now.closed is Closed.CONFIRMED) == holds, (names, first)


def test_nor_does_it_hold_past_a_request_or_a_count_of_the_entries() -> None:
    """It would be refused after them, so it doesn't outlast them either."""
    said = after(*ASKED, Confirmed(OURS, 6))
    asks = Reserved("p", By.PERSON, PERSONS)
    for word in (Word.ACCEPTED, Word.REFUSED):
        assert not after(*sent(asks, Answered("p", word, shows(8))), start=said).said
    unsure = after(Reconnected(7), Read(OURS, 8), Confirmed(OURS, 8), start=said)
    assert unsure.said
    assert after(Disarmed(1), Disarmed(2), start=unsure).closed is Closed.CONFIRMED
    assert not after(AllArmed(9), start=unsure).said


def test_once_their_word_is_over_they_are_asked_again_if_anything_is_owed() -> None:
    said = after(*BLOCK, Read(OURS, 6), Confirmed(OURS, 6))
    assert said.said
    assert not said.ask
    assert after(Written(THEIRS, shows(7)), start=said).ask
    theirs = after(Read(THEIRS, 8), start=said)
    assert (theirs.owed, theirs.ask) == (None, False)


def test_nobody_can_have_been_shown_what_isnt_known_yet() -> None:
    asked = after(*ASKED)
    assert refused(asked, Confirmed(OURS, 6.5))
    assert refused(asked, Vouched(OURS, 6.5))
    assert not refused(after(Read(OURS, 6.5), start=asked), Confirmed(OURS, 6.5))


def test_a_word_where_nothing_was_known_ends_with_the_first_that_is() -> None:
    unread = after(*TWO, Answered("c", Word.ACCEPTED, shows(5)), Confirmed(None, None))
    gone = (Disarmed(1), Disarmed(2))
    assert after(*gone, start=unread).closed is Closed.CONFIRMED
    for event in (Read(OURS, 6), Written(THEIRS, shows(6)), Written(OURS, shows(None, 6))):
        assert not after(event, start=unread).said
    assert after(Read(OURS, 4), start=unread).said  # from before the last request was over


def test_a_word_on_one_value_arms_no_entry_for_another() -> None:
    now = after(*ASKED, Vouched(OURS, 6), Reconnected(7), Read(OURS, 8))
    now = after(Vouched(OURS, 8), start=now)
    assert refused(now, Armed(2))
    assert refused(now, Arming(2, SECOND, FOUND))
    assert after(*armed(1, OURS), start=now).any(There.ARMED)


def test_nor_does_it_last_past_a_change_of_thermaestros_own() -> None:
    again = Reserved("d", By.SETTING, SECOND, "offset")
    now = after(*ASKED, Vouched(OURS, 6), *sent(again), RuledOut("d", shows(9)), Read(SECOND, 10))
    assert now.owed is not None
    assert not now.owed.vouched
    assert now.owed.ours == {SECOND}


def test_an_entry_armed_again_for_a_release_answers_no_question() -> None:
    """After a new session the gateway hasn't said that it was there. It may have restored the
    block, and someone set the same one since."""
    now = after(*BLOCK, Reconnected(4), Read(OURS, 5))
    assert now.ask
    now = after(Due(Reason.MINIMUM), *armed(1, OURS), Read(OURS, 6), start=now)
    assert now.any(There.ARMED)
    assert now.ask
    assert not refused(now, Reserved("z", By.RELEASE, FOUND))  # that waits for no person
    assert not restorable(after(NotDue(Reason.MINIMUM), start=now))


def test_a_request_never_handed_over_changed_nothing() -> None:
    now = after(*CHANGING[:4], Answered("a", Word.NOT_SENT, shows(2)))
    assert (now.owed, now.closed) == (None, Closed.UNCHANGED)
    killed = after(*CHANGING[:4], Started(5))
    assert killed.delivery is not None
    assert killed.delivery.handed_over


MORE = (
    Armed(2),
    Disarming(2),
    Disarmed(2),
    Acknowledged(2),
    Acknowledged(2, armed=True),
    *(Reported(2, outcome, shows(7)) for outcome in Outcome),
    Due(Reason.MINIMUM),
    Reserved("n", By.SETTING, OURS, "block", block=True),
)


def test_whatever_comes_nothing_is_forgotten() -> None:
    """In any order: an obligation ends only with how it ended, a delivery only by a word on it, an
    entry only by a word on that one, and what is refused changes nothing."""
    ends = (Answered, RuledOut, Reported)
    for seed in range(3000):
        rng, now, at = random.Random(seed), Record(), 0.0
        for _ in range(40):
            at += 1
            event: Any = rng.choice([*EVENTS.values(), *MORE])
            if isinstance(event, Reserved):
                event = replace(event, id=rng.choice("abcp"))
            elif isinstance(event, Answered | RuledOut | Read | Written | Reported):
                was: float | None = at - rng.choice((0, 0, 0, 1.5, 3.5))
                if isinstance(event, Reported | Written):
                    was = rng.choice((None, was))
                timed = {"at": was} if isinstance(event, Read) else {"over": shows(was, at)}
                event = replace(event, **timed)
            if isinstance(event, Started | AllArmed | Reconnected):
                event = replace(event, at=at)
            try:
                then = learn(now, event)
            except Unlisted:
                continue
            if then.owed is not None and then.read_since:  # judged, whatever came first
                assert then.value in then.owed.ours, (seed, event)
                assert then.ask or then.owner is Owner.THERMAESTRO, (seed, event)
            if now.owed is not None and then.owed is None:
                assert then.closed is not None, (seed, event)
            if now.delivery is not None and then.delivery is None:
                assert isinstance(event, ends), (seed, event)
            gone = {held.id for held in now.entries} - {held.id for held in then.entries}
            said_gone = isinstance(event, Disarmed | Acknowledged)
            said_gone = said_gone and event != Acknowledged(event.id, armed=True)
            allowed = {event.id} if said_gone else set[int]()
            assert gone <= allowed, (seed, event)
            now = then


# --- From when on it shows ----------------------------------------------------------------

LAG = 10.0
"""How long the device may take to apply what it has accepted."""
OVER = when_over(2, 2, LAG)


@pytest.mark.parametrize("theirs", [THEIRS, FOUND, OURS, None])
@pytest.mark.parametrize("read_at", [5, 12 - 1e-6, 12, 13.5, 20 - 1e-6, 20, 29])
def test_a_write_at_no_known_time_never_leaves_what_is_there_thermaestros(
    theirs: int | None, read_at: float
) -> None:
    """Told of at 5, so it may be over at 10, and show at 20. Whatever is learned first."""
    untimed = Written(theirs, when_over(None, 5, LAG))
    told: tuple[Event, ...] = (Answered("a", Word.ACCEPTED, OVER), untimed, Read(OURS, read_at))
    for events in permutations(told):
        now = after(*CHANGING, *events)
        assert not restorable(now), events
        assert now.ask == (read_at >= 20), events
        assert now.owner is Owner.UNCLEAR, events


def test_nor_where_others_writes_are_told_of_with_their_time_as_well() -> None:
    untimed = Written(THEIRS, when_over(None, 5, LAG))
    timed = Written(SECOND, when_over(1, 5, LAG))  # before its own
    told: tuple[Event, ...] = (
        *(Answered("a", Word.ACCEPTED, OVER), untimed, timed),
        *(Read(OURS, 13.5), Read(OURS, 29)),
    )
    for events in permutations(told):
        now = after(*CHANGING, *events)
        assert (now.ask, restorable(now)) == (True, False), events


@pytest.mark.parametrize("at", [None, 2, 2.0, float("nan")])
@pytest.mark.parametrize(
    "make",
    [
        lambda at: Answered("a", Word.ACCEPTED, at),
        lambda at: RuledOut("a", at),
        lambda at: Reported(1, Outcome.RESTORED, at),
        lambda at: Written(THEIRS, at),
    ],
)
def test_no_other_time_is_taken_for_when_a_write_shows(
    make: Callable[[Any], Event], at: Any
) -> None:
    """No bare number, which doesn't say how early it may have been; nor none."""
    with pytest.raises(TypeError, match="what `Over` says"):
        make(at)


@pytest.mark.parametrize(
    ("over", "told", "applies_in"),
    [(float("nan"), 1, 10), (None, float("inf"), 10), (1, 1, float("nan")), (1, 1, -1)],
)
def test_nor_is_one_made_of_what_is_no_time(
    over: float | None, told: float, applies_in: float
) -> None:
    with pytest.raises(ValueError, match=r"when was it over|before it can have"):
        when_over(over, told, applies_in)


@pytest.mark.parametrize("off", [-1e-6, 0, 1e-6])
@pytest.mark.parametrize("epoch", [0, 1_798_000_000])
def test_another_value_ends_a_change_from_the_very_microsecond_it_shows(
    off: float, epoch: int
) -> None:
    """And its own found there again is someone else's then."""
    shown = when_over(epoch + 2.3, epoch + 2.3, LAG)
    block = BLOCK[:-1]
    for other, again in ((THEIRS, 1), (FOUND, 1)):
        told: tuple[Event, ...] = (
            Answered("a", Word.ACCEPTED, shown),
            Read(other, epoch + 12.3 + off),
            Read(OURS, epoch + 12.3 + again),
        )
        for events in permutations(told):
            now = after(*block, *events)
            ended = after(Due(Reason.MINIMUM), start=now) if now.owed is not None else None
            released = ended is not None and not refused(ended, Reserved("z", By.RELEASE, FOUND))
            assert released == (off < 0), (other, events)


@pytest.mark.parametrize("missed", [Started, Reconnected, AllArmed])
def test_what_was_read_at_the_moment_of_a_start_was_read_before_it(missed: Any) -> None:
    now = after(*CHANGED, Reconnected(4), missed(7))
    assert not after(Read(OURS, 7), start=now).read_since
    assert after(Read(OURS, 7 + 1e-6), start=now).read_since


# --- What each question goes by ---------------------------------------------------------------

UNHEARD = (*BLOCK[:-1], RuledOut("a", shows(2)))
"""The block may have been activated. Nobody heard."""
NEEDED = Due(Reason.MINIMUM)


@pytest.mark.parametrize(("over", "known"), [(6, False), (14.9, False), (15, True), (16, True)])
def test_a_reading_shows_an_activation_only_from_before_anyone_elses_write_began(
    over: float, known: bool
) -> None:
    """Read at 5. A write that was over within 10 seconds of that may have been under way."""
    told: tuple[Event, ...] = (Read(OURS, 5), Written(THEIRS, shows(over)), Read(OURS, 20))
    for events in permutations(told):
        assert after(*UNHEARD, *events, NEEDED).protective == known, events


def test_the_first_of_several_writes_decides_that() -> None:
    told: tuple[Event, ...] = tuple(Written(THEIRS, shows(at)) for at in (12, 30, 40))
    for events in permutations((*told, Read(OURS, 5))):
        assert not after(*UNHEARD, *events, NEEDED).protective, events


def test_and_the_first_time_that_something_was_missed() -> None:
    missed = after(*UNHEARD, Reconnected(4), Read(OURS, 5), Reconnected(7), Read(OURS, 8), NEEDED)
    assert not missed.protective
    assert after(*UNHEARD, Read(OURS, 3), Reconnected(4), NEEDED).protective


def test_what_shows_only_after_what_a_person_was_shown_may_be_someone_elses() -> None:
    """It was over before that reading, and needn't have shown in it."""
    asked = after(*BLOCK[:-1], RuledOut("a", shows(2)), Written(THEIRS, shows(3)), Read(OURS, 20))
    now = after(Vouched(OURS, 20), Written(THEIRS, when_over(15, 15, LAG)), start=asked)
    assert after(Read(OURS, 25), start=now).ask


def test_their_word_on_whose_it_is_answers_what_was_missed_before_it() -> None:
    now = after(*UNHEARD, Reconnected(4), Read(OURS, 5))
    assert now.ask
    now = after(Vouched(OURS, 5), *armed(1, OURS), *armed(2, SECOND), start=now)
    again = Reserved("c", By.SETTING, SECOND, "block", block=True)
    now = after(*sent(again, Answered("c", Word.ACCEPTED, shows(7))), Read(SECOND, 8), start=now)
    assert (now.ask, now.owner) == (False, Owner.THERMAESTRO)


def test_a_write_that_only_one_of_two_changes_followed_holds_no_release_back() -> None:
    """It had shown by the time the second change was decided on."""
    again = Reserved("c", By.SETTING, SECOND, "block", block=True)
    second = (*armed(2, SECOND), *sent(again, Answered("c", Word.ACCEPTED, shows(10))))
    now = after(*BLOCK, Read(OURS, 8), *second, Written(THEIRS, shows(5)), NEEDED)
    assert not now.read_since
    assert not refused(now, Reserved("z", By.RELEASE, FOUND))


def test_a_report_says_by_when_its_own_was_over_and_not_since_when() -> None:
    """Something else was read there before the gateway looked: it may have ended by then."""
    way = (Read(FOUND, 1), *armed(1, OURS), *armed(2, SECOND), *BLOCK[3:-1])
    skipped = Reported(2, Outcome.SKIPPED, shows(30))
    for events in permutations((Read(THEIRS, 15), Read(OURS, 45))):
        assert not after(*way, *events, skipped, NEEDED).protective
    assert after(*way, skipped, Read(OURS, 45), NEEDED).protective


@pytest.mark.parametrize("first", [3, float("nan"), float("inf")])
def test_nothing_was_over_before_it_can_have_been(first: float) -> None:
    with pytest.raises(ValueError, match="before it can have been"):
        Over(first, 2, LAG)
    assert Over(2, 2, LAG).may_show == Over(float("-inf"), 2, LAG).shows == 12


# --- What another program wrote right before Thermaestro's own ------------------------------------


@pytest.mark.parametrize("block", [False, True])
@pytest.mark.parametrize("theirs", [THEIRS, None])
@pytest.mark.parametrize("timed", [False, True])
def test_what_someone_wrote_before_its_own_change_is_a_persons_to_decide(
    block: bool, theirs: int | None, timed: bool
) -> None:
    """Thermaestro came last, for certain. What it read before is no longer what to restore, and
    nobody has read what is. Released for the household's sake, a block waits for none of that."""
    change = Reserved("a", By.SETTING, OURS, "x", block=block)
    begun = (Read(FOUND, 1), *armed(1, OURS), *sent(change))
    gone = (Disarming(1), Disarmed(1))
    told: tuple[Event, ...] = (
        Written(theirs, shows(2 if timed else None, 2)),
        Answered("a", Word.ACCEPTED, shows(9)),
        Read(OURS, 12),
    )
    for events in permutations(told):
        now = after(*begun, *events)
        assert (now.ask, now.owner) == (True, Owner.UNCLEAR), events
        for reason in Reason:
            assert refused(after(Due(reason), start=now), Reserved("z", By.RESTORE, FOUND))
            needed = after(Due(reason), start=now)
            released = not refused(needed, Reserved("z", By.RELEASE, FOUND))
            # Of a write that says no value, nobody knows that it didn't set the block itself.
            assert released == (block and reason in r.PROTECTIVE), (events, reason)
        for later in (Read(OURS, 13), Reconnected(13)):
            assert after(later, start=now).ask
        later_on = after(Reconnected(13), AllArmed(14), Read(OURS, 15), start=now)
        assert later_on.ask
        assert refused(now, Reserved("c", By.SETTING, SECOND, "x", block=block))
        assert restorable(after(Vouched(OURS, 12), start=now))  # they say so, of that value
        assert after(Confirmed(OURS, 12), *gone, start=now).closed is Closed.CONFIRMED


@pytest.mark.parametrize(("over", "asks"), [(1 - 1e-6, False), (1, False), (1 + 1e-6, True)])
def test_but_not_where_what_is_to_be_restored_was_read_after_it(over: float, asks: bool) -> None:
    """That reading shows it: whatever they wrote, this was there then."""
    told: tuple[Event, ...] = (
        Written(THEIRS, shows(over)),
        Answered("a", Word.ACCEPTED, shows(3)),
        Read(OURS, 4),
    )
    for events in permutations(told):
        now = after(*CHANGING, *events)
        assert (now.ask, restorable(now)) == (asks, not asks), events


def test_nor_where_it_is_read_to_be_restored_already() -> None:
    now = after(*CHANGED, Written(THEIRS, shows(1.5)))
    assert now.ask
    assert after(Read(FOUND, 5), start=now).closed is Closed.VERIFIED
    assert after(Read(THEIRS, 5), start=now).closed is Closed.THEIRS


def test_one_of_several_that_wrote_something_else_is_enough() -> None:
    told = (Written(THEIRS, shows(1.5)), Written(FOUND, shows(1.7)))
    for events in permutations(told):
        assert after(*CHANGED, *events).ask, events


def test_a_persons_word_on_what_to_restore_is_asked_for_once() -> None:
    """Nor is it asked for again once that write is told of anew, which they knew of."""
    again = (Reconnected(6), AllArmed(7), Read(OURS, 8))
    theirs = Written(THEIRS, shows(1.5))
    now = after(*CHANGED, theirs, Vouched(OURS, 3))
    assert restorable(after(*again, start=now))
    assert restorable(after(theirs, *again, start=now))
    assert after(Written(THEIRS, shows(5)), *again, start=now).ask
