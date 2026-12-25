"""The planner's memory between rounds outlasts a restart: whole within the hour, and after a
longer stop, what still holds without the price holds a stop has ended."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from thermaestro.core import AuditLog, Values
from thermaestro.intents import Calendar, Capabilities, Resolver
from thermaestro.learn import Learnings
from thermaestro.planner import Planner, SettingState, Situation, Tank
from thermaestro.planner.model import FRESH_S, Effect, Memory
from thermaestro.planner.rules import BLOCK_MOST
from thermaestro.store import Database

NOW = datetime(2026, 10, 16, 0, 20, tzinfo=UTC)
TANK = "pump:hp1/dhw"
CS = "pump:hp1/cs1"


def planner(db: Database, tmp_path: Path) -> Planner:
    nothing = cast(Any, None)
    return Planner(db, Values(db), nothing, nothing, nothing, nothing, AuditLog(tmp_path / "audit"))


def remembered() -> Memory:
    return Memory(
        integral={CS: -14.0},
        last_round=NOW - timedelta(minutes=15),
        periodic={TANK: NOW - timedelta(days=3)},
        charge_s={TANK: 846.0},
        blocked={TANK: True},
        blocked_since={TANK: NOW - timedelta(hours=2)},
        active_since={TANK: NOW - timedelta(hours=2)},
        spent={f"{TANK}2": NOW - timedelta(hours=1)},
        triggered={"in-boost": NOW - timedelta(minutes=5)},
        charging_since={TANK: NOW - timedelta(minutes=4), f"{TANK}#on": NOW},
        drift={CS: 0.4},
    )


async def test_a_restart_carries_on_from_the_memory(tmp_path: Path) -> None:
    async with await Database.open(tmp_path / "t.db") as db:
        before = planner(db, tmp_path)
        before.memory = remembered()
        await before.keep_memory(NOW.timestamp())
        after = planner(db, tmp_path)
        await after.restore_memory(NOW.timestamp() + 120)
        assert after.memory == remembered()


async def test_after_a_long_stop_the_price_holds_are_over(tmp_path: Path) -> None:
    async with await Database.open(tmp_path / "t.db") as db:
        before = planner(db, tmp_path)
        before.memory = remembered()
        await before.keep_memory(NOW.timestamp())
        after = planner(db, tmp_path)
        await after.restore_memory(NOW.timestamp() + FRESH_S + 60)
        stored = after.memory
        assert stored.integral == {CS: -14.0}
        assert stored.periodic == remembered().periodic
        assert stored.charge_s == {TANK: 846.0}
        assert stored.drift == {CS: 0.4}
        assert stored.triggered == remembered().triggered  # a boost asked for isn't asked for again
        # A block active through the stop counts its time from before it: released once it
        # has been active the longest, not activated that long again.
        assert (stored.active_since, stored.spent) == (
            remembered().active_since,
            remembered().spent,
        )
        assert (stored.blocked, stored.blocked_since, stored.last_round) == ({}, {}, None)
        assert stored.charging_since == {}


async def test_how_long_a_block_is_active_is_kept_whichever_planner_activated_it(
    tmp_path: Path,
) -> None:
    block = f"{TANK}/block"

    def sit(at: datetime, *, active: bool, demand: str | None = None) -> Situation:
        return Situation(
            now=at,
            zone=UTC,
            force=Resolver([], {}, Calendar("UTC")).in_force(at),
            ahead={},
            deadlines=[],
            caps=Capabilities(tanks=frozenset({TANK})),
            prices=[],
            rooms=[],
            tanks={TANK: Tank(TANK, 48.0, 35.0, 45.0)},
            settings={block: SettingState(block, "block", active=active)},
            demand=demand,
        )

    async with await Database.open(tmp_path / "t.db") as db:
        p = planner(db, tmp_path)
        await p._observe(sit(NOW, active=True))
        await p._observe(sit(NOW + timedelta(hours=2), active=True))
        assert p.memory.active_since == {TANK: NOW}
        assert p.memory.spent == {}
        await p._observe(sit(NOW + BLOCK_MOST, active=True))
        assert p.memory.spent == {TANK: NOW + BLOCK_MOST}
        await p._observe(sit(NOW + BLOCK_MOST + timedelta(minutes=15), active=False))
        assert (p.memory.active_since, TANK in p.memory.spent) == ({}, True)  # until a charge
        await p._observe(sit(NOW + BLOCK_MOST + timedelta(minutes=30), active=False, demand="dhw"))
        assert p.memory.spent == {}


async def test_nothing_kept_starts_afresh(tmp_path: Path) -> None:
    async with await Database.open(tmp_path / "t.db") as db:
        fresh = planner(db, tmp_path)
        await fresh.restore_memory(NOW.timestamp())
        assert fresh.memory == Memory()


async def test_the_optimizer_shares_the_drift_kept(tmp_path: Path) -> None:
    async with await Database.open(tmp_path / "t.db") as db:
        before = planner(db, tmp_path)
        before.memory = remembered()
        await before.keep_memory(NOW.timestamp())
        learnings = Learnings(db, AuditLog(tmp_path / "learn-audit"))
        await learnings.load()
        nothing = cast(Any, None)
        after = Planner(
            db,
            Values(db),
            nothing,
            nothing,
            nothing,
            nothing,
            AuditLog(tmp_path / "a"),
            learnings=learnings,
        )
        await after.restore_memory(NOW.timestamp() + 60)
        assert after.optimizer is not None
        assert after.optimizer.drift is after.memory.drift
        assert after.optimizer.drift == {CS: 0.4}


async def test_the_short_cycle_guard_airing_and_waits_outlast_a_restart(tmp_path: Path) -> None:
    """When the compressor last stopped, rooms seen aired, settings the pump didn't keep and
    effects waited for: within the hour all of it; after a longer stop, not the waits."""
    t = NOW.timestamp()
    stored = Memory(
        stopped=t - 300,
        aired={"room.hall/temperature": t - 600},
        not_retained={'pump:hp1/cs1/heating.offset set {"value": 2}': t + 1000},
        effects=[Effect("pump:hp1/dhw/boost", "boost now, as asked", NOW, 900.0)],
    )
    async with await Database.open(tmp_path / "t.db") as db:
        before = planner(db, tmp_path)
        before.memory = stored
        await before.keep_memory(t)
        after = planner(db, tmp_path)
        await after.restore_memory(t + 120)
        assert after.memory == stored
        later = planner(db, tmp_path)
        await later.restore_memory(t + FRESH_S + 60)
        assert later.memory.effects == []  # a wait a stop ended isn't evaluated
        assert later.memory.stopped == t - 300
        assert later.memory.aired == stored.aired


async def test_an_ordinary_charge_isnt_taken_for_the_periodic_increase(tmp_path: Path) -> None:
    """After a charge in a warmer mode, the top stands well above economy's stop: the
    periodic increase is seen only from the charge sensor at its own stop."""

    def sit(at: datetime, tank: Tank) -> Situation:
        return Situation(
            now=at,
            zone=UTC,
            force=Resolver([], {}, Calendar("UTC")).in_force(at),
            ahead={},
            deadlines=[],
            caps=Capabilities(tanks=frozenset({TANK})),
            prices=[],
            rooms=[],
            tanks={TANK: tank},
            settings={},
        )

    economy = Tank(TANK, 48.5, 41.0, 45.0, charge=44.0, periodic_stop=55.0)
    async with await Database.open(tmp_path / "t.db") as db:
        p = planner(db, tmp_path)
        await p._observe(sit(NOW, economy))
        assert p.memory.periodic == {}
        periodic = Tank(TANK, 59.5, 41.0, 45.0, charge=54.5, periodic_stop=55.0)
        await p._observe(sit(NOW + timedelta(hours=1), periodic))
        assert p.memory.periodic == {TANK: NOW + timedelta(hours=1)}


async def test_the_offset_stays_within_three_steps_behind_plain_nibegw(tmp_path: Path) -> None:
    """Behind a gateway with no fail-safe timeout, both planners see the offset's range as
    the household's own offset, what it is restored to, give or take three steps, within the
    setting's own: a value left behind is a few degrees of water. Behind the fail-safe
    timeout, the gateway restores it, and the setting's own range is the only limit."""
    from types import SimpleNamespace

    from settingfake import SETTINGS

    from thermaestro.cap.model import Envelope
    from thermaestro.core.executor import Claim
    from thermaestro.store import Control

    offset = SETTINGS[0].model_copy(update={"path": "hp1/cs1/heating.offset"})
    ref = "dev:hp1/cs1/heating.offset"
    async with await Database.open(tmp_path / "t.db") as db:
        p = planner(db, tmp_path)
        p._values.add(
            "dev",
            Envelope(
                point="hp1/x.fake.offset",
                value=-8,
                t_observed=NOW,
                t_received=NOW,
                quality="good",
                source="measured",
            ),
        )
        p._executor = cast(Any, SimpleNamespace(claims={}))
        found = p._setting_state("dev", ref, offset, Control())
        assert (found.low, found.high) == (-10, -5)  # found at -8: no lower than the setting's
        claimed = Claim(ref, NOW.timestamp(), -4, "control", last=-6)
        p._executor = cast(Any, SimpleNamespace(claims={ref: claimed}))
        found = p._setting_state("dev", ref, offset, Control())
        assert (found.low, found.high, found.current) == (-7, -1, -6)
        assert not found.failsafe
        assert found.changed
        found = p._setting_state("dev", ref, offset, Control(), failsafe=True)
        assert (found.low, found.high, found.current) == (-10, 10, -6)
        assert found.failsafe
        other = SETTINGS[0]  # not a heating offset: its own range
        found = p._setting_state("dev", "dev:hp1/offset", other, Control())
        assert (found.low, found.high) == (-10, 10)
        # In Shadow, the offset in place is Shadow's own: as found until it would have
        # changed it, not what another program has the device at meanwhile (-8).
        shadow = Claim(ref, NOW.timestamp(), -4, "shadow")
        p._executor = cast(Any, SimpleNamespace(claims={ref: shadow}))
        assert p._setting_state("dev", ref, offset, Control()).current == -4
        shadow.last = -6
        assert p._setting_state("dev", ref, offset, Control()).current == -6
        # In Active, as found means the device shows it: what it shows is in place.
        active = Claim(ref, NOW.timestamp(), -4, "control")
        p._executor = cast(Any, SimpleNamespace(claims={ref: active}))
        assert p._setting_state("dev", ref, offset, Control()).current == -8
        p._executor = cast(Any, SimpleNamespace(claims={}))
        assert p._setting_state("dev", ref, offset, Control()).current == -8


