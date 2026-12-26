"""The planner's rules, one situation at a time: what each asks of the settings, and why."""

from dataclasses import replace
from datetime import UTC, datetime, time, timedelta

import pytest

from thermaestro.intents import (
    PRIORITY_ORDER,
    Calendar,
    Capabilities,
    Intent,
    Preset,
    Resolver,
    kinds,
)
from thermaestro.planner import (
    Decision,
    GridLimit,
    Memory,
    Price,
    RoomReading,
    SettingState,
    Situation,
    Tank,
    rules,
)
from thermaestro.planner import reasons as R
from thermaestro.planner.model import PRICE_RANK, SLOT, english

NOW = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
BEFORE = NOW - timedelta(days=2)
CS = "pump:hp1/cs1"
ROOM = "room:living"
TANK = "pump:hp1/dhw"
OFFSET = f"{CS}/heating.offset"
BLOCK = f"{TANK}/block"
BOOST = f"{TANK}/boost_once"
PRESETS = {
    "day": Preset(id="day", name="Day", scope=CS, low=20.5, high=22.0),
    "wide": Preset(id="wide", name="Wide", scope=CS, low=20.0, high=23.0),
    "tank": Preset(id="tank", name="Tank", scope=TANK, top=50.0),
}
CAPS = Capabilities(
    systems=frozenset({CS}),
    rooms={ROOM: CS},
    offset=frozenset({CS}),
    tanks=frozenset({TANK}),
    block=frozenset({TANK}),
    prices=True,
)


def who(**kw: object) -> dict[str, object]:
    return {"principal": "user:a", "created": BEFORE, **kw}


def comfort_range(preset: str = "day") -> Intent:
    return kinds.comfort_range(CS, [(preset, ((), None, None))], principal="user:a", created=BEFORE)


def price_on() -> Intent:
    return kinds.priority_order(
        order=PRIORITY_ORDER, price=True, principal="user:a", created=BEFORE
    )


def minimum(temp: float = 40.0) -> Intent:
    return kinds.hot_water_minimum(TANK, temp, principal="user:a", created=BEFORE)


def prices(cheap_now: bool | None = None) -> list[Price]:
    """A day of prices around now: expensive mornings and evenings, cheap nights and early
    afternoons; now itself (noon) cheap, expensive or ordinary as asked."""
    out = []
    t = NOW - timedelta(hours=12)
    while t < NOW + timedelta(hours=24):
        hour = t.hour
        value = 1.0 + (0.8 if hour in (7, 8, 17, 18, 19) else 0.0) - (0.5 if hour < 5 else 0.0)
        value -= 0.4 if 13 <= hour < 16 else 0.0
        if t == NOW and cheap_now is not None:
            value = 0.2 if cheap_now else 2.5
        out.append(Price(t, value))
        t += SLOT
    return out


def situation(
    intents: list[Intent],
    *,
    temp: float | None = 21.25,
    age_s: float = 60.0,
    price: list[Price] | None = None,
    top: float = 48.0,
    charge: float | None = None,
    start: float = 45.0,
    settings: dict[str, SettingState] | None = None,
    memory: Memory | None = None,
    **kw: object,
) -> Situation:
    resolver = Resolver(intents, PRESETS, Calendar("UTC"), {ROOM: CS})
    force = resolver.in_force(NOW)
    return Situation(
        now=NOW,
        zone=UTC,
        force=force,
        ahead={},
        deadlines=resolver.deadlines(NOW, NOW + timedelta(hours=36)),
        caps=CAPS,
        prices=prices() if price is None else price,
        rooms=[RoomReading(ROOM, CS, temp, age_s, 3600.0)],
        tanks={TANK: Tank(TANK, top, start, start + 5.0, charge=charge)},
        settings=settings
        if settings is not None
        else {
            OFFSET: SettingState(OFFSET, "setting", -10, 10, 1, current=0, baseline=0),
            BLOCK: SettingState(BLOCK, "block", failsafe=True),
            BOOST: SettingState(BOOST, "one_shot"),
        },
        memory=memory or Memory(),
        **kw,  # type: ignore[arg-type]
    )


def offset(decisions: list[Decision]) -> Decision:
    return next(d for d in decisions if d.setting == OFFSET)


def value(decision: Decision) -> float:
    found = decision.params["value"]
    assert isinstance(found, int | float)
    return float(found)


# --- prices -------------------------------------------------------------------------------


def test_the_price_signal() -> None:
    assert rules.signal(prices(cheap_now=True), NOW) == 1.0
    assert rules.signal(prices(cheap_now=False), NOW) == -1.0
    assert rules.signal([], NOW) is None
    flat = [replace(p, value=1.0) for p in prices()]
    assert rules.signal(flat, NOW) == 0.0


def test_a_shift_by_rank_nets_out() -> None:
    series = prices()
    day = [NOW + i * SLOT for i in range(96)]
    shifts = [round(2 * (rules.rank_signal(series, t, timedelta(hours=12)) or 0.0)) for t in day]
    assert max(shifts) == 2
    assert min(shifts) == -2
    assert abs(sum(shifts)) <= 12  # about as many raised as lowered


def test_the_cheapest_start_before_a_deadline() -> None:
    series = prices()
    deadline = NOW.replace(hour=23)
    start = rules.cheapest_start(series, NOW, deadline, 3600)
    assert start == NOW.replace(hour=13)


# --- heating ------------------------------------------------------------------------------


def test_a_cold_room_gets_more_heat_first() -> None:
    d = offset(rules.plan(situation([comfort_range()], temp=19.5)))
    assert value(d) > 0
    assert d.rank == 2  # comfort's low edge
    assert "below its 20.5 °C" in d.reason


def test_cheap_hours_aim_high_in_the_comfort_range_and_expensive_ones_low() -> None:
    wide = comfort_range("wide")
    cheap = offset(
        rules.plan(situation([wide, price_on()], temp=21.5, price=prices(cheap_now=True)))
    )
    expensive = offset(
        rules.plan(situation([wide, price_on()], temp=21.5, price=prices(cheap_now=False)))
    )
    assert value(cheap) > value(expensive)
    assert cheap.rank == expensive.rank == PRICE_RANK
    assert "cheap hours" in cheap.reason
    assert "expensive hours" in expensive.reason


def test_without_a_priority_order_price_moves_nothing() -> None:
    cheap = offset(rules.plan(situation([comfort_range()], price=prices(cheap_now=True))))
    expensive = offset(rules.plan(situation([comfort_range()], price=prices(cheap_now=False))))
    assert cheap.params == expensive.params


def test_an_old_reading_counts_less() -> None:
    fresh = offset(rules.plan(situation([comfort_range()], temp=19.5, age_s=60)))
    old = offset(rules.plan(situation([comfort_range()], temp=19.5, age_s=2700)))
    assert 0 < value(old) < value(fresh)


def test_no_fresh_room_puts_the_offset_back() -> None:
    changed = SettingState(OFFSET, "setting", -10, 10, 1, current=3, baseline=0)
    found = rules.plan(situation([comfort_range()], temp=None, settings={OFFSET: changed}))
    assert [(d.setting, d.op) for d in found] == [(OFFSET, "restore")]
    assert rules.plan(situation([comfort_range()], temp=None)) == []  # as found already


