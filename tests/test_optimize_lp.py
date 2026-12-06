"""The optimizer's plan: checked against an exhaustive search on small cases, against the
house model stepped on its own, and for what must never yield to price."""

import itertools
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

import pytest

from thermaestro.learn.cop import carnot
from thermaestro.learn.house import Fit, Hour, HouseModel
from thermaestro.learn.pump import Water
from thermaestro.optimize import (
    Auxiliary,
    ComfortRange,
    Deadline,
    Pool,
    Problem,
    Room,
    Slot,
    System,
    Tank,
    plan,
)
from thermaestro.optimize.problem import SLOT_H

T0 = 1_768_176_000.0  # 2026-01-12, midnight UTC
FIT = Fit(alpha=0.3, beta=0.1, sigma=0.0, omega=0.0, gamma=0.0, r=0.2, lag=1, rows=0, error=0.0)
WATER = Water(w0=28.0, w1=-0.5, w2=2.0, lift=2.0, rows=0)


def slots(prices: Sequence[float | None], outdoor: float = 0.0, **kw: Any) -> tuple[Slot, ...]:
    return tuple(
        Slot(T0 + 900 * j, price=p, outdoor=outdoor, source=5.0, **kw) for j, p in enumerate(prices)
    )


def hourly(prices: list[float], **kw: Any) -> tuple[Slot, ...]:
    return slots([p for p in prices for _ in range(4)], **kw)


def system(hours: int, low: float = 20.5, high: float = 22.0, room: float = 21.0) -> System:
    return System(
        scope="pump:hp1/cs1",
        model=HouseModel((FIT,)),
        water=WATER,
        emitters_kw_k=0.3,
        offset_low=-10,
        offset_high=10,
        offset_now=0,
        room=room,
        water_before=(28.0,),
        rooms=(Room("room:living", 0.0, tuple(ComfortRange(low, high) for _ in range(hours))),),
        share=0.5,
        draw_kw=1.5,
    )


# --- a tank, against every way of charging it ----------------------------------------------


def tank(**kw: object) -> Tank:
    base = Tank(
        scope="pump:hp1/dhw",
        level=46.0,
        kwh_per_k=0.21,
        loss=0.0,
        draws=(0.0,) * 8,
        ceiling=60.0,
        share=0.47,
        draw_kw=1.6,
    )
    return replace(base, **kw)  # type: ignore[arg-type]


def full_slot_rise(t: Tank, source: float = 5.0) -> float:
    """What a whole slot of charging adds, worked out on its own."""
    cop = t.share * (t.ceiling + 273.15) / (t.ceiling - source)
    return t.draw_kw * cop * 0.25 / t.kwh_per_k


def test_a_charge_goes_where_every_way_of_charging_says_is_cheapest() -> None:
    prices = [0.9, 0.4, 0.7, 0.3, 0.8, 0.35, 0.6, 1.2]
    t = tank()
    need = t.level + full_slot_rise(t) * 2  # two whole slots' worth
    t = replace(t, deadlines=(Deadline(slot=6, at_least=need, rank=3),))
    p = Problem(slots(prices), tanks=(t,), price=True)
    found = plan(p)
    assert found.ok, found.why
    assert found.stages["must_deadlines"] == pytest.approx(0.0, abs=2e-3)
    best = None
    for charges in itertools.product((0, 1), repeat=8):
        level = t.level
        for j, on in enumerate(charges):
            level += on * full_slot_rise(t)
            if j == 6 and level < need - 1e-9:
                break
        else:
            cost = sum(on * t.draw_kw * 0.25 * prices[j] for j, on in enumerate(charges))
            best = cost if best is None else min(best, cost)
    assert best is not None
    assert found.cost == pytest.approx(best, abs=1e-3)
    shares = found.tanks[t.scope].share
    assert shares[3] == pytest.approx(1.0, abs=1e-3)
    assert shares[5] == pytest.approx(1.0, abs=1e-3)
    assert shares[7] == pytest.approx(0.0)  # after the deadline nothing is needed


