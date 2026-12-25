"""From the plan to the settings: the offset's steps within the write budget, a tank's
charges and blocks, compressor starts at the pump's own pace, the auxiliary heater and a pool."""

from dataclasses import replace
from datetime import UTC, datetime

import pytest

from thermaestro.optimize import Auxiliary, ComfortRange, Deadline, Plan, Pool, Problem, Slot, Tank
from thermaestro.optimize.problem import PoolPlan, SystemPlan, TankPlan
from thermaestro.optimize.settings import Now, TankNow, decide, steps
from thermaestro.planner import reasons as R
from thermaestro.planner.model import SettingState

T0 = datetime(2026, 1, 12, 10, 0, tzinfo=UTC)
OFFSET = SettingState(
    "pump:hp1/cs1/heating.offset", "setting", low=-10, high=10, step=1, current=0, baseline=0
)
TANK = "pump:hp1/dhw"
BLOCK = SettingState(f"{TANK}/block", "block")
BOOST = SettingState(f"{TANK}/boost_once", "one_shot")


def test_the_offset_follows_the_plan_in_whole_steps() -> None:
    targets = [0.2] * 4 + [1.8] * 4 + [2.6] * 8
    found = steps(targets, 0, OFFSET, 2.0, 16)
    assert found[:4] == [0] * 4
    assert found[-1] == 2
    # Up a step at a time: a jump of two would run the pump's degree minutes deep.
    assert all(b - a <= 1 for a, b in zip([0, *found], found, strict=False))
    # A plan far above rises a step a slot through each between, not stuck where it is.
    assert steps([8.0] * 16, 0, OFFSET, 2.0, 16)[:3] == [1, 2, 3]
    assert steps([8.0] * 16, -10, OFFSET, 2.0, 16)[:3] == [-9, -8, -7]
    # Half a step off is on it: the plan's numbers wandering between two steps don't move it.
    assert steps([0.4, 0.6, 0.45, 0.55] * 4, 0, OFFSET, 2.0, 16) == [0] * 16


def test_a_step_a_little_off_the_plan_is_put_right() -> None:
    """Most of a step off the plan, the offset is moved, though four hours of the miss cost
    less than a change: it would stay as long again past them, and round after round."""
    targets = [-0.3] * 4 + [-0.2] * 8 + [-0.1] * 4
    assert steps(targets, -1, OFFSET, 2.0, 6)[0] == 0


def test_with_little_budget_left_the_offset_changes_less() -> None:
    wandering = [0.0] * 6 + [3.0] * 10
    free = steps(wandering, 0, OFFSET, 2.0, 16)
    tight = steps(wandering, 0, OFFSET, 2.0, 1)
    changes = sum(1 for a, b in zip([0, *tight], tight, strict=False) if a != b)
    assert changes <= 1
    assert sum(1 for a, b in zip([0, *free], free, strict=False) if a != b) > changes


def tank(**kw: object) -> Tank:
    base = Tank(TANK, 47.0, 0.21, 0.01, (0.0,) * 16, 55.0, 0.47, 1.6, minimum=40.0)
    return replace(base, **kw)  # type: ignore[arg-type]


def problem(t: Tank) -> Problem:
    slots = tuple(Slot(T0.timestamp() + 900 * j, price=0.5) for j in range(16))
    return Problem(slots, tanks=(t,), price=True)


def planned(share: list[float]) -> Plan:
    return Plan(True, tanks={TANK: TankPlan(TANK, share, [50.0] * len(share))})


def now(**kw: object) -> Now:
    base = Now(
        T0,
        UTC,
        {BLOCK.ref: BLOCK, BOOST.ref: BOOST},
        tanks={TANK: TankNow(48.0, 40.0, False)},
        shifting=True,
        compressor_on=True,
    )
    return replace(base, **kw)  # type: ignore[arg-type]


def test_a_charge_the_plan_makes_now_is_started() -> None:
    t = tank(deadlines=(Deadline(slot=7, at_least=52.0, rank=3),))
    [d] = decide(planned([1.0] + [0.0] * 15), problem(t), now())
    assert (d.setting, d.op, d.rank) == (BOOST.ref, "start", 3)
    assert d.reason.startswith("hot water 52 °C by 12:00: the plan charges now")