def test_quiet_hours_raise_nothing_unless_a_room_is_cold() -> None:
    quiet = kinds.quiet_hours([((), None, None)], principal="user:a", created=BEFORE)
    warm = offset(
        rules.plan(
            situation([comfort_range("wide"), price_on(), quiet], temp=21.5, price=prices(True))
        )
    )
    assert value(warm) <= 0
    assert "quiet hours" in warm.reason
    cold = offset(rules.plan(situation([comfort_range(), quiet], temp=19.0)))
    assert value(cold) > 0


def test_the_heating_stop_leaves_the_offset_to_the_pump() -> None:
    changed = SettingState(OFFSET, "setting", -10, 10, 1, current=2, baseline=0)
    found = rules.plan(
        situation([comfort_range()], temp=19.0, settings={OFFSET: changed}, heating=False)
    )
    assert [(d.setting, d.op) for d in found] == [(OFFSET, "restore")]


def test_without_a_room_sensor_price_shifts_within_the_bound() -> None:
    shift = kinds.no_sensor_comfort_range(CS, steps=2, principal="user:a", created=BEFORE)
    no_rooms = replace(CAPS, rooms={})

    def at(cheap: bool) -> Decision:
        sit = situation([shift, price_on()], price=prices(cheap_now=cheap))
        return offset(rules.plan(replace(sit, rooms=[], caps=no_rooms)))

    assert value(at(True)) == 2
    assert value(at(False)) == -2
    # The reason says why, then what the change does to the house.
    assert at(True).reason == (
        "cheap hour, ahead of more expensive ones; a little more heat (heating offset 0 → +2)"
    )
    assert at(False).reason == (
        "expensive hour, made up in cheaper ones; a little less heat (heating offset 0 → -2)"
    )


def test_a_slow_system_without_a_room_sensor_heats_ahead_of_the_weather() -> None:
    shift = kinds.no_sensor_comfort_range(CS, steps=2, principal="user:a", created=BEFORE)
    no_rooms = replace(CAPS, rooms={})

    def at(intents: list[Intent], lead: int, cheap: bool = True) -> Decision:
        sit = situation(intents, price=prices(cheap_now=cheap))
        return offset(
            rules.plan(replace(sit, rooms=[], caps=no_rooms, lead={CS: (lead, -8.0, 9.0)}))
        )

    alone = at([shift], 2)
    assert value(alone) == 2
    assert "-8 °C expected in 9 hours" in alone.reason
    assert value(at([shift, price_on()], 2)) == 2  # within the household's bound
    assert value(at([shift, price_on()], 2, cheap=False)) == 0
    without = rules.plan(replace(situation([shift]), rooms=[], caps=no_rooms))
    assert not [d for d in without if d.setting == OFFSET and d.op == "set"]


def test_the_integral_builds_while_a_room_stays_cold() -> None:
    memory = Memory(last_round=NOW - timedelta(minutes=15))
    rules.plan(situation([comfort_range()], temp=20.0, memory=memory))
    first = memory.integral[CS]
    memory.last_round = NOW - timedelta(minutes=15)
    rules.plan(situation([comfort_range()], temp=20.0, memory=memory))
    assert memory.integral[CS] > first > 0


def test_a_room_leaving_its_range_unwinds_the_integral_step_by_step() -> None:
    """Outside its range, an integral pushing the wrong way is unwound one step a quarter
    hour, down to nothing: the offset climbs (or falls) back from where it is rather than
    jumping by all the integral held, as it did from -8 to +5 in one round."""
    quarter = NOW - timedelta(minutes=15)

    def asked(current: float, integral: float, temp: float) -> tuple[float, float]:
        settings = {OFFSET: SettingState(OFFSET, "setting", -10, 10, 1, current, baseline=0)}
        memory = Memory(last_round=quarter, integral={CS: integral})
        sit = situation([comfort_range()], temp=temp, settings=settings, memory=memory)
        return value(offset(rules.plan(sit))), memory.integral[CS]

    # Below the range: from -8, a step or two up, not to +1.
    found, integral = asked(-8, -8.0, 20.4)
    assert -8 < found <= -6
    assert -7.1 < integral < -6.5  # one step unwound, and the loop's own push
    # Above it: from +8, a step or two down.
    found, integral = asked(8, 8.0, 22.5)
    assert 6 <= found < 8
    assert 6.5 < integral < 7.1
    # Unwound to nothing, not past it: then the loop's own push alone.
    assert 0 < asked(0, -0.5, 20.4)[1] < 0.1
    assert -0.1 < asked(0, 0.5, 22.5)[1] < 0
    # Pushing the right way, it is kept: the room below its range, the integral up; above it,
    # down.
    assert asked(3, 3.0, 20.4)[1] > 3.0
    assert asked(-3, -3.0, 22.5)[1] < -3.0


def test_with_nothing_to_steer_by_the_offset_goes_back() -> None:
    """The rules raised the offset, then have nothing to steer it by: its only room watched
    only, with no shift by price set for it without a room sensor; or no comfort range in
    force for its rooms. It goes back to its restore value, not left where it was. A window
    open holds it meanwhile: the room comes back once it is shut."""
    raised = {OFFSET: SettingState(OFFSET, "setting", -10, 10, 1, current=2, baseline=0)}

    def offsets(sit: Situation) -> list[tuple[str, str]]:
        return [(d.op, d.reason) for d in rules.plan(sit) if d.setting == OFFSET]

    watched = replace(
        situation([comfort_range()], settings=raised),
        rooms=[RoomReading(ROOM, CS, 21.25, 60.0, 3600.0, steers=False)],
    )
    assert offsets(watched) == [("restore", english(((R.NOTHING_STEERS, {}),)))]
    unranged = situation([], settings=raised)
    assert offsets(unranged) == [("restore", english(((R.NO_COMFORT_RANGE, {}),)))]
    found = {OFFSET: SettingState(OFFSET, "setting", -10, 10, 1, current=0, baseline=0)}
    assert offsets(replace(watched, settings=found)) == []  # as found already
    airing = replace(
        situation([comfort_range()], settings=raised),
        rooms=[RoomReading(ROOM, CS, 19.0, 60.0, 3600.0, airing=True)],
    )
    assert offsets(airing) == []


def test_one_round_moves_the_offset_at_most_three_steps() -> None:
    """As after a restart, whose stop put the offset back to its restore value: the loop
    wants it ten steps away, and it walks there three steps a round, saying so."""

    def asked(current: float, integral: float, temp: float) -> Decision:
        settings = {OFFSET: SettingState(OFFSET, "setting", -10, 10, 1, current, baseline=5)}
        memory = Memory(integral={CS: integral})
        sit = situation([comfort_range()], temp=temp, settings=settings, memory=memory)
        return offset(rules.plan(sit))

    down = asked(5, -15.0, 22.5)  # the room above its range, the loop wanting -10
    assert value(down) == 2
    assert down.reason.endswith("much less heat (heating offset +5 → +2)")
    assert value(asked(2, -15.0, 22.5)) == -1  # the next round on
    up = asked(-8, 5.0, 19.0)  # below its range, wanting the top
    assert value(up) == -5
    assert up.reason.endswith("much more heat (heating offset -8 → -5)")
    assert value(asked(-10, -14.0, 22.5)) == -10  # within three: where it is wanted
    # Without a room sensor too: wanting -2 from +5, three steps.
    shift = kinds.no_sensor_comfort_range(CS, steps=2, principal="user:a", created=BEFORE)
    at_five = {OFFSET: SettingState(OFFSET, "setting", -10, 10, 1, current=5, baseline=0)}
    sit = situation([shift, price_on()], price=prices(cheap_now=False), settings=at_five)
    shifted = offset(rules.plan(replace(sit, rooms=[], caps=replace(CAPS, rooms={}))))
    assert value(shifted) == 2
    assert shifted.reason.endswith("much less heat (heating offset +5 → +2)")


