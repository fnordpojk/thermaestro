"""Learning in the running core: what has been learned, and which inputs work here.

The inputs are checked once an hour, and when the household asks. What is found is stored
in the database, so the page and the learners see it after a restart."""

import asyncio
import json
import logging
from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, cast

from .. import clock
from ..core.audit import AuditLog
from ..core.failures import failures
from ..core.gridrules import GridLimits
from ..core.host import PluginHost
from ..core.sensors import SITE
from ..core.values import Key, Values
from ..store import Database, Transaction
from .efficiency import Efficiency
from .emitters import Emitters
from .energy import Energy
from .forecast import Forecasts
from .heating import RESPONSE, Heating
from .hotwater import HotWater
from .inputs import (
    WINDOW_S,
    Check,
    Context,
    Expect,
    Recorded,
    Verdict,
    counts_with_compressor,
    draws_with_compressor,
    evaluate,
    follows_demand,
    runs_and_stops,
    warmer_when_heating,
    warms_in_charges,
)
from .meters import pump_meters
from .model import mark
from .pool import Pools
from .store import Learnings

if TYPE_CHECKING:
    from ..core.weather import Weather
    from ..intents import Intents

log = logging.getLogger(__name__)
LEARNING = mark("Learning")

CHECK_S = 3600.0
BEHAVED = mark("Behaved as it should when last observed, %(observed)s; not observed since.")
FIRST_S = 600.0
"""The first check waits this long after a start: until then the devices may not have
said what they have, and what was stored from before remains valid."""

EXPECT: dict[tuple[str, str], Expect] = {
    ("unit", "demand"): Expect(),
    ("unit", "outdoor.temp"): Expect(),
    ("unit", "degree_minutes"): Expect(),
    ("compressor", "state"): Expect(relation=follows_demand),
    ("dhw_tank", "temp.top"): Expect(relation=warms_in_charges),
    ("dhw_tank", "temp.charge"): Expect(relation=warms_in_charges),
    ("climate_system", "supply.temp"): Expect(relation=warmer_when_heating),
    ("climate_system", "supply.temp.target"): Expect(),
    ("climate_system", "return.temp"): Expect(),
    ("auxiliary", "power"): Expect(moves=False, relation=runs_and_stops),
    ("brine_circuit", "brine.in.temp"): Expect(),
    ("brine_circuit", "brine.out.temp"): Expect(),
    ("pool", "temp"): Expect(),
}
"""The inputs the learners will use, by the kind of part they are on and their name, and
what each must have shown."""