def test_the_charges_the_pump_starts_are_blocked_until_the_plan_charges() -> None:
    [d] = decide(planned([0.0] * 8 + [1.0] + [0.0] * 7), problem(tank()), now())
    assert (d.setting, d.op) == (BLOCK.ref, "activate")
    assert d.reason == (
        "the plan: the hot-water charges the pump starts by itself are blocked; it charges at 12:00"
    )
    assert d.said == ((R.BLOCK_PLANNED, {"when": "12:00"}),)  # each reader's language
    blocked = now(settings={BLOCK.ref: replace(BLOCK, active=True), BOOST.ref: BOOST})
    # For price alone, it is released and the pump charges by itself: no charge is started.
    found = decide(planned([0.6] + [0.0] * 15), problem(tank()), blocked)
    assert [(d.setting, d.op) for d in found] == [(BLOCK.ref, "release")]
    # Active until the plan charges within the slot after; once released, activated again only
    # while nothing is planned for an hour.
    assert decide(planned([0.0] * 3 + [1.0] + [0.0] * 12), problem(tank()), blocked) == []
    assert decide(planned([0.0] * 3 + [1.0] + [0.0] * 12), problem(tank()), now()) == []
    # With shifting by price off or no prices, the pump's built-in thermostat applies.
    assert decide(planned([0.0] * 16), problem(tank()), now(shifting=False)) == []


def test_a_charge_the_plan_makes_for_price_is_the_block_released_where_the_tank_has_room() -> None:
    blocked = {BLOCK.ref: replace(BLOCK, active=True), BOOST.ref: BOOST}
    soon = planned([0.6] + [0.0] * 15)
    room = decide(soon, problem(tank()), now(settings=blocked))
    assert [(d.setting, d.op) for d in room] == [(BLOCK.ref, "release")]
    # The charge sensor at the mode's own start: a release would start nothing, so it holds.
    full = now(settings=blocked, tanks={TANK: TankNow(52.0, 40.0, False, room=False)})
    assert decide(soon, problem(tank()), full) == []
    # Not held, and a charge planned within the hour but no room: held off till there is.
    free = now(tanks={TANK: TankNow(52.0, 40.0, False, room=False)})
    assert [(d.setting, d.op) for d in decide(soon, problem(tank()), free)] == [
        (BLOCK.ref, "activate")
    ]


def test_a_block_active_the_longest_is_released_and_not_activated_again_until_a_charge() -> None:
    spent = {TANK: TankNow(48.0, 40.0, False, spent=True)}
    blocked = now(settings={BLOCK.ref: replace(BLOCK, active=True), BOOST.ref: BOOST}, tanks=spent)
    # The plan would hold on: nothing is planned for hours.
    found = decide(planned([0.0] * 16), problem(tank()), blocked)
    assert [(d.setting, d.op, d.reason) for d in found] == [
        (BLOCK.ref, "release", "blocked long enough: the pump may charge again")
    ]
    # A limit kept, not price: ranked to survive a spent write budget (rank 3 at most).
    assert found[0].rank <= 3
    assert decide(planned([0.0] * 16), problem(tank()), now(tanks=spent)) == []


def test_behind_plain_nibegw_a_block_keeps_the_wider_margin() -> None:
    """4 °C above the minimum: behind the fail-safe timeout the plan's block is activated,
    behind plain NibeGW, where nothing restores the start, it isn't."""
    nothing = planned([0.0] * 16)
    low = {TANK: TankNow(44.0, 40.0, False)}
    assert decide(nothing, problem(tank()), now(tanks=low)) == []
    timed = {BLOCK.ref: replace(BLOCK, failsafe=True), BOOST.ref: BOOST}
    found = decide(nothing, problem(tank()), now(settings=timed, tanks=low))
    assert [(d.setting, d.op) for d in found] == [(BLOCK.ref, "activate")]


def test_near_its_minimum_every_hold_goes_whatever_the_plan() -> None:
    blocked = now(
        settings={BLOCK.ref: replace(BLOCK, active=True), BOOST.ref: BOOST},
        tanks={TANK: TankNow(39.5, 40.0, False)},
    )
    found = decide(planned([0.0] * 16), problem(tank()), blocked)
    assert [(d.op, d.rank) for d in found] == [("release", 1), ("start", 1)]