def test_a_room_wavering_at_its_edge_doesnt_flip_the_offset() -> None:
    """Outside the range too, a change smaller than three quarters of a step isn't made: a
    room a little over its top edge, its reading wavering, keeps the offset where it is; a
    little further over, the offset comes down."""
    at_zero = {OFFSET: SettingState(OFFSET, "setting", -10, 10, 1, current=0, baseline=0)}

    def asked(temp: float) -> Decision:
        memory = Memory(integral={CS: 0.25})
        return offset(
            rules.plan(situation([comfort_range()], temp=temp, settings=at_zero, memory=memory))
        )

    held = asked(22.1)  # wants -0.6: less than three quarters of a step
    assert value(held) == 0
    assert held.reason.endswith("; the heating offset stays at 0")
    assert value(asked(22.3)) == -1  # wants -0.8


# --- hot water ----------------------------------------------------------------------------


def test_the_minimum_releases_a_hold_and_charges_below_it() -> None:
    blocked = {
        BLOCK: SettingState(BLOCK, "block", active=True),
        BOOST: SettingState(BOOST, "one_shot"),
    }
    near = rules.plan(situation([minimum(40.0)], top=41.5, settings=blocked))
    assert [(d.setting, d.op, d.rank) for d in near] == [(BLOCK, "release", 1)]
    below = rules.plan(situation([minimum(40.0)], top=39.0, settings=blocked))
    assert [(d.op, d.rank) for d in below] == [("release", 1), ("start", 1)]
    charging = rules.plan(situation([minimum(40.0)], top=39.0, settings=blocked, demand="dhw"))
    assert [d.op for d in charging] == ["release"]


def test_a_deadline_is_charged_for_in_its_cheapest_window() -> None:
    by = kinds.hot_water_by(TANK, [(50.0, (), time(23, 0))], **who())  # type: ignore[arg-type]
    series = prices()
    start = rules.cheapest_start(series, NOW, NOW.replace(hour=23), rules.CHARGE_S)
    assert start == NOW.replace(hour=13)
    early = rules.plan(situation([by], top=45.0, price=series))
    assert all(d.op != "start" for d in early)
    then = rules.plan(replace(situation([by], top=45.0, price=series), now=start))
    triggered = [d for d in then if d.op == "start"]
    assert len(triggered) == 1
    assert "hot water 50 °C by 23:00: the cheapest time before it" in triggered[0].reason


def test_the_grid_companys_limit_holds_a_charge_back() -> None:
    by = kinds.hot_water_by(TANK, [(50.0, (), time(23, 0))], **who())  # type: ignore[arg-type]
    series = prices()
    start = rules.cheapest_start(series, NOW, NOW.replace(hour=23), rules.CHARGE_S)
    assert start is not None
    sit = replace(situation([by], top=45.0, price=series), now=start, house_kw=4.0)
    assert any(d.op == "start" for d in rules.plan(sit))
    limited = replace(sit, grid_limit=GridLimit(5.0, "A grid company: the subscribed power"))
    assert all(d.op != "start" for d in rules.plan(limited))  # 4 kW and a charge's 2 is over 5


def test_a_learned_draw_replaces_the_guess_under_a_limit() -> None:
    by = kinds.hot_water_by(TANK, [(50.0, (), time(23, 0))], **who())  # type: ignore[arg-type]
    series = prices()
    start = rules.cheapest_start(series, NOW, NOW.replace(hour=23), rules.CHARGE_S)
    assert start is not None
    sit = replace(situation([by], top=45.0, price=series), now=start, house_kw=4.0)
    limited = replace(sit, grid_limit=GridLimit(5.0, "A grid company: the subscribed power"))
    assert all(d.op != "start" for d in rules.plan(limited))  # 4 kW and the guess's 2 is over 5
    small = replace(limited, charge_kw=0.8)
    assert any(d.op == "start" for d in rules.plan(small))  # 4.8 kW isn't


def test_a_late_deadline_charges_at_once() -> None:
    by = kinds.hot_water_by(TANK, [(50.0, (), time(12, 45))], **who())  # type: ignore[arg-type]
    found = rules.plan(situation([by], top=44.0))
    assert [d.op for d in found if d.setting == BOOST] == ["start"]
    assert "starting now to make it" in next(d.reason for d in found if d.setting == BOOST)


def test_no_charge_where_the_tank_will_make_it() -> None:
    by = kinds.hot_water_by(TANK, [(45.0, (), time(13, 0))], **who())  # type: ignore[arg-type]
    assert all(d.op != "start" for d in rules.plan(situation([by], top=52.0)))


def test_the_periodic_increase_is_detected_by_its_own_stop_at_the_charge_sensor() -> None:
    # As on a pump whose mode changes in the day: after a charge in a warmer mode, economy's
    # stop of 45 °C and the top at 48.5 °C. That is no periodic increase.
    economy = Tank(TANK, 48.5, 41.0, 45.0, charge=44.0, periodic_stop=55.0)
    assert not rules.periodic_observed(economy)
    assert not rules.periodic_observed(replace(economy, charge=51.0))  # a luxury charge's end
    assert rules.periodic_observed(replace(economy, top=59.5, charge=54.5))
    # Without its own stop, or with one an ordinary charge reaches, it isn't detected at all.
    assert not rules.periodic_observed(replace(economy, charge=56.0, periodic_stop=None))
    assert not rules.periodic_observed(replace(economy, stop=54.0, charge=56.0))


def test_the_periodic_increase_makes_a_charge_needless() -> None:
    by = kinds.hot_water_by(TANK, [(50.0, (), time(12, 45))], **who())  # type: ignore[arg-type]
    memory = Memory(
        periodic={
            TANK: NOW - timedelta(days=7) + timedelta(minutes=30),
            f"{TANK}#before": NOW - timedelta(days=14) + timedelta(minutes=30),
        }
    )
    assert all(d.op != "start" for d in rules.plan(situation([by], top=44.0, memory=memory)))


def test_a_periodic_increase_the_pump_says_is_off_is_not_counted_on() -> None:
    """Remembered as due at 12:30, before a `must` time at 12:45, but the pump says the
    increase is off: the deadline is charged for now, as if none had been observed."""
    by = kinds.hot_water_by(TANK, [(50.0, (), time(12, 45))], **who())  # type: ignore[arg-type]
    memory = Memory(periodic={TANK: NOW - timedelta(days=7) + timedelta(minutes=30)})
    sit = situation([by], top=44.0, memory=memory)
    weekly = replace(sit, tanks={TANK: replace(sit.tanks[TANK], periodic_days=7.0)})
    assert all(d.op != "start" for d in rules.plan(weekly))
    off = replace(weekly, tanks={TANK: replace(weekly.tanks[TANK], periodic_on=False)})
    assert [d.op for d in rules.plan(off) if d.setting == BOOST] == ["start"]


def blocked(*, failsafe: bool = True) -> dict[str, SettingState]:
    return {
        BLOCK: SettingState(BLOCK, "block", active=True, failsafe=failsafe),
        BOOST: SettingState(BOOST, "one_shot"),
    }