def test_the_tanks_level_is_its_own_physics() -> None:
    t = tank(loss=0.02, draws=(0.0, 0.0, 3.0, 0.0, 0.0, 0.0, 0.0, 0.0))
    t = replace(t, deadlines=(Deadline(slot=7, at_least=50.0, rank=3),))
    found = plan(Problem(slots([0.5] * 8), tanks=(t,), price=True))
    assert found.ok
    level = t.level
    for j, share in enumerate(found.tanks[t.scope].share):
        level += -t.loss * (level - t.room_c) * SLOT_H - t.draws[j]
        level += share * t.draw_kw * t.share * carnot(t.ceiling, 5.0) * SLOT_H / t.kwh_per_k
        assert found.tanks[t.scope].level[j] == pytest.approx(level, abs=1e-6)


def test_the_minimum_holds_whatever_the_price() -> None:
    t = tank(level=44.0, loss=0.05, minimum=42.0)
    found = plan(Problem(slots([50.0] * 16), tanks=(t,), price=True))
    assert found.ok
    assert found.stages["minimums"] == pytest.approx(0.0, abs=2e-3)
    assert min(found.tanks[t.scope].level) >= 42.0 - 5e-3  # within the stage's tolerance


def quiet_at(prices: list[float], quiet: set[int]) -> tuple[Slot, ...]:
    return tuple(replace(s, quiet=j in quiet) for j, s in enumerate(slots(prices)))


def test_a_charge_is_planned_outside_quiet_hours() -> None:
    """The two cheapest slots are quiet: the charge goes to the cheapest others, `must` or
    `should`, since there is time for it outside them."""
    prices = [0.9, 0.4, 0.7, 0.3, 0.8, 0.35, 0.6, 1.2]
    t = tank()
    need = t.level + full_slot_rise(t) * 2
    for rank in (3, 4):
        timed = replace(t, deadlines=(Deadline(slot=6, at_least=need, rank=rank),))
        found = plan(Problem(quiet_at(prices, {3, 5}), tanks=(timed,), price=True))
        assert found.ok, found.why
        shares = found.tanks[t.scope].share
        # Within the stage's tolerance: 0.001 h of a slot's 0.25.
        assert shares[3] == pytest.approx(0.0, abs=5e-3)
        assert shares[5] == pytest.approx(0.0, abs=5e-3)
        assert found.stages["quiet"] == pytest.approx(0.0, abs=2e-3)


def test_quiet_hours_yield_to_must_hot_water_only() -> None:
    """Every slot before the time is quiet: a `must` time is charged for in them, a `should`
    one falls short."""
    t = tank()
    need = t.level + full_slot_rise(t) * 2
    quiet = quiet_at([0.5] * 8, {0, 1, 2})
    must = replace(t, deadlines=(Deadline(slot=2, at_least=need, rank=3),))
    found = plan(Problem(quiet, tanks=(must,), price=True))
    assert found.stages["must_deadlines"] == pytest.approx(0.0, abs=2e-3)
    assert found.stages["quiet"] > 0.4  # two slots' charge, in hours
    should = replace(t, deadlines=(Deadline(slot=2, at_least=need, rank=4),))
    found = plan(Problem(quiet, tanks=(should,), price=True))
    assert found.stages["quiet"] == pytest.approx(0.0, abs=2e-3)
    assert found.stages["should_deadlines"] > 1.0


def test_price_above_comfort_never_decides_against_quiet_hours() -> None:
    """Price placed above comfort's low edges: quiet hours still come before it. A negative
    price in a quiet slot buys no charge, with nothing needing one, and a `must` time is
    charged for outside the quiet slots, the cheapest, where there is time."""
    order = (
        "must_deadlines",
        "price",
        "comfort_low",
        "should_deadlines",
        "comfort_high",
        "power_peak",
        "pools",
    )
    t = tank()
    negative = quiet_at([0.5, -0.5, 0.5, 0.5, 0.5, 0.5, 0.5, 0.5], {1})
    found = plan(Problem(negative, tanks=(t,), order=order, price=True))
    assert found.ok, found.why
    assert found.tanks[t.scope].share[1] == pytest.approx(0.0, abs=5e-3)
    prices = [0.9, 0.4, 0.7, 0.3, 0.8, 0.35, 0.6, 1.2]
    need = t.level + full_slot_rise(t) * 2
    timed = replace(t, deadlines=(Deadline(slot=6, at_least=need, rank=2),))  # `must`: first
    found = plan(Problem(quiet_at(prices, {3, 5}), tanks=(timed,), order=order, price=True))
    assert found.ok, found.why
    assert found.stages["must_deadlines"] == pytest.approx(0.0, abs=2e-3)
    shares = found.tanks[t.scope].share
    assert shares[3] == pytest.approx(0.0, abs=5e-3)
    assert shares[5] == pytest.approx(0.0, abs=5e-3)


