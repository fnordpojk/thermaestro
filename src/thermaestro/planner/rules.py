"""The rules: what to ask of each controlled setting now, and why, from what is in force.

- **Heating with room sensors:** a PI loop on the curve offset per climate system, steering
  by the median of the rooms' distances from their targets; a room below its low edge pulls
  the heat up by how far below it is. No room below its range ever gets less heat, nor one
  above it more, unless the household placed comfort after price; with rooms on both sides,
  the edge placed first decides. The target sits
  mid-range; with shifting by price on it moves across the whole comfort range, to its top
  in the cheapest hours and its bottom in the most expensive. A comfort range that rises
  later is aimed for one response time early; one that falls is kept until it does. An old
  reading counts less, a stale one not at all. Behind a gateway with no fail-safe timeout,
  never more than three steps from the household's own offset (the controlled setting's
  range says so, and the write path holds every change to it).
- **Heating without:** the offset raised in the cheapest hours and cut in the most expensive, at
  most the household's bound, ranked so it nets out over the window.
- **Nothing to steer by** (no room steers the system and no such bound is set, or no comfort
  range is in force for its rooms): the offset goes back to its restore value, never left
  where it was moved. Only a window open holds it, until it is shut.
- **A heating change moves the offset at most `ROUND_STEPS` steps a round**, with or without
  room sensors and in the optimizer's decisions too: after a restart, whose stop put it back
  to the value it goes back to, it walks back rather than jumping.
- **What a heating change does** ends its reason, with or without room sensors: a little or
  much more heat or less, from the offset in place to the one asked (`reasons.effect`).
- **Hot water, thermal storage:** the minimum temperature first (a block released, a charge
  started below it); a charge in the cheapest window before a deadline the tank won't make
  by itself, or at once when late. Otherwise, with shifting by price on and prices, the
  charges the pump starts by itself are blocked while the tank is more than `MINIMUM_MARGIN`
  above its minimum temperature, and released where the charge sensor is below the current
  mode's start, so the pump charges then: in the cheapest time before the top is expected
  near its minimum, once the tank's standing loss and draws are validated; until then, in a
  cheap hour, the tank judged by the mean of its top and its charge sensor, not the top
  alone. Behind a gateway with no fail-safe timeout: blocked only in
  expensive hours while the top is `BLOCK_MARGIN` above its minimum temperature and no
  deadline is near, three hours at most, then not again until it has charged. The pump
  starts its periodic increase on its own schedule, not by the start temperature the block
  lowers; but a blocked tank is heated through only by it, so nothing is blocked while it is
  off or set more than `PERIODIC_MOST_DAYS` apart.
- **The auxiliary heater, the pool:** as the household's policy says. The auxiliary heater
  is kept off by its stop temperature at -15 °C, no lower; a pool is steered by its start
  temperature, never switched off.
- Between slots, only hot water: the rest changes at most once a slot.
- Quiet hours, a fireplace and a power limit keep the heat from being raised, unless a
  room is below its comfort range or the minimum temperature needs it. A charge planned
  ahead, for the minimum or a `should` hot-water time, is planned outside quiet hours, and
  waits while the house's load and the charge would be over the power limit. Control paused
  restores everything Thermaestro changed, and asks for nothing else; with shifting by price
  off or no prices nothing moves by price; with the write budget spent only ranks 1 to 3
  still change a controlled setting.
- **Price's place in the order:** what the household placed below price is met only where
  the price allows. A `should` hot-water time then gets a charge only in a cheap hour; a
  room below its comfort range isn't warmed in an expensive hour, nor one above it cooled
  in a cheap one; the power limit doesn't hold anything back in a cheap hour. The pools'
  ranges are kept by their start temperatures whatever their place: the optimizer follows
  their row.

The rules store their loop state in `Situation.memory`; otherwise they only read.
"""

import math
import statistics
from collections.abc import Callable, Iterable
from dataclasses import replace
from datetime import datetime, timedelta

from ..intents import Deadline, Resolver
from ..intents.entry import RESPONSE_H
from . import reasons as R
from .model import (
    AUXILIARY_OFF_C,
    PRICE_RANK,
    SLOT,
    Decision,
    Memory,
    Part,
    Price,
    RoomReading,
    SettingState,
    Situation,
    Tank,
    part,
    said,
)

