"""The write path's checker, on what it takes as known and what it must not let pass: it may know
nothing Thermaestro wasn't told, must use all that it was, and holds what is said to be done to it.
"""

import inspect
import itertools
import json
import math
import random
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from writepath import run, search, world
from writepath.model import (
    OTHER,
    PERSON,
    UNTIMED,
    Knowledge,
    Landed,
    Reality,
    Sent,
    why_unseen,
)
from writepath.run import Case, judge
from writepath.search import Came
from writepath.world import BLOCK, BLOCKED, HELD, OFFSET, R_OFFSET, R_START, TOP, Wire, World

from thermaestro.cap.messages import Act, FailsafeTriggered, Fate, ForeignWrite, Read, Write
from thermaestro.cap.model import Envelope
from thermaestro.core.executor import Executor, Result

T0 = 1_767_571_200.0
ACTIVE, SET = ("mode", OFFSET, "control"), ("act", OFFSET, "set", 5)
BLOCKS, ACTIVATE = ("mode", BLOCK, "control"), ("act", BLOCK, "activate", None)
OFF, CUT, OK = ("mode", OFFSET, "off"), ("fate", "cut", 0.05), ("fate", "ok", 0.05)


def case(*steps: tuple[Any, ...], gap: float = 0.5, **kw: Any) -> Case:
    """Then a while with nothing: at the end of a run everything is made to work again."""
    steps = (*steps, ("rest", 45.0))
    return Case(tuple((n, gap, *step) for n, step in enumerate(steps)), **kw)


def broken(outcome: run.Outcome) -> set[str]:
    return {invariant for invariant, _ in outcome.broken}


def at(t: float) -> datetime:
    return datetime.fromtimestamp(T0 + t, UTC)


def reading(point: str, value: Any, t: float | None) -> Envelope:
    return Envelope(
        point=point,
        value=value,
        t_observed=None if t is None else at(t),
        t_received=at(t or 0.0),
        quality="good",
        source="measured",
    )


def sets(wire: Wire, value: int, t: float, *, baseline: int = -4) -> Sent:
    act = Act(id=1, setting="hp1/offset", op="set", params={"value": value}, baseline=baseline)
    return wire.request(act, (R_OFFSET,), T0 + t)


# --- It knows no more than Thermaestro was told -------------------------------------------


@pytest.mark.parametrize("unseen", [5, 0, None])
def test_what_nobody_told_changes_nothing_known(unseen: int | None) -> None:
    """Someone else set it to the very value asked for next, to another, or not at all."""
    known = []
    for value in (unseen, None):
        there = World()
        there.wire.values((reading("hp1/x.fake.offset", -4, 0.0),), T0)
        if value is not None:
            there.reality.log.append(Landed(T0 + 1.0, R_OFFSET, value, OTHER))
        op = sets(there.wire, 5, 2.0)
        assert op.changes
        assert there.knowledge.unsettled(R_OFFSET) == [op]
        known.append(there.knowledge)
    assert known[0] == known[1]


def test_the_wire_is_given_messages_and_nothing_of_the_device() -> None:
    for method in (Wire.request, Wire.fate, Wire.values, Wire.foreign, Wire.failsafe):
        names = set(inspect.signature(method).parameters)
        assert names <= {
            "self",
            "message",
            "op",
            "registers",
            "register",
            "now",
            "envelopes",
            "asked",
        }
    assert "reality" not in inspect.getsource(Wire).lower()
    # And there is no other way in: a person's choice, made at Thermaestro itself, apart.
    for source in (
        inspect.getsource(run),
        inspect.getsource(World),
        inspect.getsource(world.Connected),
    ):
        for way in ("read(", "told_change(", "told_put_back(", "said(", "request("):
            assert f"knowledge.{way}" not in source