def test_without_a_price_stage_quiet_hours_stay_after_comfort() -> None:
    """Price placed above comfort's low edges, but shifting by price off, or no prices:
    price has no stage, so quiet hours stay after comfort's low edges, and a room below its
    comfort range is still warmed in them."""
    order = (
        "must_deadlines",
        "price",
        "comfort_low",
        "should_deadlines",
        "comfort_high",
        "power_peak",
        "pools",
    )
    s = system(4, room=19.5)

    def quiet(prices: Sequence[float | None]) -> tuple[Slot, ...]:
        return tuple(replace(sl, quiet=True) for sl in slots(prices))

    for found in (
        plan(Problem(quiet([0.5] * 16), systems=(s,), order=order, price=False)),
        plan(Problem(quiet([None] * 16), systems=(s,), order=order, price=True)),
    ):
        assert found.ok, found.why
        assert max(found.systems[s.scope].offset) >= 1


def test_a_should_time_below_price_is_met_only_where_the_price_allows() -> None:
    """Charging costs: a `should` time above price is met; placed below price, it isn't."""
    t = tank()
    need = t.level + full_slot_rise(t) * 2
    timed = replace(t, deadlines=(Deadline(slot=6, at_least=need, rank=4),))
    above = plan(Problem(slots([0.5] * 8), tanks=(timed,), price=True))
    assert above.stages["should_deadlines"] == pytest.approx(0.0, abs=2e-3)
    first = ("comfort_low", "must_deadlines", "price", "should_deadlines", "comfort_high")
    below = plan(
        Problem(
            slots([0.5] * 8),
            tanks=(replace(timed, deadlines=(Deadline(6, need, 5),)),),
            order=(*first, "power_peak", "pools"),
            price=True,
        )
    )
    assert below.stages["should_deadlines"] > 1.0
    assert sum(below.tanks[t.scope].share) == pytest.approx(0.0, abs=1e-3)


def test_the_minimum_holds_in_quiet_hours_too() -> None:
    t = tank(level=44.0, loss=0.05, minimum=42.0)
    found = plan(Problem(quiet_at([1.0] * 16, set(range(16))), tanks=(t,), price=True))
    assert found.ok
    assert found.stages["minimums"] == pytest.approx(0.0, abs=2e-3)
    assert min(found.tanks[t.scope].level) >= 42.0 - 5e-3


def test_a_fireplace_keeps_the_heat_from_being_raised() -> None:
    """Cheap first, expensive after: heat raised early would carry the rooms through, but a
    fireplace is on, and the rooms keep to their comfort range without it."""
    s = replace(system(6), fireplace=(True,) * 6)
    found = plan(Problem(hourly([0.2, 0.2, 2.0, 2.0, 2.0, 2.0]), systems=(s,), price=True))
    assert found.ok, found.why
    offsets = [s.offset_now, *found.systems[s.scope].offset]
    assert all(b <= a + 1e-3 for a, b in itertools.pairwise(offsets))
    assert found.stages["quiet"] == pytest.approx(0.0, abs=2e-3)