WINDOW = timedelta(hours=12)
"""How far back and ahead prices are compared, at least."""
EXPENSIVE, STILL_EXPENSIVE = -0.3, -0.1
"""The price signal below which an hour is expensive, and the one it must rise above again
before a block for price is released (behind a gateway with no fail-safe timeout)."""
MINIMUM_MARGIN = 2.0
"""How close to its minimum temperature the tank's top may come before every block on it
is released."""
BLOCK_MARGIN = 5.0
"""Behind a gateway with no fail-safe timeout: how far above its minimum temperature the
tank's top must be for price to block its charges. A shower can take several degrees off
the top in minutes, and a block left behind by a Thermaestro that stopped stays. Behind the
fail-safe timeout, the minimum temperature's own margin (`MINIMUM_MARGIN`) is the only one."""
PERIODIC_MOST_DAYS = 7.0
"""How many days apart the pump's periodic increase (legionella) may run for the hot water's
charges to be blocked at all: the block lowers the tank's minimum, so the increase must come
often enough to heat it through."""
DEADLINE_MARGIN = 1.0
TANK_LOSS_C_H = 0.5
"""How fast the tank's top is assumed to cool, until it is learned: what the learned loss is
tested against (the learner's `LOSS_GUESS_C_H`)."""
TANK_ROOM_C = 20.0
"""Where a tank stands, about, as the learned standing loss is reckoned."""
CHARGE_S = 3600.0
"""How long a charge is assumed to take until one has been observed."""
PERIODIC_MARGIN = 1.0
"""How close below the periodic increase's own stop the charge sensor must come for it to
count as running."""
KP = {
    "radiators": 1.5,
    "fan_coils": 2.0,
    "floor_light": 1.25,
    "slab": 0.75,
    "radiators_and_floor_light": 1.25,
    "radiators_and_slab": 1.0,
    "unknown": 1.0,
}
"""Offset steps per °C a room is off its target, by emitter: a slow slab gets less."""
DEADBAND = 0.75
"""How far, in steps, the loop must want the offset from where it is before it changes it,
inside the comfort range or out: less would flip it back and forth as a room's reading
wavers at an edge."""
UNWIND_STEPS_H = 4.0
"""How fast, in steps an hour, the loop's built-up correction is unwound where it pushes a
room outside its range the wrong way: one step a quarter hour, not all at once."""
WEAR_RANK = 3
"""With the day's write budget spent, only decisions up to this rank are sent."""
BOOST_KW = 2.0
"""What a charge adds to the house's power, until it is learned."""
BLOCK_MOST = timedelta(hours=3)
"""Behind a gateway with no fail-safe timeout, the longest either planner blocks the hot
water's charges: nothing there releases the block while Thermaestro is away, the charge that
follows takes the heat from the rooms for a time, a long block makes it longer, and the
tank stays cooler. Once a block has been active this long, it is released, and no new block
begins until the pump has charged. Where the fail-safe timeout covers the block, the minimum
temperature is the limit."""
QUIET_AHEAD_H = 48
"""How far ahead quiet hours are looked up, hours: as far as prices are known, and more."""
LOW_PRICE_SHARE = 0.25
"""A cheap hour: among this cheapest share of the known prices from `WINDOW` back to
`WINDOW` ahead."""


def plan(sit: Situation) -> list[Decision]:
    """Everything the planner asks for now, most important first. Prices not published
    yet aren't used: the rules consider only what is known."""
    if sit.force.control_paused_until is not None and sit.now < sit.force.control_paused_until:
        return paused(sit)
    if any(p.estimated for p in sit.prices):
        sit = replace(sit, prices=[p for p in sit.prices if not p.estimated])
    if sit.slot:
        decisions = [*heating(sit), *hot_water(sit), *auxiliary(sit), *pools(sit)]
    else:
        decisions = hot_water(sit)
    if sit.budget is not None and sit.budget[0] >= sit.budget[1]:
        decisions = [d for d in decisions if d.rank <= WEAR_RANK]
    return sorted(decisions, key=lambda d: d.rank)


# --- prices -------------------------------------------------------------------------------


def price_at(prices: Iterable[Price], t: datetime) -> float | None:
    for p in prices:
        if p.start <= t < p.start + SLOT:
            return p.value
    return None


def _window(prices: list[Price], now: datetime, half: timedelta) -> list[float]:
    return [p.value for p in prices if now - half <= p.start < now + half]


def signal(prices: list[Price], now: datetime, half: timedelta = WINDOW) -> float | None:
    """How cheap the price now is against the hours around it: 1 the cheapest, -1 the
    most expensive, 0 the median. None without enough prices."""
    current = price_at(prices, now)
    window = _window(prices, now, half)
    if current is None or len(window) < 8:
        return None
    low, high = min(window), max(window)
    median = statistics.median(window)
    if high - low < max(1e-3, 0.02 * abs(median)):
        return 0.0
    return max(-1.0, min(1.0, (median - current) / ((high - low) / 2)))


def in_low_price(prices: list[Price], now: datetime, half: timedelta = WINDOW) -> bool | None:
    """Whether the price now is among the cheapest `LOW_PRICE_SHARE` of the known prices from
    `half` back to `half` ahead. None without enough prices."""
    current = price_at(prices, now)
    window = sorted(_window(prices, now, half))
    if current is None or len(window) < 8:
        return None
    return current <= window[max(0, math.ceil(len(window) * LOW_PRICE_SHARE) - 1)]


def rank_signal(prices: list[Price], now: datetime, half: timedelta = WINDOW) -> float | None:
    """The price now by its rank among the hours around it, 1 the cheapest to -1 the
    most expensive: a shift by it nets out over the window."""
    current = price_at(prices, now)
    window = _window(prices, now, half)
    if current is None or len(window) < 8:
        return None
    below = sum(1 for v in window if v < current)
    same = sum(1 for v in window if v == current)
    rank = below + (same - 1) / 2
    return 1.0 - 2.0 * rank / (len(window) - 1)