def free(*, failsafe: bool = True) -> dict[str, SettingState]:
    return {
        BLOCK: SettingState(BLOCK, "block", failsafe=failsafe),
        BOOST: SettingState(BOOST, "one_shot"),
    }


def block(decisions: list[Decision]) -> list[tuple[str, int]]:
    return [(str(d.op), d.rank) for d in decisions if d.setting == BLOCK]


def test_a_low_price_period_is_the_cheapest_quarter_of_the_known_prices_around_now() -> None:
    assert rules.in_low_price(prices(cheap_now=True), NOW)
    assert not rules.in_low_price(prices(cheap_now=False), NOW)
    assert not rules.in_low_price(prices(), NOW)  # noon: an ordinary hour
    assert rules.in_low_price(prices(), NOW.replace(hour=14))  # the early afternoon's dip
    assert rules.in_low_price([], NOW) is None
    flat = [replace(p, value=1.0) for p in prices()]
    assert rules.in_low_price(flat, NOW)  # nothing is cheaper: as good a time as any


def test_the_block_holds_the_pumps_own_charges_off_by_default() -> None:
    intents = [minimum(40.0), price_on()]
    found = rules.plan(situation(intents, top=48.0, charge=44.0, settings=free()))
    assert block(found) == [("activate", PRICE_RANK)]
    assert "blocked until a cheap hour" in next(d.reason for d in found if d.setting == BLOCK)
    # Active, and no cheap hour now: it stays active, however long it has been.
    long_ago = Memory(blocked_since={TANK: NOW - timedelta(hours=9)})
    assert block(rules.plan(situation(intents, settings=blocked(), memory=long_ago))) == []


@pytest.mark.parametrize("failsafe", [True, False])
def test_a_block_that_may_not_be_in_place_is_activated_again_or_released(failsafe: bool) -> None:
    """Nothing can read it: wanted, it is asked for again, and not wanted, released."""
    intents = [minimum(40.0), price_on()]
    dear = prices(cheap_now=False)
    unsure = blocked(failsafe=failsafe)
    unsure[BLOCK] = replace(unsure[BLOCK], maybe_gone=True)
    wanted = situation(intents, top=48.0, charge=44.0, settings=unsure, price=dear)
    assert block(rules.plan(wanted)) == [("activate", PRICE_RANK)]
    cold = situation(intents, top=40.5, charge=38.0, settings=unsure, price=dear)
    assert block(rules.plan(cold)) == [("release", 1)]


def test_the_periodic_increase_must_run_at_most_seven_days_apart() -> None:
    intents = [minimum(40.0), price_on()]

    def pump_says(sit: Situation, **kw: object) -> Situation:
        return replace(sit, tanks={TANK: replace(sit.tanks[TANK], **kw)})  # type: ignore[arg-type]

    free_sit = situation(intents, top=48.0, charge=44.0, settings=free())
    weekly = pump_says(free_sit, periodic_on=True, periodic_days=7.0)
    assert block(rules.plan(weekly)) == [("activate", PRICE_RANK)]
    assert block(rules.plan(pump_says(free_sit, periodic_on=False))) == []
    assert block(rules.plan(pump_says(free_sit, periodic_days=14.0))) == []
    # Activated already: released at once, as protection.
    blocked_sit = situation(intents, top=48.0, charge=44.0, settings=blocked())
    off = rules.plan(pump_says(blocked_sit, periodic_on=False))
    assert block(off) == [("release", 1)]
    assert "periodic increase is off" in next(d.reason for d in off if d.setting == BLOCK)
    # Where the pump doesn't say, nothing is held against it.
    assert block(rules.plan(free_sit)) == [("activate", PRICE_RANK)]


def test_behind_the_fail_safe_timeout_only_the_minimums_own_margin_counts() -> None:
    intents = [minimum(40.0), price_on()]
    expensive = prices(cheap_now=False)
    # 3 °C above the minimum: blocked behind the timeout, which restores the block if
    # Thermaestro stops; behind plain NibeGW the 5 °C margin still applies.
    timeout = rules.plan(situation(intents, top=43.0, charge=42.5, settings=free()))
    assert block(timeout) == [("activate", PRICE_RANK)]
    plain = situation(intents, top=43.0, settings=free(failsafe=False), price=expensive)
    assert block(rules.plan(plain)) == []
    warmer = situation(intents, top=46.0, settings=free(failsafe=False), price=expensive)
    assert block(rules.plan(warmer)) == [("activate", PRICE_RANK)]


def test_a_cheap_hour_charges_where_the_tank_has_room() -> None:
    intents = [minimum(40.0), price_on()]
    cheap = prices(cheap_now=True)
    room = rules.plan(situation(intents, top=48.0, charge=42.0, settings=blocked(), price=cheap))
    assert block(room) == [("release", PRICE_RANK)]
    assert "a cheap hour: the tank charges" in next(d.reason for d in room if d.setting == BLOCK)
    assert all(d.setting != BOOST for d in room)  # the release starts it: no boost
    # The charge sensor at the mode's own start: the pump wouldn't charge, so it stays active.
    full = rules.plan(situation(intents, top=52.0, charge=45.0, settings=blocked(), price=cheap))
    assert block(full) == []


def test_the_room_is_the_current_modes_start() -> None:
    intents = [minimum(40.0), price_on()]
    cheap = prices(cheap_now=True)
    # Luxury: a start of 47 °C, so a charge sensor at 45 has room. Economy's 41 doesn't.
    luxury = situation(intents, charge=45.0, start=47.0, settings=blocked(), price=cheap)
    assert block(rules.plan(luxury)) == [("release", PRICE_RANK)]
    economy = situation(intents, charge=45.0, start=41.0, settings=blocked(), price=cheap)
    assert block(rules.plan(economy)) == []


def learned(sit: Situation, loss: float = 0.01, draws: float = 1.0) -> Situation:
    """The situation's tank with its standing loss and draws learned: `draws` °C off the
    top every hour from now."""
    tank = replace(sit.tanks[TANK], loss_per_h=loss, draws=(draws,) * 36)
    return replace(sit, tanks={TANK: tank})


def reason(decisions: list[Decision]) -> str:
    return next(d.reason for d in decisions if d.setting == BLOCK)


def test_planned_ahead_the_cheapest_charge_before_the_minimum() -> None:
    """48 °C falling 1.28 °C an hour reaches 42, its minimum's margin, at 16:45: the cheapest
    hour before then is 13:00, not noon's ordinary price."""
    intents = [minimum(40.0), price_on()]
    sit = learned(situation(intents, top=48.0, charge=42.0, settings=free()))
    assert rules.charge_ahead(sit, sit.tanks[TANK], 40.0, 3600.0) == (
        NOW.replace(hour=16, minute=45),
        NOW.replace(hour=13),
    )
    found = rules.plan(sit)
    assert block(found) == [("activate", PRICE_RANK)]
    assert reason(found).endswith("nears its minimum temperature starts at 13:00")
    # Active, at 13:00 it is released, and the pump charges.
    at_one = replace(
        learned(situation(intents, charge=42.0, settings=blocked())), now=NOW.replace(hour=13)
    )
    released = rules.plan(at_one)
    assert block(released) == [("release", PRICE_RANK)]
    assert reason(released).startswith("the cheapest time to charge before the hot water nears")
    # Noon isn't it, though it would be a cheap hour without the tank's models.
    assert block(rules.plan(learned(situation(intents, charge=42.0, settings=blocked())))) == []