def test_a_part_of_the_price_the_same_every_hour_can_change_when_to_charge() -> None:
    """The energy tax and the transfer fee are the same every hour, but they are paid per
    kWh, and a charge takes fewer kWh where the heat pump works more efficiently. Here the
    spot price is lower in the hours with cold brine (a lower COP): on spot alone those are
    cheapest, with the fixed part added the warm-brine ones are, and scored on what is
    actually paid, planning without the fixed part costs more."""
    cold, warm = 0.0, 10.0  # the brine, °C
    spot = [0.29, 0.36] * 4  # cold-brine slots cheaper on spot
    fixed = 0.6716  # an energy tax and transfer fee, SEK/kWh
    t = tank()
    sources = [cold, warm] * 4
    rises = [full_slot_rise(t, s) for s in sources]
    need = t.level + 2 * min(rises)
    t = replace(t, deadlines=(Deadline(slot=7, at_least=need, rank=3),))

    def priced(prices: list[float]) -> tuple[Slot, ...]:
        return tuple(
            Slot(T0 + 900 * j, price=p, outdoor=0.0, source=s)
            for j, (p, s) in enumerate(zip(prices, sources, strict=True))
        )

    def paid(shares: Sequence[float]) -> float:
        """What a schedule actually costs: every kWh at spot and the fixed part."""
        return sum(s * t.draw_kw * SLOT_H * (p + fixed) for s, p in zip(shares, spot, strict=True))

    on_spot = plan(Problem(priced(spot), tanks=(t,), price=True))
    in_full = plan(Problem(priced([p + fixed for p in spot]), tanks=(t,), price=True))
    assert on_spot.ok, on_spot.why
    assert in_full.ok, in_full.why
    spot_shares = on_spot.tanks[t.scope].share
    full_shares = in_full.tanks[t.scope].share
    # On spot alone the charge goes to the cold-brine slots; in full, to the warm ones.
    assert sum(spot_shares[0::2]) > sum(spot_shares[1::2])
    assert sum(full_shares[1::2]) > sum(full_shares[0::2])
    # Both make the deadline; planned in full, it is cheaper as paid, by fewer kWh.
    assert in_full.stages["must_deadlines"] == pytest.approx(0.0, abs=2e-3)
    assert on_spot.stages["must_deadlines"] == pytest.approx(0.0, abs=2e-3)
    assert paid(full_shares) < paid(spot_shares) - 0.01
    assert sum(full_shares) < sum(spot_shares)


# --- the house ------------------------------------------------------------------------------


def test_the_rooms_follow_the_house_model_stepped_on_its_own() -> None:
    hours = 12
    p = Problem(hourly([0.5] * 6 + [1.5] * 6), systems=(system(hours),), price=True)
    found = plan(p)
    assert found.ok, found.why
    planned = found.systems["pump:hp1/cs1"]
    s = p.systems[0]
    mass = FIT.mass(s.room, Hour(T0, s.room, 0.0, None), s.water_before[-1])
    assert mass is not None
    room = s.room
    for h, offset in enumerate(planned.offset):
        mass += FIT.r * (room - mass)
        room = FIT.room(mass, Hour(T0, None, 0.0, None), WATER.water(0.0, offset))
        assert planned.room[h] == pytest.approx(room, abs=1e-6)
        # The compressor and the auxiliary heater give the heat the water hands the house (these
        # radiators store none), within the last stage's rounding.
        heat = 0.3 * (WATER.water(0.0, offset) - room)
        assert planned.heat_kw[h] == pytest.approx(heat, abs=2e-3)


def test_the_households_heat_follows_who_is_expected_home() -> None:
    """A house model with the household's heat: the rooms follow it stepped on its own, with
    the household out for the middle hours; and holding the comfort range then takes more heat."""
    hours = 12
    fit = replace(FIT, eta=0.2, household=True)
    home = (1.0,) * 3 + (0.0,) * 5 + (1.0,) * 4
    s = replace(system(hours), model=HouseModel((fit,)), home=home)
    found = plan(Problem(hourly([0.5] * hours), systems=(s,), price=True))
    assert found.ok, found.why
    planned = found.systems["pump:hp1/cs1"]
    mass = fit.mass(s.room, Hour(T0, s.room, 0.0, None, home=home[0]), s.water_before[-1])
    assert mass is not None
    room = s.room
    for h, offset in enumerate(planned.offset):
        mass += fit.r * (room - mass)
        room = fit.room(mass, Hour(T0, None, 0.0, None, home=home[h]), WATER.water(0.0, offset))
        assert planned.room[h] == pytest.approx(room, abs=1e-6)
    everyone = plan(Problem(hourly([0.5] * hours), systems=(replace(s, home=()),), price=True))
    assert everyone.ok
    out = sum(planned.heat_kw)
    stayed = sum(everyone.systems["pump:hp1/cs1"].heat_kw)
    assert out > stayed + 0.1  # their heat, made up by the pump while they are out