def cheapest_start(
    prices: list[Price],
    now: datetime,
    deadline: datetime,
    length_s: float,
    avoid: Callable[[datetime], bool] | None = None,
) -> datetime | None:
    """The slot to start a charge of `length_s` in so it ends by `deadline` at the least
    mean price, no slot of it one to `avoid` (quiet hours); None if no window has prices."""
    first = now - timedelta(seconds=now.timestamp() % SLOT.total_seconds())
    slots = max(1, round(length_s / SLOT.total_seconds()))
    best: tuple[float, datetime] | None = None
    start = first
    while start + slots * SLOT <= deadline:
        values = [price_at(prices, start + i * SLOT) for i in range(slots)]
        avoided = avoid is not None and any(avoid(start + i * SLOT) for i in range(slots))
        if not avoided and all(v is not None for v in values):
            mean = sum(v for v in values if v is not None) / slots
            if best is None or mean < best[0]:
                best = (mean, start)
        start += SLOT
    return None if best is None else best[1]


# --- helpers ------------------------------------------------------------------------------


def _number(value: object, default: float = 0.0) -> float:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    return default


def _changed(setting: SettingState) -> bool:
    return (
        setting.changed
        or setting.active
        or (
            setting.current is not None
            and setting.baseline is not None
            and _number(setting.current) != _number(setting.baseline)
        )
    )


def _price(sit: Situation) -> int:
    """Price's place in the priority order: the rank of what is decided by price."""
    return sit.force.rank("price")


def _yields(sit: Situation, item: str) -> bool:
    """Whether `item` is placed below price in the order, with shifting by price on: it is
    met only where the price allows."""
    return sit.force.price and sit.force.rank(item) > _price(sit)


def _quiet(sit: Situation) -> bool:
    bound = sit.force.bound("quiet", "house")
    return bound is not None and bound.value is True


def quiet_hours(resolver: Resolver, now: datetime, heating: bool = True) -> frozenset[datetime]:
    """The hours from now's over the next `QUIET_AHEAD_H` (each by its start) that quiet
    hours hold, as each hour's middle has them."""
    first = now.replace(minute=0, second=0, microsecond=0)
    out = set()
    for h in range(QUIET_AHEAD_H):
        start = first + timedelta(hours=h)
        force = resolver.in_force(start + timedelta(minutes=30), heating=heating)
        bound = force.bound("quiet", "house")
        if bound is not None and bound.value is True:
            out.add(start)
    return frozenset(out)


def quiet_at(sit: Situation, t: datetime) -> bool:
    """Whether quiet hours hold `t`: by its hour, and for the slot now, as in force too."""
    hour = t.replace(minute=0, second=0, microsecond=0) in sit.quiet_ahead
    return hour or (t <= sit.now and _quiet(sit))


def power_limit(sit: Situation) -> float | None:
    """The most the house may draw now: the household's limit, or the grid company's
    where that is lower."""
    bound = sit.force.bound("house_power", "house")
    limits = [bound.high] if bound is not None and bound.high is not None else []
    if sit.grid_limit is not None:
        limits.append(sit.grid_limit.kw)
    return min(limits, default=None)


def _over_peak(sit: Situation, extra_kw: float = 0.0) -> bool:
    """Whether the house's load, and `extra_kw`, would be over its power limit; never in a
    cheap hour where the household placed the power limit below price."""
    if _yields(sit, "power_peak") and in_low_price(sit.prices, sit.now):
        return False
    limit = power_limit(sit)
    return limit is not None and sit.house_kw is not None and sit.house_kw + extra_kw > limit


def _local(sit: Situation, t: datetime) -> str:
    return f"{t.astimezone(sit.zone):%H:%M}"


def _name(scope: str) -> str:
    return scope.removeprefix("room:").replace("-", " ").replace("_", " ")


def _restore(setting: SettingState, why: Part, rank: int = PRICE_RANK) -> list[Decision]:
    return [Decision(setting.ref, "restore", rank=rank, **said(why))] if _changed(setting) else []


def paused(sit: Situation) -> list[Decision]:
    """Control paused: every controlled setting Thermaestro changed is restored, each round, so
    the pump runs on its built-in control and a block can't keep the hot water below its minimum
    temperature. A one-shot setting runs its course."""
    return [
        d
        for ref, setting in sorted(sit.settings.items())
        if setting.kind != "one_shot"
        for d in _restore(setting, part(R.CONTROL_PAUSED), 1)
    ]


# --- heating ------------------------------------------------------------------------------


def heating(sit: Situation) -> list[Decision]:
    out: list[Decision] = []
    for system in sorted(sit.caps.systems):
        setting = sit.settings.get(f"{system}/heating.offset")
        if setting is None:
            continue
        if not sit.heating:
            out += _restore(setting, part(R.HEATING_STOP))
            continue
        if setting.unmet:
            # The pump's built-in room control is on: it undoes an offset by itself, so no
            # shifting by price. Asked every round, changed or not, so the page says why.
            said_why = said(part(R.ROOM_CONTROL_ON))
            out.append(Decision(setting.ref, "restore", rank=_price(sit), **said_why))
            continue
        # A climate system with no room but ones watched only is steered as one without a
        # room sensor.
        rooms = steering(sit, system)
        found = _steer(sit, system, setting, rooms) if rooms else _shift(sit, system, setting)
        out += found
    return out


def steering(sit: Situation, system: str) -> list[RoomReading]:
    """The climate system's rooms whose temperature steers its heat: not those watched only,
    which the heat doesn't reach."""
    return [r for r in sit.rooms if r.system == system and r.steers]


