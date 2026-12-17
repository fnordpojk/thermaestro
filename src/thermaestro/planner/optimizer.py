"""The optimizer in the running core: from what the planner gathered and what has been
learned, the problem over the next 48 hours; the plan; and what it asks of the controlled
settings.

An intent is planned here only where what it rests on is learned and validated (or pinned):
- a climate system: its house model (the one with internal heat gains once that has
  beaten it, with who is expected home), how its water follows the offset, its emitters'
  output, and a room with a fresh temperature; its COP and draw learned or documented;
- a tank: its standing loss and its week, and its volume;
- a pool: how fast it warms and cools.

The rules plan whatever isn't covered. The weather is the forecast, its learned bias
taken off; the source the brine as it came in over the last hour (or the forecast outdoor
temperature, for a pump without brine); the power limit the one in force now, and the
household's own load that of the last hour, for the whole horizon. What was measured is
read only up to the last minute surely written, so that Shadow plans as Active does.
"""

import asyncio
import logging
import math
import statistics
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from ..cap.model import Rating
from ..core.executor import COUNTED, split
from ..core.failures import failures
from ..core.gridrules import GridLimits
from ..core.host import PluginHost
from ..core.values import Key, Sample, Values
from ..intents.resolve import Resolver
from ..learn import Learnings
from ..learn.efficiency import DHW, HEATING
from ..learn.emitters import EMITTERS, STORED
from ..learn.energy import DRAW, STARTS
from ..learn.forecast import correction
from ..learn.heating import HOUSEHOLD, MODEL, WATER
from ..learn.hotwater import CEILING
from ..learn.house import HouseModel
from ..learn.inputs import States, states
from ..learn.model import mark
from ..learn.occupied import Expected, asked_away
from ..learn.pool import POOL
from ..learn.pump import Water
from ..optimize import (
    Auxiliary,
    ComfortRange,
    Deadline,
    Plan,
    Pool,
    Problem,
    Room,
    Slot,
    System,
    Tank,
    settings,
)
from ..optimize import plan as solve
from ..store import Database, Rated, Transaction
from . import rules
from .model import Decision, Memory, Situation

if TYPE_CHECKING:
    from ..core.weather import Weather

log = logging.getLogger(__name__)
MAKING = mark("Making the optimizer's problem")
SOLVING = mark("Solving the optimizer's problem")
READING = mark("Reading a forecast for the optimizer")

HORIZON_H = 48
SLOTS = 4 * HORIZON_H
TIME_LIMIT_S = 30.0
PLAN_BUDGET_S = 30.0
"""The longest a plan may take, its problem made and solved together: past it, the plan
has failed and the rules drive."""
SOLVER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="thermaestro-solve")
"""Plans are solved one at a time, on a thread of their own. A solve the budget cut off
continues there until its own limit, and delays the next one rather than run alongside it."""
WATER_KJ_L_K = 4.186
MUST_MARGIN = 1.0
"""A `must` hot-water deadline is planned this much warmer: what is drawn isn't known."""
AUXILIARY_KW = 3.0
"""The auxiliary heater's power where the pump doesn't say."""
BEYOND = 1.0
"""How far past the offsets the house was learned on the plan may go, in steps."""
DRIFT_GAIN = 0.15
"""The share of an hour's miss carried into the drift."""
DRIFT_MOST = 1.0
"""The most drift carried, °C an hour."""
MARGIN_ERRORS = 2.0
MARGIN_LEAST, MARGIN_MOST = 0.25, 0.75
"""The margin kept inside each comfort range, °C: twice the house model's own mean miss six hours
ahead, within these."""

WATER_UNVALIDATED = mark("how its water follows the offset hasn't been validated")
POOL_UNVALIDATED = mark("how it warms and cools hasn't been validated")
NO_COP = mark("its COP or the compressor's draw isn't known")
HOUSE_UNVALIDATED = mark("its house model hasn't been validated")
NO_OFFSET = mark("its offset isn't a controlled setting in use")
TANK_UNVALIDATED = mark("its standing loss and its week haven't been validated")
NO_VOLUME = mark("its volume isn't known")
NO_COMFORT_RANGE = mark("it has no comfort range")
NO_TANK_SETTING = mark("neither its block nor its boost is a controlled setting in use")
NO_POOL_SETTING = mark("none of its controlled settings is in use")
NO_ROOM = mark("no room in it has a fresh temperature")
NO_DRAW = mark("the compressor's draw isn't known")
HEATING_OFF = mark("the pump's heating stop has heating off")
ROOM_CONTROL = mark("the pump's built-in room control is on: no shifting by price")
EMITTERS_UNVALIDATED = mark("what its emitters give hasn't been validated")
NOTHING = mark("nothing it could plan yet: every intent is with the rules")
OVER = mark("it took over 30 seconds")
BUSY = mark("the solve before it was still running")


def _numeric(s: Sample) -> float | None:
    return s.value


