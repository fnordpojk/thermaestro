"""The plan over the horizon: a linear program, solved rank by rank.

**What it decides:** per climate system and hour, the heating offset (as a number, not yet
on the controlled setting's steps) and so the water; per slot, the share of the slot the
compressor heats each climate system, charges each tank and heats each pool (together at
most the whole slot: it serves one at a time); and the auxiliary heater's kW per hour.

**How the house follows** is the learned two-part model (`learn.house`), hour by hour: the
rooms pulled toward the water (its mean over the fit's lag) and the outdoor temperature,
the building's mass following the rooms; with internal heat gains where the model has it,
by who is expected home each hour. The model is three lags' fits: each follows its own
rooms and mass, and the rooms planned (their median, as learned) are the fits' mean. The
water follows the offset by the learned curve (`learn.pump.Water`), keeping a share of
where it was an hour before, and gives the house `K · (water - room)` kW, `K` the emitters'
learned output; the compressor and the auxiliary heater must give that heat. The offset
rises at most a step an hour: faster, the pump's degree minutes run deep and its auxiliary
heater starts. Where the
auxiliary heater is the pump's built-in one, not planned, it gives what the compressor
can't, as the pump's deep degree minutes start it then: below its stop, and at most half
its power, as the pump steps it up only as they deepen.

**What it costs:** the compressor's draw while it runs, its heat the draw times its COP at
the slot's source and the water it makes (a share of the ideal, learned or documented);
the auxiliary heater at COP 1. A tank's level follows its standing loss and the draws
expected; a pool its learned warming and cooling.

**The priority order** is solved in stages: the protection minimums first, then the
household's priority order (by default comfort's low edges, `must` and `should`
hot-water deadlines, comfort's high edges, the power limit, the pools' temperature ranges,
and price, which the household may place anywhere below `must` hot water), with quiet
hours and a fireplace right after comfort's low edges and `must` hot water, and never after
price (no charge in quiet hours, and no heat raised in them or with a fireplace on). Price's
stage is what the electricity costs, there only with shifting by price on; whatever price's
stage leaves open yields to it. Last, closeness to each comfort range's middle. Every
household intent is soft, its slack in its own unit (°C·h below a comfort range, °C short
at a deadline, kWh over a limit), so the plan always exists and says what falls short.

The COP depends on the water planned, so the plan is solved twice: first at the water of
the offset as it is now, then at the water the first solve planned.
"""

import statistics
import time
from collections.abc import Sequence
from dataclasses import dataclass, field, replace

from ..learn.cop import carnot
from ..learn.house import Hour
from .problem import (
    SLOT_H,
    Plan,
    PoolPlan,
    Problem,
    SystemPlan,
    TankPlan,
)
from .solver import INF, Program, Solved, Stage

MINIMUMS = "minimums"
QUIET = "quiet"
POOLS = "pools"
PRICE = "price"
CLOSENESS = "closeness"
"""The last stage: closeness to the middle of each comfort range."""
TOLERANCE = 0.001
"""How far above its optimum a stage may be relaxed by the ones after, in its own unit
(°C·h, °C, kWh): next to nothing, so what an earlier stage reached isn't traded away, but
not none, which a solver's rounding can't keep."""
CALM = 0.002
"""What each degree of change in a planned offset costs in the last stage: enough that it
doesn't wander between equal plans."""
UNPRICED = 0.01
"""Without prices or shifting by price, energy still counts, a little: no heat for nothing."""
REFINE = 1
RAMP = 1.0
"""The most a planned offset rises in an hour, in steps."""
AHEAD_OF_WATER = 1.0
"""How far above its water a climate system may be asked to settle, °C."""
OWN_SHARE = 0.5
"""The share of the pump's built-in auxiliary heater a plan counts on: its first steps."""