def _comfort_range(sit: Situation, room: RoomReading) -> tuple[float, float] | None:
    """A room's comfort range in force: its own, or its climate system's."""
    bound = sit.force.bound("room_temp", room.scope) or sit.force.bound("room_temp", room.system)
    if bound is None or bound.low is None or bound.high is None:
        return None
    return bound.low, bound.high


def _response_h(sit: Situation, system: str) -> float:
    """How long the system's heat takes to show: learned, once validated; else from its
    emitter, as setup answered."""
    learned = sit.response_h.get(system)
    if learned is not None:
        return learned
    emitter = sit.caps.emitters.get(system, "unknown")
    return RESPONSE_H.get(emitter, RESPONSE_H["unknown"])


Steered = tuple[float, RoomReading, float, float, float, float]
"""A room as the loop sees it: how far below its target it is, the room, its temperature,
its comfort range's edges, its target."""


def _steered_by(found: list[Steered]) -> Steered:
    """What the loop steers by: the median of the rooms' distances from their targets, so no
    one room, kept differently or with its sensor in a cold spot, drives the house. A room
    below its own low edge pulls the heat up by how far below that edge it is, where that is
    more than the median: the edges are the guarantees, and at the edge the median takes
    over again. The room named is the one steered for: the one furthest below its low edge,
    else the one nearest the median. With one room, its own distance from its target."""
    below = [f for f in found if f[2] < f[3]]
    median = statistics.median(f[0] for f in found)
    if below:
        coldest = max(below, key=lambda f: f[3] - f[2])
        return (max(median, coldest[3] - coldest[2]), *coldest[1:])
    # Nearest the median; between two as near, the one further below its target.
    nearest = min(found, key=lambda f: (abs(f[0] - median), -f[0]))
    return (median, *nearest[1:])


def _steer(
    sit: Situation, system: str, setting: SettingState, rooms: list[RoomReading]
) -> list[Decision]:
    live = [r for r in rooms if r.weight > 0]
    if not live:
        return _restore(setting, part(R.NO_FRESH_ROOM), 2)
    response = _response_h(sit, system)
    half = max(WINDOW, timedelta(hours=response))
    s = signal(sit.prices, sit.now, half)
    lean = s if sit.force.price and s is not None else 0.0
    found: list[tuple[float, RoomReading, float, float, float, float]] = []
    for room in live:
        if room.airing:
            continue  # not chased: it comes back once the window is shut
        comfort_range = _comfort_range(sit, room)
        if comfort_range is None or room.temp is None:
            continue
        low, high = comfort_range
        ahead_low, ahead_high = sit.ahead.get(room.scope, (None, None))
        low = max(low, ahead_low) if ahead_low is not None else low
        high = max(high, ahead_high) if ahead_high is not None else high
        target = (low + high) / 2 + max(0.0, high - low) / 2 * lean
        found.append((target - room.temp, room, room.temp, low, high, target))
    if not found:
        if any(room.airing for room in live):
            return []  # held while a window is open: the room comes back once it is shut
        return _restore(setting, part(R.NO_COMFORT_RANGE))  # nothing asks for the rooms
    error, room, temp, low, high, target = _steered_by(found)
    memory: Memory = sit.memory
    dt = 0.0
    if memory.last_round is not None:
        dt = min(1800.0, max(0.0, (sit.now - memory.last_round).total_seconds()))
    emitter = sit.caps.emitters.get(system, "unknown")
    kp = KP.get(emitter, KP["unknown"])
    base = _number(setting.baseline, _number(setting.current))
    step = kp * error * dt / (2 * response * 3600) * room.weight
    integral = memory.integral.get(system, 0.0)
    # Outside the comfort range the integral stops pushing the wrong way, so it doesn't hold the
    # room there: unwound toward nothing step by step, so the offset climbs (or falls) back
    # rather than jumping by all the integral held.
    unwind = UNWIND_STEPS_H * (setting.step or 1.0) * dt / 3600
    if temp < low and integral < 0:
        integral = min(0.0, integral + unwind)
    elif temp > high and integral > 0:
        integral = max(0.0, integral - unwind)
    integral += step
    lowest = (setting.low if setting.low is not None else -10.0) - base
    highest = (setting.high if setting.high is not None else 10.0) - base
    integral = max(lowest, min(highest, integral))
    memory.integral[system] = integral
    raw = base + kp * error * room.weight + integral
    value = setting.fit(raw)
    current = _number(setting.current, base)
    below = temp < low
    if abs(raw - current) < DEADBAND * (setting.step or 1.0):
        value = current
    # A comfort edge that outranks price is never moved away from: a room below its range
    # isn't given less heat, even where the expensive hour's target is the edge itself, nor
    # one above it more. Every room counts, not only the one steered by: the median may sit
    # inside the range while a room is above it. With one room below its range and another
    # above, the edge the household placed first decides, both ways.
    hottest = max(found, key=lambda f: f[2] - f[4])
    hot = hottest[2] > hottest[4]
    low_first = sit.force.rank("comfort_low") < sit.force.rank("comfort_high")
    cold_first, hot_first = below and hot and low_first, below and hot and not low_first
    out_low = below and value < current and not _yields(sit, "comfort_low") and not hot_first
    out_high = hot and value > current and not _yields(sit, "comfort_high") and not cold_first
    if out_low or out_high:
        value = current
    if (out_high or hot_first) and temp <= high:  # the room above its range decides: said for it
        _, room, temp, low, high, target = hottest
        below = False
    held_back = None
    if value > current and not below:
        if system in sit.force.fireplace or "house" in sit.force.fireplace:
            held_back = R.FIREPLACE_ON
        elif _quiet(sit):
            held_back = R.QUIET_HOURS
        elif _over_peak(sit):
            held_back = R.NEAR_POWER_LIMIT
    if held_back is not None:
        value = current
    name = room.name or _name(room.scope)
    # A comfort edge the household placed below price yields to it: a room below its range
    # isn't warmed in an expensive hour, nor one above it cooled in a cheap one.
    price_first = None
    if below and lean < -0.25 and _yields(sit, "comfort_low") and value > current:
        value, price_first = current, R.PRICE_BEFORE_LOW
    elif temp > high and lean > 0.25 and _yields(sit, "comfort_high") and value < current:
        value, price_first = current, R.PRICE_BEFORE_HIGH
    if price_first is not None:
        rank = _price(sit)
        why = part(price_first, room=name)
    elif below:
        rank = sit.force.rank("comfort_low")
        shown = math.floor(temp * 10) / 10  # never shown as at the edge it is below
        why = part(R.BELOW_HELD if out_low else R.BELOW, room=name, temp=shown, low=low)
    elif temp > high:
        rank = sit.force.rank("comfort_high")
        shown = math.ceil(temp * 10) / 10
        why = part(R.ABOVE_HELD if out_high else R.ABOVE, room=name, temp=shown, high=high)
    elif lean > 0.25:
        rank = _price(sit)
        why = part(R.CHEAP_WARMING, room=name, target=target)
    elif lean < -0.25:
        rank = _price(sit)
        why = part(R.EXPENSIVE_DRIFT, room=name, target=target)
    else:
        rank = _price(sit)
        why = part(R.KEEPING, room=name, target=target)
    parts = [why] if held_back is None else [why, part(R.NOT_RAISED, why_label=held_back)]
    value = setting.paced(current, value)
    parts.append(R.effect(current, value, setting.step))
    return [Decision(setting.ref, "set", {"value": value}, rank, **said(*parts))]


