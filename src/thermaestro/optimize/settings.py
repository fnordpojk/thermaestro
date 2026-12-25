"""From the plan to the controlled settings: what to ask of each now.

**The heating offset** takes whole steps, and every change is a write. Over the next four
hours a small dynamic program picks the steps that come closest to the plan's water,
`w2` °C a step, half a step either side counting as on it, where each change costs a step
left wrong for an hour and a half, with no more changes than what is left of half the
day's write budget, after the changes since midnight, spread over the hours left. Only the
first slot's step is asked for; the next slot plans again. With a room below its comfort
range now, the offset isn't lowered, and with one above it, it isn't raised, whatever the
plan expects.

**A tank** is charged by a boost where the plan charges it in this slot for a hot-water
deadline and the pump isn't charging, and at once where the household asked for a boost
now: the plan doesn't plan that charge, it only follows it. For price, the tank is thermal
storage: its own charges are blocked while the plan charges it no sooner than an hour on,
and the block is released once the plan charges it within the slot after, where the charge
sensor is below the current mode's start, so the pump charges then (only with a
shifting by price on and prices: otherwise the pump's built-in thermostat applies). Behind
a gateway with no fail-safe timeout, as the rules: held only while the top is
`BLOCK_MARGIN` above its minimum temperature, released when the plan charges whatever the
charge sensor reads, and a block lasts three hours at most, and then not again until the
pump has charged. Near its minimum temperature every block is released, and below it a
charge is started, whatever the plan. Nothing is blocked while the pump's periodic increase
is off or set too far apart.

**A pool** heats now where the plan heats it now: its start temperature set just above
where it is; else it is left to the bottom of its temperature range, where the pump heats
it again by itself. **The auxiliary heater** is kept off where the plan doesn't use it in
the hour, unless the household leaves it to the pump: its stop temperature at -15 °C, no
lower, so with the mean outdoor temperature below that the pump may still use it.

**Compressor starts** stay at the pace the pump kept on its own: a charge that would start
an idle compressor waits for it to run while today's starts are ahead of that pace, unless
a protection minimum, a room below its comfort range or a `must` deadline needs it. And a
compressor that stopped within twenty minutes isn't started for a plan's sake.
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from typing import Any

from ..planner import reasons as R
from ..planner.model import AUXILIARY_OFF_C, PRICE_RANK, Decision, SettingState, part, said
from ..planner.rules import BLOCK_MARGIN
from .problem import Plan, Problem

AHEAD = 16
"""Slots the offset's steps are planned over."""
WRITE_COST = 3.0
"""What a change of the offset costs, in °C·h of the water's miss: a step left wrong for an
hour and a half."""
DEAD = 0.5
"""How far, in steps, the offset may sit from the plan's before it counts as a miss: the
plan's numbers wander between two steps from one slot to the next, and the offset
shouldn't follow them back and forth."""
RAMP = 1.0
"""The most the offset rises from one slot's step to the next: the plan raises it at most a
step an hour, and the steps never run ahead of it."""
BUDGET_SHARE = 0.5
"""Of what the day's budget leaves for the hours ahead, the share the offset may use."""
CHARGE_SHARE = 0.25
"""The plan charges in a slot where it gives the tank at least this share of it."""
MINIMUM_MARGIN = 2.0
SHORT_CYCLE_S = 1200.0
URGENT = 3
"""Ranks up to this start the compressor whatever its pace: protection minimums, comfort's
low edges, `must` deadlines in the default priority order."""


@dataclass(frozen=True)
class TankNow:
    top: float | None
    minimum: float | None
    charging: bool
    spent: bool = False
    """Its block has been active the longest (only behind a gateway with no fail-safe
    timeout): released, and not activated again until the pump has charged."""
    room: bool = True
    """The charge sensor is below the current mode's start: released, the block lets the
    pump charge."""
    unsafe: tuple[str, dict[str, Any]] | None = None
    """Why its charges may not be blocked at all (`planner.rules.periodic_unsafe`), or None."""


@dataclass(frozen=True)
class Now:
    t: datetime
    zone: tzinfo
    settings: dict[str, SettingState]
    tanks: dict[str, TankNow] = field(default_factory=dict)
    pools: dict[str, float | None] = field(default_factory=dict)
    rooms_below: dict[str, str] = field(default_factory=dict)
    """Per climate system, a room below its comfort range now, by name."""
    rooms_above: dict[str, str] = field(default_factory=dict)
    shifting: bool = False
    """Shifting by price on, and prices: price may move things."""
    budget: tuple[int, int] | None = None
    """Writes in the last day, and the soft budget."""
    boosts: dict[str, int] = field(default_factory=dict)
    """Tanks the household asked to charge now, not yet asked of the pump: the rank."""
    compressor_on: bool = False
    stopped_s: float | None = None
    """How long ago the compressor stopped, if it is idle."""
    starts_today: int | None = None
    pace: float | None = None
    """How many starts a day the pump made on its own."""
    policy: str | None = None
    """The auxiliary heater's policy."""
    ranks: dict[str, int] = field(default_factory=dict)
    """comfort_low and comfort_high's places in the priority order."""
    recent: dict[str, int] = field(default_factory=dict)
    """Per controlled setting, the changes made since midnight."""