def test_a_boost_asked_for_now_is_triggered_whatever_the_plan() -> None:
    """The plan charges only for deadlines; a boost now, asked by the household, is carried
    out at once, a block on the pump's charges released for it."""
    blocked = now(
        settings={BLOCK.ref: replace(BLOCK, active=True), BOOST.ref: BOOST},
        boosts={TANK: 2},
    )
    found = decide(planned([0.0] * 16), problem(tank()), blocked)
    assert [(d.setting, d.op, d.rank, d.reason) for d in found] == [
        (BLOCK.ref, "release", 2, "boost now, as asked"),
        (BOOST.ref, "start", 2, "boost now, as asked"),
    ]
    # Already charging: nothing more to ask, and nothing blocked for price meanwhile.
    charging = now(boosts={TANK: 2}, tanks={TANK: TankNow(48.0, 40.0, True)})
    assert decide(planned([0.0] * 16), problem(tank()), charging) == []


SHOULD = (Deadline(slot=7, at_least=52.0, rank=4),)


def test_starts_stay_at_the_pumps_own_pace() -> None:
    standing = now(compressor_on=False, stopped_s=3600.0, starts_today=20, pace=24.0)
    # By 10:00 the pump on its own would have started ten times, not twenty: a charge for
    # a deadline that should be met, not must, waits for the compressor to run.
    found = decide(planned([1.0] + [0.0] * 15), problem(tank(deadlines=SHOULD)), standing)
    assert [d.op for d in found] == []
    # A must deadline doesn't wait.
    urgent = tank(deadlines=(Deadline(slot=3, at_least=52.0, rank=3),))
    assert [d.op for d in decide(planned([1.0] + [0.0] * 15), problem(urgent), standing)] == [
        "start"
    ]
    # Nor does a compressor already running: no start to count.
    running = replace(standing, compressor_on=True, stopped_s=None)
    should = problem(tank(deadlines=SHOULD))
    assert [d.op for d in decide(planned([1.0] + [0.0] * 15), should, running)] == ["start"]


def test_a_compressor_that_just_stopped_isnt_started_for_price() -> None:
    just = now(compressor_on=False, stopped_s=300.0)
    assert decide(planned([1.0] + [0.0] * 15), problem(tank(deadlines=SHOULD)), just) == []


def test_the_auxiliary_is_kept_off_where_the_plan_needs_none() -> None:
    stop = SettingState(
        "pump:hp1/auxiliary/stop_temp", "setting", low=-30, high=10, step=1, current=5, baseline=5
    )
    p = Problem(
        (Slot(T0.timestamp()),) * 4, auxiliary=Auxiliary(kw=6.0, policy="when_needed"), price=True
    )
    plan = Plan(True, systems={"pump:hp1/cs1": SystemPlan("pump:hp1/cs1", auxiliary_kw=[0.0])})
    [d] = decide(plan, p, now(settings={stop.ref: stop}))
    # At -15 °C, not the setting's lowest: left there, it still helps in real cold.
    assert (d.op, d.params) == ("set", {"value": -15})
    assert decide(plan, p, now(settings={stop.ref: replace(stop, current=-15)})) == []
    used = Plan(True, systems={"pump:hp1/cs1": SystemPlan("pump:hp1/cs1", auxiliary_kw=[2.0])})
    off = replace(stop, current=-15)
    [d] = decide(used, p, now(settings={stop.ref: off}))
    assert d.op == "restore"
    # Left to the pump, as the household chose.
    pump = replace(p, auxiliary=Auxiliary(kw=6.0, policy="pump"))
    assert decide(plan, pump, now(settings={stop.ref: stop})) == []


def test_the_auxiliarys_power_with_an_unknown_change_is_restored() -> None:
    """It reads as found, but a change of it may yet take: restored all the same."""
    power = SettingState(
        "pump:hp1/auxiliary/max_power", "setting", low=0, high=9, step=1, current=9, baseline=9
    )
    p = Problem((Slot(T0.timestamp()),) * 4, auxiliary=Auxiliary(kw=6.0, policy="pump"))
    plan = Plan(True, systems={"pump:hp1/cs1": SystemPlan("pump:hp1/cs1", auxiliary_kw=[0.0])})
    assert decide(plan, p, now(settings={power.ref: power})) == []
    [d] = decide(plan, p, now(settings={power.ref: replace(power, changed=True)}))
    assert (d.setting, d.op) == (power.ref, "restore")