def _shift(sit: Situation, system: str, setting: SettingState) -> list[Decision]:
    """Without a room sensor: the offset moved by price, within the household's bound."""
    bound = sit.force.bound("offset_shift", system)
    if bound is None or bound.low is None or bound.high is None:
        # No room steers it (none, or all watched only), and nothing set to shift it by:
        # whatever the offset was moved to before goes back.
        return _restore(setting, part(R.NOTHING_STEERS))
    half = max(WINDOW, timedelta(hours=_response_h(sit, system)))
    s = rank_signal(sit.prices, sit.now, half)
    lead, ahead, hours = sit.lead.get(system, (0, 0.0, 0.0))
    if not sit.force.price or s is None:
        if not lead:
            return _restore(setting, part(R.NO_SHIFTING if not sit.force.price else R.NO_PRICES))
        shift = 0
    else:
        steps = min(abs(bound.low), abs(bound.high))
        shift = round(steps * s)
    if _quiet(sit) or _over_peak(sit):
        shift = min(shift, 0)
        lead = min(lead, 0)
    base = _number(setting.baseline, _number(setting.current))
    current = _number(setting.current, base)
    value = setting.paced(current, base + max(bound.low, min(bound.high, shift + lead)))
    if shift > 0:
        why = part(R.CHEAP_RAISED)
    elif shift < 0:
        why = part(R.EXPENSIVE_LOWERED)
    elif lead:
        why = part(R.AHEAD_OF_WEATHER)
    else:
        why = part(R.AVERAGE_HOUR)
    parts = [why]
    if lead:
        parts.append(part(R.WEATHER, temp=round(ahead), hours=round(hours)))
    parts.append(R.effect(current, value, setting.step))
    return [Decision(setting.ref, "set", {"value": value}, _price(sit), **said(*parts))]


# --- hot water ----------------------------------------------------------------------------


def periodic_observed(tank: Tank) -> bool:
    """Whether the pump's periodic increase is running: the charge sensor, where the stop
    temperatures apply, at the periodic increase's own stop, less a margin. Not the top
    against the current mode's stop: the top runs warmer than the charge sensor, and the
    mode may have changed since the charge. Only where the periodic stop is far enough above
    the mode's for an ordinary charge not to reach it."""
    charge, periodic, stop = tank.charge, tank.periodic_stop, tank.stop
    if charge is None or periodic is None:
        return False
    if stop is not None and periodic - PERIODIC_MARGIN <= stop + PERIODIC_MARGIN:
        return False
    return charge >= periodic - PERIODIC_MARGIN


def next_periodic(memory: Memory, scope: str, tank: Tank) -> datetime | None:
    """When the pump's periodic increase is due: the last observed and the pump's built-in
    interval; without the interval, from the last two observed. None where the pump says
    it is off, whatever was observed before."""
    if tank.periodic_on is False:
        return None
    observed = memory.periodic.get(scope)
    if observed is None:
        return None
    days = tank.periodic_days
    if days is not None and days > 0:
        return observed + timedelta(days=days)
    before = memory.periodic.get(f"{scope}#before")
    if before is None or observed <= before:
        return None
    return observed + (observed - before)