def test_planned_ahead_the_charge_is_outside_quiet_hours() -> None:
    """13:00 to 14:00 quiet: the cheapest hour before 16:45 outside them starts at 14:00."""
    intents = [minimum(40.0), price_on()]
    sit = learned(situation(intents, top=48.0, charge=42.0, settings=free()))
    sit = replace(sit, quiet_ahead=frozenset({NOW.replace(hour=13)}))
    assert rules.charge_ahead(sit, sit.tanks[TANK], 40.0, 3600.0) == (
        NOW.replace(hour=16, minute=45),
        NOW.replace(hour=14),
    )


def test_quiet_hours_ahead_from_the_intents() -> None:
    quiet = kinds.quiet_hours([((), time(22), time(6))], principal="user:a", created=BEFORE)
    resolver = Resolver([quiet], PRESETS, Calendar("UTC"), {ROOM: CS})
    found = rules.quiet_hours(resolver, NOW)
    assert NOW.replace(hour=22) in found
    assert NOW.replace(hour=21) not in found
    assert (NOW + timedelta(days=1)).replace(hour=5) in found
    assert (NOW + timedelta(days=1)).replace(hour=6) not in found
    assert len(found) == 16  # two nights of eight hours


@pytest.mark.parametrize(("strength", "starts"), [("should", False), ("must", True)])
def test_a_should_times_charge_is_planned_outside_quiet_hours(strength: str, starts: bool) -> None:
    """The cheapest window before 23:00 is 13:00. Quiet then, a `should` time's charge waits
    for the cheapest outside it; a `must` time's doesn't."""
    by = kinds.hot_water_by(TANK, [(50.0, (), time(23, 0))], strength=strength, **who())  # type: ignore[arg-type]
    at_one = replace(situation([by], top=45.0), now=NOW.replace(hour=13))
    assert [d.op for d in rules.plan(at_one) if d.setting == BOOST] == ["start"]
    quiet = replace(at_one, quiet_ahead=frozenset({NOW.replace(hour=13)}))
    assert bool([d for d in rules.plan(quiet) if d.setting == BOOST]) is starts


FIRST_PRICE = (
    "must_deadlines",
    "price",
    "comfort_low",
    "should_deadlines",
    "comfort_high",
    "power_peak",
    "pools",
)


def price_first() -> Intent:
    return kinds.priority_order(order=FIRST_PRICE, price=True, principal="user:a", created=BEFORE)


def test_with_the_pumps_room_control_on_nothing_is_shifted_by_price() -> None:
    """The offset's precondition doesn't hold: no shifting, and every round says why."""
    on = {
        OFFSET: SettingState(
            OFFSET, "setting", -10, 10, 1, current=0, baseline=0, unmet=("cs1/x == 0",)
        )
    }
    found = rules.plan(situation([comfort_range(), price_on()], temp=20.0, settings=on))
    assert [(d.setting, d.op) for d in found] == [(OFFSET, "restore")]
    assert found[0].reason.startswith("the pump's built-in room control is on")


def test_a_should_time_below_price_is_met_only_where_the_price_allows() -> None:
    """A `should` time an hour off, the tank short: charged at once, unless the household
    put price above it; then only in a cheap hour."""
    by = kinds.hot_water_by(TANK, [(50.0, (), time(13, 0))], **who())  # type: ignore[arg-type]
    late = rules.plan(situation([by, price_on()], top=45.0))
    assert [d.op for d in late if d.setting == BOOST] == ["start"]
    below = rules.plan(situation([by, price_first()], top=45.0))
    assert [d for d in below if d.setting == BOOST] == []
    cheap = rules.plan(situation([by, price_first()], top=45.0, price=prices(cheap_now=True)))
    assert [d.op for d in cheap if d.setting == BOOST] == ["start"]


def test_a_comfort_range_below_price_isnt_kept_in_an_expensive_hour() -> None:
    expensive = prices(cheap_now=False)
    # A degree below its 20.5, the edge the expensive hour aims for: more heat, whatever
    # the price.
    kept = offset(rules.plan(situation([comfort_range(), price_on()], temp=19.5, price=expensive)))
    assert value(kept) > 0
    yielded = offset(
        rules.plan(situation([comfort_range(), price_first()], temp=19.5, price=expensive))
    )
    assert value(yielded) == 0
    assert yielded.reason.endswith(
        "comes after price: not warmed in an expensive hour; the heating offset stays at 0"
    )
    assert yielded.rank == 3  # price's place in that order


def rooms(sit: Situation, temps: dict[str, float]) -> Situation:
    """`sit` with these rooms instead, each in the climate system's comfort range."""
    return replace(
        sit, rooms=[RoomReading(f"room:{n}", CS, t, 60.0, 3600.0) for n, t in temps.items()]
    )


def test_one_cold_room_inside_its_range_doesnt_drive_the_house() -> None:
    """The loop steers by the median of the rooms' distances from their targets: a room
    inside its range but below its target (a sensor in a cold spot) doesn't raise the heat
    for a house whose other rooms sit at or above theirs. The day preset is 20.5 to 22: the
    target, with no price, 21.25."""
    sit = rooms(
        situation([comfort_range()]), {"stairs": 20.6, "hall": 21.25, "office": 21.5, "den": 22.0}
    )
    found = offset(rules.plan(sit))
    assert value(found) <= 0  # the stairs alone, 0.65 below its target, would have raised it
    assert found.reason.startswith("keeping hall near")


def test_a_room_below_its_low_edge_pulls_the_heat_up_on_its_own() -> None:
    """A room below its own low edge drives the heat, ranked as the low edge: the edges are
    the guarantees, whatever the median."""
    sit = rooms(situation([comfort_range()]), {"stairs": 19.5, "hall": 21.25, "office": 21.5})
    found = offset(rules.plan(sit))
    assert value(found) > 0
    assert found.rank == 2  # the low edge's rank
    assert found.reason.startswith("stairs is 19.5 °C, below its 20.5 °C")


def test_a_room_outside_its_range_is_never_moved_further_out() -> None:
    """With comfort before price, a room below its range is never given less heat, even in
    the most expensive hour, whose target is the low edge itself; nor one above it more in
    the cheapest. Placed after price, comfort yields to it (`..._isnt_kept_in_...`)."""
    # From two steps out, so that it is this guard that keeps it, not the dead band.
    raised = {OFFSET: SettingState(OFFSET, "setting", -10, 10, 1, current=2, baseline=0)}
    cold = situation(
        [comfort_range(), price_on()], temp=20.1, price=prices(cheap_now=False), settings=raised
    )
    kept = offset(rules.plan(cold))
    assert value(kept) >= 2  # 0.4 below the edge it aims for: 0 by itself, from +2
    assert kept.reason == (
        "living is 20.1 °C, below its 20.5 °C: the heat isn't lowered; the heating offset stays"
        " at +2"
    )
    lowered = {OFFSET: SettingState(OFFSET, "setting", -10, 10, 1, current=-2, baseline=0)}
    warm = situation(
        [comfort_range(), price_on()], temp=22.4, price=prices(cheap_now=True), settings=lowered
    )
    assert value(offset(rules.plan(warm))) <= -2  # 0.4 above the edge it aims for: from -2


