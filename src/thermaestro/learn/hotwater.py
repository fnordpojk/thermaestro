"""The tank's learning, day by day, from what is recorded.

Once a day is over (and an hour more, so a charge or draw across midnight is observed; longer
while a charge begun in it is still under way or settling, `tank.CHARGE_WAIT_S`), it is
read: its charges and draws are stored as events, the week's demand is evaluated against it
and then learns from it, and the standing loss, the ceiling and the validations are worked
out again.
Alongside the week, what is drawn by kind of day (home, away, a departure, a return) is
evaluated (`learn.drawn`), and planned with instead once it has beaten it. Days still in the
raw history (two weeks) that were never read are read in order, so a new install learns
from what it has recorded so far.

A tank is learned only once its top, its charge sensor and the pump's demand have each
behaved as they should (the input checks).
"""

import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from .. import clock
from ..core.failures import failures
from ..core.host import PluginHost
from ..core.values import Key, Values
from ..intents.calendar import Calendar
from ..store import Climate, Database, Home, Location, Transaction
from . import drawn, occupied, records, tank, water
from .inputs import states
from .model import Learned, State, mark
from .records import (
    CHARGE,
    DAY_KIND,
    DRAW,
    KEEP_S,
    OFFER_DISMISSED,
    TANK_DAY,
    ChargeObserved,
    DayKind,
    DrawObserved,
    Gap,
    OfferDismissed,
    TankDay,
)
from .store import Learnings
from .validate import unevaluated

if TYPE_CHECKING:
    from ..intents import Intents

log = logging.getLogger(__name__)
LEARNING_TANK = mark("Learning a hot-water tank")

LOSS = "tank.loss"
DEMAND = "tank.demand"
DRAWS = "tank.draws"
"""What will be drawn by kind of day (`learn.drawn`): planned with instead of the week once
it has beaten it."""
CEILING = "tank.ceiling"
EVALUATED_DAYS = 14
"""The days the demand's validation looks back over."""
LOSS_DAYS = 13
LOSS_TEST_S = 2 * 86_400.0
"""The standing loss is evaluated on the last two days, fitted on the days before."""

NOT_USABLE = mark("Not learned: %(what)s isn't usable on this pump yet.")
LEARNING = unevaluated(
    mark("Days learned from: %(days)s. Evaluated once each weekday has been observed.")
)
LOSS_LEARNING = unevaluated(mark("Evaluated once there are two days to test it on."))
CEILING_WHY = mark(
    "The highest the top has reached at the end of a charge, the periodic increase left out."
)
WHAT = {
    "top": mark("the tank's top temperature"),
    "low": mark("the tank's charge sensor"),
    "demand": mark("the pump's demand"),
}


@dataclass(frozen=True, slots=True)
class TankKeys:
    scope: str
    """`instance:path` of the tank."""
    top: Key
    low: Key
    demand: Key
    stop: Key
    periodic: Key | None = None
    """The periodic increase's own stop temperature, where the pump has one."""