def expected_top(tank: Tank, now: datetime, until: datetime) -> float | None:
    """How warm the tank's top is expected to be at `until`, with no charge between: with
    the learned standing loss and what the household is expected to draw, once both are
    validated (a draw counted as if it all came off the top, to be on the safe
    side); else at a guessed fall per hour."""
    if tank.top is None:
        return None
    hours = max(0.0, (until - now).total_seconds() / 3600)
    if tank.loss_per_h is None:
        return tank.top - TANK_LOSS_C_H * hours
    lost = tank.loss_per_h * max(0.0, tank.top - TANK_ROOM_C) * hours
    first = now.timestamp() // 3600 * 3600
    drawn = 0.0
    for i, drop in enumerate(tank.draws):
        t0, t1 = first + i * 3600, first + (i + 1) * 3600
        share = (min(t1, until.timestamp()) - max(t0, now.timestamp())) / 3600
        if share > 0:
            drawn += drop * share
    return tank.top - lost - drawn


def minimum_reached(tank: Tank, now: datetime, at: float, until: datetime) -> datetime | None:
    """When the tank's top is expected to have fallen to `at`, slot by slot from now up to
    `until`, with no charge between (`expected_top`); None if not before then."""
    t = now
    while t < until:
        t = min(until, t + SLOT)
        top = expected_top(tank, now, t)
        if top is None:
            return None
        if top <= at:
            return t
    return None


def charge_ahead(
    sit: Situation, tank: Tank, least: float | None, charge_s: float
) -> tuple[datetime | None, datetime | None] | None:
    """Hot water planned ahead: when the top is expected within `MINIMUM_MARGIN` of its
    minimum temperature, where every block is released whatever the price, over the known
    prices; and when the cheapest charge before then starts, outside quiet hours: now, where
    there is barely time left for one; None where quiet hours leave no time before then, so
    the minimum releases it. (None, None) where the top stays above that while prices are
    known. None
    where the tank's standing loss and its draws aren't both learned and validated, or its
    top, minimum or prices aren't known: a cheap hour charges instead."""
    if tank.loss_per_h is None or not tank.draws or least is None or tank.top is None:
        return None
    end = max((p.start + SLOT for p in sit.prices), default=None)
    if end is None:
        return None
    due = minimum_reached(tank, sit.now, least + MINIMUM_MARGIN, end)
    if due is None:
        return None, None
    if (due - sit.now).total_seconds() <= charge_s + SLOT.total_seconds():
        return due, sit.now
    return due, cheapest_start(sit.prices, sit.now, due, charge_s, lambda t: quiet_at(sit, t))


def periodic_unsafe(tank: Tank) -> Part | None:
    """Why the hot water's charges may not be blocked at all, or None: the pump's periodic
    increase is off, or set further apart than `PERIODIC_MOST_DAYS`. Where the pump doesn't
    say, nothing is held against it. Thermaestro never writes these settings: the household
    sets them at the pump."""
    if tank.periodic_on is False:
        return part(R.PERIODIC_OFF)
    if tank.periodic_days is not None and tank.periodic_days > PERIODIC_MOST_DAYS:
        return part(R.PERIODIC_RARE, days=tank.periodic_days)
    return None