def _price(now: Now) -> int:
    """Price's place in the priority order in force: the rank of what is decided by price."""
    return now.ranks.get("price", PRICE_RANK)


def _number(value: object, default: float = 0.0) -> float:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    return default


def steps(
    targets: Sequence[float], current: float, setting: SettingState, w2: float, allowed: int
) -> list[float]:
    """The offset's steps over the slots of `targets`, starting from `current`: closest to
    the planned offsets with at most `allowed` changes, each change costing `WRITE_COST`."""
    # Every step between where it is and the plan's targets, a step beyond: it rises a step a
    # slot, so one far above it is reached only through each between.
    each = setting.step or 1.0
    lo, hi = min(current, *targets) - each, max(current, *targets) + each
    values = sorted(
        {setting.fit(current)}
        | {setting.fit(t + d) for t in targets for d in (-1.0, -0.5, 0.0, 0.5, 1.0)}
        | {setting.fit(lo + k * each) for k in range(math.ceil((hi - lo) / each) + 1)}
    )
    # By the step it is at and the changes used so far: the least cost, and the path.
    best: dict[tuple[float, int], tuple[float, list[float]]] = {(current, 0): (0.0, [])}
    for target in targets:
        step: dict[tuple[float, int], tuple[float, list[float]]] = {}
        for (was, used), (score, path) in best.items():
            for v in values:
                if v > target + DEAD + 1e-9 or v - was > RAMP + 1e-9:
                    continue  # never ahead of the plan's rise, nor up more than a step
                changes = used + (v != was)
                if changes > allowed:
                    continue
                miss = w2 * max(0.0, abs(v - target) - DEAD) * 0.25
                total = score + miss + (WRITE_COST if v != was else 0.0)
                key = (v, changes)
                if key not in step or total < step[key][0]:
                    step[key] = (total, [*path, v])
        if not step:
            return [current] * len(targets)
        best = step
    # The last step stays past the slots looked at: its miss continues as long again, or a
    # step a little off would never be worth a change, round after round.
    last = targets[-1] if targets else current
    tail = len(targets) * w2 * 0.25
    return min(
        best.items(), key=lambda kv: kv[1][0] + tail * max(0.0, abs(kv[0][0] - last) - DEAD)
    )[1][1]


def decide(plan: Plan, problem: Problem, now: Now) -> list[Decision]:
    """What to ask of each controlled setting now, most important first."""
    out: list[Decision] = []
    out += _heating(plan, problem, now)
    out += _tanks(plan, problem, now)
    out += _pools(plan, problem, now)
    out += _auxiliary(plan, problem, now)
    return sorted(out, key=lambda d: d.rank)


def _allowed(now: Now, setting: str, settings: int) -> int:
    """Changes one controlled setting may make over the next four hours: what is left of its
    share of the day's soft budget, after its changes since midnight, spread over the
    hours left in the day; and no more than the budget leaves."""
    if now.budget is None:
        return AHEAD
    used, soft = now.budget
    if soft - used <= 0:
        return 0
    local = now.t.astimezone(now.zone)
    hours = max(1.0, 24 - local.hour - local.minute / 60)
    left = BUDGET_SHARE * soft / max(1, settings) - now.recent.get(setting, 0)
    return max(0, min(soft - used, math.ceil(left * min(1.0, 4 / hours))))


def _price_ahead(problem: Problem) -> tuple[float | None, float | None]:
    """The price now, and the mean over the next six hours."""
    now = problem.slots[0].price if problem.slots else None
    ahead = [s.price for s in problem.slots[1:25] if s.price is not None]
    return now, (sum(ahead) / len(ahead) if ahead else None)


