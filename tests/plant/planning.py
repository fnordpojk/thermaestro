"""The planner on the plant: rooms with the plant's sensors, intents, prices, and the
planner sending its heartbeat every minute as the daemon runs it."""

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from thermaestro.auth.permissions import ALL
from thermaestro.core import AuditLog
from thermaestro.core.events import Events
from thermaestro.core.executor import COUNTED
from thermaestro.core.house import House
from thermaestro.core.sensors import SensorHub
from thermaestro.intents import Intent, Intents, Preset
from thermaestro.learn import Learnings
from thermaestro.planner import Planner, Price
from thermaestro.store import Location, Room, Sensor

from .harness import PLANT, SLOT_S, Sim
from .model import begin
from .vloop import every

EVERYTHING = frozenset({ALL})
CHECK_S = 60.0
"""How often the planner checks, as the daemon runs it. A reading replayed for Shadow can
come a check before the pump's bus showed it in the run being replayed, so a round
between slots may come a check earlier: a decision within a check of the next slot counts
as that slot's."""
CS = "pump:hp1/cs1"
TANK = "pump:hp1/dhw"


@dataclass
class Planned:
    sim: Sim
    planner: Planner
    intents: Intents
    house: House
    hub: SensorHub


@asynccontextmanager
async def planning(
    sim: Sim,
    intents: Sequence[Intent],
    presets: Sequence[Preset],
    prices: list[Price] | Callable[[datetime], list[Price]],
    *,
    rooms: bool = True,
    watched: bool = False,
    learnings: Learnings | None = None,
    weather: Any = None,
) -> AsyncIterator[Planned]:
    """The planner around a started sim, ticking every minute while the context lasts.
    `watched`: its rooms are watched only."""
    await sim.db.put(Location(latitude=57.7, longitude=12.0, timezone="UTC"))
    hub = SensorHub(sim.db, sim.values)
    if rooms:
        for i in range(1, sim.plant.systems + 1):
            room = Room(name=f"Room {i}", climate_system=f"pump:hp1/cs{i}", steers=not watched)
            await sim.db.put(room, f"room{i}")
            await sim.db.put(
                Sensor(
                    name=f"Room {i}",
                    source="point",
                    point=f"{PLANT}:room.cs{i}/temperature",
                    room=f"room{i}",
                ),
                f"t{i}",
            )
    await hub.load()
    house = House(sim.db, sim.host, sim.values)
    audit = AuditLog(sim.path / "planner-audit")
    service = Intents(sim.db, audit, capabilities=lambda: house.capabilities)

    async def tick() -> None:
        hub.tick()
        await house.refresh()
        await service.advance()

    await asyncio.sleep(120)  # the plant's sensors report
    await tick()
    for preset in presets:
        await service.put_preset(preset, who="user:test", granted=EVERYTHING)
    for intent in intents:
        verdict = await service.create(intent, granted=EVERYTHING)
        assert verdict.accepted, verdict.messages

    async def given(now: datetime) -> list[Price]:
        return prices(now) if callable(prices) else prices

    planner = Planner(
        sim.db,
        sim.values,
        sim.host,
        sim.executor,
        service,
        house,
        audit,
        sensors=hub,
        prices=given,
        learnings=learnings,
        weather=weather,
        events=Events(sim.db),
    )
    service.final = planner.final_report
    service.answer = planner.answer
    # A house that has run a while has seen its pump's last periodic increase, and counts on
    # the next to heat the tank. From the scenario, so that a replay of a run is told the same.
    last = begin(sim.scenario).last_periodic
    planner.memory.periodic[TANK] = datetime.fromtimestamp(last, UTC)
    await planner._keep_periodic(TANK)

    async def check() -> None:
        await tick()
        await planner.check()

    task = asyncio.create_task(every(CHECK_S, check))
    try:
        yield Planned(sim, planner, service, house, hub)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def intended(sim: Sim) -> list[tuple[float, str, str, str]]:
    """The planner's intended writes, by slot: what was sent or, in shadow, would have been.
    One asked within a check of the next slot counts as that slot's (`CHECK_S`)."""
    rows = await sim.db.run(
        lambda t: t.execute(
            "SELECT t, setting, op, params, outcome FROM acts WHERE who = 'planner'"
            " ORDER BY t, rowid"
        ).fetchall()
    )
    return [
        (
            (t + CHECK_S) // SLOT_S * SLOT_S,
            setting,
            op,
            json.dumps(json.loads(params), sort_keys=True),
        )
        for t, setting, op, params, outcome in rows
        if outcome in COUNTED
    ]
