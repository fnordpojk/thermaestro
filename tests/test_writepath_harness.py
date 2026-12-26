"""The write path's search, checked itself: each fault once found in it, and what it must never do,
such as pass a case it couldn't run."""

import asyncio
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from plant.vloop import VirtualClock
from writepath import events, run, search
from writepath.model import AVAILABLE, GIVEN_UP, UNOBTAINABLE
from writepath.run import ENDLESS, SITUATIONS, START, Case, Outcome, judge
from writepath.world import BLOCK, LEASED, OFFSET, R_BOOST, R_OFFSET, R_START, TWIN

from thermaestro.core.executor import Executor

ACTIVE, SET = ("mode", OFFSET, "control"), ("act", OFFSET, "set", 5)
BLOCKS, ACTIVATE = ("mode", BLOCK, "control"), ("act", BLOCK, "activate", None)


def case(*steps: tuple[Any, ...], gap: float = 0.5, **kw: Any) -> Case:
    return Case(tuple((n, gap, *step) for n, step in enumerate(steps)), **kw)


def broken(outcome: Outcome) -> set[str]:
    return {invariant for invariant, _ in outcome.broken}


# --- Time ---------------------------------------------------------------------------------


def test_a_wait_shorter_than_the_clock_can_count_passes() -> None:
    """A real clock always gets there. Rounded away, the wait looked like an endless loop."""
    loop = run._Loop(VirtualClock(START), 0)

    async def waits() -> None:
        until = loop.time() + 1e-7
        while loop.time() < until:
            await asyncio.sleep(until - loop.time())

    try:
        loop.run_until_complete(asyncio.wait_for(waits(), 1.0))
    finally:
        loop.close()
    assert loop.rounds < 100


async def _spins(self: run.Life, *_: Any) -> None:
    while True:
        try:
            await asyncio.sleep(0)
        except Exception:  # noqa: BLE001, S112 - as code that takes any failure for its own would
            continue


def test_a_run_that_never_ends_is_ended_and_said(monkeypatch: pytest.MonkeyPatch) -> None:
    """Wherever it goes round, whatever that code catches, and at the same place each time."""
    monkeypatch.setattr(run, "ROUNDS", 5000)
    monkeypatch.setattr(run.Life, "_confirm", _spins)
    assert judge(case(("confirm", OFFSET))).broken == [ENDLESS]
    assert run.shorten(case(ACTIVE, ("confirm", OFFSET)), ENDLESS).steps == (
        (1, 0.0, "confirm", OFFSET),
    )


# --- What it goes by ----------------------------------------------------------------------


@pytest.mark.parametrize("seed", [0, 3, 56])
def test_a_mode_is_known_from_the_store_not_from_who_stored_it(seed: int) -> None:
    """Stopped right after, whoever stored it never hears that it was."""
    assert "I13" not in broken(judge(case(BLOCKS, ("stop",), ACTIVATE, gap=0.0, seed=seed)))


@pytest.mark.parametrize("seed", [2, 25, 40])
def test_modes_stored_together_are_known_in_their_order(seed: int) -> None:
    """The answers come in any order."""
    leased = ("act", LEASED, "set", 40)
    together = case(BLOCKS, ("mode", LEASED, "control"), leased, gap=0.0, seed=seed)
    assert "I13" not in broken(judge(together))


@pytest.mark.parametrize("ref", [OFFSET, BLOCK])
def test_two_that_ask_for_the_same_at_once_arent_confused(ref: str) -> None:
    """One is answered `unchanged`, and what was sent was the other's."""
    act = events.change(ref)
    outcome = judge(case(("mode", ref, "control"), act, act, gap=0.0, seed=1422))
    assert not broken(outcome) & {"I10", "I15"}


def test_a_leases_renewal_isnt_a_change_of_unknown_value() -> None:
    act = ("act", LEASED, "set", 40)
    outcome = judge(case(("mode", LEASED, "control"), act, ("read", "no"), act, gap=30.0))
    assert "I10" not in broken(outcome)