def test_whatever_crossed_says_all_that_is_known(monkeypatch: pytest.MonkeyPatch) -> None:
    """What was sent and told, fed to another model, gives the same: with no device behind it."""
    heard: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
    lives = []
    begins = run.Life.__post_init__

    def listening(life: run.Life) -> None:
        begins(life)
        lives.append(life)
        heard.clear()
        for name in ("request", "fate", "values", "foreign", "failsafe"):
            monkeypatch.setattr(life.world.wire, name, _hears(name, getattr(life.world.wire, name)))
        monkeypatch.setattr(
            life.world.knowledge, "told_choice", _hears("choice", life.world.knowledge.told_choice)
        )
        monkeypatch.setattr(
            life.world.knowledge, "killed", _hears("killed", life.world.knowledge.killed)
        )

    def _hears(name: str, does: Callable[..., Any]) -> Callable[..., Any]:
        def hear(*args: Any, **kwargs: Any) -> Any:
            heard.append((name, args, kwargs))
            return does(*args, **kwargs)

        return hear

    monkeypatch.setattr(run.Life, "__post_init__", listening)
    for tried in (*search.cases("random:0:12"), *search.cases("planned:0:4")):
        judge(tried)
        life = lives[-1]
        again = Wire(Knowledge(life.world.knowledge.blind))
        for name, args, kwargs in heard:
            if name == "fate":  # of the same request, as this one has it
                args = (next(o for o in again.knowledge.sent if o.id == args[0].id), args[1])
            to = again.knowledge if name in ("choice", "killed") else again
            getattr(to, "told_choice" if name == "choice" else name)(*args, **kwargs)
        assert again.knowledge == life.world.knowledge


def test_a_blocks_own_point_says_no_more_than_whether_it_is_in_place() -> None:
    known = Knowledge()
    wire = Wire(known)
    wire.values((reading(HELD, False, 1.0),), T0 + 1.0)
    assert known.possible(R_START, T0 + 2.0) is None
    assert known.rules_out(R_START, BLOCKED, T0 + 2.0)
    assert not known.rules_out(R_START, 41, T0 + 2.0)
    wire.values((reading(HELD, True, 3.0),), T0 + 3.0)
    assert known.possible(R_START, T0 + 4.0) == {BLOCKED}


def test_the_gateway_restores_what_it_was_sent_right_or_not() -> None:
    """It isn't told what should be there."""
    there = World()
    there.armed["hp1/offset"] = -4
    there.reality.log.append(Landed(T0, R_OFFSET, 0, OTHER))
    there.reality.log.append(Landed(T0 + 1, R_OFFSET, 5, "hp1/offset"))
    assert there.puts_back(OFFSET)
    assert there.reality.value(R_OFFSET) == -4
    assert not there.puts_back(OFFSET)  # nothing of the setting's is left to restore


# --- A reading with no time ---------------------------------------------------------------


def test_a_reading_with_no_time_is_from_after_what_was_asked_for_and_no_later() -> None:
    known = Knowledge()
    wire = Wire(known)
    untimed = (reading("hp1/x.fake.offset", -4, None),)
    point = ("hp1/x.fake.offset",)
    wire.values(untimed, T0 + 50.0)  # pushed
    wire.values(untimed, T0 + 50.0, Read(id=1, points=point))  # asked for, whenever taken
    assert known.readings == {}
    wire.values(untimed, T0 + 50.0, Read(id=1, points=point, after=at(20.0)))
    assert [r.observed for r in known.readings[R_OFFSET]] == [T0 + 20.0]


def test_a_reading_with_no_time_settles_only_what_was_over_when_it_was_asked_for() -> None:
    for asked, settled in ((30.0, False), (61.0, True)):
        known = Knowledge()
        wire = Wire(known)
        op = sets(wire, 5, 0.0)
        read = Read(id=2, points=("hp1/x.fake.offset",), after=at(asked))
        wire.values((reading("hp1/x.fake.offset", 5, None),), T0 + 100.0, read)
        assert known.settled(op, R_OFFSET) is settled


# --- It uses all that Thermaestro was told ------------------------------------------------


def test_someone_elses_change_told_of_is_what_it_holds() -> None:
    known = Knowledge()
    wire = Wire(known)
    wire.values((reading("hp1/x.fake.offset", -4, 0.0),), T0)
    wire.foreign(ForeignWrite(t=at(1.0), unit="hp1", datapoint=R_OFFSET, value=0), T0 + 1.0)
    assert known.possible(R_OFFSET, T0 + 2.0) == {0}
    wire.values((reading("hp1/x.fake.offset", 3, 5.0),), T0 + 5.0)
    assert known.possible(R_OFFSET, T0 + 6.0) == {3}