def hot_water(sit: Situation) -> list[Decision]:
    out: list[Decision] = []
    charging = sit.demand == "dhw"
    for scope, tank in sorted(sit.tanks.items()):
        block = sit.settings.get(f"{scope}/block")
        boost = sit.settings.get(f"{scope}/boost_once")
        if block is None and boost is None:
            continue
        top = tank.top
        minimum = sit.force.bound("tank_top_temp", scope)
        least = minimum.low if minimum is not None else None
        if top is not None and least is not None and top <= least + MINIMUM_MARGIN:
            sit.memory.blocked[scope] = False
            if block is not None and block.active:
                near_min = part(R.NEAR_MINIMUM, top=top, least=least)
                out.append(Decision(block.ref, "release", rank=1, **said(near_min)))
            if boost is not None and top < least and not charging:
                charging_now = part(R.BELOW_MINIMUM_CHARGING, top=top, least=least)
                out.append(Decision(boost.ref, "start", rank=1, **said(charging_now)))
            continue
        charge_s = sit.memory.charge_s.get(scope, CHARGE_S)
        periodic = next_periodic(sit.memory, scope, tank)
        need = None
        cheap_now = bool(in_low_price(sit.prices, sit.now))
        for deadline in sit.deadlines:
            if deadline.scope not in (scope, "house") or deadline.t <= sit.now:
                continue
            if deadline.strength != "must" and _yields(sit, "should_deadlines") and not cheap_now:
                continue  # placed below price: met only where the price allows
            if periodic is not None and sit.now < periodic <= deadline.t:
                continue  # the pump's periodic increase heats it before then anyway
            expected = expected_top(tank, sit.now, deadline.t)
            if expected is None or expected < deadline.at_least + DEADLINE_MARGIN:
                need = deadline
                break
        boosting: int | None = None  # the rank of a charge asked for now
        if boost is not None and not charging:
            if scope in sit.boost_scopes:
                rank = boosting = sit.force.rank("must_deadlines")
                out.append(Decision(boost.ref, "start", rank=rank, **said(part(R.BOOST_ASKED))))
            elif need is not None:
                left = (need.t - sit.now).total_seconds()
                late = left <= charge_s + SLOT.total_seconds()
                must = need.strength == "must"
                # A `should` time's charge is planned outside quiet hours; a `must` one's
                # where it is cheapest.
                avoid: Callable[[datetime], bool] | None = (
                    None if must else lambda t: quiet_at(sit, t)
                )
                start = cheapest_start(sit.prices, sit.now, need.t, charge_s, avoid)
                window = start is not None and start <= sit.now < start + SLOT
                if start is None and sit.prices == []:
                    window = left <= 2 * charge_s  # no prices: in good time before it
                draw = sit.charge_kw if sit.charge_kw is not None else BOOST_KW
                hindered = _quiet(sit) or _over_peak(sit, draw)
                if (late or window) and (must or not hindered):
                    boosting = need.rank
                    when = _local(sit, need.t)
                    how = R.DEADLINE_LATE if late else R.DEADLINE_CHEAPEST
                    why = part(how, least=need.at_least, when=when)
                    out.append(Decision(boost.ref, "start", rank=need.rank, **said(why)))
        if block is None:
            continue
        unsafe = periodic_unsafe(tank)
        if unsafe is not None:
            sit.memory.blocked[scope] = False
            sit.memory.blocked_since.pop(scope, None)
            if block.active:
                out.append(Decision(block.ref, "release", rank=1, **said(unsafe)))
            continue
        if block.failsafe:
            out += _storage(sit, scope, tank, block, least, need, boosting, charge_s)
        else:
            out += _block_capped(sit, scope, tank, block, least, need, boosting, charge_s)
    return out


def _block_capped(
    sit: Situation,
    scope: str,
    tank: Tank,
    block: SettingState,
    least: float | None,
    need: Deadline | None,
    boosting: int | None,
    charge_s: float,
) -> list[Decision]:
    """Behind a gateway with no fail-safe timeout, where nothing releases the block while
    Thermaestro is away: the charges the pump starts by itself blocked in expensive hours
    only, three hours at most, then not again until the pump has charged."""
    top = tank.top
    s = signal(sit.prices, sit.now)
    was = sit.memory.blocked.get(scope, False)
    expensive = sit.force.price and s is not None and s < (STILL_EXPENSIVE if was else EXPENSIVE)
    safe = top is not None and (least is None or top >= least + BLOCK_MARGIN)
    near = need is not None and (need.t - sit.now).total_seconds() <= 2 * charge_s
    since = sit.memory.blocked_since.get(scope)
    long = (since is not None and sit.now - since >= BLOCK_MOST) or scope in sit.memory.spent
    want = expensive and safe and not near and boosting is None and not long
    sit.memory.blocked[scope] = want
    if want and since is None:
        sit.memory.blocked_since[scope] = sit.now
    elif not want and not expensive:
        sit.memory.blocked_since.pop(scope, None)  # a new block may begin
    if want and (not block.active or block.maybe_gone):
        return [Decision(block.ref, "activate", rank=_price(sit), **said(part(R.BLOCK_EXPENSIVE)))]
    if want or not block.active:
        return []
    why = (
        R.RELEASE_DEADLINE
        if near or boosting is not None
        else R.RELEASE_LONG
        if long
        else R.RELEASE_CHEAPER
    )
    # Released before a charge asked for it is triggered: ranked with it. Blocked the
    # longest, it is a limit respected, not price: ranked to survive a spent budget.
    rank = boosting if boosting is not None else 1 if long else _price(sit)
    return [Decision(block.ref, "release", rank=rank, **said(part(why)))]