def test_its_own_last_requests_are_decisions_too() -> None:
    """At the end it asks for changes itself: not a decision an older one replaced."""
    outcome = judge(case(ACTIVE, SET, ("act", OFFSET, "set", 3), gap=61.0))
    assert outcome.broken == []


def test_a_blocks_release_restores_what_the_activation_replaced() -> None:
    """A person's 44, not the 45 it was found with."""
    outcome = judge(case(("write", R_START, 44), BLOCKS, ACTIVATE, gap=5.0))
    assert outcome.broken == []
    assert outcome.blind_spots == []


def test_a_released_setting_isnt_wanted_any_more() -> None:
    """The planner leaves it to whoever changed it, whatever is stored of it."""
    skipped = ("report", BLOCK, "skipped")
    outcome = judge(case(BLOCKS, ACTIVATE, skipped, ACTIVATE, blind=True, guarded=True))
    assert "I10" not in broken(outcome)


def test_a_one_shots_register_has_nothing_to_restore() -> None:
    assert R_BOOST not in run.CONTESTED


# --- Killed -------------------------------------------------------------------------------


@pytest.mark.parametrize("planner", [False, True])
def test_a_kill_may_strike_its_own_task(planner: bool) -> None:
    """Each of a few sequences killed at each commit and request: every one runs to its end."""
    first = 2 if planner else 0
    tried = [c for c in search.kills(first, 1) if c.planner == planner][:25]
    assert len(tried) > 5
    # Killed again while it starts, which the step itself waits for.
    starts = case(("kill",), gap=5.0, seed=1)
    tried += [replace(starts, kill=("commit", n)) for n in range(1, judge(starts).commits + 1)]
    assert "search" not in {way[0] for way in search.search(tried).broken}


# --- What it says -------------------------------------------------------------------------