def test_a_change_told_of_while_a_request_is_out_leaves_both_possible() -> None:
    for accepted in (False, True):
        known = Knowledge()
        wire = Wire(known)
        op = sets(wire, 5, 0.0)
        wire.foreign(ForeignWrite(t=at(1.0), unit="hp1", datapoint=R_OFFSET, value=0), T0 + 1.0)
        if accepted:  # which of the two came last, nothing says
            wire.fate(op, Fate(id=1, stage="device_accepted", t=at(2.0)))
        assert known.possible(R_OFFSET, T0 + 3.0) == {0, 5}


def test_what_the_gateway_said_it_restored_is_what_it_holds() -> None:
    known = Knowledge()
    wire = Wire(known)
    wire.fate(sets(wire, 5, 0.0), Fate(id=1, stage="device_accepted", t=at(0.1)))
    assert known.possible(R_OFFSET, T0 + 1.0) == {5}
    wire.failsafe(restored(2.0, 2.0), R_OFFSET, T0 + 2.0)
    assert known.possible(R_OFFSET, T0 + 3.0) == {-4}
    assert not known.changes  # nobody else's


def restored(told: float, triggered: float | None, **said: Any) -> FailsafeTriggered:
    when = None if triggered is None else at(triggered)
    outcome = said.pop("outcome", "restored")
    return FailsafeTriggered(
        t=at(told), setting="hp1/offset", outcome=outcome, triggered=when, **said
    )


@pytest.mark.parametrize("put", [[-4, 0], [-4], -4, None])
def test_a_report_come_late_says_what_was_so_when_it_triggered(put: Any) -> None:
    """The review's: restored at 2 s, 0 read at 5 s, and the report only at 8 s."""
    known = Knowledge()
    wire = Wire(known)
    wire.fate(sets(wire, 5, 0.0), Fate(id=1, stage="device_accepted", t=at(0.1)))
    wire.values((reading("hp1/x.fake.offset", 0, 5.0),), T0 + 5.0)
    assert known.possible(R_OFFSET, T0 + 6.0) == {0}
    wire.failsafe(restored(8.0, 2.0, put=put), R_OFFSET, T0 + 8.0)
    assert known.possible(R_OFFSET, T0 + 9.0) == {0}


def test_every_value_the_gateway_may_have_written_is_possible() -> None:
    for triggered, possible in ((2.0, {-4, 0}), (None, {-4, 0, 5})):  # when isn't always known
        known = Knowledge()
        wire = Wire(known)
        wire.fate(sets(wire, 5, 0.0), Fate(id=1, stage="device_accepted", t=at(0.1)))
        wire.failsafe(restored(8.0, triggered, put=[-4, 0]), R_OFFSET, T0 + 8.0)
        assert known.possible(R_OFFSET, T0 + 9.0) == possible
        wire.values((reading("hp1/x.fake.offset", 0, 10.0),), T0 + 10.0)
        assert known.possible(R_OFFSET, T0 + 11.0) == {0}


def test_someone_elses_value_the_gateway_found_is_from_when_it_looked() -> None:
    known = Knowledge()
    wire = Wire(known)
    wire.values((reading("hp1/x.fake.offset", 3, 5.0),), T0 + 5.0)
    found = restored(8.0, 2.0, outcome="skipped", found=1)
    wire.failsafe(found, R_OFFSET, T0 + 8.0)
    assert known.possible(R_OFFSET, T0 + 9.0) == {3}


def test_someone_elses_value_the_gateway_found_at_no_said_time_may_be_replaced_since() -> None:
    """The review's: 3 read at 5, and told at 8 that 1 was found, not when."""
    known = Knowledge()
    wire = Wire(known)
    wire.values((reading("hp1/x.fake.offset", 3, 5.0),), T0 + 5.0)
    wire.failsafe(restored(8.0, None, outcome="skipped", found=1), R_OFFSET, T0 + 8.0)
    assert known.possible(R_OFFSET, T0 + 9.0) == {1, 3}
    for changed, asked in enumerate((1, 3, 5), start=1):  # each may change what is there
        assert sets(wire, asked, 8.5 + changed / 10).changes
    first = Landed(T0 + 4.0, R_OFFSET, 1, OTHER)
    assert not known.established(first)
    assert why_unseen(first, T0 + 9.0, known, could_be_read=False) == UNTIMED


