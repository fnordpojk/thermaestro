"""After a start: the planner waits for the plugins before it decides, evaluates or reports;
the watch's timers carry on; a failed solve changes no intent; and one failing step
doesn't end a round."""

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from thermaestro import clock
from thermaestro.core import AuditLog, Key, State, Values
from thermaestro.core.events import Events, Raise
from thermaestro.core.failures import PREFIX, attached_for_tests
from thermaestro.optimize import Problem, Slot
from thermaestro.planner import Planner, rules, service
from thermaestro.planner import optimizer as optimizing
from thermaestro.planner.optimizer import Optimized, Optimizer
from thermaestro.planner.watch import DOWN, MISSING_S, Watch
from thermaestro.store import Control, Database

NOW = datetime(2026, 10, 16, 0, 20, tzinfo=UTC)


class House:
    capabilities = SimpleNamespace(tanks=frozenset())

    async def refresh(self) -> None:
        return None


def planner(db: Database, tmp_path: Path, host: Any, **kw: Any) -> Planner:
    nothing = cast(Any, None)
    return Planner(
        db, Values(db), host, nothing, nothing, cast(Any, House()), AuditLog(tmp_path / "a"), **kw
    )


async def test_a_round_waits_for_the_plugins(tmp_path: Path) -> None:
    """Up, described, and the readings the plan rests on come: the tank's top, the point the
    offset is read back by, and the one its precondition reads. A top not yet read would
    release the hot water's block as protection."""
    starting = SimpleNamespace(state=State.STARTING, described=None)
    host = cast(Any, SimpleNamespace(instances={"pump": starting}))
    offset = SimpleNamespace(
        path="hp1/cs1/heating.offset",
        unavailable=None,
        verify=SimpleNamespace(kind="readback", point="hp1/cs1/x.nibe.47011"),
        preconditions=SimpleNamespace(value=("hp1/cs1/x.nibe.47394 == 0",)),
    )
    async with await Database.open(tmp_path / "t.db") as db:
        await db.put(Control(settings={"pump:hp1/cs1/heating.offset": "shadow"}))
        p = planner(db, tmp_path, host)
        cast(Any, p._house).capabilities = SimpleNamespace(tanks=frozenset({"pump:hp1/dhw"}))
        assert await p.round() is None  # nothing planned
        assert p.situation is None  # nothing kept from an empty house
        starting.state = State.UP  # up, but not described yet
        assert not await p._ready()
        starting.described = SimpleNamespace(settings=[offset])
        assert not await p._ready()  # nothing read yet
        good = cast(Any, SimpleNamespace(quality="good"))
        for point in ("hp1/dhw/temp.top", "hp1/cs1/x.nibe.47011"):
            p._values.latest[Key("pump", point)] = good
        assert not await p._ready()  # the precondition's point not yet
        p._values.latest[Key("pump", "hp1/cs1/x.nibe.47394")] = cast(
            Any, SimpleNamespace(quality="unknown")
        )
        assert not await p._ready()
        p._values.latest[Key("pump", "hp1/cs1/x.nibe.47394")] = good
        assert await p._ready()
        starting.state = State.STARTING
        assert p._began is not None
        p._began = (
            clock.time() - service.READY_S - 1
        )  # waited long enough: plans with what there is
        assert await p._ready()


async def test_a_round_doesnt_wait_for_a_setting_that_is_off(tmp_path: Path) -> None:
    """A setting that is Off isn't in the round: the points it is read back by and its
    preconditions read aren't waited for, so the first round comes once the hot water's are
    read, not `READY_S` later, near the watchdog releasing a block left active."""
    offset = SimpleNamespace(
        path="hp1/cs1/heating.offset",
        unavailable=None,
        verify=SimpleNamespace(kind="readback", point="hp1/cs1/x.nibe.47011"),
        preconditions=SimpleNamespace(value=("hp1/cs1/x.nibe.47394 == 0",)),
    )
    block = SimpleNamespace(
        path="hp1/dhw/block",
        unavailable=None,
        verify=SimpleNamespace(kind="readback", point="hp1/dhw/x.nibe.47044"),
        preconditions=SimpleNamespace(value=()),
    )
    up = SimpleNamespace(state=State.UP, described=SimpleNamespace(settings=[offset, block]))
    host = cast(Any, SimpleNamespace(instances={"pump": up}))
    async with await Database.open(tmp_path / "t.db") as db:
        await db.put(Control(settings={"pump:hp1/dhw/block": "control"}))
        p = planner(db, tmp_path, host)
        p._began = clock.time()
        good = cast(Any, SimpleNamespace(quality="good"))
        p._values.latest[Key("pump", "hp1/dhw/temp.top")] = good
        cast(Any, p._house).capabilities = SimpleNamespace(tanks=frozenset({"pump:hp1/dhw"}))
        assert not await p._ready()  # the block's readback not yet
        p._values.latest[Key("pump", "hp1/dhw/x.nibe.47044")] = good
        assert await p._ready()  # the offset's readback and precondition never came
        await db.put(
            Control(
                settings={"pump:hp1/dhw/block": "control", "pump:hp1/cs1/heating.offset": "shadow"}
            )
        )
        assert not await p._ready()  # in Shadow, it is in the round: waited for