@pytest.mark.parametrize("error", [RuntimeError("mine"), asyncio.CancelledError()])
def test_a_case_it_couldnt_run_isnt_passed(
    monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    async def fails(*_: Any) -> None:
        raise error

    monkeypatch.setattr(run.Life, "settle", fails)
    found = search.search([case(ACTIVE)])
    assert found.failed == 1
    assert [way[0] for way in found.broken] == ["search"]


def test_what_only_the_device_shows_is_said_with_why() -> None:
    """Someone else's change nothing pushed: a read before writing would have shown it."""
    unseen = ("other", R_OFFSET, -1, "unseen")
    for gap, why in ((1.0, AVAILABLE), (0.0, UNOBTAINABLE)):  # overwritten before any answer
        outcome = judge(case(ACTIVE, unseen, SET, gap=gap, blind=True, seed=103))
        assert outcome.blind_spots
        assert all(how.endswith(why) for _, how in outcome.blind_spots)


def test_a_reading_asked_for_and_given_up_on_isnt_called_unasked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    explain = run.Life.explain

    def as_if_asked(life: run.Life) -> None:
        life.world.asked += [(c.t, c.register) for _, _, c, _ in life.unexplained]
        explain(life)

    monkeypatch.setattr(run.Life, "explain", as_if_asked)
    unseen = ("other", R_OFFSET, -1, "unseen")
    outcome = judge(case(ACTIVE, unseen, SET, gap=1.0, blind=True, seed=103))
    assert outcome.blind_spots
    assert all(how.endswith(GIVEN_UP) for _, how in outcome.blind_spots)


def test_one_fault_has_one_name() -> None:
    """Someone else's change undone by an older value isn't also a change left behind."""
    told = ("other", R_OFFSET, -1, "told")
    outcome = judge(case(ACTIVE, told, SET, gap=0.0, blind=True, seed=283))
    assert broken(outcome) <= {"I6"}
    off = case(ACTIVE, told, SET, ("mode", OFFSET, "off"), ("rest", 200.0), blind=True, seed=283)
    assert broken(judge(off)) <= {"I6"}


def test_a_request_sent_after_off_is_seen(monkeypatch: pytest.MonkeyPatch) -> None:
    """As if the write path didn't look at the mode again after reading what it is to restore."""
    unknown, ok = ("fate", "unknown", 25.0), ("fate", "ok", 0.05)
    new = (("read", "lagging"), ("act", OFFSET, "set", 3), ("rest", 0.5), ("mode", OFFSET, "off"))
    asked = case(ACTIVE, unknown, SET, ("rest", 30.0), ok, *new, seed=1)
    assert "I13" not in broken(judge(asked))

    async def in_control(*_: Any) -> str:
        return "control"

    monkeypatch.setattr(Executor, "_stored_mode", in_control)
    assert ("I13", "changed though it is in off") in judge(asked).broken


def test_only_breaking_runs_break_assumptions() -> None:
    """What the write path may assume holds in every other kind of run."""
    seen: dict[bool, set[events.Step]] = {}
    for breaking in (False, True):
        steps = (s for n in range(300) for s in events.at_random(n, breaking=breaking))
        seen[breaking] = {step[2:] for step in steps}
    assert not seen[False] & set(events.BREAKING)
    assert set(events.BREAKING) <= seen[True]


# --- Each run the same --------------------------------------------------------------------


def test_taking_a_step_away_changes_no_others_chance() -> None:
    """Each draws by its own number: else a shortened case would be another one."""
    drawn = []
    for steps in (("0", "1", "2"), ("0", "2")):
        loop = run._Loop(VirtualClock(START), 7)
        for step in steps:
            token = run._STEP.set(step)
            loop.run_in_executor(None, lambda: None)
            run._STEP.reset(token)
        drawn.append({k: r.getstate() for k, r in loop._drawn.items()})
        loop.close()
    assert drawn[0]["2"] == drawn[1]["2"]


def test_a_case_is_stored_and_read_back_whole() -> None:
    whole = case(ACTIVE, SET, seed=5, blind=True, guarded=True, kill=("commit", 3), planner=True)
    assert Case.load(whole.dump()) == whole


ACCOUNT = """
import json, sys
from writepath import run
from writepath.run import Case, judge
lives = []
begins = run.Life.__post_init__
def keep(self):
    begins(self)
    lives.append(self)
run.Life.__post_init__ = keep
out = []
for text in json.load(sys.stdin):
    o = judge(Case.load(text))
    log = [[e.t, e.register, e.value, e.by, e.op] for e in lives[-1].world.reality.log]
    out.append([o.broken, o.blind_spots, sorted(o.situations), o.commits, o.sent, log])
print(json.dumps(out))
"""


def accounts(tried: list[Case], hashed: str) -> list[Any]:
    """All that came of each, in a process of its own."""
    done = subprocess.run(  # noqa: S603 - this interpreter, on the text above
        [sys.executable, "-W", "ignore", "-c", ACCOUNT],
        input=json.dumps([c.dump() for c in tried]),
        env={**os.environ, "PYTHONHASHSEED": hashed, "PYTHONPATH": os.pathsep.join(sys.path)},
        capture_output=True,
        text=True,
        check=True,
        timeout=300,
    )
    found: list[Any] = json.loads(done.stdout)
    return found


def test_a_case_goes_the_same_way_in_every_process() -> None:
    """Of each kind, the known defects' shortened ones among them."""
    known = json.loads((Path(run.__file__).parent / "known.json").read_text())
    tried = [Case.load(json.dumps(k["case"])) for k in known[::3]]
    for kind in ("random:0:8", "planned:0:8", "breaking:0:5", "directed:0:5"):
        tried += search.cases(kind)
    assert accounts(tried, "1") == accounts(tried, "2")


def test_every_situation_has_a_name_it_can_be_noted_by() -> None:
    source = Path(run.__file__).read_text()
    for situation in SITUATIONS:
        assert source.count(f'"{situation}"') == 2, situation  # as listed, and where it is noted


def test_twin_and_offset_share_a_register() -> None:
    from writepath.world import REGISTER

    assert REGISTER[TWIN] == REGISTER[OFFSET] == R_OFFSET