def retrieved(future: "asyncio.Future[Any]") -> None:
    """Its outcome taken, so a solve no one awaits any more (cut off by a budget) isn't
    reported as an exception never retrieved."""
    if not future.cancelled():
        future.exception()


def held_mean(
    found: States,
    start: float,
    end: float,
    of: Callable[[Sample], float | None] = _numeric,
) -> float | None:
    """The mean from `start` to `end`, each good reading held until the next reading while
    its plugin is heard from: what is stored is a point's changes, and a mean of those would
    weight a reading by how often the point moved, not by how long it held. A silence ends a
    reading at the plugin's last sample before it. A reading that isn't good ends the one
    before it, as the supply's does while a charge takes the water: what the water was then
    isn't known, and the heating's water before it doesn't stand for it."""
    rows = [(s.t, of(s) if s.quality == "good" else None) for s in found.samples]
    total = held = 0.0
    for i, (t, value) in enumerate(rows):
        if value is None:
            continue
        until = rows[i + 1][0] if i + 1 < len(rows) else end
        span = min(until, found.silent(t), end) - max(t, start)
        if span > 0:
            total += value * span
            held += span
    return total / held if held > 0 else None


def _running(s: Sample) -> float | None:
    """A compressor's state as the share of the time it ran."""
    return None if s.text is None else float(s.text == "running")


@dataclass(frozen=True)
class RoomAsked:
    """What a room's intents ask of it, hour by hour, as they ask it: the comfort range's low
    edge without the margin the plan keeps inside it, and which intents set it."""

    system: str
    name: str
    low: tuple[float | None, ...]
    by: tuple[tuple[str, ...], ...]
    reach_h: float
    """How long its heat takes to show: a comfort range can't be met sooner."""


@dataclass(frozen=True)
class DeadlineAsked:
    """A hot-water deadline as its intent asks it, without the margin a `must` is planned
    with."""

    by: str
    scope: str
    slot: int
    at_least: float
    strength: str


@dataclass
class Watched:
    """What each planned intent asks, for evaluating how it stands in the plan."""

    rooms: dict[str, RoomAsked] = field(default_factory=dict)
    deadlines: list[DeadlineAsked] = field(default_factory=list)


@dataclass
class Optimized:
    ok: bool
    why: str = ""
    problem: Problem | None = None
    plan: Plan | None = None
    decisions: list[Decision] = field(default_factory=list)
    covered: frozenset[str] = frozenset()
    """The controlled settings it decided for; the rules decide the rest."""
    notes: list[tuple[str, str]] = field(default_factory=list)
    """Intents it left to the rules, by scope, and why: a message for the web UI's catalog."""
    watched: Watched = field(default_factory=Watched)