def _heating(plan: Plan, problem: Problem, now: Now) -> list[Decision]:
    out = []
    config = sum(
        1 for ref in now.settings if ref.endswith(("/heating.offset", "/start_temp", "/stop_temp"))
    )
    for system in problem.systems:
        planned = plan.systems.get(system.scope)
        setting = now.settings.get(f"{system.scope}/heating.offset")
        if planned is None or setting is None or not planned.offset:
            continue
        current = _number(setting.current, system.offset_now)
        targets = [planned.offset[j // 4] for j in range(min(AHEAD, 4 * len(planned.offset)))]
        allowed = _allowed(now, setting.ref, config)
        if system.scope in now.rooms_below:
            allowed = max(allowed, 1)
        path = steps(targets, current, setting, system.water.step, allowed)
        value = path[0] if path else current
        # Whatever the plan expects, a room outside its comfort range now is never stepped
        # away from.
        if system.scope in now.rooms_below:
            value = max(value, current)
        elif system.scope in now.rooms_above:
            value = min(value, current)
        value = setting.paced(current, value)
        if value == current:
            continue
        room = planned.room[min(len(planned.room) - 1, 3)]
        price, ahead = _price_ahead(problem)
        if system.scope in now.rooms_below:
            rank = now.ranks.get("comfort_low", 2)
            why = part(R.ROOM_BELOW, room=now.rooms_below[system.scope])
        elif system.scope in now.rooms_above:
            rank = now.ranks.get("comfort_high", 5)
            why = part(R.ROOM_ABOVE, room=now.rooms_above[system.scope])
        elif value > current:
            rank = _price(now)
            cheaper = now.shifting and price is not None and ahead is not None and price < ahead
            why = part(R.STORING if cheaper else R.ROOMS_NEAR, temp=room)
        else:
            rank = _price(now)
            more_expensive = (
                now.shifting and price is not None and ahead is not None and price > ahead
            )
            why = part(R.USING_STORED if more_expensive else R.ROOMS_NEAR, temp=room)
        does = R.effect(current, value, setting.step)
        out.append(Decision(setting.ref, "set", {"value": value}, rank, **said(why, does)))
    return out


def _local(now: Now, t: float) -> str:
    return f"{datetime.fromtimestamp(t, now.zone):%H:%M}"


def _tanks(plan: Plan, problem: Problem, now: Now) -> list[Decision]:
    out = []
    pace = (
        now.pace is not None
        and now.starts_today is not None
        and now.starts_today >= now.pace * _day_share(now) + 1
    )
    for tank in problem.tanks:
        planned = plan.tanks.get(tank.scope)
        state = now.tanks.get(tank.scope)
        block = now.settings.get(f"{tank.scope}/block")
        boost = now.settings.get(f"{tank.scope}/boost_once")
        if planned is None or state is None or (block is None and boost is None):
            continue
        top, minimum = state.top, state.minimum
        if top is not None and minimum is not None and top <= minimum + MINIMUM_MARGIN:
            if block is not None and block.active:
                near_min = part(R.NEAR_MINIMUM, top=top, least=minimum)
                out.append(Decision(block.ref, "release", rank=1, **said(near_min)))
            if boost is not None and top < minimum and not state.charging:
                charging_now = part(R.BELOW_MINIMUM_CHARGING, top=top, least=minimum)
                out.append(Decision(boost.ref, "start", rank=1, **said(charging_now)))
            continue
        asked = now.boosts.get(tank.scope)
        if asked is not None and boost is not None:
            if not state.charging:
                as_asked = said(part(R.BOOST_ASKED))
                if block is not None and block.active:
                    out.append(Decision(block.ref, "release", rank=asked, **as_asked))
                out.append(Decision(boost.ref, "start", rank=asked, **as_asked))
            continue
        share = planned.share
        upcoming = [d for d in tank.deadlines if d.slot >= 0]
        first = min(upcoming, key=lambda d: d.slot) if upcoming else None
        rank = first.rank if first is not None else _price(now)
        charge = bool(share) and share[0] >= CHARGE_SHARE
        triggered = False
        # A charge is started only for a deadline: for price, the charges the pump starts by
        # itself are blocked and released, and the rooms keep the compressor meanwhile.
        if charge and boost is not None and not state.charging and first is not None:
            waits = None
            if not now.compressor_on and rank > URGENT:
                if pace:
                    waits = "today's compressor starts are ahead of the pump's own pace"
                elif now.stopped_s is not None and now.stopped_s < SHORT_CYCLE_S:
                    waits = "the compressor stopped only minutes ago"
            if waits is None:
                end = problem.slots[min(first.slot, len(problem.slots) - 1)].t + 900
                planned_charge = said(
                    part(R.DEADLINE_PLANNED, least=first.at_least, when=_local(now, end))
                )
                if block is not None and block.active:
                    out.append(Decision(block.ref, "release", rank=rank, **planned_charge))
                out.append(Decision(boost.ref, "start", rank=rank, **planned_charge))
                triggered = True
        if block is None or triggered:
            continue
        if state.unsafe is not None:
            if block.active:
                out.append(Decision(block.ref, "release", rank=1, **said(state.unsafe)))
            continue
        later = next((j for j, s in enumerate(share) if s >= CHARGE_SHARE), None)
        margin = MINIMUM_MARGIN if block.failsafe else BLOCK_MARGIN
        safe = top is not None and (minimum is None or top >= minimum + margin)
        if state.spent:
            # Blocked the longest: not again until the pump has charged.
            want = False
        elif block.active:
            # Blocked until the plan charges within the next slot, where the pump would then
            # charge: below its start. Above it, a release would start nothing.
            want = now.shifting and safe and (later is None or later > 1 or not state.room)
        else:
            # Blocked only while no charge is planned for the next hour, and not mid-charge.
            want = (
                now.shifting
                and safe
                and not state.charging
                and (later is None or later >= 4 or not state.room)
            )
        if want and not block.active:
            why = (
                part(R.BLOCK_PLANNED, when=_local(now, problem.slots[later].t))
                if later is not None and later < len(problem.slots)
                else part(R.BLOCK_PLANNED_NONE)
            )
            out.append(Decision(block.ref, "activate", rank=_price(now), **said(why)))
        elif not want and block.active:
            why = part(R.RELEASE_LONG if state.spent else R.RELEASE_PLANNED)
            # Blocked the longest, it is a limit respected, not price: ranked to survive a spent
            # budget.
            released = 1 if state.spent else min(rank, _price(now))
            out.append(Decision(block.ref, "release", rank=released, **said(why)))
    return out


def _day_share(now: Now) -> float:
    local = now.t.astimezone(now.zone)
    return (local.hour + local.minute / 60) / 24


def _pools(plan: Plan, problem: Problem, now: Now) -> list[Decision]:
    out: list[Decision] = []
    for pool in problem.pools:
        planned = plan.pools.get(pool.scope)
        start = now.settings.get(f"{pool.scope}/start_temp")
        stop = now.settings.get(f"{pool.scope}/stop_temp")
        temp = now.pools.get(pool.scope)
        comfort_range = pool.comfort_ranges[0] if pool.comfort_ranges else None
        if (
            planned is None
            or comfort_range is None
            or comfort_range.low is None
            or comfort_range.high is None
        ):
            continue
        if not now.shifting:
            for setting in (start, stop):
                if setting is not None and _changed(setting):
                    why = said(part(R.POOL_NO_SHIFTING))
                    out.append(Decision(setting.ref, "restore", rank=_price(now), **why))
            continue
        heat = bool(planned.share) and planned.share[0] >= CHARGE_SHARE
        if start is not None:
            if heat and temp is not None:
                value = start.fit(min(comfort_range.high - 0.5, temp + 0.5))
                why = said(part(R.POOL_PLANNED))
            else:
                value = start.fit(comfort_range.low)
                why = said(part(R.POOL_WAITS))
            if value != _number(start.current, value + 1):
                out.append(Decision(start.ref, "set", {"value": value}, _price(now), **why))
        if stop is not None:
            value = stop.fit(comfort_range.high)
            if value != _number(stop.current, value + 1):
                top = said(part(R.POOL_TOP))
                out.append(Decision(stop.ref, "set", {"value": value}, _price(now), **top))
    return out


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


def _auxiliary(plan: Plan, problem: Problem, now: Now) -> list[Decision]:
    out: list[Decision] = []
    stop = next(
        (lv for ref, lv in sorted(now.settings.items()) if ref.endswith("/auxiliary/stop_temp")),
        None,
    )
    power = next(
        (lv for ref, lv in sorted(now.settings.items()) if ref.endswith("/auxiliary/max_power")),
        None,
    )
    if problem.auxiliary is None:
        return out
    policy = problem.auxiliary.policy
    if power is not None:
        if policy == "limit" and problem.auxiliary.limit_kw is not None:
            value = power.fit(problem.auxiliary.limit_kw)
            limited = said(part(R.AUX_LIMITED, kw=value))
            out.append(Decision(power.ref, "set", {"value": value}, _price(now), **limited))
        elif _changed(power):
            as_pump = said(part(R.AUX_POWER_AS_PUMP))
            out.append(Decision(power.ref, "restore", rank=_price(now), **as_pump))
    if stop is None:
        return out
    used = sum(max(p.auxiliary_kw[:1] or [0.0]) for p in plan.systems.values())
    cold = bool(now.rooms_below)
    if policy != "pump" and used < 0.05 and not cold and stop.low is not None:
        kept_off = said(part(R.AUX_OFF_PLANNED))
        off = stop.fit(max(stop.low, AUXILIARY_OFF_C))
        if _number(stop.current, off + 1) != off:
            out.append(Decision(stop.ref, "set", {"value": off}, _price(now), **kept_off))
    elif _changed(stop):
        why = said(part(R.AUX_MAY_HELP if cold else R.AUX_PLANNED))
        out.append(Decision(stop.ref, "restore", rank=2 if cold else _price(now), **why))
    return out