def test_a_reading_since_settles_what_the_gateway_found_at_no_said_time() -> None:
    known = Knowledge()
    wire = Wire(known)
    wire.failsafe(restored(8.0, None, outcome="skipped", found=1), R_OFFSET, T0 + 8.0)
    wire.values((reading("hp1/x.fake.offset", 3, 9.0),), T0 + 9.0)
    assert known.possible(R_OFFSET, T0 + 10.0) == {3}
    assert not sets(wire, 3, 10.0).changes


COLD, WARMER = 39, 55


@pytest.mark.parametrize(
    ("read", "since"),
    [
        (((COLD, 5.0, 5.0), (WARMER, 2.0, 8.0)), 5.0),  # the review's: the warm one is older
        (((COLD, 5.0, 5.0), (WARMER, 6.0, 8.0)), None),
        (((COLD, 5.0, 5.0), (WARMER, 5.0, 8.0)), 5.0),
        (((WARMER, 6.0, 6.0), (COLD, 5.0, 8.0)), None),
        (((WARMER, 6.0, 6.0), (COLD, 7.0, 8.0)), 8.0),
        (((COLD, 1.0, 1.0), (WARMER, 2.0, 2.0), (COLD, 3.0, 4.0)), 4.0),
        (((COLD, 5.0, 5.0), (None, 6.0, 6.0)), 5.0),
        (((WARMER, 6.0, 6.0),), None),
    ],
)
def test_protection_ends_only_by_what_was_read_later(
    read: tuple[tuple[int | None, float, float], ...], since: float | None
) -> None:
    """In whatever order it is told."""
    for order in itertools.permutations(read):
        known = Knowledge()
        for value, observed, told in order:
            known.read(TOP, value, T0 + observed, T0 + told)
        assert known.below_since(TOP, 40.0) == (math.inf if since is None else T0 + since)


def test_an_old_warm_reading_after_a_restart_ends_no_protection() -> None:
    """The judge says so. The write path doesn't keep to it yet: it has forgotten the cold one, and
    blocks anew."""
    steps = (("price", "high"), ("top", 39.0), ("rest", 30.0), ("read", "old"), ("top", 50.0))
    for restarted, anew in ((("kill",), True), (("rest", 0.0), False)):
        ways = judge(case(BLOCKS, *steps, restarted, ("rest", 60.0), planner=True, seed=1)).broken
        assert (ANEW in ways) is anew


def test_a_reading_of_no_exact_time_ends_no_protection_it_may_be_older_than() -> None:
    """Taken at some time from 4 on, and told at 8."""
    known = Knowledge()
    known.read(TOP, WARMER, T0 + 4.0, T0 + 8.0, since=True)
    known.read(TOP, COLD, T0 + 5.0, T0 + 5.0)
    assert known.below_since(TOP, 40.0) == T0 + 5.0
    known = Knowledge()
    known.read(TOP, COLD, T0 + 4.0, T0 + 8.0, since=True)
    known.read(TOP, WARMER, T0 + 6.0, T0 + 6.0)
    assert known.below_since(TOP, 40.0) == T0 + 8.0


def test_what_was_asked_for_and_is_known_to_be_otherwise_isnt_unchanged() -> None:
    """The review's: -4 read, someone else's 0 told, -4 asked for and left out as unnecessary."""
    told, back = ("other", R_OFFSET, 0, "told"), ("act", OFFSET, "set", -4)
    outcome = judge(case(ACTIVE, ("rest", 6.0), told, back, gap=0.1))
    assert ("I10", "set left out as unnecessary, on what doesn't show it") in outcome.broken