class HotWater:
    def __init__(
        self,
        db: Database,
        values: Values,
        host: PluginHost,
        learnings: Learnings,
        usable: Callable[[Key], bool],
        intents: "Intents | None" = None,
    ) -> None:
        self._db = db
        self._values = values
        self._host = host
        self._learnings = learnings
        self._usable = usable
        self._intents = intents

    def tanks(self) -> Iterator[TankKeys]:
        for instance_id, instance in sorted(self._host.instances.items()):
            described = instance.described
            if described is None:
                continue
            units = [n.path for n in described.nodes if n.kind == "unit"]
            for node in described.nodes:
                if node.kind != "dhw_tank":
                    continue
                unit = next((u for u in units if node.path.startswith(f"{u}/")), None)
                if unit is None:
                    continue
                yield TankKeys(
                    f"{instance_id}:{node.path}",
                    Key(instance_id, f"{node.path}/temp.top"),
                    Key(instance_id, f"{node.path}/temp.charge"),
                    Key(instance_id, f"{unit}/demand"),
                    Key(instance_id, f"{node.path}/temp.stop"),
                    Key(instance_id, f"{node.path}/temp.stop.periodic"),
                )

    async def run(self, now: float | None = None) -> None:
        now = clock.time() if now is None else now
        calendar, season = await house(self._db)
        for keys in self.tanks():
            part = f"learn.tank:{keys.scope}"
            try:
                await self._learn(keys, calendar, season, now)
            except Exception as e:  # noqa: BLE001 - logged and raised as an event
                failures.failed(part, LEARNING_TANK, e, where=keys.scope, logger=log)
            else:
                failures.worked(part)

    async def _learn(
        self, keys: TankKeys, calendar: Calendar, season: Callable[[date], float], now: float
    ) -> None:
        missing = [
            WHAT[what]
            for what, key in (("top", keys.top), ("low", keys.low), ("demand", keys.demand))
            if not self._usable(key)
        ]
        if missing:
            await self._note(keys.scope, missing[0])
            return
        zone = calendar.zone
        first = await self._first_raw(keys.top)
        if first is None:
            return
        day = tank.first_day(first, await self._last_day(keys.scope), zone)
        end = now - tank.READ_AFTER_S
        while tank.bounds(day, zone)[1] <= end:
            if not await self._read(keys, day, calendar, season, now):
                break  # a charge begun in it still under way: read once it has ended
            day += timedelta(days=1)
        await self._evaluate(keys, now)
        await self._by_kind(keys, calendar, now)

    async def _by_kind(self, keys: TankKeys, calendar: Calendar, now: float) -> None:
        """Each day's kind as known now, stored for the planner; and the line by kind of day
        evaluated as at each midnight of the days before (`learn.drawn`)."""
        zone = calendar.zone
        since = now - (drawn.POOL_DAYS + drawn.EVALUATED_DAYS + 2) * 86_400
        found = [d for _, d in await self.days(keys.scope, since) if isinstance(d, TankDay)]
        if not found:
            return
        read = {d.day: tuple(d.hourly) for d in found}
        issued = {d.day: (d.ahead, d.baseline) for d in found}
        tanks = [k.scope for k in self.tanks()]
        rows = await occupied.history(self._db, since, now, tanks, zone, self._intents)
        known = occupied.line(rows, now)

        def free(day: date) -> bool:
            return calendar.weekday(day) >= 5

        kinds = {d: known.day(d, zone) for d in read}
        today = datetime.fromtimestamp(now, zone).date()
        stored = [
            records.row(DAY_KIND, tank.bounds(d, zone)[0], DayKind(day=d, kind=k, free=free(d)))
            for d, k in kinds.items()
            if d >= today - timedelta(days=drawn.POOL_DAYS)
        ]
        await self._db.run(lambda t: records.keep(t, keys.scope, stored))
        moments = []
        for back in range(drawn.EVALUATED_DAYS, 1, -1):
            day = today - timedelta(days=back)
            if day in read and day + timedelta(days=1) in read:
                moments.append(evaluated_at(day, kinds[day], read, issued, rows, zone, free))
        scored = drawn.score(moments)
        await self._learnings.put(
            Learned(
                name=DRAWS,
                scope=keys.scope,
                kind="model",
                value={
                    "by_class": 1.0 if scored.by_class else 0.0,
                    "recent": 1.0 if scored.recent else 0.0,
                },
                state="validated" if scored.validated else "learning",
                why=scored.why,
                args=scored.args,
                n=len(moments),
                since=tank.bounds(found[0].day, zone)[0],
            )
        )

    async def _read(
        self,
        keys: TankKeys,
        day: date,
        calendar: Calendar,
        season: Callable[[date], float],
        now: float,
    ) -> bool:
        """A day read and stored; False where a charge begun in it is still under way or
        settling, so its end and the tank it left aren't known yet (`tank.CHARGE_WAIT_S`)."""
        zone = calendar.zone
        start, end = tank.bounds(day, zone)
        since = end - LOSS_DAYS * 86_400
        until = min(now, end + tank.CHARGE_WAIT_S)
        top = tank.Series(await self._values.history(keys.top, since, until))
        low = tank.Series(await self._values.history(keys.low, since, until))
        if not (tank.covers(top.samples, start, end) and tank.covers(low.samples, start, end)):
            # Thermaestro or the pump's connection was down: what was drawn isn't known,
            # which isn't the same as nothing drawn. Marked read, learned from nothing.
            gap = [records.row(TANK_DAY, start, Gap(day=day, skipped="gap"))]
            await self._db.run(lambda t: records.keep(t, keys.scope, gap))
            return True
        demand = await states(self._values, keys.demand, since, until)
        found = tank.charges(demand, until, top)
        if until < end + tank.CHARGE_WAIT_S and tank.unsettled(found, end, until):
            return False
        hours = tank.steps(top, low, found, since, end, step=3600)
        k = tank.loss_rate(hours) or 0.0
        quarters = tank.steps(top, low, found, since, end)
        opens = tank.threshold(quarters, k)
        scale = season(day)
        read = tank.read_day(day, zone, top, low, found, k, opens, scale)
        learned = self._learnings.get(DEMAND, keys.scope)
        demand_now = tank.Demand.from_value(learned.value if learned else None)
        weekday = calendar.weekday(day)
        if demand_now.observed[weekday]:
            predicted: list[float] | None = list(demand_now.day(weekday))
            flat = sum(demand_now.hours) / tank.HOURS
            baseline: list[float] | None = [flat] * 24
        else:
            predicted = baseline = None
        after = [calendar.weekday(day + timedelta(days=i)) for i in (1, 2)]
        ahead: list[float] | None = None
        if all(demand_now.observed[w] for w in after):
            ahead = [v for w in after for v in demand_now.day(w)]
        demand_now.learn(weekday, read.hourly)
        n = (learned.n if learned else 0) + 1
        await self._learnings.put(
            # Not evaluated yet: a week validated before stays in use until this one is validated.
            Learned(
                name=DEMAND,
                scope=keys.scope,
                kind="model",
                value=demand_now.to_value(),
                unit="tank_c",
                state="learning",
                why=LEARNING,
                args={"days": n},
                n=n,
                since=learned.since if learned and learned.since else start,
            )
        )
        observed = TankDay(
            day=day,
            hourly=list(read.hourly),
            predicted=predicted,
            baseline=baseline,
            draws=len(read.draws),
            drawn=round(sum(d.size for d in read.draws), 3),
            charges=len(read.charges),
            k=k,
            opens=opens,
            season=round(scale, 3),
            ahead=ahead,
        )
        rows = [
            records.row(TANK_DAY, start, observed),
            *(
                records.row(DRAW, d.at, DrawObserved(start=d.start, end=d.end, size=d.size))
                for d in read.draws
            ),
            *(
                records.row(
                    CHARGE,
                    c.start,
                    ChargeObserved(end=c.end, top0=c.top0, top1=c.top1, stopped=c.stopped),
                )
                for c in read.charges
            ),
        ]
        await self._db.run(lambda t: records.keep(t, keys.scope, rows))
        return True

    async def _evaluate(self, keys: TankKeys, now: float) -> None:
        """The demand's validation from the days stored; the standing loss fitted and
        evaluated; the ceiling."""
        days = await self.days(keys.scope, now - EVALUATED_DAYS * 86_400)
        evaluated = [
            (d.predicted, d.baseline, d.hourly)
            for _, d in days
            if isinstance(d, TankDay) and d.predicted is not None and d.baseline is not None
        ]
        learned = self._learnings.get(DEMAND, keys.scope)
        if learned is not None and learned.value is not None:
            if evaluated:
                verdict = tank.evaluate(evaluated)
                state = "validated" if verdict.validated else "learning"
                why, args = verdict.why, verdict.args
            else:
                state, why, args = "learning", LEARNING, {"days": learned.n}
            update = {"state": state, "why": why, "args": args}
            await self._learnings.put(learned.model_copy(update=update))
        await self._loss(keys, now)
        await self._ceiling(keys, now)

    async def _loss(self, keys: TankKeys, now: float) -> None:
        since = now - LOSS_DAYS * 86_400
        top = tank.Series(await self._values.history(keys.top, since, now))
        low = tank.Series(await self._values.history(keys.low, since, now))
        demand = await states(self._values, keys.demand, since, now)
        found = tank.charges(demand, now, top)
        hours = tank.steps(top, low, found, since, now, step=3600)
        split = now - LOSS_TEST_S
        train = [h for h in hours if h[1] <= split]
        test = [h for h in hours if h[0] >= split]
        k_all = tank.loss_rate(hours)
        if k_all is None:
            return
        verdict = tank.evaluate_loss(train, test)
        state: State = "learning"
        why: str | None = LOSS_LEARNING
        args: dict[str, float | int | str] = {}
        if verdict is not None:
            state = "validated" if verdict.validated else "learning"
            why, args = verdict.why, verdict.args
        before = self._learnings.get(LOSS, keys.scope)
        await self._learnings.put(
            Learned(
                name=LOSS,
                scope=keys.scope,
                kind="model",
                value=round(k_all, 5),
                unit="1/h",
                state=state,
                why=why,
                args=args,
                n=len(hours),
                since=before.since if before and before.since else since,
            )
        )

    async def _ceiling(self, keys: TankKeys, now: float) -> None:
        # The periodic increase is recognized by its own stop, where the pump has one: the mode's
        # stop changes with the mode, so a charge in a warmer mode would look like one.
        periodic_c = await self._stop(keys.periodic) if keys.periodic is not None else None
        bar = periodic_c if periodic_c is not None else await self._stop(keys.stop)
        found = await records.read(self._db, keys.scope, CHARGE, now - KEEP_S)
        # A charge whose stop wasn't observed ended where its readings broke off, not where
        # the compressor left it.
        ends = [
            c.top1
            for _, c in found
            if c.stopped
            and c.top1 is not None
            and (bar is None or c.top1 < bar + tank.PERIODIC_ABOVE)
        ]
        if not ends:
            return
        before = self._learnings.get(CEILING, keys.scope)
        await self._learnings.put(
            Learned(
                name=CEILING,
                scope=keys.scope,
                kind="observed",
                value=max(ends),
                unit="°C",
                state="learning",
                why=CEILING_WHY,
                n=len(ends),
                since=before.since if before and before.since else found[0][0],
            )
        )

    async def _stop(self, key: Key) -> float | None:
        """The tank's stop temperature: as read now, or, just after a restart before it is
        read again, the last one stored."""
        stop = self._values.latest.get(key)
        if stop is not None and isinstance(stop.value, int | float):
            return float(stop.value)
        stored = (await self._values.last([key])).get(key)
        if stored is not None and stored.quality == "good" and stored.value is not None:
            return stored.value
        return None

    async def _note(self, scope: str, what: str) -> None:
        """Why the tank isn't learned, where nothing has been."""
        found = self._learnings.get(DEMAND, scope)
        if found is not None and found.state != "starting":
            return
        await self._learnings.put(
            Learned(
                name=DEMAND,
                scope=scope,
                kind="model",
                state="starting",
                why=NOT_USABLE,
                args={"what": what},
            )
        )

    async def _first_raw(self, key: Key) -> float | None:
        def read(t: Transaction) -> float | None:
            row = t.execute(
                "SELECT MIN(t) FROM history WHERE instance = ? AND point = ?",
                (key.instance, key.point),
            ).fetchone()
            return None if row is None else row[0]

        return await self._db.run(read)

    async def _last_day(self, scope: str) -> date | None:
        found = await records.last(self._db, scope, TANK_DAY)
        return found[1].day if found else None

    async def days(self, scope: str, since: float) -> list[tuple[float, TankDay | Gap]]:
        """The tank's days from `since` on: each read, or passed over for a gap."""
        return await records.read(self._db, scope, TANK_DAY, since)

    async def dismiss(self, scope: str, offer: str) -> None:
        """An offer the household turned down."""
        stored = [records.row(OFFER_DISMISSED, clock.time(), OfferDismissed(id=offer))]
        await self._db.run(lambda t: records.keep(t, scope, stored))

    async def dismissed(self, scope: str, since: float) -> set[str]:
        """The offers turned down since `since`."""
        return {d.id for _, d in await records.read(self._db, scope, OFFER_DISMISSED, since)}