async def test_the_first_round_comes_once_the_plugins_are_up_not_at_the_next_slot(
    tmp_path: Path,
) -> None:
    """A check before the plugins are up plans nothing, and doesn't count its slot as
    planned: the next check, once they are, plans in the same slot. Waiting for the next
    slot would leave a block left active unclaimed past the watchdog, which releases it."""
    from thermaestro.planner.service import Plan

    async with await Database.open(tmp_path / "t.db") as db:
        p = planner(db, tmp_path, cast(Any, SimpleNamespace(instances={})))
        rounds: list[bool] = []
        ready = False
        managed: list[set[str]] = []

        async def none() -> list[Any]:
            return []

        async def round(*, slot: bool = True) -> Plan | None:
            rounds.append(slot)
            if not ready:
                return None
            looked = SimpleNamespace(
                tanks={"pump:hp1/dhw": None},
                caps=SimpleNamespace(systems={}),
                settings={"pump:hp1/dhw/block": None},
                now=NOW,
                zone=UTC,
            )
            p.situation = cast(Any, looked)
            return Plan(NOW, [])

        async def nothing(*args: Any, **kwargs: Any) -> None:
            return None

        p._intents = cast(Any, SimpleNamespace(all=none))
        p._house = cast(
            Any, SimpleNamespace(capabilities=SimpleNamespace(tanks=frozenset({"pump:hp1/dhw"})))
        )
        p._executor = cast(
            Any,
            SimpleNamespace(
                manages=lambda refs, observed: managed.append(refs), heartbeat=lambda: None
            ),
        )
        p.round = round  # type: ignore[method-assign]
        p._follow_up = nothing  # type: ignore[method-assign]
        p.summaries = cast(Any, SimpleNamespace(due=nothing))
        fixed = SimpleNamespace(monotonic=lambda: 0.0, time=lambda: NOW.timestamp())
        with clock.simulated(cast(Any, fixed)):
            assert await p.check() is None  # the plugins still coming up
            assert managed == []
            ready = True
            assert await p.check() is not None  # the same slot: planned now
            assert rounds == [True, True]
            assert managed == [{"pump:hp1/dhw/block"}]
            assert await p.check() is None  # planned: not again within the slot
            assert rounds == [True, True]


async def test_an_open_plugin_missing_event_stays_open_after_a_restart(tmp_path: Path) -> None:
    down = SimpleNamespace(state=State.RESTARTING, health=None, active={})
    host = cast(Any, SimpleNamespace(instances={"pump": down}))
    async with await Database.open(tmp_path / "t.db") as db:
        events = Events(db)
        now = NOW.timestamp()
        missing = Raise("plugin.missing", "pump", DOWN, {"name": "pump", "state_label": "x"})
        await events.raise_("plugin.missing:pump", missing, now=now - 2 * MISSING_S)
        watch = Watch(events, cast(Any, SimpleNamespace(claims={})), host)
        await watch.resume()
        assert "plugin.missing:pump" in watch._plugins(now)  # still missing: still raised