@dataclass
class _Built:
    program: Program
    stages: list[Stage]
    offset: dict[str, list[int]] = field(default_factory=dict)
    room: dict[str, list[int]] = field(default_factory=dict)
    water: dict[str, list[int]] = field(default_factory=dict)
    x: dict[str, list[int]] = field(default_factory=dict)
    add: dict[str, list[int]] = field(default_factory=dict)
    y: dict[str, list[int]] = field(default_factory=dict)
    level: dict[str, list[int]] = field(default_factory=dict)
    z: dict[str, list[int]] = field(default_factory=dict)
    temp: dict[str, list[int]] = field(default_factory=dict)
    kw: list[dict[int, float]] = field(default_factory=list)
    """The pump's electricity per slot, by column."""
    heat: dict[str, list[dict[int, float]]] = field(default_factory=dict)
    """Per system and hour, the heat the pump gives, by column; with `heat_const`."""
    heat_const: dict[str, list[float]] = field(default_factory=dict)
    why: str = ""


def _hourly(values: Sequence[float]) -> list[float]:
    return [sum(values[4 * h : 4 * h + 4]) / 4 for h in range(len(values) // 4)]


def _cop(share: float, made: float, source: float) -> float:
    return max(1.0, share * carnot(made, source))


def _mean(now: float | None, outdoor: Sequence[float], h: int) -> float:
    """The pump's mean outdoor temperature at the end of hour `h`, over a day: its mean now
    for the hours before the plan's, the forecast after."""
    hours = outdoor[max(0, h - 23) : h + 1]
    if now is None or h >= 23:
        return statistics.mean(hours)
    return (now * (23 - h) + sum(hours)) / 24


def _build(p: Problem, supply: dict[str, list[float]]) -> _Built:
    g = Program()
    stages: dict[str, dict[int, float]] = {}
    rank_of = {name: 2 + i for i, name in enumerate(p.order)}
    names = {v: k for k, v in rank_of.items()}

    def add(stage: str, column: int, weight: float) -> None:
        stages.setdefault(stage, {})
        stages[stage][column] = stages[stage].get(column, 0.0) + weight

    built = _Built(g, [])
    hours, slots = p.hours, len(p.slots)
    outdoor = _hourly([s.outdoor for s in p.slots])
    sun = _hourly([s.sun for s in p.slots])
    wind = _hourly([s.wind for s in p.slots])
    source = _hourly([s.source for s in p.slots])
    kw: list[dict[int, float]] = [{} for _ in range(slots)]
    load: list[dict[int, float]] = [{} for _ in range(slots)]
    """The compressor's share of each slot, by column."""
    distance: list[tuple[int, float]] = []
    """Columns of distance from the middle of a comfort range, °C·h, with their weight."""
    forced: list[tuple[int, float, int]] = []
    """Columns of °C asked ahead of the water, the kW of the auxiliary heater's heat a
    degree of it brings, and the hour."""
    calm: list[int] = []

    for s in p.systems:
        home = [s.home[h] if h < len(s.home) else 1.0 for h in range(hours)]
        here = Hour(p.slots[0].t, s.room, outdoor[0], None, sun[0], wind[0], home=home[0])
        now_water = s.water.water(outdoor[0], s.offset_now)
        before = list(s.water_before) or [now_water]
        # Each of the model's fits that can place the building's mass now, with the drift.
        placed = []
        for fit in s.model.fits:
            f = replace(fit, gamma=fit.gamma + s.drift)
            lag = max(1, int(f.lag))
            mass0 = f.mass(s.room, here, sum(before[-lag:]) / len(before[-lag:]))
            if mass0 is not None:
                placed.append((f, lag, mass0))
        if not placed:
            built.why = f"{s.scope}: the house model can't place the building's mass"
            continue
        f = placed[0][0]
        offset = [g.var(s.offset_low, s.offset_high, f"{s.scope} offset {h}") for h in range(hours)]
        room = [g.var(-INF, INF, f"{s.scope} room {h}") for h in range(hours)]
        water = [g.var(-INF, INF, f"{s.scope} water {h}") for h in range(hours)]
        built.offset[s.scope] = offset
        built.room[s.scope] = room
        built.water[s.scope] = water
        # The water follows the offset, keeping a share of where it was.
        curve = s.water
        for h in range(hours):
            row = {water[h]: 1.0, offset[h]: -curve.w2}
            const = curve.w0 + curve.w1 * outdoor[h]
            if h == 0:
                const += curve.a * before[-1]
            else:
                row[water[h - 1]] = -curve.a
            g.equal(row, const)
            # What the offset asks for (where the water would settle) never more than a
            # little above where the water can be: the pump's degree minutes add up the
            # difference, and once deep enough its auxiliary heater starts, at a COP of 1. A
            # slab follows slowly, so its offset rises only as fast as its water.
            # Beyond it, the auxiliary heater's heat at a COP of 1 is what it costs.
            settle = 1.0 - curve.a
            ahead = g.var(0.0, INF, f"{s.scope} ahead of its water {h}")
            g.row(
                {offset[h]: curve.w2 / settle, water[h]: -1.0, ahead: -1.0},
                -INF,
                AHEAD_OF_WATER - (curve.w0 + curve.w1 * outdoor[h]) / settle,
            )
            forced.append((ahead, s.emitters_kw_k, h))
            # And raised at most a step an hour, for the same reason.
            if h == 0:
                g.row({offset[0]: 1.0}, -INF, s.offset_now + RAMP)
            else:
                g.row({offset[h]: 1.0, offset[h - 1]: -1.0}, -INF, RAMP)
            # Not raised in quiet hours or with a fireplace on, unless what ranks above them
            # needs it: the steps it is raised by count against them.
            quiet = any(sl.quiet for sl in p.slots[4 * h : 4 * h + 4])
            fire = h < len(s.fireplace) and s.fireplace[h]
            if quiet or fire:
                raised = g.var(0.0, INF, f"{s.scope} raised in quiet hours {h}")
                if h == 0:
                    g.row({offset[0]: 1.0, raised: -1.0}, -INF, s.offset_now)
                else:
                    g.row({offset[h]: 1.0, offset[h - 1]: -1.0, raised: -1.0}, -INF, 0.0)
                add(QUIET, raised, 1.0)
        # Each fit follows its own room and mass, as it was evaluated; the planned room is
        # their mean, as the model predicts it.
        rooms_by_fit = []
        for n, (fi, lag, mass0) in enumerate(placed):
            own = [g.var(-INF, INF, f"{s.scope} room {n} {h}") for h in range(hours)]
            mass = [g.var(-INF, INF, f"{s.scope} mass {n} {h}") for h in range(hours)]
            for h in range(hours):
                if h == 0:
                    g.equal({mass[0]: 1.0}, mass0 + fi.r * (s.room - mass0))
                else:
                    g.equal({mass[h]: 1.0, mass[h - 1]: -(1 - fi.r), own[h - 1]: -fi.r}, 0.0)
                pull = fi.beta + fi.omega * wind[h] / 10
                keep = 1 - fi.alpha - pull
                # The water's mean over the lag: planned hours, and before them what was.
                coefs: dict[int, float] = {own[h]: 1.0, mass[h]: -keep}
                const = pull * outdoor[h] + fi.sigma * sun[h] / 100 + fi.gamma + fi.eta * home[h]
                for i in range(h - lag + 1, h + 1):
                    if i >= 0:
                        coefs[water[i]] = coefs.get(water[i], 0.0) - fi.alpha / lag
                    else:
                        known = before[i] if -i <= len(before) else before[0]
                        const += fi.alpha * known / lag
                g.equal(coefs, const)
            rooms_by_fit.append(own)
        for h in range(hours):
            mean = {room[h]: 1.0}
            for own in rooms_by_fit:
                mean[own[h]] = -1.0 / len(rooms_by_fit)
            g.equal(mean, 0.0)
        # The heat the water gives, and who gives it.
        k = s.emitters_kw_k
        xs = [g.var(0.0, 1.0, f"{s.scope} share {j}") for j in range(slots)]
        built.x[s.scope] = xs
        adds: list[int] = []
        if p.auxiliary is not None:
            for h in range(hours):
                most = p.auxiliary.kw
                if p.auxiliary.policy == "limit" and p.auxiliary.limit_kw is not None:
                    most = min(most, p.auxiliary.limit_kw)
                if p.auxiliary.policy == "not_when_expensive" and any(
                    sl.expensive for sl in p.slots[4 * h : 4 * h + 4]
                ):
                    most = 0.0
                if p.auxiliary.own:
                    most *= OWN_SHARE
                    stop = p.auxiliary.stop_c
                    if stop is not None and _mean(p.auxiliary.mean_c, outdoor, h) >= stop:
                        most = 0.0
                adds.append(g.var(0.0, max(0.0, most), f"{s.scope} auxiliary {h}"))
        built.add[s.scope] = adds
        heats: list[dict[int, float]] = []
        consts: list[float] = []
        for h in range(hours):
            # The pump gives at least the heat the water hands the house, K · (water - room),
            # and what warms the emitters themselves, C · the water's rise; nothing where that
            # is below zero, as when a slab cooling heats the rooms with heat stored before.
            # More than the compressor and the auxiliary heater can give is physics, not an
            # intent: the plan keeps it first.
            given: dict[int, float] = {}
            cop = _cop(s.share, supply[s.scope][h], source[h])
            row = {water[h]: -k - s.emitters_kwh_k, room[h]: k}
            const = 0.0
            if h == 0:
                const = -s.emitters_kwh_k * before[-1]
            else:
                row[water[h - 1]] = s.emitters_kwh_k
            short = g.var(0.0, INF, f"{s.scope} heat short {h}")
            row[short] = 1.0
            add(MINIMUMS, short, 1.0)
            for j in range(4 * h, 4 * h + 4):
                row[xs[j]] = s.draw_kw * cop * SLOT_H
                given[xs[j]] = s.draw_kw * cop * SLOT_H
            if adds:
                row[adds[h]] = 1.0
                given[adds[h]] = 1.0
            g.row(row, const, INF)
            heats.append(given)
            consts.append(0.0)
        built.heat[s.scope] = heats
        built.heat_const[s.scope] = consts
        for j in range(slots):
            load[j][xs[j]] = 1.0
            kw[j][xs[j]] = kw[j].get(xs[j], 0.0) + s.draw_kw
            if adds:
                kw[j][adds[j // 4]] = kw[j].get(adds[j // 4], 0.0) + 1.0
        # The rooms' comfort ranges, and how far from their middles.
        ua = k * f.beta / f.alpha if f.alpha > 0 else 0.0
        reference = _cop(s.share, supply[s.scope][0], source[0])
        per_degree = ua / reference / max(1, len(s.rooms))
        """kWh of electricity a °C·h of one room's distance from its middle is worth."""
        for r in s.rooms:
            for h in range(hours):
                comfort_range = (
                    r.comfort_ranges[h] if h < len(r.comfort_ranges) else r.comfort_ranges[-1]
                )
                if comfort_range.low is not None:
                    short = g.var(0.0, INF, f"{r.scope} below {h}")
                    g.row({room[h]: 1.0, short: 1.0}, comfort_range.low - r.off, INF)
                    add("comfort_low", short, 1.0)
                if comfort_range.high is not None:
                    over = g.var(0.0, INF, f"{r.scope} above {h}")
                    g.row({room[h]: 1.0, over: -1.0}, -INF, comfort_range.high - r.off)
                    add("comfort_high", over, 1.0)
                if comfort_range.low is not None and comfort_range.high is not None:
                    middle = (comfort_range.low + comfort_range.high) / 2
                    up = g.var(0.0, INF)
                    down = g.var(0.0, INF)
                    g.equal({room[h]: 1.0, up: -1.0, down: 1.0}, middle - r.off)
                    distance += [(up, per_degree), (down, per_degree)]
        for h in range(hours):
            change = g.var(0.0, INF)
            if h == 0:
                g.row({change: 1.0, offset[0]: -1.0}, -s.offset_now, INF)
                g.row({change: 1.0, offset[0]: 1.0}, s.offset_now, INF)
            else:
                g.row({change: 1.0, offset[h]: -1.0, offset[h - 1]: 1.0}, 0.0, INF)
                g.row({change: 1.0, offset[h]: 1.0, offset[h - 1]: -1.0}, 0.0, INF)
            calm.append(change)

    for t in p.tanks:
        ys = [g.var(0.0, 1.0, f"{t.scope} share {j}") for j in range(slots)]
        top = max(t.ceiling, t.level)
        levels = [g.var(-INF, top, f"{t.scope} level {j}") for j in range(slots)]
        built.y[t.scope], built.level[t.scope] = ys, levels
        for j in range(slots):
            heat = t.draw_kw * _cop(t.share, t.ceiling, p.slots[j].source) * SLOT_H / t.kwh_per_k
            keep = 1 - t.loss * SLOT_H
            row = {levels[j]: 1.0, ys[j]: -heat}
            const = t.loss * t.room_c * SLOT_H - (t.draws[j] if j < len(t.draws) else 0.0)
            if j == 0:
                const += keep * t.level
            else:
                row[levels[j - 1]] = -keep
            g.equal(row, const)
            load[j][ys[j]] = 1.0
            kw[j][ys[j]] = t.draw_kw
            if p.slots[j].quiet:
                # No charge in quiet hours, unless what ranks above them needs it.
                charged = g.var(0.0, INF, f"{t.scope} charged in quiet hours {j}")
                g.row({ys[j]: 1.0, charged: -1.0}, -INF, 0.0)
                add(QUIET, charged, SLOT_H)
            for least in (t.minimum, t.least):
                if least is not None:
                    short = g.var(0.0, INF)
                    g.row({levels[j]: 1.0, short: 1.0}, least, INF)
                    add(MINIMUMS, short, SLOT_H)
        for d in t.deadlines:
            if 0 <= d.slot < slots:
                short = g.var(0.0, INF, f"{t.scope} short {d.slot}")
                g.row({levels[d.slot]: 1.0, short: 1.0}, d.at_least, INF)
                add(names.get(d.rank, "should_deadlines"), short, 1.0)

    for pool in p.pools:
        zs = [g.var(0.0, 1.0, f"{pool.scope} share {j}") for j in range(slots)]
        temps = [g.var(-INF, INF, f"{pool.scope} temp {j}") for j in range(slots)]
        built.z[pool.scope], built.temp[pool.scope] = zs, temps
        for j in range(slots):
            keep = 1 - pool.b * SLOT_H
            row = {temps[j]: 1.0, zs[j]: -pool.a * SLOT_H}
            const = pool.b * p.slots[j].outdoor * SLOT_H
            if j == 0:
                const += keep * pool.temp
            else:
                row[temps[j - 1]] = -keep
            g.equal(row, const)
            load[j][zs[j]] = 1.0
            kw[j][zs[j]] = pool.draw_kw
            comfort_range = (
                pool.comfort_ranges[j] if j < len(pool.comfort_ranges) else pool.comfort_ranges[-1]
            )
            if comfort_range.low is not None:
                short = g.var(0.0, INF)
                g.row({temps[j]: 1.0, short: 1.0}, comfort_range.low, INF)
                add(POOLS, short, SLOT_H)
            if comfort_range.high is not None:
                over = g.var(0.0, INF)
                g.row({temps[j]: 1.0, over: -1.0}, -INF, comfort_range.high)
                add(POOLS, over, SLOT_H)

    for j, sl in enumerate(p.slots):
        if load[j]:
            g.row(load[j], -INF, 1.0)  # one compressor: one thing at a time
        if sl.power_limit is not None and kw[j]:
            over = g.var(0.0, INF, f"over the limit {j}")
            g.row({**kw[j], over: -1.0}, -INF, sl.power_limit - sl.other_kw)
            add("power_peak", over, SLOT_H)
    built.kw = kw

    # Price: what the electricity costs, as a stage at price's place in the household's
    # order, with shifting by price on and prices known. Then last, closeness to the middle
    # of each comfort range: what decides without price, and breaks ties with it.
    cost: dict[int, float] = {}
    last: dict[int, float] = {}
    prices = [sl.price for sl in p.slots if sl.price is not None]
    priced = p.price and len(prices) >= 4
    spread = 1.0
    if priced:
        ordered = sorted(prices)
        spread = ordered[int(0.9 * (len(ordered) - 1))] - ordered[int(0.1 * (len(ordered) - 1))]
        spread = max(spread, 0.05 * abs(statistics.mean(prices)), 1e-3)
    energy = cost if priced else last
    for j, sl in enumerate(p.slots):
        for c, v in kw[j].items():
            if priced and sl.price is not None:
                weight = sl.price * v * SLOT_H / spread
            else:
                weight = UNPRICED * v * SLOT_H
            energy[c] = energy.get(c, 0.0) + weight
    for c, kw_per_k, h in forced:
        price = statistics.mean(
            [sl.price for sl in p.slots[4 * h : 4 * h + 4] if sl.price is not None] or [0.0]
        )
        per_kwh = price / spread if priced else UNPRICED
        energy[c] = energy.get(c, 0.0) + max(per_kwh, UNPRICED) * kw_per_k
    if cost:
        stages[PRICE] = cost
    for c, w in distance:
        last[c] = last.get(c, 0.0) + w
    for c in calm:
        last[c] = last.get(c, 0.0) + CALM
    sequence = [MINIMUMS, *p.order]
    if QUIET in stages:
        # Quiet hours and a fireplace yield to rooms below their comfort ranges and to
        # `must` hot water, as in the rules, and come before the rest. Never after price's
        # stage: where the household places price above comfort's low edges, they come right
        # before it, so price alone never decides a charge or a raise in them. Without
        # shifting by price, or without prices, price has no stage, and they stay put.
        above = [sequence.index(n) for n in ("comfort_low", "must_deadlines") if n in sequence]
        at = max(above, default=0) + 1
        if PRICE in stages:
            at = min(at, sequence.index(PRICE))
        sequence.insert(at, QUIET)
    built.stages = [Stage(name, stages[name], TOLERANCE) for name in sequence if name in stages]
    built.stages.append(Stage(CLOSENESS, last, 0.0))
    return built


def plan(p: Problem, time_limit_s: float = 30.0, refine: int = REFINE) -> Plan:
    """The plan for `p`, or why there is none."""
    began = time.monotonic()
    if p.hours < 1:
        return Plan(False, "no horizon")
    supply = {
        s.scope: [
            (s.water_before[-1] if s.water_before else s.water.water(sl.outdoor, s.offset_now))
            + s.water.lift
            for sl in p.slots[::4]
        ]
        for s in p.systems
    }
    built: _Built | None = None
    solved: Solved | None = None
    for _ in range(refine + 1):
        built = _build(p, supply)
        left = max(1.0, time_limit_s - (time.monotonic() - began))
        solved = built.program.solve(built.stages, left)
        if not solved.ok:
            return Plan(False, solved.why or built.why, seconds=time.monotonic() - began)
        for scope, waters in built.water.items():
            system = next(s for s in p.systems if s.scope == scope)
            supply[scope] = [solved.x[c] + system.water.lift for c in waters]
    if built is None or solved is None:
        return Plan(False, "not solved")
    return _read(p, built, solved, time.monotonic() - began)


def _read(p: Problem, b: _Built, s: Solved, seconds: float) -> Plan:
    x = s.x
    out = Plan(True, b.why, stages=dict(s.values), widened=list(s.widened), seconds=seconds)
    for system in p.systems:
        scope = system.scope
        if scope not in b.offset:
            continue
        sp = SystemPlan(scope)
        sp.offset = [x[c] for c in b.offset[scope]]
        sp.water = [x[c] for c in b.water[scope]]
        sp.room = [x[c] for c in b.room[scope]]
        sp.heat_kw = [
            sum(v * x[c] for c, v in given.items()) + const
            for given, const in zip(b.heat[scope], b.heat_const[scope], strict=True)
        ]
        sp.auxiliary_kw = [x[c] for c in b.add.get(scope, [])]
        sp.share = [x[c] for c in b.x[scope]]
        out.systems[scope] = sp
    for t in p.tanks:
        out.tanks[t.scope] = TankPlan(
            t.scope, [x[c] for c in b.y[t.scope]], [x[c] for c in b.level[t.scope]]
        )
    for pool in p.pools:
        out.pools[pool.scope] = PoolPlan(
            pool.scope, [x[c] for c in b.z[pool.scope]], [x[c] for c in b.temp[pool.scope]]
        )
    out.kw = [sum(v * x[c] for c, v in kw.items()) for kw in b.kw]
    out.cost = sum(
        k * SLOT_H * sl.price for k, sl in zip(out.kw, p.slots, strict=True) if sl.price is not None
    )
    out.stages.pop(CLOSENESS, None)
    out.stages.pop(PRICE, None)  # what it costs, not what falls short
    out.stages = {k: max(0.0, round(v, 6)) for k, v in out.stages.items()}
    return out