def test_a_room_above_its_range_holds_the_heat_whatever_the_median() -> None:
    """In the cheapest hour two rooms just inside the range would raise the heat, steered by
    their median; a third above its range keeps it where it is, and the reason names it."""
    cheap = prices(cheap_now=True)
    sit = rooms(
        situation([comfort_range(), price_on()], price=cheap),
        {"hall": 20.6, "office": 20.7, "den": 22.4},
    )
    held = offset(rules.plan(sit))
    assert value(held) == 0
    assert held.reason == (
        "den is 22.4 °C, above its 22 °C: the heat isn't raised; the heating offset stays at 0"
    )
    assert held.rank == PRIORITY_ORDER.index("comfort_high") + 2
    # Without the den, the median raises it: the guard, not the target, held it.
    alone = rooms(situation([comfort_range(), price_on()], price=cheap), {"hall": 20.6})
    assert value(offset(rules.plan(alone))) > 0


def test_with_rooms_on_both_sides_of_the_range_the_edge_placed_first_decides() -> None:
    """One room below its range, another above: by default the low edge comes first, so the
    heat goes up and isn't lowered; with the high edge placed first, it isn't raised and may
    be lowered."""
    temps = {"hall": 19.5, "den": 22.4}
    raised = offset(rules.plan(rooms(situation([comfort_range(), price_on()]), temps)))
    assert value(raised) > 0
    assert raised.reason.startswith("hall is 19.5 °C, below its 20.5 °C")
    order = [o for o in PRIORITY_ORDER if o != "comfort_high"]
    order.insert(order.index("comfort_low"), "comfort_high")
    high_first = kinds.priority_order(
        order=tuple(order), price=True, principal="user:a", created=BEFORE
    )
    held = offset(rules.plan(rooms(situation([comfort_range(), high_first]), temps)))
    assert value(held) == 0
    assert held.reason == (
        "den is 22.4 °C, above its 22 °C: the heat isn't raised; the heating offset stays at 0"
    )
    # Both ways: from +2, the loop lowers it. The low edge first, the cold room holds it; the
    # high edge first, it doesn't.
    temps = {"hall": 20.4, "den": 22.4}
    plus_two = {OFFSET: SettingState(OFFSET, "setting", -10, 10, 1, current=2, baseline=0)}
    kept = offset(
        rules.plan(rooms(situation([comfort_range(), price_on()], settings=plus_two), temps))
    )
    assert value(kept) == 2
    assert kept.reason.startswith("hall is ")
    assert kept.reason.endswith(
        ", below its 20.5 °C: the heat isn't lowered; the heating offset stays at +2"
    )
    lowered = offset(
        rules.plan(rooms(situation([comfort_range(), high_first], settings=plus_two), temps))
    )
    assert value(lowered) < 2
    assert lowered.reason == f"den is 22.4 °C, above its 22 °C; {does(2, value(lowered))}"
    assert lowered.rank == order.index("comfort_high") + 2


def signed(offset: float) -> str:
    """An offset as a reason shows it."""
    if offset == 0:
        return "0"
    return f"+{offset:g}" if offset > 0 else f"-{-offset:g}"


def does(before: float, after: float) -> str:
    """What a heating reason says a change from `before` to `after` does, in steps of 1."""
    if after == before:
        return f"the heating offset stays at {signed(after)}"
    size = "much" if abs(after - before) >= 3 else "a little"
    way = "more" if after > before else "less"
    return f"{size} {way} heat (heating offset {signed(before)} → {signed(after)})"


@pytest.mark.parametrize(
    ("before", "after", "said"),
    [
        (-1, -2, "a little less heat (heating offset -1 → -2)"),
        (-4, 5, "much more heat (heating offset -4 → +5)"),
        (3, 5, "a little more heat (heating offset +3 → +5)"),
        (2, -1, "much less heat (heating offset +2 → -1)"),
        (0, 0, "the heating offset stays at 0"),
        (-2.5, -2.5, "the heating offset stays at -2.5"),
    ],
)
def test_what_a_change_does_is_said_in_plain_words(before: float, after: float, said: str) -> None:
    """A little or much, by the setting's steps (three or more is much), more or less heat,
    and the offsets signed as a pump's display shows them."""
    assert english((R.effect(before, after, 1),)) == said
    # In steps of a half, three of them are 1.5.
    assert english((R.effect(0, 1.5, 0.5),)).startswith("much more heat")
    assert english((R.effect(0, 1, 0.5),)).startswith("a little more heat")


def test_a_heating_reason_says_which_way_the_offset_goes() -> None:
    """With the room above its range placed after price, the loop may raise the offset from
    the one before (in Shadow, the one Shadow would have in place) while the room is above its
    range: the room's state no longer says "less heat" by itself, and what the change does
    is said from the offset before. From every offset before, it agrees with the value
    asked."""
    order = [o for o in PRIORITY_ORDER if o != "price"]
    order.insert(order.index("comfort_high"), "price")
    price_above = kinds.priority_order(
        order=tuple(order), price=True, principal="user:a", created=BEFORE
    )
    seen = set()
    expensive = prices(cheap_now=False)  # not a cheap hour, where price may keep it from falling
    for before in range(-6, 10):
        settings = {OFFSET: SettingState(OFFSET, "setting", -10, 10, 1, current=before, baseline=5)}
        sit = situation([comfort_range(), price_above], price=expensive, settings=settings)
        sit = rooms(sit, {"den": 22.4})
        found = offset(rules.plan(sit))
        asked = value(found)
        assert found.reason == f"den is 22.4 °C, above its 22 °C; {does(before, asked)}"
        seen.add((asked > before, asked < before))
    # Raised while the room is above its range: said as more heat, not less.
    assert (True, False) in seen


def test_a_room_inside_its_range_says_what_the_change_does_too() -> None:
    """Cheap hours steer a room toward the top of its range, expensive ones toward its bottom;
    neither says which way the heat goes, as the room may already be past its target: what
    the change does says it."""
    for cheap, lead in ((True, "cheap hours: steering"), (False, "expensive hours: steering")):
        sit = situation([comfort_range(), price_on()], temp=21.2, price=prices(cheap_now=cheap))
        found = offset(rules.plan(sit))
        assert found.reason.startswith(f"{lead} living toward ")
        assert found.reason.endswith(f"; {does(0, value(found))}")


def test_price_moves_the_target_across_the_whole_comfort_range() -> None:
    """In the cheapest hour the target is the comfort range's top, in the most expensive
    its bottom: no margin kept from the edges."""
    for cheap, edge in ((True, 22.0), (False, 20.5)):
        found = offset(
            rules.plan(situation([comfort_range(), price_on()], price=prices(cheap_now=cheap)))
        )
        assert [args["target"] for _, args in found.said if "target" in args] == [edge]


def test_planned_ahead_a_charge_with_little_time_left_starts_now() -> None:
    intents = [minimum(40.0), price_on()]
    late = rules.plan(learned(situation(intents, top=43.0, charge=41.0, settings=blocked())))
    assert block(late) == [("release", PRICE_RANK)]


def test_planned_ahead_a_tank_that_stays_warm_keeps_its_block() -> None:
    intents = [minimum(40.0), price_on()]
    warm = learned(situation(intents, top=55.0, charge=42.0, settings=free()), draws=0.0)
    assert rules.charge_ahead(warm, warm.tanks[TANK], 40.0, 3600.0) == (None, None)
    found = rules.plan(warm)
    assert block(found) == [("activate", PRICE_RANK)]
    assert reason(found).endswith("stays above its minimum temperature while prices are known")
    cheap = prices(cheap_now=True)
    blocked_warm = learned(
        situation(intents, top=55.0, charge=42.0, settings=blocked(), price=cheap), draws=0.0
    )
    assert block(rules.plan(blocked_warm)) == []  # a cheap hour alone doesn't charge it