async def test_the_watchs_timers_as_kept(tmp_path: Path) -> None:
    async with await Database.open(tmp_path / "t.db") as db:
        watch = Watch(Events(db), cast(Any, None), cast(Any, None))
        state = {"since": {"k": 1.0}, "low": {"room:a": 20.5}, "rose": {"room:a": 2.0}, "below": {}}
        watch.load(state, fresh=False)
        assert (watch._rose, watch._low, watch._since) == ({"room:a": 2.0}, {"room:a": 20.5}, {})
        watch.load(state, fresh=True)
        assert watch._since == {"k": 1.0}
        assert watch.state()["rose"] == {"room:a": 2.0}


async def test_a_failed_solve_changes_no_intent(tmp_path: Path) -> None:
    reported: list[str] = []

    class Intents:
        async def all(self) -> list[Any]:
            return [SimpleNamespace(id="in-1", state="at_risk", scope="x", why_args={})]

        async def report(self, id: str, *args: Any, **kw: Any) -> None:
            reported.append(id)

    async with await Database.open(tmp_path / "t.db") as db:
        nothing = cast(Any, None)
        p = Planner(
            db,
            Values(db),
            nothing,
            nothing,
            cast(Any, Intents()),
            cast(Any, House()),
            AuditLog(tmp_path / "a"),
        )
        await p._assure(Optimized(False, "the solve failed"), cast(Any, None))
        assert reported == []  # at risk stays at risk: no plan said otherwise


async def test_a_failing_solve_is_a_failed_plan_until_a_solve_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A solve that crashed is a failed plan and a failure on the Events page; the failure
    clears once a solve runs to its end again, whether or not it found a plan."""
    crashing = [True]

    def solver(problem: Problem, limit: float) -> Any:
        if crashing[0]:
            raise RuntimeError("the solver crashed")
        return SimpleNamespace(ok=False, why="no plan within the limits", systems={})

    monkeypatch.setattr(optimizing, "solve", solver)
    async with await Database.open(tmp_path / "t.db") as db:
        events = Events(db)
        opt = Optimizer(db, Values(db), cast(Any, None), cast(Any, None))
        problem = Problem((Slot(NOW.timestamp(), price=0.5),))

        async def made(sit: Any, resolver: Any, **kw: Any) -> Any:
            return problem, frozenset({"pump:hp1/cs1/heating.offset"}), []

        opt.problem = made  # type: ignore[method-assign]
        sit = cast(Any, SimpleNamespace(now=NOW + timedelta(0)))
        with attached_for_tests(events) as failures:
            found = await opt.run(sit, cast(Any, None))
            assert not found.ok
            assert "the solver crashed" in found.why
            await failures.settle()
            assert [e.key for e in await events.open(PREFIX)] == ["failure:optimizer.solve"]
            crashing[0] = False
            found = await opt.run(sit, cast(Any, None))
            assert found.why == "no plan within the limits"
            await failures.settle()
            assert await events.open(PREFIX) == []


async def test_a_plan_over_its_budget_leaves_it_to_the_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past its budget, the problem made and solved together, a plan has failed and the
    rules drive. The solve it cut off goes on on the solver's thread, so the next plan
    waits for none and runs no second solve beside it."""
    release = threading.Event()

    def slow(problem: Problem, limit: float) -> Any:
        release.wait(3)
        raise RuntimeError("the slow solve ended")

    monkeypatch.setattr(optimizing, "solve", slow)
    monkeypatch.setattr(optimizing, "PLAN_BUDGET_S", 0.2)
    async with await Database.open(tmp_path / "t.db") as db:
        opt = Optimizer(db, Values(db), cast(Any, None), cast(Any, None))
        problem = Problem((Slot(NOW.timestamp(), price=0.5),))

        async def made(sit: Any, resolver: Any, **kw: Any) -> Any:
            return problem, frozenset({"pump:hp1/cs1/heating.offset"}), []

        opt.problem = made  # type: ignore[method-assign]
        sit = cast(Any, SimpleNamespace(now=NOW))
        first = await opt.run(sit, cast(Any, None))
        assert (first.ok, first.why) == (False, optimizing.OVER)
        second = await opt.run(sit, cast(Any, None))
        assert (second.ok, second.why) == (False, optimizing.BUSY)
        release.set()
        async with asyncio.timeout(3):
            while True:  # the cut-off solve ends; the thread is free again
                third = await opt.run(sit, cast(Any, None))
                if third.why != optimizing.BUSY:
                    break
                await asyncio.sleep(0.02)
        assert third.why == "the slow solve ended"


