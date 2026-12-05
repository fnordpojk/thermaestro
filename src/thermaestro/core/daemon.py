"""`thermaestro run`: the long-running process.

It reads the start-up file, opens the store, runs the plugins and the web UI, and stores
their values until it is asked to stop. On SIGTERM or SIGINT it restores every controlled
setting to its original value, runs the other shutdown hooks, stops the plugins, writes
what's waiting, and exits. The core keeps those signals for itself, so the restore always
runs first.
"""

import asyncio
import contextlib
import logging
import signal
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..cap.sockets import listen_tcp, listen_unix, unix_available
from ..files import private_directory
from ..store import Database, Layout, SecretStore, Startup, load_startup
from .audit import AuditLog
from .discovery import Publisher
from .events import Events, mark
from .executor import Executor
from .failures import failures
from .host import PluginHost, State
from .house import House
from .mqtt import MqttClient
from .plugins import Factory, discover
from .sensors import SensorHub
from .series import Series
from .values import Values
from .weather import Weather

if TYPE_CHECKING:
    from ..intents import Intents
    from ..learn import Learning
    from ..occupancy import Occupancy
    from ..planner import Planner

log = logging.getLogger(__name__)

FLUSH_S = 60.0
PRUNE_S = 3600.0
INTENTS_S = 60.0
"""How often intents move along with time, and the house's capabilities are read again."""
SEED_EVERY = 10
"""Seeding is tried every this many rounds, until every part of the house has been."""
SHUTTING_DOWN = mark("A step of stopping Thermaestro")
KEEPING_INTENTS = mark("Keeping the intents up to date")
MARKING_STALE = mark("Marking quiet sensors as stale")
STORING_RHYTHMS = mark("Storing how often each sensor reports")

ShutdownHook = Callable[[], Awaitable[None]]


@dataclass
class Core:
    """What a running Thermaestro holds; the web UI and later stages work with it."""

    layout: Layout
    startup: Startup
    db: Database
    secrets: SecretStore
    audit: AuditLog
    values: Values
    host: PluginHost
    sensors: SensorHub
    mqtt: MqttClient
    weather: Weather
    discovery: Publisher
    executor: Executor
    house: House
    intents: "Intents"
    planner: "Planner"
    learning: "Learning"
    events: Events | None = None
    shutdown_hooks: list[ShutdownHook] = field(default_factory=list)
    occupancy: "Occupancy | None" = None
    """Whether anyone is home, as concluded; nothing acts on it yet."""
    """Run in order on the way out, before the plugins stop."""


async def run(
    layout: Layout,
    *,
    stop: asyncio.Event | None = None,
    factories: Mapping[str, Factory] | None = None,
    flush_s: float = FLUSH_S,
    started: Callable[[Core], Awaitable[None]] | None = None,
) -> None:
    """Run until `stop` is set, or until SIGTERM or SIGINT. `started` is called once
    everything runs."""
    stop = stop or asyncio.Event()
    startup = load_startup(layout.startup)
    layout = startup.layout(layout)
    private_directory(layout.state)
    db = await Database.open(layout.database)
    try:
        secrets = SecretStore(layout.secrets)
        audit = AuditLog(layout.audit)
        values = Values(db)
        series = Series(db)
        host = PluginHost(
            db=db,
            secrets=secrets,
            values=values,
            audit=audit,
            series=series,
            factories=factories if factories is not None else discover(),
        )

        def up(instance: str) -> bool:
            found = host.instances.get(instance)
            return found is not None and found.state is State.UP

        sensors = SensorHub(db, values, up=up)
        host.on_up.append(sensors.connected)
        mqtt = MqttClient(db, secrets, sensors)
        weather = Weather(db, series, values, host)
        discovery = Publisher(db, values, host, sensors, series, mqtt)
        executor = Executor(db, host, values, audit)
        events = Events(db)
        executor.events = events
        house = House(db, host, values)
        # The intents, learning and the planner are built on the core's parts: imported here,
        # so that importing any of them alone doesn't import the core half-way.
        from ..intents import Intents
        from ..learn import Learning
        from ..planner import Planner

        intents = Intents(db, audit, capabilities=lambda: house.capabilities)

        learning = Learning(db, values, host, audit, weather, intents)
        house.responses = learning.responses
        await learning.load()
        planner = Planner(
            db,
            values,
            host,
            executor,
            intents,
            house,
            audit,
            sensors=sensors,
            series=series,
            learnings=learning.learnings,
            weather=weather,
            events=events,
        )
        intents.final = planner.final_report
        intents.answer = planner.answer
        from ..occupancy import Occupancy

        occupancy = Occupancy(
            db,
            values,
            sensors,
            hot_water=learning.hot_water,
            usable=learning.usable,
            learnings=learning.learnings,
            intents=intents,
        )
        await occupancy.load()
        planner.occupied = lambda: occupancy.last_known
        if planner.optimizer is not None:
            planner.optimizer.occupied = lambda: occupancy.last_known
        core = Core(
            layout,
            startup,
            db,
            secrets,
            audit,
            values,
            host,
            sensors,
            mqtt,
            weather,
            discovery,
            executor,
            house,
            intents,
            planner,
            learning,
            events,
            occupancy=occupancy,
        )
        # The planner stops first, so nothing asks for a change once settings are restored.
        discovery.asker = _mqtt_asker(db, intents)
        discovery.control = _control_state(db, intents)
        core.shutdown_hooks.append(planner.stop)
        core.shutdown_hooks.append(learning.stop)
        core.shutdown_hooks.append(occupancy.stop)
        core.shutdown_hooks.append(_restore(executor))
        await _serve(core, stop, flush_s, started)
    finally:
        await db.close()