def test_a_pool_heats_when_the_plan_heats_it() -> None:
    scope = "pump:hp1/pool1"
    start = SettingState(f"{scope}/start_temp", "setting", low=5, high=35, step=0.5, current=22)
    pool = Pool(scope, 25.0, 0.2, 0.002, (ComfortRange(24.0, 28.0),) * 16, 1.5)
    p = Problem(tuple(Slot(T0.timestamp() + 900 * j) for j in range(16)), pools=(pool,))
    heats = Plan(True, pools={scope: PoolPlan(scope, [1.0] + [0.0] * 15, [25.0] * 16)})
    [d] = decide(heats, p, now(settings={start.ref: start}, pools={scope: 25.0}))
    assert d.params == {"value": pytest.approx(25.5)}
    rests = Plan(True, pools={scope: PoolPlan(scope, [0.0] * 16, [25.0] * 16)})
    [d] = decide(rests, p, now(settings={start.ref: start}, pools={scope: 25.0}))
    assert d.params == {"value": 24.0}


def test_a_room_outside_its_comfort_range_is_never_stepped_away_from() -> None:
    from thermaestro.learn.house import Fit, HouseModel
    from thermaestro.learn.pump import Water
    from thermaestro.optimize import Room, System
    from thermaestro.optimize.problem import SystemPlan

    fit = Fit(0.3, 0.1, 0.0, 0.0, 0.0, 0.2, 1, 0, 0.1)
    system = System(
        "pump:hp1/cs1",
        HouseModel((fit,), 0, 0.1),
        Water(28.0, -0.5, 2.0, 2.0, 0),
        0.3,
        -10,
        10,
        0,
        20.0,
        (28.0,),
        (Room("room:r1", 0.0, (ComfortRange(20.5, 22.0),) * 4),),
        0.5,
        1.5,
    )
    p = Problem(tuple(Slot(T0.timestamp() + 900 * j) for j in range(16)), systems=(system,))
    lower = Plan(
        True, systems={system.scope: SystemPlan(system.scope, offset=[-2.0] * 4, room=[21.0] * 4)}
    )
    cold = now(settings={OFFSET.ref: OFFSET}, rooms_below={system.scope: "Bedroom"})
    assert decide(lower, p, cold) == []
    warm = now(settings={OFFSET.ref: OFFSET}, rooms_above={system.scope: "Bedroom"})
    higher = Plan(
        True, systems={system.scope: SystemPlan(system.scope, offset=[2.0] * 4, room=[21.0] * 4)}
    )
    assert decide(higher, p, warm) == []
    assert [d.params for d in decide(lower, p, warm)] == [{"value": -2}]  # lowered at once
    # Each reason says what the change does, from the offset in place: a room's state alone
    # no longer says "more heat" or "less heat".
    [lowered] = decide(lower, p, warm)
    assert lowered.reason == (
        "Bedroom is above its comfort range; a little less heat (heating offset 0 → -2)"
    )
    assert lowered.said == (
        (R.ROOM_ABOVE, {"room": "Bedroom"}),
        (R.LITTLE_LESS, {"now": "0", "value": "-2"}),
    )
    [raised] = decide(higher, p, cold)
    up = raised.params["value"]
    assert isinstance(up, int | float)
    assert up > 0
    assert raised.reason == (
        f"Bedroom is below its comfort range; a little more heat (heating offset 0 → +{up:g})"
    )
    for plan, way in ((higher, "more"), (lower, "less")):
        [d] = decide(plan, p, now(settings={OFFSET.ref: OFFSET}))
        asked = d.params["value"]
        assert d.reason == (
            f"keeping the rooms near 21 °C; a little {way} heat (heating offset 0 → {asked:+g})"
        )
    # One decision moves it at most three steps, as the rules' do: the rest the next rounds.
    # Up, it rises a step a slot anyway, and a plan far above is still followed.
    for far, first in ((-8.0, -3), (8.0, 1)):
        plan = Plan(
            True,
            systems={system.scope: SystemPlan(system.scope, offset=[far] * 4, room=[21.0] * 4)},
        )
        [d] = decide(plan, p, now(settings={OFFSET.ref: OFFSET}))
        assert d.params == {"value": first}
        assert d.reason.endswith(f"heating offset 0 → {first:+g})")