async def test_evaluating_the_intents_has_its_own_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Evaluating the plan's intents solves again: past its budget, the round goes on without
    it, and while the evaluating cut off still runs, the next round doesn't start another."""
    release = threading.Event()
    calls: list[int] = []

    def slow(*args: Any) -> Any:
        calls.append(1)
        release.wait(3)
        return {}

    monkeypatch.setattr(service, "evaluate", slow)
    monkeypatch.setattr(service, "EXPLAIN_BUDGET_S", 0.2)
    async with await Database.open(tmp_path / "t.db") as db:
        p = planner(db, tmp_path, cast(Any, None))
        planned = Optimized(True, "", cast(Any, object()), cast(Any, object()))
        sit = cast(Any, SimpleNamespace(zone=UTC))
        with pytest.raises(TimeoutError):
            await p._assure(planned, sit)
        await p._assure(planned, sit)  # still evaluating: not again
        assert calls == [1]
        release.set()


async def test_a_round_waits_for_the_planning_lock_within_its_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An answer being planned holds the lock while it gathers: a scheduled round waits
    for it only within the plan's budget, and the rules drive; so does an answer, which
    gives up within the same budget."""
    from thermaestro.planner.model import Decision

    monkeypatch.setattr(optimizing, "PLAN_BUDGET_S", 0.2)
    ruled = [Decision("pump:hp1/cs1/heating.offset", "set", {"value": 1})]
    monkeypatch.setattr(rules, "plan", lambda sit: ruled)
    async with await Database.open(tmp_path / "t.db") as db:
        p = planner(db, tmp_path, cast(Any, None))
        p.optimizer = Optimizer(db, Values(db), cast(Any, None), cast(Any, None))
        p._resolver = cast(Any, object())
        stuck = asyncio.Event()

        async def gathering() -> Any:
            await stuck.wait()

        async def nothing(*args: Any, **kwargs: Any) -> None:
            return None

        p.gather = gathering  # type: ignore[method-assign]
        p._keep = nothing  # type: ignore[method-assign]
        sit = cast(
            Any,
            SimpleNamespace(
                force=SimpleNamespace(control_paused_until=None), now=NOW, budget=None, zone=UTC
            ),
        )
        async with p._planning:  # held, as an answer being planned holds it
            async with asyncio.timeout(1):
                chosen, after = await p._decide(sit, slot=True)
        assert (chosen, after) == (ruled, None)
        assert p.optimized is not None
        assert (p.optimized.ok, p.optimized.why) == (False, optimizing.OVER)
        # Answers stuck gathering, queued for the lock: each gives up within its budget.
        answers = [
            asyncio.create_task(p.answer(cast(Any, SimpleNamespace(kind="bath")))) for _ in range(3)
        ]
        async with asyncio.timeout(1):
            said = await asyncio.gather(*answers)
        assert said == [[], [], []]
        assert not p._planning.locked()


async def test_control_paused_lets_the_rules_restore_whichever_planner_drives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the optimizer driving, what it covers would otherwise drop the rules' restores."""
    from thermaestro.planner.model import Decision

    ref = "pump:hp1/cs1/heating.offset"
    restore = [Decision(ref, "restore", rank=1)]
    monkeypatch.setattr(rules, "plan", lambda sit: restore)
    async with await Database.open(tmp_path / "t.db") as db:
        await db.put(Control(planner="optimizer"))
        p = planner(db, tmp_path, cast(Any, None))
        p.optimizer = Optimizer(db, Values(db), cast(Any, None), cast(Any, None))
        p._resolver = cast(Any, object())
        planned = Optimized(
            True, decisions=[Decision(ref, "set", {"value": 2})], covered=frozenset({ref})
        )

        async def run(sit: Any, resolver: Any) -> Optimized:
            return planned

        async def nothing(*args: Any, **kwargs: Any) -> None:
            return None

        p.optimizer.run = run  # type: ignore[method-assign]
        p._keep = nothing  # type: ignore[method-assign]
        p._assure = nothing  # type: ignore[method-assign]

        def sit(paused: datetime | None) -> Any:
            return SimpleNamespace(
                force=SimpleNamespace(control_paused_until=paused),
                now=NOW,
                budget=None,
                zone=UTC,
                caps=SimpleNamespace(systems=frozenset()),
                settings={},
            )

        assert await p._decide(sit(None), slot=True) == (planned.decisions, None)  # it drives
        chosen, after = await p._decide(sit(NOW + timedelta(hours=2)), slot=True)
        assert chosen == restore
        assert after is not None  # the plan for the record, once they are asked
        assert await p._decide(sit(NOW + timedelta(hours=2)), slot=False) == (restore, None)