def test_the_rooms_planned_are_the_mean_of_the_fits_rooms() -> None:
    """A model of several lags' fits: each follows its own rooms and mass, and the rooms
    planned are their mean, as the model predicts them. With the offset held, the plan's
    rooms are the mean of those each fit plans alone."""
    hours = 8
    slow = replace(FIT, alpha=0.2, lag=3, r=0.1)  # pulled less by the water, and slower
    held = replace(system(hours), offset_low=0, offset_high=0, water_before=(28.0,) * 3)

    def rooms(*fits: Fit) -> list[float]:
        s = replace(held, model=HouseModel(fits))
        found = plan(Problem(hourly([0.5] * hours), systems=(s,), price=True))
        assert found.ok, found.why
        return list(found.systems["pump:hp1/cs1"].room)

    alone, other, both = rooms(FIT), rooms(slow), rooms(FIT, slow)
    assert max(abs(a - b) for a, b in zip(alone, other, strict=True)) > 0.05  # they differ
    assert both == pytest.approx([(a + b) / 2 for a, b in zip(alone, other, strict=True)], abs=1e-6)


def test_cheap_hours_store_heat_in_the_house_and_expensive_ones_use_it() -> None:
    hours = 12
    p = Problem(hourly([0.2] * 6 + [2.0] * 6), systems=(system(hours),), price=True)
    found = plan(p)
    assert found.ok
    planned = found.systems["pump:hp1/cs1"]
    assert max(planned.room[:6]) > 21.25  # warmed while cheap
    assert sum(planned.offset[:6]) > sum(planned.offset[6:])
    assert found.stages["comfort_low"] == pytest.approx(0.0, abs=2e-3)
    assert found.stages["comfort_high"] == pytest.approx(0.0, abs=2e-3)
    # With shifting by price off nothing is moved by price: the rooms kept near the middle.
    still = plan(replace(p, price=False))
    assert max(abs(r - 21.25) for r in still.systems["pump:hp1/cs1"].room[2:]) < 0.15


def test_extreme_prices_buy_neither_cold_nor_heat() -> None:
    hours = 8
    expensive = plan(Problem(hourly([1000.0] * hours), systems=(system(hours),), price=True))
    assert expensive.ok
    assert expensive.stages["comfort_low"] == pytest.approx(0.0, abs=2e-3)
    assert min(expensive.systems["pump:hp1/cs1"].room) >= 20.5 - 2e-3
    free = plan(Problem(hourly([-5.0] * hours), systems=(system(hours),), price=True))
    assert free.ok
    assert free.stages["comfort_high"] == pytest.approx(0.0, abs=2e-3)
    assert max(free.systems["pump:hp1/cs1"].room) <= 22.0 + 2e-3


def test_the_order_decides_what_yields() -> None:
    """A cold house and a bath, with one compressor that can't do both at once: comfort's
    low edge first by default; the bath first once the household ranks it higher."""
    hours = 2
    s = replace(system(hours, low=21.0, high=22.0, room=20.0), offset_low=-10, offset_high=10)
    t = tank(level=30.0, deadlines=(Deadline(slot=7, at_least=59.0, rank=3),))
    p = Problem(hourly([0.5] * hours, outdoor=-15.0), systems=(s,), tanks=(t,), price=True)
    first = plan(p)
    assert first.ok, first.why
    assert first.stages["must_deadlines"] > 0.5  # the bath falls short
    swapped = plan(
        replace(
            p,
            order=(
                "must_deadlines",
                "comfort_low",
                "should_deadlines",
                "comfort_high",
                "power_peak",
            ),
            tanks=(replace(t, deadlines=(Deadline(slot=7, at_least=59.0, rank=2),)),),
        )
    )
    assert swapped.stages["must_deadlines"] == pytest.approx(0.0, abs=2e-3)
    assert swapped.stages["comfort_low"] > first.stages["comfort_low"]