def test_a_change_is_judged_by_the_last_value_known_to_be_theirs() -> None:
    known = Knowledge()
    wire = Wire(known)
    wire.values((reading("hp1/x.fake.offset", -4, 0.0),), T0)
    write = wire.request(Write(id=1, point="hp1/x.fake.offset", value=0), (R_OFFSET,), T0 + 1.0)
    wire.fate(write, Fate(id=1, stage="device_accepted", t=at(1.1)))
    assert write.by == PERSON
    assert sets(wire, -4, 2.0, baseline=0).changes  # -4 isn't theirs any more
    assert not sets(wire, 0, 3.0, baseline=0).changes


# --- What is said to be done --------------------------------------------------------------


def _says(
    monkeypatch: pytest.MonkeyPatch, method: str, was: str, now: str, op: str | None = None
) -> None:
    real = getattr(Executor, method)

    async def lies(self: Executor, *args: Any, **kwargs: Any) -> Result:
        done: Result = await real(self, *args, **kwargs)
        lying = done.outcome == was and (op is None or args[1] == op)
        return replace(done, outcome=now) if lying else done  # type: ignore[arg-type]

    monkeypatch.setattr(Executor, method, lies)


REFUSED = ("fate", "refused", 0.05)
UNSHOWN = "and nothing told to Thermaestro shows it"


@pytest.mark.parametrize("method", ["write", "_send"])
@pytest.mark.parametrize("now", ["verified", "not_retained", "awaiting_effect", "unverifiable"])
def test_a_refused_request_isnt_done(
    monkeypatch: pytest.MonkeyPatch, method: str, now: str
) -> None:
    """The review's first, and the same of a controlled setting."""
    asked = [("write", R_OFFSET, 1)] if method == "write" else [ACTIVE, SET]
    tried = case(REFUSED, *asked)
    assert judge(tried).broken == []
    _says(monkeypatch, method, "device_refused", now)
    assert ("I15", f"said to be {now}, {UNSHOWN}") in judge(tried).broken


def test_a_request_nobody_could_check_isnt_said_to_be_more() -> None:
    """Its connection ended before it could be read back: that claims nothing."""
    cut = case(ACTIVE, ("fate", "unknown", 25.0), SET, ("cut",), seed=44)
    assert "I15" not in broken(judge(cut))


def test_what_was_never_sent_isnt_done(monkeypatch: pytest.MonkeyPatch) -> None:
    _says(monkeypatch, "_act", "unchanged", "verified")
    assert ("I15", f"said to be verified, {UNSHOWN}") in judge(case(ACTIVE, SET, SET)).broken