async def test_a_paused_round_asks_its_restores_before_the_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control paused: the rules' restores are asked first, and only then is the optimizer's
    plan made and its intents evaluated, for the record, stored with the rules as the
    planner that drove; not ahead of the restores, with a budget of their own each. A
    round that fails asking them takes its plan with it: the next round's plan, made
    once the pause is over, is the last."""
    from thermaestro.intents import Calendar, Capabilities, Resolver
    from thermaestro.planner.model import Decision, Situation

    ref = "pump:hp1/dhw/block"
    restore = [Decision(ref, "restore", rank=1)]
    monkeypatch.setattr(rules, "plan", lambda sit: restore)
    order: list[str] = []

    def situation(at: datetime, paused: bool) -> Situation:
        force = Resolver([], {}, Calendar("UTC")).in_force(at)
        force.control_paused_until = at + timedelta(minutes=1) if paused else None
        return Situation(
            now=at,
            zone=UTC,
            force=force,
            ahead={},
            deadlines=[],
            caps=Capabilities(),
            prices=[],
            rooms=[],
            tanks={},
            settings={},
        )

    async with await Database.open(tmp_path / "t.db") as db:
        await db.put(Control(planner="optimizer"))
        p = planner(db, tmp_path, cast(Any, SimpleNamespace(instances={})))
        p.optimizer = Optimizer(db, Values(db), cast(Any, None), cast(Any, None))
        p._resolver = cast(Any, object())
        plans = {
            NOW: Optimized(True, decisions=[Decision(ref, "activate")], covered=frozenset({ref})),
            NOW + timedelta(minutes=1): Optimized(True, decisions=[], covered=frozenset({ref})),
        }
        now = NOW
        paused = True
        failing = False

        async def gathered() -> Situation:
            return situation(now, paused)

        async def run(sit: Situation, resolver: Any) -> Optimized:
            order.append(f"solve {sit.now:%H:%M}")
            return plans[sit.now]

        async def assure(optimized: Optimized, sit: Any) -> None:
            order.append("evaluate")

        async def ask(decision: Decision, now: datetime) -> Any:
            if failing:
                raise RuntimeError("the restore failed")
            order.append(f"ask {decision.op}")

        async def kept(sit: Any, ruled: Any, theirs: Any, optimized: Any, chosen: str) -> None:
            order.append(f"keep, {chosen} driving")

        async def nothing(*args: Any, **kwargs: Any) -> None:
            return None

        unread = False

        async def confirm() -> None:
            order.append("confirm blocks")
            if unread:
                raise RuntimeError("the pump didn't answer")

        p._executor = cast(Any, SimpleNamespace(confirm_blocks=confirm))
        p.gather = gathered  # type: ignore[method-assign]
        p._observe = nothing  # type: ignore[method-assign]
        p.optimizer.run = run  # type: ignore[method-assign]
        p._assure = assure  # type: ignore[method-assign]
        p._ask = ask  # type: ignore[method-assign]
        p._keep = kept  # type: ignore[method-assign]
        p._follow_up = nothing  # type: ignore[method-assign]
        plan = await p.round()
        assert plan is not None
        assert plan.decisions == restore
        # The blocks checked against the pump first: decided from what it has.
        assert order == [
            "confirm blocks",
            "ask restore",
            "solve 00:20",
            "evaluate",
            "keep, rules driving",
        ]
        assert p.optimized is plans[NOW]
        # A paused round that fails asking its restore; then the pause is over.
        order.clear()
        failing = True
        with pytest.raises(RuntimeError):
            await p.round()
        failing, paused, now = False, False, NOW + timedelta(minutes=1)
        order.clear()
        unread = True  # a check that fails doesn't stop the round
        await p.round()
        assert order == ["confirm blocks", "solve 00:21", "evaluate", "keep, optimizer driving"]
        assert p.optimized is plans[now]