def test_the_auxiliary_follows_its_policy() -> None:
    hours = 4
    cold = replace(system(hours, room=20.0), offset_high=10)
    p = Problem(
        hourly([0.5] * hours, outdoor=-25.0),
        systems=(cold,),
        auxiliary=Auxiliary(kw=6.0, policy="pump"),
        price=True,
    )
    found = plan(p)
    assert found.ok
    never = plan(replace(p, auxiliary=Auxiliary(kw=6.0, policy="limit", limit_kw=0.0)))
    assert never.ok
    assert max(never.systems["pump:hp1/cs1"].auxiliary_kw) == pytest.approx(0.0, abs=1e-9)


def test_the_pumps_own_auxiliary_gives_what_the_compressor_cant() -> None:
    """Not planned or steered: counted where the compressor falls short, at most half its
    power, and not while the pump's mean outdoor temperature is at its stop or above."""
    hours = 6
    small = replace(system(hours, room=20.0), offset_high=10, draw_kw=0.6)
    p = Problem(hourly([0.5] * hours, outdoor=-25.0), systems=(small,), price=True)
    without = plan(p)
    own = plan(replace(p, auxiliary=Auxiliary(kw=6.0, own=True, stop_c=5.0, mean_c=-20.0)))
    assert without.ok
    assert own.ok
    assert without.stages["comfort_low"] > 0.1  # the compressor alone can't keep it warm
    assert own.stages["comfort_low"] < without.stages["comfort_low"]
    used = own.systems["pump:hp1/cs1"].auxiliary_kw
    assert 0 < max(used) <= 3.0 + 1e-6
    # Its kW are the house's: in what the plan draws, and paid at a COP of 1.
    assert all(own.kw[4 * h] >= kw - 1e-6 for h, kw in enumerate(used))
    # Off at its stop.
    stopped = plan(replace(p, auxiliary=Auxiliary(kw=6.0, own=True, stop_c=-30.0, mean_c=-25.0)))
    assert max(stopped.systems["pump:hp1/cs1"].auxiliary_kw) == pytest.approx(0.0, abs=1e-9)
    assert stopped.stages["comfort_low"] == pytest.approx(without.stages["comfort_low"], abs=2e-3)
    mild = plan(replace(p, auxiliary=Auxiliary(kw=6.0, own=True, stop_c=-10.0, mean_c=8.0)))
    # Every hour is colder than its stop, but the pump's mean of the day isn't yet.
    assert max(mild.systems["pump:hp1/cs1"].auxiliary_kw) == pytest.approx(0.0, abs=1e-9)


def test_the_power_limit_yields_only_to_what_ranks_above_it() -> None:
    t = tank(level=45.0, deadlines=(Deadline(slot=3, at_least=50.0, rank=4),))
    limited = slots([0.5] * 16, power_limit=1.2, other_kw=1.0)
    found = plan(Problem(limited, tanks=(t,), price=True))
    assert found.ok
    # 0.2 kW to spare, as a slot's mean, isn't enough to make it within the hour, and a
    # should deadline ranks above the power limit: it charges anyway, and says by how
    # much it went over.
    assert found.stages["should_deadlines"] == pytest.approx(0.0, abs=2e-3)
    assert found.stages["power_peak"] > 0


def test_a_pool_is_kept_in_its_comfort_range_cheaply() -> None:
    pool = Pool(
        scope="pump:hp1/pool1",
        temp=24.0,
        a=0.2,
        b=0.002,
        comfort_ranges=tuple(ComfortRange(24.0, 28.0) for _ in range(16)),
        draw_kw=1.5,
    )
    prices = [1.0] * 8 + [0.1] * 4 + [1.0] * 4
    found = plan(Problem(slots(prices, outdoor=5.0), pools=(pool,), price=True))
    assert found.ok
    assert found.stages["pools"] == pytest.approx(0.0, abs=2e-3)
    shares = found.pools[pool.scope].share
    assert sum(shares[8:12]) > sum(shares[:8])  # heated in the cheap hour