def test_until_the_tank_is_learned_it_is_judged_by_more_than_its_top() -> None:
    """Without the tank's models, a top well above the minimum over a charge sensor below it
    has little left to give: the mean of the two, 42 °C, is within the minimum's margin, so
    the block is released at once, as protection, and not taken again. Planned ahead, the top
    is projected with the expected draws instead."""
    intents = [minimum(40.0), price_on()]
    cold_below = rules.plan(situation(intents, top=44.5, charge=39.5, settings=blocked()))
    assert block(cold_below) == [("release", 1)]
    assert reason(cold_below).startswith("the hot water is 44.5 °C at the top and 39.5 °C lower")
    assert block(rules.plan(situation(intents, top=44.5, charge=39.5, settings=free()))) == []
    warmer = situation(intents, top=44.5, charge=40.5, settings=free())  # a mean of 42.5
    assert block(rules.plan(warmer)) == [("activate", PRICE_RANK)]
    ahead = learned(situation(intents, top=44.5, charge=39.5, settings=free()), draws=0.0)
    assert block(rules.plan(ahead)) == [("activate", PRICE_RANK)]


def test_planned_ahead_away_still_charges_to_keep_the_minimum() -> None:
    intents = [minimum(40.0), price_on()]
    sit = learned(situation(intents, charge=42.0, settings=blocked(), away=True))
    assert block(rules.plan(replace(sit, now=NOW.replace(hour=13)))) == [("release", PRICE_RANK)]


def test_a_charge_under_way_is_left_to_finish() -> None:
    intents = [minimum(40.0), price_on()]
    charging = situation(intents, top=50.0, charge=47.0, settings=free(), demand="dhw")
    assert block(rules.plan(charging)) == []  # activated once it has ended


def test_quiet_hours_away_and_the_power_limit_keep_a_cheap_hours_charge_off() -> None:
    cheap = prices(cheap_now=True)
    base = [minimum(40.0), price_on()]
    quiet = kinds.quiet_hours([((), None, None)], principal="user:a", created=BEFORE)
    assert (
        block(rules.plan(situation([*base, quiet], charge=42.0, settings=blocked(), price=cheap)))
        == []
    )
    away = situation(base, charge=42.0, settings=blocked(), price=cheap, away=True)
    assert block(rules.plan(away)) == []
    peak = kinds.power_peak(3.0, principal="user:a", created=BEFORE)
    over = situation([*base, peak], charge=42.0, settings=blocked(), price=cheap, house_kw=2.5)
    assert block(rules.plan(over)) == []  # 2.5 kW and a charge's 2 is over 3


def test_without_a_priority_order_or_prices_the_pump_charges_on_its_own() -> None:
    no_order = rules.plan(situation([minimum(40.0)], charge=44.0, settings=blocked()))
    assert block(no_order) == [("release", PRICE_RANK)]
    assert block(rules.plan(situation([minimum(40.0)], charge=44.0, settings=free()))) == []
    no_prices = rules.plan(
        situation([minimum(40.0), price_on()], charge=44.0, settings=blocked(), price=[])
    )
    assert block(no_prices) == [("release", PRICE_RANK)]


def test_near_the_minimum_the_block_is_released_whatever_the_price() -> None:
    near = rules.plan(
        situation([minimum(40.0), price_on()], top=41.5, charge=40.0, settings=blocked())
    )
    assert block(near) == [("release", 1)]
    assert (
        block(rules.plan(situation([minimum(40.0), price_on()], top=41.5, settings=free()))) == []
    )


def periodic(sit: Situation, *, days: float | None = 7.0) -> Situation:
    """The situation's pump with a periodic increase, every `days`."""
    tank = replace(sit.tanks[TANK], periodic_days=days)
    return replace(sit, tanks={TANK: tank})


@pytest.mark.parametrize(
    ("observed", "days", "now"),
    [
        (None, None, NOW),  # just started: none seen, the interval not read
        (NOW - timedelta(days=1), None, NOW),  # one seen, the interval not read
        (NOW + timedelta(minutes=40) - timedelta(days=7), 7.0, NOW),  # due in 40 minutes
        (NOW + timedelta(minutes=40) - timedelta(days=7), 7.0, NOW.replace(hour=17)),  # late
    ],
    ids=["unknown", "no-interval", "due", "overdue"],
)
def test_the_block_holds_whenever_the_periodic_increase_is_due(
    observed: datetime | None, days: float | None, now: datetime
) -> None:
    # The pump starts its periodic increase by its own schedule, not by the start
    # temperature the block lowers: the block has no reason to release for it.
    intents = [minimum(40.0), price_on()]
    memory = Memory(periodic={TANK: observed} if observed is not None else {})
    sit = periodic(situation(intents, charge=46.0, settings=blocked(), memory=memory), days=days)
    assert block(rules.plan(replace(sit, now=now))) == []
    free_ = periodic(situation(intents, charge=44.0, settings=free(), memory=memory), days=days)
    assert block(rules.plan(replace(free_, now=now))) == [("activate", PRICE_RANK)]
    # Behind a gateway without the fail-safe timeout too, in an expensive hour.
    plain = situation(
        intents, charge=44.0, settings=free(failsafe=False), price=prices(cheap_now=False)
    )
    assert block(rules.plan(periodic(plain, days=days))) == [("activate", PRICE_RANK)]


def test_behind_a_gateway_without_a_failsafe_charges_are_blocked_in_expensive_hours_only() -> None:
    intents = [minimum(40.0), price_on()]
    plain = free(failsafe=False)
    expensive = rules.plan(
        situation(intents, top=48.0, charge=44.0, settings=plain, price=prices(cheap_now=False))
    )
    assert block(expensive) == [("activate", PRICE_RANK)]
    assert block(rules.plan(situation(intents, top=48.0, charge=44.0, settings=plain))) == []
    low = situation(intents, top=42.5, settings=plain, price=prices(cheap_now=False))
    assert block(rules.plan(low)) == []
    # Active, it is released once prices ease.
    eased = situation(
        intents,
        settings=blocked(failsafe=False),
        memory=Memory(blocked={TANK: True}),
        price=prices(cheap_now=True),
    )
    assert block(rules.plan(eased)) == [("release", PRICE_RANK)]


def test_behind_a_gateway_without_a_failsafe_a_hold_lasts_three_hours_at_most() -> None:
    intents = [minimum(40.0), price_on()]
    spent = Memory(spent={TANK: NOW})
    found = rules.plan(
        situation(intents, charge=44.0, settings=blocked(failsafe=False), memory=spent)
    )
    assert block(found) == [("release", 1)]
    assert "blocked long enough" in next(d.reason for d in found if d.setting == BLOCK)
    again = situation(intents, charge=44.0, settings=free(failsafe=False), memory=spent)
    assert block(rules.plan(again)) == []
    # The day's write budget spent: the limit is kept all the same.
    budget = situation(
        intents, charge=44.0, settings=blocked(failsafe=False), memory=spent, budget=(50, 50)
    )
    assert block(rules.plan(budget)) == [("release", 1)]
    # Behind it, the margin above the minimum stays too: 5 °C, so 44 °C over a minimum of 40 isn't.
    near = situation(intents, top=44.0, charge=40.0, settings=free(failsafe=False))
    assert block(rules.plan(near)) == []