async def _serve(
    core: Core,
    stop: asyncio.Event,
    flush_s: float,
    started: Callable[[Core], Awaitable[None]] | None,
) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await core.audit.record("core", "core.start")
    if core.db.renamed:
        # Entries before this one keep the names they were written with.
        await core.audit.record("core", "core.renamed", details={"renamed": core.db.renamed})
    if core.events is not None:
        await failures.attach(core.events)
    history = core.startup.history
    await core.sensors.load()
    sensor_tasks = [
        asyncio.create_task(failures.run()),
        asyncio.create_task(core.mqtt.run()),
        asyncio.create_task(_tick(core.sensors)),
        asyncio.create_task(core.weather.run()),
        asyncio.create_task(_intents(core)),
    ]
    writer = asyncio.create_task(
        core.values.run(
            flush_s=flush_s,
            prune_s=PRUNE_S,
            raw_days=history.raw_days,
            aggregate_days=history.aggregate_days,
        )
    )
    server = await _plugin_socket(core)
    await core.executor.listen()  # a fail-safe timeout's report comes as soon as a plugin is up
    await core.host.start()
    await core.executor.start()
    stop_web = None
    try:
        from ..web.server import start as start_web

        # The web side first: its notifications hear the planner's first round.
        stop_web = await start_web(core)
        core.planner.start()
        core.learning.start()
        if core.occupancy is not None:
            core.occupancy.start()
        log.info("Thermaestro is running")
        if started is not None:
            await started(core)
        await stop.wait()
    finally:
        log.info("stopping")
        if stop_web is not None:
            await stop_web()  # first, so nothing is changed on the way out
        for hook in core.shutdown_hooks:
            try:
                await hook()
            except Exception as e:  # noqa: BLE001 - logged and raised as an event
                failures.failed("shutdown", SHUTTING_DOWN, e, logger=log, moment=True)
        await failures.settle()
        await core.executor.stop()
        await core.host.stop()
        if server is not None:
            server.close()
            server.close_clients()
            await server.wait_closed()
        for task in sensor_tasks:
            task.cancel()
        await asyncio.gather(*sensor_tasks, return_exceptions=True)
        writer.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await writer
        failures.detach()
        await core.audit.record("core", "core.stop")
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(sig)