class Learning:
    def __init__(
        self,
        db: Database,
        values: Values,
        host: PluginHost,
        audit: AuditLog,
        weather: "Weather | None" = None,
        intents: "Intents | None" = None,
    ) -> None:
        self._db = db
        self._values = values
        self._host = host
        self.learnings = Learnings(db, audit)
        self.checks: dict[Key, Check] = {}
        self.hot_water = HotWater(db, values, host, self.learnings, self.usable, intents)
        self.heating = Heating(
            db,
            values,
            host,
            self.learnings,
            self.usable,
            weather,
            tanks=lambda: [k.scope for k in self.hot_water.tanks()],
            intents=intents,
        )
        self.energy = Energy(
            db,
            values,
            host,
            self.learnings,
            self.usable,
            GridLimits(db, values).house_power,
        )
        self.efficiency = Efficiency(db, values, host, self.learnings, self.usable)
        self.forecasts = Forecasts(db, self.learnings)
        self.emitters = Emitters(db, host, self.learnings, self.heating.systems)
        self.pools = Pools(db, values, host, self.learnings, self.usable)
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    async def load(self) -> None:
        await self.learnings.load()

        def read(t: Transaction) -> dict[Key, Check]:
            rows = t.execute(
                "SELECT instance, point, verdict, why, checked, args FROM input_checks"
            )
            return {
                Key(i, p): Check(i, p, cast(Verdict, v), w, c, json.loads(a))
                for i, p, v, w, c, a in rows
            }

        self.checks = await self._db.run(read)

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _run(self) -> None:
        await asyncio.sleep(FIRST_S)
        while True:
            try:
                await self.check_inputs()
                await self.learn()
            except Exception as e:  # noqa: BLE001 - logged and raised as an event
                failures.failed("learn", LEARNING, e, logger=log)
            else:
                failures.worked("learn")
            await asyncio.sleep(CHECK_S)

    async def learn(self) -> None:
        """What the inputs allow: the tanks', the houses', the compressors' and the pools'
        days not yet read, the COP and the emitters' output from them, and how far the
        forecasts miss. One learner failing stops none after it: the failures are raised
        together once all have run. All read as at one moment, so the COP's days are those
        the tanks' were: a day one waits on, the other does too."""
        failed: list[Exception] = []
        now = clock.time()
        async with self._lock:
            for learner in (
                self.hot_water,
                self.heating,
                self.energy,
                self.efficiency,
                self.emitters,
                self.pools,
                self.forecasts,
            ):
                try:
                    await learner.run(now)
                except Exception as e:  # noqa: BLE001 - raised below, with the others'
                    failed.append(e)
        if failed:
            raise ExceptionGroup("learning failed", failed)

    def responses(self, systems: frozenset[str]) -> dict[str, float]:
        """How long each climate system's heat takes to show, where learned and validated
        (or pinned)."""
        found = {s: self.learnings.used(RESPONSE, s) for s in systems}
        return {s: float(v) for s, v in found.items() if isinstance(v, int | float)}

    def usable(self, key: Key) -> bool:
        found = self.checks.get(key)
        return found is not None and found.verdict == "usable"

    async def check_inputs(self) -> list[Check]:
        """Evaluate every input over the last week, and store what is found."""
        async with self._lock:
            now = clock.time()
            recorded = Recorded(self._values, now - WINDOW_S, now)
            found = []
            meters = await pump_meters(self._db)
            for key, expect, context in self._inputs(meters):
                evaluated = await evaluate(key, expect, recorded, context, now)
                found.append(_still_validated(evaluated, self.checks.get(key)))
            # A plugin not described yet (starting, or its device unreachable) can't be
            # evaluated now: what was found of it remains valid until it can.
            unobserved = {
                id for id, instance in self._host.instances.items() if instance.described is None
            }
            evaluated_now = {Key(c.instance, c.point) for c in found}
            found += [
                c
                for k, c in self.checks.items()
                if k.instance in unobserved and k not in evaluated_now
            ]
            await self._db.run(lambda t: _keep(t, found))
            self.checks = {Key(c.instance, c.point): c for c in found}
            return found

    def _inputs(self, meters: Mapping[str, Key]) -> Iterator[tuple[Key, Expect, Context]]:
        house = GridLimits(self._db, self._values).house_power()
        for instance_id, instance in sorted(self._host.instances.items()):
            described = instance.described
            if described is None:
                continue
            kinds = {n.path: n.kind for n in described.nodes}
            paths = {p.path for p in described.points}
            for unit in (n.path for n in described.nodes if n.kind == "unit"):
                context = Context(
                    demand=_key(instance_id, f"{unit}/demand", paths),
                    compressor=next(
                        (
                            Key(instance_id, p)
                            for p in sorted(paths)
                            if p.startswith(f"{unit}/")
                            and p.endswith("/state")
                            and kinds.get(p.rpartition("/")[0]) == "compressor"
                        ),
                        None,
                    ),
                    house=house,
                )
                for path in sorted(paths):
                    if not path.startswith(f"{unit}/"):
                        continue
                    node, _, name = path.rpartition("/")
                    expect = EXPECT.get((kinds.get(node, ""), name))
                    if expect is not None:
                        yield Key(instance_id, path), expect, context
                if house is not None and context.compressor is not None:
                    yield house[0], Expect(relation=draws_with_compressor), context
                meter = meters.get(f"{instance_id}:{unit}")
                if meter is not None:
                    yield meter, Expect(relation=counts_with_compressor), context
        for key in sorted(self._values.latest, key=lambda k: k.point):
            if key.instance != SITE:
                continue
            if key.point == "outdoor/temperature" or (
                key.point.startswith("room.") and key.point.endswith("/temperature")
            ):
                yield key, Expect(), Context()


def _still_validated(now: Check, before: Check | None) -> Check:
    """A week that shows nothing doesn't undo what an earlier one validated: the auxiliary
    heater may run only for the periodic increase, every week or two, and in the coldest
    days. Only a week that shows something wrong does."""
    if now.verdict != "not_yet" or before is None or before.verdict != "usable":
        return now
    observed = before.args.get("observed", before.checked)
    return Check(now.instance, now.point, "usable", BEHAVED, now.checked, {"observed": observed})


def _key(instance: str, path: str, paths: set[str]) -> Key | None:
    return Key(instance, path) if path in paths else None


def _keep(t: Transaction, found: list[Check]) -> None:
    t.execute("DELETE FROM input_checks")
    t.executemany(
        "INSERT INTO input_checks (instance, point, verdict, why, args, checked)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        [
            (c.instance, c.point, c.verdict, c.why, json.dumps(dict(c.args)), c.checked)
            for c in found
        ],
    )