def test_boost_now() -> None:
    found = rules.plan(situation([], boost_scopes=frozenset({TANK})))
    assert [(d.setting, d.op) for d in found] == [(BOOST, "start")]


# --- what holds everything back -----------------------------------------------------------


def test_control_paused_restores_what_thermaestro_changed() -> None:
    """The pump runs on its built-in control: a block left active would keep the hot water below
    its minimum temperature for as long as control is paused."""
    control_paused = kinds.control_paused(NOW + timedelta(hours=2), principal="user:a", created=NOW)
    intents = [comfort_range(), minimum(40.0), control_paused]
    changed = {
        OFFSET: SettingState(OFFSET, "setting", -10, 10, 1, current=3, baseline=0),
        BLOCK: SettingState(BLOCK, "block", active=True, failsafe=True),
        BOOST: SettingState(BOOST, "one_shot", active=True),  # runs its course
    }
    found = rules.plan(situation(intents, temp=18.0, top=30.0, settings=changed))
    assert sorted((d.setting, d.op, d.rank) for d in found) == sorted(
        [(OFFSET, "restore", 1), (BLOCK, "restore", 1)]
    )
    # Between slots too, and with the day's write budget spent.
    between = situation(intents, top=30.0, settings=changed, slot=False, budget=(50, 50))
    assert {d.setting for d in rules.plan(between)} == {OFFSET, BLOCK}
    # Nothing changed: nothing is asked for.
    assert rules.plan(situation(intents, temp=18.0, top=30.0)) == []


def test_a_change_whose_result_isnt_known_is_restored_like_any_other() -> None:
    """The offset reads as found, but a change of it is on its way or its answer was lost:
    the device may have it yet, so a pause, or a room without a reading, restores it."""
    unknown = SettingState(OFFSET, "setting", -10, 10, 1, current=0, baseline=0, changed=True)
    paused = kinds.control_paused(NOW + timedelta(hours=2), principal="user:a", created=NOW)
    for sit in (
        situation([comfort_range(), paused], settings={OFFSET: unknown}),
        situation([comfort_range()], temp=None, settings={OFFSET: unknown}),
    ):
        assert [(d.setting, d.op) for d in rules.plan(sit)] == [(OFFSET, "restore")]


def test_a_spent_budget_leaves_only_the_top_ranks() -> None:
    expensive = prices(cheap_now=False)
    spent = rules.plan(
        situation([comfort_range(), minimum(40.0), price_on()], price=expensive, budget=(50, 50))
    )
    assert spent == []
    cold = rules.plan(situation([comfort_range(), minimum(40.0)], temp=19.0, budget=(50, 50)))
    assert [d.setting for d in cold] == [OFFSET]


def test_the_auxiliary_by_policy() -> None:
    stop = "pump:hp1/auxiliary/stop_temp"
    power = "pump:hp1/auxiliary/max_power"
    settings = {
        stop: SettingState(stop, "setting", -25, 40, 1, current=5, baseline=5),
        power: SettingState(power, "setting", 0, 45, 0.5, current=6, baseline=6),
    }
    expensive = prices(cheap_now=False)
    not_expensive = kinds.auxiliary_policy("not_when_expensive", **who())  # type: ignore[arg-type]
    found = rules.plan(situation([not_expensive], settings=settings, price=expensive))
    # Kept off at -15 °C, not the setting's -25: left there, it still helps in real cold.
    assert [(d.setting, d.params) for d in found] == [(stop, {"value": -15})]
    cold = rules.plan(
        situation([not_expensive, comfort_range()], temp=19.0, settings=settings, price=expensive)
    )
    assert all(d.setting != stop for d in cold)
    limit = kinds.auxiliary_policy("limit", kw=3.0, **who())  # type: ignore[arg-type]
    found = rules.plan(situation([limit], settings=settings))
    assert [(d.setting, d.params) for d in found] == [(power, {"value": 3.0})]


def test_a_room_watched_only_never_steers() -> None:
    """A room the heating doesn't reach, watched only: however cold, it moves neither the
    offset nor the auxiliary heater; one left alone in its climate system has it steered as
    one without a room sensor."""

    def watched(sit: Situation, name: str) -> Situation:
        found = [replace(r, steers=False) if r.scope == name else r for r in sit.rooms]
        return replace(sit, rooms=found)

    hall = rooms(situation([comfort_range()]), {"hall": 21.6})
    with_stairs = rooms(situation([comfort_range()]), {"hall": 21.6, "stairs": 17.0})
    alone = offset(rules.plan(hall))
    assert value(offset(rules.plan(with_stairs))) > value(alone)  # steering: it raises the heat
    beside = offset(rules.plan(watched(with_stairs, "room:stairs")))
    assert (value(beside), beside.reason) == (value(alone), alone.reason)
    # Alone in its climate system: as without a room sensor.
    stairs = rooms(situation([comfort_range(), price_on()]), {"stairs": 17.0})
    unsensed = rules.plan(rooms(situation([comfort_range(), price_on()]), {}))
    assert rules.plan(watched(stairs, "room:stairs")) == unsensed
    # Nor does the auxiliary heater help it: kept off in an expensive hour.
    stop = "pump:hp1/auxiliary/stop_temp"
    settings = {stop: SettingState(stop, "setting", -25, 40, 1, current=5, baseline=5)}
    policy = kinds.auxiliary_policy("not_when_expensive", **who())  # type: ignore[arg-type]
    cold = rooms(
        situation([policy, comfort_range()], settings=settings, price=prices(cheap_now=False)),
        {"stairs": 17.0},
    )
    assert any(d.setting == stop for d in rules.plan(cold)) is False  # steering: it may help
    found = rules.plan(watched(cold, "room:stairs"))
    assert [(d.setting, d.params) for d in found] == [(stop, {"value": -15})]


def test_an_aired_room_isnt_heated_harder() -> None:
    sit = situation([comfort_range()], temp=19.0)
    aired = replace(sit, rooms=[replace(sit.rooms[0], airing=True)])
    assert rules.plan(aired) == []
    assert value(offset(rules.plan(sit))) > 0


def test_a_pool_by_price() -> None:
    pool = "pump:hp1/pool1"
    presets = {**PRESETS, "warm": Preset(id="warm", name="Warm", scope=pool, low=26.0, high=29.0)}
    intent = kinds.pool(pool, "warm", **who())  # type: ignore[arg-type]
    start, stop = f"{pool}/start_temp", f"{pool}/stop_temp"
    settings = {
        start: SettingState(start, "setting", 5, 80, 0.5, current=26, baseline=26),
        stop: SettingState(stop, "setting", 5, 80, 0.5, current=29, baseline=29),
    }
    resolver = Resolver([intent, price_on()], presets, Calendar("UTC"))

    def at(cheap: bool) -> dict[str, object]:
        sit = situation([], settings=settings, price=prices(cheap_now=cheap))
        sit = replace(sit, force=resolver.in_force(NOW), pools={pool: 27.0})
        return {d.setting: (d.op, d.params.get("value")) for d in rules.plan(sit)}

    cheap, expensive = at(True), at(False)
    assert cheap[start] == ("set", 28.5)  # warmed toward the top
    assert expensive[start] == ("set", 26.0)  # kept at the range's bottom, never switched off