async def test_a_pause_restores_a_change_whose_answer_was_lost(tmp_path: Path) -> None:
    """The offset was sent +3 and the answer lost: the device last read as found, and may
    have it yet. A pause restores it, by what is stored, not by what was read."""
    from types import SimpleNamespace

    from settingfake import SETTINGS
    from test_planner_rules import NOW as THEN
    from test_planner_rules import comfort_range, situation

    from thermaestro.cap.model import Envelope
    from thermaestro.core.executor import Claim
    from thermaestro.intents import kinds
    from thermaestro.planner import rules
    from thermaestro.store import Control

    offset = SETTINGS[0].model_copy(update={"path": "hp1/cs1/heating.offset"})
    ref = f"{CS}/heating.offset"
    async with await Database.open(tmp_path / "t.db") as db:
        p = planner(db, tmp_path)
        p._values.add(
            "pump",
            Envelope(
                point="hp1/x.fake.offset",
                value=0,
                t_observed=NOW,
                t_received=NOW,
                quality="good",
                source="measured",
            ),
        )
        lost = Claim(ref, NOW.timestamp(), 0, "control")
        lost.pending = {"op": "set", "params": {"value": 3}}
        restored: dict[bool, list[tuple[str, str]]] = {}
        for sent in (True, False):
            p._executor = cast(Any, SimpleNamespace(claims={ref: lost}))
            state = p._setting_state("pump", ref, offset, Control())
            assert (state.current, state.baseline) == (0, 0)
            until = THEN + timedelta(hours=2)
            pause = kinds.control_paused(until, principal="user:a", created=THEN)
            sit = situation([comfort_range(), pause], settings={ref: state})
            restored[sent] = [(d.setting, d.op) for d in rules.plan(sit)]
            lost.pending = None  # then: it never came, and nothing is changed
        assert restored == {True: [(ref, "restore")], False: []}