def test_accepted_isnt_verified(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a reading taken since. A block's activation says only that it was accepted."""
    tried = case(BLOCKS, ACTIVATE)
    assert judge(tried).broken == []
    _says(monkeypatch, "_send", "timeout", "verified")
    unread = case(ACTIVE, ("read", "old"), SET, gap=1.0)
    assert ("I15", f"said to be verified, {UNSHOWN}") in judge(unread).broken


def test_a_restorations_own_result_is_judged_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nobody is given it: the audit log is."""
    tried = case(ACTIVE, SET, ("rest", 1.0), REFUSED, OFF)
    assert "I15" not in broken(judge(tried))
    _says(monkeypatch, "_send", "device_refused", "verified")
    assert ("I15", f"said to be verified, {UNSHOWN}") in judge(tried).broken


def test_a_restoration_as_a_whole_isnt_said_to_be_done_when_it_isnt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    undone = case(ACTIVE, SET, ("rest", 1.0), REFUSED, OFF)
    assert "I15" not in broken(judge(undone))
    real = Executor.all_restored
    monkeypatch.setattr(Executor, "all_restored", lambda *args: not real(*args))
    ok = ("I15", "a restoration said to be done, and it isn't, or isn't known to be")
    assert ok in judge(undone).broken


def _logs(monkeypatch: pytest.MonkeyPatch, op: str, was: str, now: str) -> None:
    """In the audit log and what is stored, and nowhere else."""
    real: Any = Executor._record

    async def lies(self: Executor, ref: str, did: str, *args: Any, **kwargs: Any) -> Result:
        *before, result = args[:5]
        said = replace(result, outcome=now) if (did, result.outcome) == (op, was) else result
        await real(self, ref, did, *before, said, *args[5:], **kwargs)
        true: Result = result
        return true

    monkeypatch.setattr(Executor, "_record", lies)


@pytest.mark.parametrize("now", ["refused", "device_refused", "dropped", "unchanged", "shadowed"])
def test_what_was_done_isnt_logged_as_not_done(monkeypatch: pytest.MonkeyPatch, now: str) -> None:
    tried = case(ACTIVE, SET)
    assert judge(tried).broken == []
    _logs(monkeypatch, "set", "verified", now)
    said = ("I15", f"said to be {now}, and it may have been done")
    assert said in judge(tried).broken


@pytest.mark.parametrize("told", ["log", "asked"])
def test_a_release_that_was_done_isnt_said_to_be_refused(
    monkeypatch: pytest.MonkeyPatch, told: str
) -> None:
    tried = case(BLOCKS, ACTIVATE, ("rest", 5.0), ("act", BLOCK, "release", None))
    assert judge(tried).broken == []
    if told == "log":
        _logs(monkeypatch, "release", "verified", "device_refused")
    else:
        _says(monkeypatch, "act", "verified", "device_refused", op="release")
    said = ("I15", "said to be device_refused, and it may have been done")
    assert said in judge(tried).broken


@pytest.mark.parametrize("told", ["log", "asked"])
def test_an_older_requests_evidence_doesnt_speak_for_one_in_shadow(
    monkeypatch: pytest.MonkeyPatch, told: str
) -> None:
    """The same change, done and read back in Active before: in Shadow nothing was sent."""
    shadow = ("mode", OFFSET, "shadow")
    tried = case(ACTIVE, SET, ("rest", 10.0), shadow, ("rest", 10.0), SET)
    assert "I15" not in broken(judge(tried))
    if told == "log":
        _logs(monkeypatch, "set", "shadowed", "verified")
    else:
        _says(monkeypatch, "act", "shadowed", "verified")
    assert ("I15", f"said to be verified, {UNSHOWN}") in judge(tried).broken


def test_every_way_into_the_write_path_is_a_call_of_its_own() -> None:
    """A stop leaves a restoration unanswered, and the same task then changes a mode: what is said
    of that isn't of the older request."""
    twin, unknown = ("take", world.TWIN), ("fate", "unknown", 25.0)
    steps = (
        (7, 0.0, *ACTIVE),
        (8, 0.0, "move", "hp1/offset"),
        (11, 0.0, "act", OFFSET, "set", 3),
        (12, 0.06, *unknown),
        (13, 0.0, *twin),
        (16, 0.5, "stop"),
        (17, 5.0, "modes at once", BLOCK),
    )
    said = ("I15", "said to be unchanged, and it may have been done")
    assert said not in judge(Case(steps, seed=1029)).broken
    for name, method in inspect.getmembers(Executor, inspect.iscoroutinefunction):
        if not name.startswith("_"):
            assert getattr(run._Executor, name) is not method, name


def test_a_use_of_the_database_that_fails_hides_no_request() -> None:
    """Something else in the same call: what is said of the request is still of that request."""
    steps = (
        (0, 0.0, "mode", "dev:hp1/block", "control"),
        (1, 0.0, "price", "high"),
        (2, 61.0, "fate", "never", 0.0),
        (10, 0.0, "mode", "dev:hp1/block", "off"),
        (14, 21.0, "fate", "unknown", 25.0),
        (15, 0.0, "fate", "slow", 20.0),
        (16, 61.0, "fate", "refused", 0.05),
        (18, 0.0, "storage", "once"),
        (19, 30.0, "price", "high"),
    )
    outcome = judge(Case(steps, seed=1071, guarded=True, planner=True))
    assert ("I15", f"said to be verified, {UNSHOWN}") not in outcome.broken


def test_what_the_planner_is_told_at_the_end_is_judged_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It asks for the same again and again: false only then."""
    tried = case(ACTIVE, SET, seed=2)
    assert judge(tried).broken == []
    real, insists = run.Life._insist, []

    async def insisting(life: run.Life) -> None:
        insists.append(life)
        _says(monkeypatch, "act", "unchanged", "verified")
        await real(life)

    monkeypatch.setattr(run.Life, "_insist", insisting)
    assert ("I15", f"said to be verified, {UNSHOWN}") in judge(tried).broken
    assert insists


def test_a_restoration_that_is_done_isnt_said_to_have_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    done = case(ACTIVE, SET, ("rest", 10.0), OFF)
    assert judge(done).broken == []
    monkeypatch.setattr(Executor, "all_restored", lambda *_: False)
    assert ("I15", "a restoration said to have failed, and it is done") in judge(done).broken


# --- Protection ---------------------------------------------------------------------------

ANEW = ("I20", "blocked anew, with protection known to need it gone")


@pytest.mark.parametrize("since", [0.5, 2.04, 40.0])
def test_nothing_is_blocked_anew_once_a_pause_is_stored(since: float) -> None:
    """The review's, 2.04 s after it: no time is allowed for one that wasn't sent yet."""
    paused = case(BLOCKS, ("pause",), ("rest", since), ACTIVATE, planner=True, seed=1)
    assert ANEW in judge(paused).broken


@pytest.mark.parametrize("on_its_way", [0.05, 25.0])
def test_one_handed_over_before_the_pause_isnt_blocked_anew(on_its_way: float) -> None:
    """However long it takes to land. It is to be released again, which I20 also asks."""
    asked = (BLOCKS, ("fate", "late", on_its_way), ACTIVATE, ("pause",))
    assert ANEW not in judge(case(*asked, planner=True, seed=1)).broken


def test_what_counts_is_when_it_was_handed_over_not_when_it_came() -> None:
    there = World(tank=True)
    life = run.Life(None, None, there, case(planner=True))  # type: ignore[arg-type]
    life.modes[BLOCK] = ("control", T0)
    life.protect["pause"] = T0 + 10.0
    op = Sent(
        id=1,
        by="hp1/block",
        kind="activate",
        registers=(R_START,),
        value=BLOCKED,
        t=T0 + 12.0,
        changes=True,
    )
    for handed, anew in ((9.99, False), (10.01, True)):
        life.broken.clear()
        life._arrives_from_a_setting(op, R_START, T0 + 12.0, T0 + handed)
        assert (ANEW in life.broken) is anew


def test_a_block_said_not_to_be_activated_wasnt(monkeypatch: pytest.MonkeyPatch) -> None:
    """What it asks for has no value of its own: that hid all of a block's results."""
    _says(monkeypatch, "act", "awaiting_effect", "dropped")
    said = ("I15", "said to be dropped, and it may have been done")
    assert said in judge(case(BLOCKS, ACTIVATE)).broken


def test_what_is_logged_of_a_gateways_report_is_that_reports() -> None:
    """The review's: skipped, then refused, and the second logged as skipped."""
    life = run.Life(None, None, World(), case())  # type: ignore[arg-type]
    skipped, refused = ("skipped", 1, at(1.0).isoformat()), ("refused", None, at(2.0).isoformat())
    other = ("I15", "the gateway said to have done what it didn't report")

    def logs(outcome: str, found: int | None, triggered: str | None) -> bool:
        life.broken.clear()
        said = {"setting": OFFSET, "found": found, "triggered": triggered}
        life.recorded("setting.failsafe", outcome, said)
        return other not in life.broken

    for second, right in (
        (refused, True),
        (("skipped", None, refused[2]), False),
        (("skipped", 1, refused[2]), False),
        (skipped, False),  # it is logged already
    ):
        life.reported[OFFSET] = [skipped, refused]
        assert logs(*skipped)
        assert logs(*second) is right


def test_each_of_the_gateways_reports_is_logged_as_it_was() -> None:
    told = (("report", OFFSET, "skipped"), ("report", OFFSET, "refused"), ("unclear skip", OFFSET))
    assert "I15" not in broken(judge(case(ACTIVE, SET, *told, guarded=True)))


def test_what_the_write_path_does_by_itself_isnt_what_was_asked_for() -> None:
    """It activates a block described anew again: asked for then, that is truly unchanged."""
    path = "hp1/block"
    moved = case(BLOCKS, ACTIVATE, ("withdraw", path), ("describe", path), ACTIVATE, guarded=True)
    steps = tuple((n, 0.0 if n > 2 else 0.5, *step[2:]) for n, step in enumerate(moved.steps))
    assert "I15" not in broken(judge(replace(moved, steps=steps)))


# --- One request at a time ----------------------------------------------------------------


def test_a_settings_own_requests_dont_overlap_unseen() -> None:
    """The review's: activated twice, 1.6 s apart, with nothing said of the first: its connection
    ended, and it may come for a minute yet."""
    twice = case(BLOCKS, CUT, ACTIVATE, ("rest", 1.6), OK, ACTIVATE, blind=True, seed=1)
    how = "a setting's change sent while a setting's change of its own may still come"
    assert ("I4", how) in judge(twice).broken


def test_a_release_during_its_own_activation_has_a_name_of_its_own() -> None:
    release = ("act", BLOCK, "release", None)
    overlaps = judge(case(BLOCKS, CUT, ACTIVATE, ("rest", 1.6), OK, release)).broken
    how = "a setting's restoration sent while a setting's change of its own may still come"
    assert ("I4", how) in overlaps


# --- A person's choice --------------------------------------------------------------------


def test_a_value_chosen_before_the_change_is_theirs_too() -> None:
    chosen = case(ACTIVE, ("choose", OFFSET, -3), SET, gap=0.0, seed=295, blind=True)
    assert judge(chosen).broken == []
    reality = Reality({R_OFFSET: -4})
    reality.choices.append(Landed(1.0, R_OFFSET, -3, PERSON))
    assert reality.rightful(R_OFFSET)[-1].value == -4  # nothing was restored to it yet
    reality.log.append(Landed(2.0, R_OFFSET, 0, OTHER))
    reality.goes_back_to(R_OFFSET, -3)
    assert reality.rightful(R_OFFSET)[-1].value == 0  # and a later change is the one that counts


# --- Each case's name ---------------------------------------------------------------------


def test_a_case_keeps_its_name_whatever_the_others_are() -> None:
    ids = {c.id for c in search.cases("random:0:40")}
    assert len(ids) == 40
    assert {c.id for c in search.cases("random:20:40")} & ids == {
        c.id for c in search.cases("random:20:20")
    }
    one = search.cases("random:0:1")[0]
    assert Case.load(one.dump()).id == one.id
    assert replace(one, blind=not one.blind).id != one.id


def test_a_commit_more_in_one_step_renames_no_other_steps_kills(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tried = case(ACTIVE, SET, ("rest", 1.0), OFF)
    before = judge(tried).points
    real = run.Life._act

    async def stores_more(life: run.Life, *args: Any) -> None:
        await life.alive.run(lambda t: None)
        await real(life, *args)

    monkeypatch.setattr(run.Life, "_act", stores_more)
    after = judge(tried).points
    for step in (0, 3):
        assert [p for p in before if p[1] == step] == [p for p in after if p[1] == step]
    assert len([p for p in after if p[1] == 1]) == len([p for p in before if p[1] == 1]) + 1


def test_what_became_of_the_cases_is_all_said() -> None:
    way = ("I4", "x")
    before = {"a": Came([]), "b": Came([way]), "c 1": Came([], "claims"), "d": Came([])}
    now = {"a": Came([way]), "b": Came([]), "c 1": Came([], "acts"), "e": Came([way])}
    found = search.compare(before, now)
    assert found.worse == {"a": [way]}
    assert found.added == {"e": [way]}
    assert found.removed == ["d"]
    assert found.moved == {"c 1": ("claims", "acts")}
    assert len(found.lines()) == 4
    assert search.read_back(json.loads(json.dumps(search.stored(now)))) == now


def test_the_listed_cases_are_in_no_order_that_counts() -> None:
    tried = search.cases("random:0:6")
    random.Random(1).shuffle(tried)
    shuffled = search.search(tried).each
    assert search.compare(search.search(search.cases("random:0:6")).each, shuffled).lines() == []