def expected(
    learnings: Learnings,
    scope: str,
    calendar: Calendar,
    season: Callable[[date], float],
    start: datetime,
    hours: int = 48,
) -> tuple[float, tuple[float, ...]] | None:
    """A tank's standing loss and the draws expected hour by hour from `start`, where both
    are to be used: validated, or the loss pinned."""
    loss = learnings.used(LOSS, scope)
    demand = learnings.used(DEMAND, scope)
    if not isinstance(loss, int | float) or not isinstance(demand, dict):
        return None
    week = tank.Demand.from_value(demand)
    drawn = tank.expected(week, calendar.weekday, calendar.zone, season, start, hours)
    return float(loss), drawn


def evaluated_at(
    day: date,
    kind: "occupied.DayLabel",
    read: dict[date, tuple[float, ...]],
    issued: dict[date, tuple[list[float] | None, list[float] | None]],
    rows: list[occupied.Row],
    zone: tzinfo,
    free: Callable[[date], bool],
) -> drawn.Moment:
    """`day`'s midnight evaluated: each guess's line then for it and the day after, from what
    was known by then. A day is read only once it is over, so the day just ended isn't: the
    line by kind of day is from the days read before it, labeled as whether anyone was home
    was concluded by midnight; the week's two days and its flat day as stored with the day just
    ended (`issued`: the week as it stood before learning from it). What was drawn in the two
    days is only what each is evaluated against; `kind`, the day's own as known now, is for the
    report."""
    after = day + timedelta(days=1)
    known = day - timedelta(days=1)
    midnight = tank.bounds(day, zone)[0]
    then = occupied.line(rows, midnight)
    past = [
        drawn.Past(d, read[d], then.day(d, zone), free(d))
        for d in read
        if day - timedelta(days=drawn.POOL_DAYS) <= d < known
    ]
    expected: occupied.DayLabel = "away" if then.at(midnight) == "away" else "home"
    ahead = {d: drawn.Ahead(d, expected, free(d)) for d in (day, after)}
    hours = [(d, h) for d in (day, after) for h in range(24)]
    week, flat = issued.get(known, (None, None))
    guesses = drawn.others(day, read, week, flat)
    for model, (by_class, recent) in drawn.MODELS.items():
        since = day - timedelta(days=drawn.RECENT_DAYS) if recent else None
        found = drawn.line(hours, ahead, past, by_class, since)
        if found is not None:
            guesses[model] = found
    actual = drawn.blocks([*read[day], *read[after]])
    return drawn.Moment(tuple(actual), kind, guesses)