class Optimizer:
    def __init__(
        self,
        db: Database,
        values: Values,
        host: PluginHost,
        learnings: Learnings,
        weather: "Weather | None" = None,
    ) -> None:
        self._db = db
        self._values = values
        self._host = host
        self._learnings = learnings
        self._weather = weather
        self.last: Optimized | None = None
        self.memory = Memory()
        """The planner's memory: when the compressor last stopped is stored there."""
        self._was_on: bool | None = None
        self._expected: dict[str, dict[float, float]] = {}
        """Per climate system: how warm each plan expected its rooms to be an hour on, by
        when."""
        self.drift: dict[str, float] = {}
        """Per climate system: the learned correction of the house model; the planner's
        memory, stored across a restart."""
        self.occupied: Callable[[], str | None] | None = None
        """Whether anyone is home as last known (`occupancy`): home, away, or None."""
        self._watched = Watched()
        self._solving: asyncio.Future[Any] | None = None

    # --- a round ---------------------------------------------------------------------------

    async def run(self, sit: Situation, resolver: Resolver) -> Optimized:
        """The plan, within `PLAN_BUDGET_S`: past it, a failed one, and the rules drive."""
        deadline = asyncio.get_running_loop().time() + PLAN_BUDGET_S
        try:
            async with asyncio.timeout_at(deadline):
                return await self._run(sit, resolver, deadline)
        except TimeoutError:
            log.warning("the optimizer's plan took over %s s: the rules drive", PLAN_BUDGET_S)
            self.last = Optimized(False, OVER)
            return self.last

    async def _run(self, sit: Situation, resolver: Resolver, deadline: float) -> Optimized:
        try:
            problem, covered, notes = await self.problem(sit, resolver)
        except Exception as e:  # noqa: BLE001 - logged and raised as an event
            failures.failed("optimizer.problem", MAKING, e, logger=log)
            self.last = Optimized(False, f"{e}")
            return self.last
        failures.worked("optimizer.problem")
        watched = self._watched
        if not covered:
            self.last = Optimized(False, NOTHING, problem, notes=notes, watched=watched)
            return self.last
        try:
            found = await self._solve(problem, deadline)
        except Exception as e:  # noqa: BLE001 - logged and raised as an event
            failures.failed("optimizer.solve", SOLVING, e, logger=log)
            self.last = Optimized(False, f"{e}", problem, notes=notes, watched=watched)
            return self.last
        if found is None:
            self.last = Optimized(False, BUSY, problem, notes=notes, watched=watched)
            return self.last
        failures.worked("optimizer.solve")  # a solve ran to its end, plan or not
        if found.ok:
            for scope, planned in found.systems.items():
                if planned.room:
                    stored = self._expected.setdefault(scope, {})
                    stored[problem.slots[0].t + 3600] = planned.room[0]
                    for t in [t for t in stored if t < problem.slots[0].t]:
                        del stored[t]
        if not found.ok:
            self.last = Optimized(False, found.why, problem, found, notes=notes, watched=watched)
            return self.last
        decisions = settings.decide(found, problem, await self.now(sit, problem))
        mine = [replace_planner(d) for d in decisions if d.setting in covered]
        self.last = Optimized(True, "", problem, found, mine, covered, notes, watched)
        return self.last

    async def preview(self, sit: Situation, resolver: Resolver) -> Optimized:
        """The plan as it would be now, stored nowhere: for an answer as something is asked.
        What the plans an hour ago expected isn't checked off by it, nor the drift moved.
        Within the same budget as a plan."""
        deadline = asyncio.get_running_loop().time() + PLAN_BUDGET_S
        try:
            async with asyncio.timeout_at(deadline):
                try:
                    problem, covered, notes = await self.problem(sit, resolver, preview=True)
                except Exception as e:  # noqa: BLE001 - logged and raised as an event
                    failures.failed("optimizer.problem", MAKING, e, logger=log)
                    return Optimized(False, f"{e}")
                watched = self._watched
                if not covered:
                    return Optimized(False, NOTHING, problem, notes=notes, watched=watched)
                found = await self._solve(problem, deadline)
        except TimeoutError:
            return Optimized(False, OVER)
        if found is None:
            return Optimized(False, BUSY, problem, notes=notes, watched=watched)
        return Optimized(found.ok, found.why, problem, found, notes=notes, watched=watched)

    async def _solve(self, problem: Problem, deadline: float) -> Any:
        """The plan, solved on the solver's thread within what is left of the budget; None
        while a solve before it still runs there."""
        if self._solving is not None and not self._solving.done():
            return None
        loop = asyncio.get_running_loop()
        limit = max(1.0, min(TIME_LIMIT_S, deadline - loop.time()))
        self._solving = loop.run_in_executor(SOLVER, solve, problem, limit)
        self._solving.add_done_callback(retrieved)
        # Shielded: cut off, the solve continues, and `_solving` says so until it ends.
        return await asyncio.shield(self._solving)

    async def between(self, sit: Situation) -> list[Decision]:
        """Between slots, only hot water: from the slot's plan, with what is observed now."""
        last = self.last
        if last is None or not last.ok or last.plan is None or last.problem is None:
            return []
        tanks_only = Problem(
            last.problem.slots,
            tanks=last.problem.tanks,
            order=last.problem.order,
            price=last.problem.price,
        )
        decisions = settings.decide(last.plan, tanks_only, await self.now(sit, tanks_only))
        return [replace_planner(d) for d in decisions if d.setting in last.covered]

    # --- the problem -----------------------------------------------------------------------

    async def problem(
        self, sit: Situation, resolver: Resolver, *, preview: bool = False
    ) -> tuple[Problem, frozenset[str], list[tuple[str, str]]]:
        t0 = sit.now.timestamp() // 900 * 900
        starts = [t0 + 900 * j for j in range(SLOTS)]
        self._watched = Watched()
        covered: set[str] = set()
        notes: list[tuple[str, str]] = []
        slots = await self._slots(sit, starts)
        units = self._units()
        systems = []
        for system in sorted(sit.caps.systems):
            found, why = await self._system(sit, resolver, system, units, starts, preview)
            if found is None:
                notes.append((system, why))
                continue
            systems.append(found)
            covered.add(f"{system}/heating.offset")
        tanks = []
        for scope in sorted(sit.tanks):
            found_tank, why = await self._tank(sit, scope, units, starts)
            if found_tank is None:
                notes.append((scope, why))
                continue
            tanks.append(found_tank)
            covered |= {f"{scope}/block", f"{scope}/boost_once"}
        pools = []
        for scope in sorted(sit.pools):
            found_pool, why = self._pool(sit, scope, units)
            if found_pool is None:
                notes.append((scope, why))
                continue
            pools.append(found_pool)
            covered |= {f"{scope}/start_temp", f"{scope}/stop_temp"}
        auxiliary = self._auxiliary(sit)
        if auxiliary is not None and systems:
            covered |= {
                ref
                for ref in sit.settings
                if ref.endswith(("/auxiliary/stop_temp", "/auxiliary/max_power"))
            }
        else:
            auxiliary = None
        published = [p for p in sit.prices if not p.estimated]
        problem = Problem(
            tuple(slots),
            tuple(systems),
            tuple(tanks),
            tuple(pools),
            auxiliary,
            tuple(sit.force.order),
            sit.force.price and bool(published),
        )
        return problem, frozenset(c for c in covered if c in sit.settings), notes

    def _units(self) -> dict[str, dict[str, Any]]:
        """Per pump unit, `instance:path`: its compressor's documented figures, its tanks'
        volumes, and its brine point."""
        out: dict[str, dict[str, Any]] = {}
        for instance_id, instance in sorted(self._host.instances.items()):
            described = instance.described
            if described is None:
                continue
            paths = {p.path for p in described.points}
            for unit in (n.path for n in described.nodes if n.kind == "unit"):
                below = [n for n in described.nodes if n.path.startswith(f"{unit}/")]
                compressor = next((n for n in below if n.kind == "compressor"), None)
                brine = next(
                    (
                        Key(instance_id, p)
                        for p in sorted(paths)
                        if p.startswith(f"{unit}/") and p.endswith("/brine.in.temp")
                    ),
                    None,
                )
                out[f"{instance_id}:{unit}"] = {
                    "rating": compressor.rating if compressor is not None else None,
                    "liters": {
                        f"{instance_id}:{n.path}": n.rating.liters
                        for n in below
                        if n.kind == "dhw_tank" and n.rating is not None and n.rating.liters
                    },
                    "brine": brine,
                    "compressor": next(
                        (
                            Key(instance_id, f"{n.path}/state")
                            for n in below
                            if n.kind == "compressor" and f"{n.path}/state" in paths
                        ),
                        None,
                    ),
                }
        return out

    @staticmethod
    def _unit_of(scope: str) -> str:
        instance, path = split(scope)
        return f"{instance}:{path.split('/')[0]}"

    async def _slots(self, sit: Situation, starts: list[float]) -> list[Slot]:
        prices = {p.start.timestamp(): p for p in sit.prices}
        weather = await self._forecasts(sit, starts)
        brine = await self._brine(sit)
        limit = rules.power_limit(sit)
        other = await self._other_kw(sit)
        published = [p for p in sit.prices if not p.estimated]
        out = []
        for j, t in enumerate(starts):
            price = prices.get(t)
            at = datetime.fromtimestamp(t, UTC)
            signal = rules.signal(published, at) if price is not None else None
            outdoor, sun, wind = weather[j]
            out.append(
                Slot(
                    t,
                    price=price.value if price is not None else None,
                    estimated=price.estimated if price is not None else False,
                    outdoor=outdoor,
                    sun=sun,
                    wind=wind,
                    source=brine if brine is not None else outdoor,
                    power_limit=limit,
                    other_kw=other,
                    expensive=signal is not None and signal < rules.EXPENSIVE,
                    quiet=rules.quiet_at(sit, at),
                )
            )
        return out

    async def _forecasts(
        self, sit: Situation, starts: list[float]
    ) -> list[tuple[float, float, float]]:
        """Per slot: the outdoor temperature (its learned bias taken off), the sun, the
        wind. Where nothing is forecast, the outdoor temperature as it is now."""
        from ..core.sensors import SITE
        from ..core.weather import INSTANT, value_at

        now_out = self._number(self._values.latest.get(Key(SITE, "outdoor/temperature")))
        if now_out is None:
            now_out = next(
                (
                    self._number(e)
                    for k, e in sorted(self._values.latest.items(), key=lambda kv: kv[0].instance)
                    if k.point.endswith("/outdoor.temp") and self._number(e) is not None
                ),
                None,
            )
        fallback = now_out if now_out is not None else 0.0
        first = datetime.fromtimestamp(starts[0], UTC)
        last = datetime.fromtimestamp(starts[-1] + 900, UTC)
        found: dict[str, Any] = {}
        if self._weather is not None:
            for quantity in ("temperature", "irradiance.global", "wind_speed"):
                part = f"optimizer.forecast:{quantity}"
                try:
                    found[quantity] = await self._weather.forecast(quantity, first, last)
                except Exception as e:  # noqa: BLE001 - logged and raised as an event
                    failures.failed(part, READING, e, where=quantity, logger=log)
                else:
                    failures.worked(part)
        out = []
        for t in starts:
            mid = datetime.fromtimestamp(t + 450, UTC)
            hours = (t + 450 - sit.now.timestamp()) / 3600
            temp = None
            if "temperature" in found:
                temp = value_at(found["temperature"].spans, mid, True)
                if temp is not None:
                    temp -= correction(self._learnings, found["temperature"].source, max(0, hours))
            sun = (
                value_at(found["irradiance.global"].spans, mid, "irradiance.global" in INSTANT)
                if "irradiance.global" in found
                else None
            )
            wind = value_at(found["wind_speed"].spans, mid, True) if "wind_speed" in found else None
            out.append((temp if temp is not None else fallback, sun or 0.0, wind or 0.0))
        return out

    async def _brine(self, sit: Situation) -> float | None:
        """The brine as it came in over the last hour."""
        for unit in self._units().values():
            if unit["brine"] is not None:
                found = await self._hour_mean(unit["brine"], sit.now.timestamp())
                if found is not None:
                    return found
        return None

    async def _other_kw(self, sit: Situation) -> float:
        """The household's own load over the last hour: the house's, less the pump's (the
        compressor's learned draw for the share of the hour it ran, and the auxiliary
        heater's power). Without the house's power, none."""
        found = GridLimits(self._db, self._values).house_power()
        if found is None:
            return 0.0
        now = sit.now.timestamp()
        house = await self._hour_mean(found[0], now)
        if house is None:
            return 0.0
        pump = 0.0
        for unit, info in self._units().items():
            if info["compressor"] is not None:
                ran = await self._hour_mean(info["compressor"], now, _running)
                draw = self._draw(unit, "heating", info.get("rating"))
                pump += (ran or 0.0) * (draw or 0.0)
            instance, path = split(unit)
            added = await self._hour_mean(Key(instance, f"{path}/auxiliary/power"), now)
            pump += added or 0.0
        return max(0.0, house * found[1] - pump)

    def _draw(self, unit: str, purpose: str, rating: Rating | None) -> float | None:
        draws = self._learnings.used(DRAW, unit)
        if isinstance(draws, dict):
            for p in (purpose, "heating"):
                if isinstance(draws.get(p), int | float):
                    return float(draws[p])
        if rating is not None and rating.heating:
            return rating.heating[0].elec_kw
        return None

    async def _system(
        self,
        sit: Situation,
        resolver: Resolver,
        system: str,
        units: dict[str, dict[str, Any]],
        starts: list[float],
        preview: bool = False,
    ) -> tuple[System | None, str]:
        setting = sit.settings.get(f"{system}/heating.offset")
        if setting is None:
            return None, NO_OFFSET
        if not sit.heating:
            return None, HEATING_OFF
        if setting.unmet:
            return None, ROOM_CONTROL
        model = self.house_model(system)
        water = self._learnings.used(WATER, system)
        k = self._learnings.used(EMITTERS, system)
        stored = self._learnings.used(STORED, system)
        if not isinstance(model, dict):
            return None, HOUSE_UNVALIDATED
        if not isinstance(water, dict):
            return None, WATER_UNVALIDATED
        if not isinstance(k, int | float) or k <= 0:
            return None, EMITTERS_UNVALIDATED
        unit = self._unit_of(system)
        info = units.get(unit, {})
        share = self._learnings.used(HEATING, unit)
        draw = self._draw(unit, "heating", info.get("rating"))
        if not isinstance(share, int | float) or draw is None:
            return None, NO_COP
        rooms = [
            r
            for r in rules.steering(sit, system)
            if r.temp is not None and r.weight > 0 and not r.airing
        ]
        if not rooms:
            return None, NO_ROOM
        # The house was learned on hourly means: it starts from the rooms' last hour too,
        # not from the air as it swings with each run of the compressor.
        temps = {
            r.scope: await self._room_mean(r.scope, sit.now.timestamp(), r.temp) for r in rooms
        }
        # The rooms' median, as the house model is learned on.
        middle = statistics.median(temps.values())
        if preview:
            drift = self.drift.get(system, 0.0)
        else:
            drift = self._came_out(system, sit.now.timestamp(), middle)
        house = HouseModel.from_value(model)
        curve = Water.from_value(water)
        # Not beyond what the house was learned on, a step past it at most: lowered further,
        # the pump stops heating altogether, which the learned curve doesn't know either.
        lowest = max(setting.low if setting.low is not None else -10.0, curve.low - BEYOND)
        highest = min(setting.high if setting.high is not None else 10.0, curve.high + BEYOND)
        margin = min(MARGIN_MOST, max(MARGIN_LEAST, MARGIN_ERRORS * house.error))
        comfort_ranges: dict[str, list[ComfortRange]] = {r.scope: [] for r in rooms}
        lows: dict[str, list[float | None]] = {r.scope: [] for r in rooms}
        whose: dict[str, list[tuple[str, ...]]] = {r.scope: [] for r in rooms}
        fireplace: list[bool] = []
        for h in range(HORIZON_H):
            at = datetime.fromtimestamp(starts[0] + 3600 * h + 1800, UTC)
            force = resolver.in_force(at, heating=sit.heating)
            fireplace.append(system in force.fireplace or "house" in force.fireplace)
            for r in rooms:
                bound = force.bound("room_temp", r.scope) or force.bound("room_temp", system)
                comfort_ranges[r.scope].append(_inside(bound, margin))
                lows[r.scope].append(bound.low if bound is not None else None)
                whose[r.scope].append(bound.by if bound is not None else ())
        reach = rules._response_h(sit, system)
        for r in rooms:
            self._watched.rooms[r.scope] = RoomAsked(
                system, r.name, tuple(lows[r.scope]), tuple(whose[r.scope]), reach
            )
        current = rules._number(setting.current, rules._number(setting.baseline))
        before = await self._water_before(system, sit.now.timestamp(), house.longest_lag)
        return (
            System(
                system,
                house,
                curve,
                float(k),
                min(lowest, current),
                max(highest, current),
                current,
                middle,
                before,
                tuple(
                    Room(r.scope, temps[r.scope] - middle, tuple(comfort_ranges[r.scope]), r.name)
                    for r in rooms
                ),
                float(share),
                draw,
                float(stored) if isinstance(stored, int | float) else 0.0,
                drift,
                self._home_ahead(resolver, starts, sit.now) if house.household else (),
                tuple(fireplace),
            ),
            "",
        )

    def house_model(self, system: str) -> Any:
        """The house to plan with: the one with internal heat gains once it is validated,
        which it is only by beating the model as it is; else that one."""
        household = self._learnings.used(HOUSEHOLD, system)
        return household if isinstance(household, dict) else self._learnings.used(MODEL, system)

    def _home_ahead(
        self, resolver: Resolver, starts: list[float], now: datetime
    ) -> tuple[float, ...]:
        """Who is expected home in each hour ahead, as the tank's plan takes it too, from
        the same moment (`occupied.Expected`): away while an away request holds, and home
        after it ends; else as concluded now, where unknown the last that was known, and
        home where nothing has been."""
        away = Expected(
            now, self.occupied() if self.occupied is not None else None, asked_away(resolver)
        )
        return tuple(
            0.0 if away(datetime.fromtimestamp(starts[0] + 3600 * h + 1800, UTC)) else 1.0
            for h in range(HORIZON_H)
        )

    async def _room_mean(self, scope: str, now: float, fallback: float | None) -> float:
        """A room's mean temperature over the last hour."""
        from ..core.sensors import SITE

        key = Key(SITE, f"room.{scope.removeprefix('room:')}/temperature")
        found = await self._hour_mean(key, now)
        if found is not None:
            return found
        return fallback if fallback is not None else 20.0

    async def _hour_mean(
        self, key: Key, now: float, of: Callable[[Sample], float | None] = _numeric
    ) -> float | None:
        """A point's mean over the last hour; None where it has none. Read only up to what
        is surely written: whether this minute's reading came in before the round must not
        change the plan, or Shadow wouldn't decide as Active does."""
        now = settled(now)
        return await self._mean(key, now - 3600, now, of)

    async def _last(self, key: Key, now: float) -> float | None:
        """A point's value as it stood at the last minute surely written; where it hasn't
        moved for hours, as it is."""
        now = settled(now)
        samples = await self._values.history(key, now - 2 * 3600, now)
        found = [s for s in samples if s.value is not None]
        if found:
            return found[-1].value if found[-1].quality == "good" else None
        return self._number(self._values.latest.get(key))

    async def _mean(
        self, key: Key, start: float, end: float, of: Callable[[Sample], float | None] = _numeric
    ) -> float | None:
        """A point's mean from `start` to `end` (`held_mean`)."""
        return held_mean(await states(self._values, key, start, end), start, end, of)

    def _came_out(self, system: str, now: float, room: float) -> float:
        """How the rooms came out against what the plan an hour ago expected for now: a
        share of each miss is carried as a drift the house model didn't foresee, so a
        model that is a little off is corrected by what it observes."""
        expected = self._expected.get(system, {}).pop(now // 900 * 900, None)
        drift = self.drift.get(system, 0.0)
        if expected is not None:
            drift += DRIFT_GAIN * (room - expected)
            drift = max(-DRIFT_MOST, min(DRIFT_MOST, drift))
            self.drift[system] = drift
        return drift

    async def _water_before(self, system: str, now: float, lag: int) -> tuple[float, ...]:
        """The system's water, the mean of its supply and return, in each of the last hours."""
        instance, path = split(system)
        now = settled(now)
        hours = max(lag, 1)
        out = []
        for h in range(hours, 0, -1):
            t0, t1 = now - 3600 * h, now - 3600 * (h - 1)
            means = []
            for name in ("supply.temp", "return.temp"):
                found = await self._mean(Key(instance, f"{path}/{name}"), t0, t1)
                if found is not None:
                    means.append(found)
            if means:
                out.append(sum(means) / len(means))
        return tuple(out)

    async def _tank(
        self, sit: Situation, scope: str, units: dict[str, dict[str, Any]], starts: list[float]
    ) -> tuple[Tank | None, str]:
        tank = sit.tanks[scope]
        block = sit.settings.get(f"{scope}/block")
        boost = sit.settings.get(f"{scope}/boost_once")
        if block is None and boost is None:
            return None, NO_TANK_SETTING
        if tank.loss_per_h is None or tank.top is None:
            return None, TANK_UNVALIDATED
        unit = self._unit_of(scope)
        info = units.get(unit, {})
        rated = await self._db.get(Rated) or Rated()
        liters = info.get("liters", {}).get(scope) or rated.liters.get(scope)
        if not liters:
            return None, NO_VOLUME
        share = self._learnings.used(DHW, unit)
        draw = self._draw(unit, "dhw", info.get("rating"))
        if not isinstance(share, int | float) or draw is None:
            return None, NO_COP
        instance, path = split(scope)
        now = sit.now.timestamp()
        found = await self._last(Key(instance, f"{path}/temp.top"), now)
        top = found if found is not None else tank.top
        low = await self._last(Key(instance, f"{path}/temp.charge"), now)
        level = (top + low) / 2 if low is not None else top
        hour0 = sit.now.timestamp() // 3600 * 3600
        draws = []
        for t in starts:
            i = int((t - hour0) // 3600)
            draws.append(tank.draws[i] / 4 if 0 <= i < len(tank.draws) else 0.0)
        ceiling = self._learnings.used(CEILING, scope)
        top = float(ceiling) if isinstance(ceiling, int | float) else (tank.stop or 55.0)
        minimum = sit.force.bound("tank_top_temp", scope)
        deadlines = []
        for d in sit.deadlines:
            if d.scope not in (scope, "house"):
                continue
            slot = math.ceil((d.t.timestamp() - starts[0]) / 900) - 1
            if 0 <= slot < len(starts):
                margin = MUST_MARGIN if d.strength == "must" else 0.0
                deadlines.append(Deadline(slot, d.at_least + margin, d.rank, d.by))
                goal = DeadlineAsked(d.by, scope, slot, d.at_least, d.strength)
                self._watched.deadlines.append(goal)
        return (
            Tank(
                scope,
                level,
                liters * WATER_KJ_L_K / 3600,
                tank.loss_per_h,
                tuple(draws),
                max(top, level),
                float(share),
                draw,
                minimum=minimum.low if minimum is not None else None,
                # A spent block, released, can't block it: the pump charges at its built-in
                # start. While still active, the start read is the lowered one: not counted on.
                least=tank.start
                if block is None or (scope in sit.memory.spent and not block.active)
                else None,
                deadlines=tuple(deadlines),
                room_c=rules.TANK_ROOM_C,
            ),
            "",
        )

    def _pool(
        self, sit: Situation, scope: str, units: dict[str, dict[str, Any]]
    ) -> tuple[Pool | None, str]:
        temp = sit.pools.get(scope)
        model = self._learnings.used(POOL, scope)
        bound = sit.force.bound("pool_temp", scope)
        if not any(f"{scope}/{n}" in sit.settings for n in ("start_temp", "stop_temp")):
            return None, NO_POOL_SETTING
        if not isinstance(model, dict) or temp is None:
            return None, POOL_UNVALIDATED
        if bound is None or bound.low is None or bound.high is None:
            return None, NO_COMFORT_RANGE
        unit = self._unit_of(scope)
        draw = self._draw(unit, "pool", units.get(unit, {}).get("rating"))
        if draw is None:
            return None, NO_DRAW
        return (
            Pool(
                scope,
                temp,
                float(model["a"]),
                float(model["b"]),
                (ComfortRange(bound.low, bound.high),) * SLOTS,
                draw,
            ),
            "",
        )

    def _auxiliary(self, sit: Situation) -> Auxiliary | None:
        stop = next(
            (lv for r, lv in sit.settings.items() if r.endswith("/auxiliary/stop_temp")), None
        )
        power = next(
            (lv for r, lv in sit.settings.items() if r.endswith("/auxiliary/max_power")), None
        )
        if stop is None and power is None:
            return self._own_auxiliary()
        bound = sit.force.bound("auxiliary", "house")
        policy = str(bound.value) if bound is not None and bound.value is not None else "pump"
        kw = rules._number(power.current, power.high or AUXILIARY_KW) if power else AUXILIARY_KW
        limit = bound.high if bound is not None else None
        return Auxiliary(kw, policy, limit)

    def _own_auxiliary(self) -> Auxiliary | None:
        """With neither of the auxiliary heater's controlled settings in use, the pump's
        built-in auxiliary heater: its power and its stop as the pump has them, read back
        through those controlled settings, and the mean outdoor temperature its stop is set
        against. None where the pump doesn't say."""
        for instance_id, instance in sorted(self._host.instances.items()):
            described = instance.described
            if described is None:
                continue
            found: dict[str, float] = {}
            unit = None
            for setting in described.settings:
                point = setting.verify.point
                if (
                    setting.path.endswith(("/auxiliary/max_power", "/auxiliary/stop_temp"))
                    and point
                ):
                    unit = setting.path.partition("/auxiliary/")[0]
                    value = self._number(self._values.latest.get(Key(instance_id, point)))
                    if value is not None:
                        found[setting.path.rpartition("/")[2]] = value
            power = found.get("max_power")
            if unit is None or power is None or power <= 0:
                continue
            mean = self._number(
                self._values.latest.get(Key(instance_id, f"{unit}/outdoor.temp.mean"))
            )
            return Auxiliary(power, own=True, stop_c=found.get("stop_temp"), mean_c=mean)
        return None

    # --- what is observed now --------------------------------------------------------------

    async def now(self, sit: Situation, problem: Problem) -> "settings.Now":
        tanks = {}
        for scope, tank in sit.tanks.items():
            minimum = sit.force.bound("tank_top_temp", scope)
            block = sit.settings.get(f"{scope}/block")
            # Thermal storage only where the fail-safe timeout covers the block; behind a
            # plain gateway, as before.
            storage = block is not None and block.failsafe
            tanks[scope] = settings.TankNow(
                tank.top,
                minimum.low if minimum is not None else None,
                sit.demand == "dhw",
                spent=scope in sit.memory.spent,
                room=not storage
                or (
                    tank.charge is not None and tank.start is not None and tank.charge < tank.start
                ),
                unsafe=rules.periodic_unsafe(tank),
            )
        below: dict[str, str] = {}
        above: dict[str, str] = {}
        for room in sit.rooms:
            comfort_range = rules._comfort_range(sit, room)
            if not room.steers or room.temp is None or comfort_range is None or room.weight <= 0:
                continue
            name = room.name or rules._name(room.scope)
            if room.temp < comfort_range[0]:
                below.setdefault(room.system, name)
            elif room.temp > comfort_range[1]:
                above.setdefault(room.system, name)
        on, stopped = self._compressor(sit)
        starts = await self._starts_today(sit)
        pace = None
        for unit in self._units():
            found = self._learnings.used(STARTS, unit)
            if isinstance(found, int | float):
                pace = float(found)
        bound = sit.force.bound("auxiliary", "house")
        local = sit.now.astimezone(sit.zone)
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
        recent = await self._recent(midnight.timestamp())
        return settings.Now(
            sit.now,
            sit.zone,
            sit.settings,
            tanks=tanks,
            pools=dict(sit.pools),
            rooms_below=below,
            rooms_above=above,
            shifting=sit.force.price and any(not p.estimated for p in sit.prices),
            budget=sit.budget,
            compressor_on=on,
            stopped_s=stopped,
            starts_today=starts,
            pace=pace,
            policy=str(bound.value) if bound is not None and bound.value is not None else None,
            boosts={scope: sit.force.rank("must_deadlines") for scope in sit.boost_scopes},
            ranks={
                "comfort_low": sit.force.rank("comfort_low"),
                "comfort_high": sit.force.rank("comfort_high"),
                "price": sit.force.rank("price"),
            },
            recent=recent,
        )

    async def _recent(self, since: float) -> dict[str, int]:
        """Per controlled setting, the changes sent (or in Shadow, that would have been) since
        `since`."""
        counted = sorted(COUNTED)

        def read(t: Transaction) -> dict[str, int]:
            marks = ", ".join("?" * len(counted))
            rows = t.execute(
                f"SELECT setting, COUNT(*) FROM acts WHERE t >= ? AND outcome IN ({marks})"  # noqa: S608 - marks, not input
                " GROUP BY setting",
                (since, *counted),
            )
            return {setting: n for setting, n in rows}

        return await self._db.run(read)

    def _compressor(self, sit: Situation) -> tuple[bool, float | None]:
        """Whether the compressor runs now, and if it is idle, how long since it stopped."""
        on = False
        for info in self._units().values():
            if info["compressor"] is None:
                continue
            state = self._values.latest.get(info["compressor"])
            on = on or (state is not None and state.quality == "good" and state.value == "running")
        now = sit.now.timestamp()
        if self._was_on and not on:
            self.memory.stopped = now
        self._was_on = on
        stopped = self.memory.stopped
        return on, None if on or stopped is None else now - stopped

    async def _starts_today(self, sit: Situation) -> int | None:
        local = sit.now.astimezone(sit.zone)
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
        since = midnight.timestamp()
        count: int | None = None
        for info in self._units().values():
            if info["compressor"] is None:
                continue
            until = settled(sit.now.timestamp())
            samples = await self._values.history(info["compressor"], since, until)
            was = None
            n = 0
            for s in samples:
                running = s.quality == "good" and s.text == "running"
                if running and was is False:
                    n += 1
                was = running
            count = (count or 0) + n
        return count

    @staticmethod
    def _number(envelope: Any) -> float | None:
        if envelope is None or envelope.quality != "good":
            return None
        value = envelope.value
        if isinstance(value, int | float) and not isinstance(value, bool):
            return float(value)
        return None


def settled(now: float) -> float:
    """The end of the history that is surely written: values are written every minute, and
    the last minute's may not be yet."""
    return now // 60 * 60 - 60


def replace_planner(d: Decision) -> Decision:
    return replace(d, planner="optimizer")


def _inside(bound: Any, margin: float) -> ComfortRange:
    """A room's comfort range less a margin on each side, for the house model's own error; a
    comfort range narrower than both margins is planned at its middle."""
    if bound is None:
        return ComfortRange()
    low, high = bound.low, bound.high
    if low is not None and high is not None and high - low < 2 * margin:
        middle = (low + high) / 2
        return ComfortRange(middle, middle)
    return ComfortRange(
        None if low is None else low + margin, None if high is None else high - margin
    )