def _mqtt_asker(
    db: Database, intents: "Intents"
) -> Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]:
    """Requests over MQTT, as the MQTT principal with the MQTT group's rights."""
    from pydantic import ValidationError

    from .. import clock
    from ..auth.permissions import MQTT_GROUP
    from ..intents import Forbidden
    from ..intents.requests import Request, build

    async def ask(body: dict[str, Any]) -> dict[str, Any]:
        rights = await db.run(
            lambda t: frozenset(
                p
                for (p,) in t.execute(
                    "SELECT permission FROM group_permissions WHERE group_name = ?", (MQTT_GROUP,)
                )
            )
        )
        try:
            request = Request.model_validate(body)
            intent = build(request, principal="mqtt", now=clock.now())
        except ValidationError as e:
            return {"accepted": False, "messages": [str(e.errors()[0]["msg"])]}
        except ValueError as e:
            return {"accepted": False, "messages": [str(e)]}
        try:
            verdict = await intents.create(intent, granted=rights)
        except Forbidden as e:
            why = f"the {MQTT_GROUP} group needs the right {e.right}"
            return {"accepted": False, "messages": [why]}
        return {
            "accepted": verdict.accepted,
            "id": verdict.intent.id,
            "messages": list(verdict.messages),
        }

    return ask


def _control_state(db: Database, intents: "Intents") -> Callable[[], Awaitable[dict[str, Any]]]:
    """What discovery shows of control: the intents in force, the next hot-water deadline,
    the controlled settings' modes, and the last change asked."""
    from datetime import timedelta

    from .. import clock
    from ..store import Control

    async def state() -> dict[str, Any]:
        resolver = await intents.resolver()
        now = clock.now()
        rows = []
        for i in resolver.intents:
            end = resolver.end(i)
            rows.append(
                {
                    "kind": i.kind,
                    "scope": i.scope,
                    "end": end.isoformat() if end else None,
                    "by": i.principal,
                }
            )
        due = next(iter(resolver.deadlines(now, now + timedelta(hours=36))), None)
        control = await db.get(Control) or Control()
        last = await db.run(
            lambda t: t.execute(
                "SELECT t, setting, op, outcome, why FROM acts ORDER BY t DESC LIMIT 1"
            ).fetchone()
        )
        return {
            "intents": rows,
            "deadline": (
                {"t": due.t.isoformat(), "at_least": due.at_least, "scope": due.scope}
                if due
                else None
            ),
            "modes": dict(control.settings),
            "last": (
                {"setting": last[1], "op": last[2], "outcome": last[3], "why": last[4]}
                if last
                else None
            ),
        }

    return state


def _restore(executor: Executor) -> ShutdownHook:
    async def hook() -> None:
        await executor.stopping("Thermaestro is stopping")

    return hook


async def _intents(core: Core, every_s: float = INTENTS_S) -> None:
    """Keep intents moving with time and the house's capabilities current; seed defaults
    from how the house runs, part by part, as soon as each has a day of readings."""
    rounds = 0
    while True:
        await asyncio.sleep(every_s)
        try:
            await core.house.refresh()
            await core.intents.advance()
            if rounds % SEED_EVERY == 0:
                await core.intents.seed(await core.house.found())
        except Exception as e:  # noqa: BLE001 - logged and raised as an event
            failures.failed("intents", KEEPING_INTENTS, e, logger=log)
        else:
            failures.worked("intents")
        rounds += 1


async def _tick(sensors: SensorHub, every_s: float = 30.0) -> None:
    """Mark sensors that have gone quiet as stale, and store how often each reports."""
    while True:
        await asyncio.sleep(every_s)
        try:
            sensors.tick()
        except Exception as e:  # noqa: BLE001 - logged and raised as an event
            # Never the end of marking sensors stale: a dead one would stay good.
            failures.failed("sensors.stale", MARKING_STALE, e, logger=log)
        else:
            failures.worked("sensors.stale")
        try:
            await sensors.save()
        except Exception as e:  # noqa: BLE001 - logged and raised as an event
            failures.failed("sensors.rhythms", STORING_RHYTHMS, e, logger=log)
        else:
            failures.worked("sensors.rhythms")


async def _plugin_socket(core: Core) -> asyncio.Server | None:
    path = core.startup.plugins.socket
    if path is None:
        return None
    if unix_available():
        return await listen_unix(path, core.host.attach)
    return await listen_tcp(path.with_suffix(".json"), core.host.attach)