async def planned(
    db: Database,
    learnings: Learnings,
    scope: str,
    calendar: Calendar,
    season: Callable[[date], float],
    start: datetime,
    away: Callable[[datetime], bool] = lambda at: False,
) -> tuple[float, tuple[float, ...]] | None:
    """A tank's standing loss and the draws to plan for, hour by hour from `start`: by kind
    of day once that has beaten the week (`learn.drawn`), with whether nobody is expected
    home (`away`, as `occupied.Expected` gives it); else the week, as `expected`."""
    loss = learnings.used(LOSS, scope)
    model = learnings.used(DRAWS, scope)
    if isinstance(loss, int | float) and isinstance(model, dict):
        by_class, recent = bool(model.get("by_class")), bool(model.get("recent"))
        found = await line_at(db, scope, calendar, season, start, away, by_class, recent)
        if found is not None:
            return float(loss), found
    return expected(learnings, scope, calendar, season, start)


async def line_at(
    db: Database,
    scope: str,
    calendar: Calendar,
    season: Callable[[date], float],
    start: datetime,
    away: Callable[[datetime], bool],
    by_class: bool,
    recent: bool = False,
) -> tuple[float, ...] | None:
    """The draws by kind of day hour by hour from `start` (`learn.drawn`), from the days
    stored with their kinds as last labeled, the last two weeks' only with `recent`; None
    where there are none to take."""
    zone = calendar.zone
    hours = drawn.local_hours(start.timestamp(), zone)
    since = start.timestamp() - (drawn.POOL_DAYS + 1) * 86_400
    read = {
        d.day: tuple(d.hourly)
        for _, d in await records.read(db, scope, TANK_DAY, since)
        if isinstance(d, TankDay)
    }
    kinds = {k.day: k for _, k in await records.read(db, scope, DAY_KIND, since)}
    past = [
        drawn.Past(d, hourly, kinds[d].kind, kinds[d].free)
        for d, hourly in read.items()
        if d in kinds
    ]
    days = sorted({d for d, _ in hours})
    ahead = {
        d: drawn.Ahead(d, kind, free, season(d))
        for d, (kind, free) in drawn.kinds_ahead(
            days, zone, away, lambda d: calendar.weekday(d) >= 5
        ).items()
    }
    today = datetime.fromtimestamp(start.timestamp(), zone).date()
    recent_from = today - timedelta(days=drawn.RECENT_DAYS) if recent else None
    found = drawn.line(hours, ahead, past, by_class, recent_from)
    return drawn.hourly(found) if found is not None else None


async def house(db: Database) -> tuple[Calendar, Callable[[date], float]]:
    """The house's days (its zone, its holidays) and how much more heat a draw takes on a
    day than at the year's mean cold water: 1 where the climate isn't known."""
    location = await db.get(Location)
    home = await db.get(Home) or Home()
    climate = await db.get(Climate)
    zone = ZoneInfo(location.timezone) if location else ZoneInfo("UTC")
    calendar = Calendar(zone, home.holidays, home.holidays_as)
    if climate is None:
        return calendar, lambda day: 1.0
    well, south = home.water == "well", location is not None and location.latitude < 0
    mean, spread = climate.annual_mean, climate.monthly_spread
    return calendar, lambda day: water.season(day, mean, spread, well=well, south=south)