def _storage(
    sit: Situation,
    scope: str,
    tank: Tank,
    block: SettingState,
    least: float | None,
    need: Deadline | None,
    boosting: int | None,
    charge_s: float,
) -> list[Decision]:
    """Thermal storage: the charges the pump starts by itself blocked, and a charge let
    happen where the tank has room: in the cheapest time before its top is expected near its
    minimum temperature (`charge_ahead`), or until the tank's models are validated, in a
    cheap hour (not while away). A release restores the current mode's start, and the pump
    charges if the charge sensor is below it: so a charge needs no boost, and the mode the
    household picked says how full a charge makes the tank."""
    shifting = sit.force.price and price_at(sit.prices, sit.now) is not None
    ahead = charge_ahead(sit, tank, least, charge_s)
    # Planned ahead, the top is projected with the household's expected draws. Until then,
    # the tank is judged by the mean of its top and its charge sensor: a tank warm only at
    # the top has little left to give. The minimum temperature's own margin only: the
    # fail-safe timeout releases the block if Thermaestro stops, so no wider one is needed.
    top, low = tank.top, tank.charge if ahead is None else None
    stored = top if top is None or low is None else (top + low) / 2
    safe = stored is not None and (least is None or stored > least + MINIMUM_MARGIN)
    near = need is not None and (need.t - sit.now).total_seconds() <= 2 * charge_s
    since = sit.memory.blocked_since.get(scope)
    room = tank.charge is not None and tank.start is not None and tank.charge < tank.start
    draw = sit.charge_kw if sit.charge_kw is not None else BOOST_KW
    if ahead is None:
        timely = bool(in_low_price(sit.prices, sit.now)) and not sit.away
    else:
        timely = ahead[1] is not None and ahead[1] <= sit.now < ahead[1] + SLOT
    cheap = shifting and timely and room and not _quiet(sit) and not _over_peak(sit, draw)
    want = shifting and safe and not near and boosting is None and not cheap
    sit.memory.blocked[scope] = want
    if want and since is None:
        sit.memory.blocked_since[scope] = sit.now
    elif not want:
        sit.memory.blocked_since.pop(scope, None)  # a new block may begin
    if (
        want and (not block.active or block.maybe_gone) and sit.demand != "dhw"
    ):  # a charge under way is let finish
        if ahead is None:
            blocked = part(R.BLOCK_UNTIL_CHEAP)
        elif ahead[1] is None:
            blocked = part(R.BLOCK_AHEAD_NONE)
        else:
            blocked = part(R.BLOCK_AHEAD, when=_local(sit, ahead[1]))
        return [Decision(block.ref, "activate", rank=_price(sit), **said(blocked))]
    if want or not block.active:
        return []
    if near or boosting is not None:
        why, rank = part(R.RELEASE_DEADLINE), boosting if boosting is not None else _price(sit)
    elif shifting and not safe:
        if top is None:
            why = part(R.RELEASE_UNKNOWN)
        elif low is None:
            why = part(R.RELEASE_NEAR_MINIMUM, top=top)
        else:
            why = part(R.RELEASE_LOW_DOWN, top=top, low=low)
        rank = 1
    elif cheap:
        if ahead is None or ahead[0] is None:
            charges = part(R.CHEAP_CHARGE)
        else:
            charges = part(R.CHARGE_AHEAD, when=_local(sit, ahead[0]))
        return [Decision(block.ref, "release", rank=_price(sit), **said(charges))]
    else:
        why, rank = part(R.RELEASE_NO_SHIFTING), _price(sit)
    return [Decision(block.ref, "release", rank=rank, **said(why))]


# --- the auxiliary heater and the pools ---------------------------------------------------


def _find(sit: Situation, suffix: str) -> SettingState | None:
    return next((lv for ref, lv in sorted(sit.settings.items()) if ref.endswith(suffix)), None)


def auxiliary(sit: Situation) -> list[Decision]:
    stop = _find(sit, "/auxiliary/stop_temp")
    power = _find(sit, "/auxiliary/max_power")
    bound = sit.force.bound("auxiliary", "house")
    policy = bound.value if bound is not None else None
    out: list[Decision] = []
    cold = any(
        r.steers
        and r.temp is not None
        and (comfort_range := _comfort_range(sit, r)) is not None
        and r.temp < comfort_range[0]
        for r in sit.rooms
    )  # the heat doesn't reach a room watched only: the auxiliary heater wouldn't either
    if power is not None:
        if policy == "limit" and bound is not None and bound.high is not None:
            value = power.fit(bound.high)
            why = part(R.AUX_LIMITED, kw=value)
            out.append(Decision(power.ref, "set", {"value": value}, _price(sit), **said(why)))
        else:
            out += _restore(power, part(R.AUX_POWER_AS_PUMP))
    if stop is not None:
        s = signal(sit.prices, sit.now)
        expensive = policy == "not_when_expensive" and s is not None and s < EXPENSIVE
        peak = _over_peak(sit)
        if (expensive or peak) and not cold and stop.low is not None:
            why = part(R.AUX_OFF_EXPENSIVE if expensive else R.AUX_OFF_PEAK)
            value = stop.fit(max(stop.low, AUXILIARY_OFF_C))
            out.append(Decision(stop.ref, "set", {"value": value}, _price(sit), **said(why)))
        else:
            why = part(R.AUX_MAY_HELP if cold else R.AUX_AS_PUMP)
            out += _restore(stop, why, 2 if cold else _price(sit))
    return out


def pools(sit: Situation) -> list[Decision]:
    out: list[Decision] = []
    for scope in sorted(sit.pools):
        start = sit.settings.get(f"{scope}/start_temp")
        stop = sit.settings.get(f"{scope}/stop_temp")
        bound = sit.force.bound("pool_temp", scope)
        s = signal(sit.prices, sit.now)
        if bound is None or bound.low is None or bound.high is None:
            continue
        if not sit.force.price or s is None:
            for setting in (start, stop):
                if setting is not None:
                    out += _restore(setting, part(R.POOL_NO_SHIFTING))
            continue
        low, high = bound.low, bound.high
        lean = max(s, 0.0)
        if _quiet(sit) or _over_peak(sit):
            lean = 0.0
        if start is not None:
            value = start.fit(low + (high - low - 0.5) * lean)
            why = part(R.POOL_WARMED if lean > 0 else R.POOL_BOTTOM)
            out.append(Decision(start.ref, "set", {"value": value}, _price(sit), **said(why)))
        if stop is not None:
            value = stop.fit(high)
            top = said(part(R.POOL_TOP))
            out.append(Decision(stop.ref, "set", {"value": value}, _price(sit), **top))
    return out
