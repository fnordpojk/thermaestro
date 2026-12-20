"""Runs the plugin instances the settings name, and stores what they describe and send.

Each instance is supervised: if its plugin fails or its connection ends, the instance is
restarted after a growing pause, and the failure is reported. One plugin failing never
stops the others or the core.

Nothing here acts on a controlled setting: the executor does, through the link an instance has while
it is up.
"""

import asyncio
import contextlib
import logging
from collections import deque
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from .. import clock, durations
from ..cap import Closed, Endpoint, Link, Message, pair, serve
from ..cap.messages import FEATURES, Described, DeviceEvent, ForeignWrite, Health, Hello
from ..store import Database, Plugin, SecretStore
from .audit import AuditLog
from .events import mark
from .failures import failures
from .plugins import Factory, PluginContext, PluginStore
from .series import Series
from .values import Values

log = logging.getLogger(__name__)
RUNNING = mark("Running a plugin")
AUDITING = mark("Recording a plugin's restart in the audit log")
STORING_DESCRIBED = mark("Storing what a plugin described")

STABLE_S = 60.0
"""A session that lasted this long resets the failure count."""
RESHAPE_CHECK_S = 5.0
"""How often a subscription with nothing new looks whether its points were added to."""
DESCRIBE_S = 60.0
"""How long a plugin has to describe itself once it has said hello."""


class State(StrEnum):
    STARTING = "starting"
    UP = "up"
    RESTARTING = "restarting"
    WAITING = "waiting"
    """An out-of-process plugin that hasn't connected."""
    STOPPED = "stopped"


@dataclass
class Instance:
    id: str
    config: Plugin
    state: State = State.STARTING
    hello: Hello | None = None
    described: Described | None = None
    health: Health | None = None
    failures: int = 0
    last_error: str | None = None
    events: deque[Message] = field(default_factory=lambda: deque(maxlen=50))
    """Device events and foreign writes, newest last."""
    active: dict[tuple[str, str], DeviceEvent] = field(default_factory=dict)
    """The device events that are on now, by unit and code: a warning stays until the
    plugin says it's over, however many events came since, or its connection ends (a
    plugin started again tells what is still on)."""
    link: Link | None = None
    """The connection while the instance is up: what the write path sends through."""
    up_since: float | None = None
    """When the connection came up, described, while it is up."""
    reshaped: asyncio.Event = field(default_factory=asyncio.Event)
    """Set when a partial description adds points: they are subscribed to then."""
    following: set[asyncio.Future[None]] = field(default_factory=set)
    """Series a partial description added, followed until the connection ends."""


class PluginHost:
    def __init__(
        self,
        *,
        db: Database,
        secrets: SecretStore,
        values: Values,
        audit: AuditLog,
        factories: Mapping[str, Factory],
        series: Series | None = None,
        backoff_s: tuple[float, float] = (1.0, 60.0),
        timeout_s: float = 10.0,
        describe_timeout_s: float = DESCRIBE_S,
    ) -> None:
        self._db = db
        self._keeping: set[asyncio.Future[None]] = set()
        self._secrets = secrets
        self.values = values
        self.series = series
        self._audit = audit
        self._factories = factories
        self._backoff = backoff_s
        self._timeout = timeout_s
        self._describe_timeout = describe_timeout_s
        """A plugin may first have to identify its device: a Nibe pump names its model
        every 15 s."""
        self.instances: dict[str, Instance] = {}
        self.listeners: list[Callable[[str, Message], None]] = []
        """Notified of what plugins send unasked (health, device events, foreign writes),
        with the instance's id."""
        self.on_up: list[Callable[[str], None]] = []
        """Notified when an instance has come up and described itself, with its id."""
        self._tasks: set[asyncio.Task[None]] = set()
        self._supervisors: dict[str, asyncio.Task[None]] = {}

    async def start(self) -> None:
        for id, config in (await self._db.all(Plugin)).items():
            self._begin(id, config)

    async def apply(self, id: str) -> None:
        """Start, restart or stop one instance after its setting changed."""
        supervisor = self._supervisors.pop(id, None)
        if supervisor is not None:
            supervisor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await supervisor
        self.instances.pop(id, None)
        config = await self._db.get(Plugin, id)
        if config is not None:
            self._begin(id, config)

    def _begin(self, id: str, config: Plugin) -> None:
        if not config.enabled:
            return
        instance = Instance(id, config)
        self.instances[id] = instance
        if config.plugin in self._factories:
            self._supervisors[id] = self._spawn(self._supervise(instance))
        else:
            instance.state = State.WAITING

    async def stop(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        for instance in self.instances.values():
            instance.state = State.STOPPED

    async def attach(self, endpoint: Endpoint) -> None:
        """Run an out-of-process plugin's connection, for as long as it lasts. It is
        matched to a waiting instance by the plugin name in its `hello`."""
        matched: list[Instance] = []

        def on_event(message: Message) -> None:
            if matched:
                self._event(matched[0], message)

        link = Link(endpoint, on_event=on_event)
        link.start()
        try:
            hello = await link.hello(timeout=self._timeout, features=FEATURES)
            instance = next(
                (
                    i
                    for i in self.instances.values()
                    if i.state == State.WAITING and i.config.plugin == hello.plugin
                ),
                None,
            )
            if instance is None:
                log.warning("plugin %s connected, but no instance is waiting for it", hello.plugin)
                return
            instance.active.clear()
            matched.append(instance)
            instance.hello = hello
            try:
                await self._session(instance, link)
            except (Closed, TimeoutError) as e:
                instance.last_error = type(e).__name__
            finally:
                instance.state = State.WAITING
        finally:
            await link.close()

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _supervise(self, instance: Instance) -> None:
        factory = self._factories[instance.config.plugin]
        while True:
            started = clock.monotonic()
            try:
                await self._run_in_process(instance, factory)
                error = "the plugin ended its connection"
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - logged and raised as an event
                part = f"plugin:{instance.id}"
                failures.failed(part, RUNNING, e, where=instance.id, logger=log)
                error = f"{type(e).__name__}: {e}"
            if clock.monotonic() - started >= STABLE_S:
                instance.failures = 0
            instance.failures += 1
            instance.last_error = error
            instance.state = State.RESTARTING
            pause = min(self._backoff[1], self._backoff[0] * 2 ** (instance.failures - 1))
            log.warning(
                "plugin instance %s stopped (%s); restarting in %s",
                instance.id,
                error,
                durations.text(pause),
            )
            try:
                await self._audit.record(
                    f"plugin:{instance.config.plugin}",
                    "plugin.restart",
                    outcome="failed",
                    details={"instance": instance.id, "error": error},
                )
            except Exception as e:  # noqa: BLE001 - logged and raised as an event
                failures.failed(
                    "audit.restart", AUDITING, e, where=instance.id, logger=log, moment=True
                )
            await asyncio.sleep(pause)

    async def _run_in_process(self, instance: Instance, factory: Factory) -> None:
        context = PluginContext(
            instance.id,
            instance.config.config,
            self._secrets,
            PluginStore(self._db, instance.id),
        )
        plugin = factory(context)
        instance.active.clear()
        core, plugin_side = pair()
        served = asyncio.create_task(serve(plugin_side, plugin))
        link = Link(core, on_event=lambda m: self._event(instance, m))
        link.start()
        try:
            instance.hello = await link.hello(timeout=self._timeout, features=FEATURES)
            await self._session(instance, link)
        except Closed:
            pass
        finally:
            await link.close()
            await plugin_side.close()
            served.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await served

    async def _keep(self, instance: str, described: Described) -> None:
        """What the plugin described, stored for an export; a failure only logged."""
        try:
            await _write_described(self._db, instance, described)
        except Exception as e:  # noqa: BLE001 - logged and raised as an event
            failures.failed(
                "plugin.described", STORING_DESCRIBED, e, where=instance, logger=log, moment=True
            )

    async def _session(self, instance: Instance, link: Link) -> None:
        """Describe, subscribe to every point, and keep the values until the connection
        ends (Closed)."""
        instance.described = await link.describe(timeout=self._describe_timeout)
        await self._keep(instance.id, instance.described)
        instance.state = State.UP
        instance.link = link
        instance.up_since = clock.time()
        failures.worked(f"plugin:{instance.id}")
        for listener in self.on_up:
            listener(instance.id)
        await self._audit.record(
            f"plugin:{instance.config.plugin}",
            "plugin.start",
            details={
                "instance": instance.id,
                "version": instance.hello.plugin_version if instance.hello else None,
            },
        )
        followed = None
        if self.series is not None and instance.described.series:
            followed = asyncio.create_task(
                self.series.follow(instance.id, link, instance.described.series)
            )
        try:
            await self._points(instance, link)
        finally:
            instance.link = instance.up_since = None
            for task in [followed, *instance.following]:
                if task is not None:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Closed):
                        await task

    async def _points(self, instance: Instance, link: Link) -> None:
        """Subscribe to every described point, and again when a description adds some."""
        while True:
            assert instance.described is not None  # noqa: S101 - described before this
            instance.reshaped.clear()
            points = [p.path for p in instance.described.points]
            if not points:
                waits = {
                    asyncio.ensure_future(link.done.wait()),
                    asyncio.ensure_future(instance.reshaped.wait()),
                }
                try:
                    await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for wait in waits:
                        wait.cancel()
                if link.done.is_set():
                    raise Closed
                continue
            async with link.subscribe(points) as subscription:
                while not instance.reshaped.is_set():
                    try:
                        update = await subscription.next(timeout=RESHAPE_CHECK_S)
                    except TimeoutError:
                        continue  # nothing new; health says why, if anything
                    described = {p.path: p for p in instance.described.points}
                    for envelope in update.values:
                        self.values.add(instance.id, envelope, described.get(envelope.point))

    def _event(self, instance: Instance, message: Message) -> None:
        if isinstance(message, Health):
            instance.health = message
        elif isinstance(message, DeviceEvent | ForeignWrite):
            instance.events.append(message)
            if isinstance(message, DeviceEvent):
                key = (message.unit, message.code)
                if message.active:
                    instance.active[key] = message
                else:
                    instance.active.pop(key, None)
        elif isinstance(message, Described) and instance.described is not None:
            before = instance.described
            instance.described = _merge(before, message)
            if {p.path for p in instance.described.points} - {p.path for p in before.points}:
                instance.reshaped.set()
            known = {s.id for s in before.series}
            added = [s for s in instance.described.series if s.id not in known]
            if added and instance.link is not None and self.series is not None:
                follow = self.series.follow(instance.id, instance.link, added, adding=True)
                task = asyncio.ensure_future(follow)
                instance.following.add(task)
                task.add_done_callback(instance.following.discard)
            task = asyncio.ensure_future(self._keep(instance.id, instance.described))
            self._keeping.add(task)
            task.add_done_callback(self._keeping.discard)
        for listener in self.listeners:
            listener(instance.id, message)


async def _write_described(db: Database, instance: str, described: Described) -> None:
    body = described.model_dump_json(exclude={"id"})
    await db.run(
        lambda t: t.execute(
            "INSERT OR REPLACE INTO described (instance, body, updated) VALUES (?, ?, ?)",
            (instance, body, clock.time()),
        )
    )


def _merge(old: Described, change: Described) -> Described:
    """A partial `described` applied to the full one: changed items replace, removed
    paths go. A changed item keeps its place, so pages that list them in order don't
    move it; only new items go at the end."""
    removed = set(change.removed)

    def merged[T](current: tuple[T, ...], new: tuple[T, ...], key: str) -> tuple[T, ...]:
        changed = {getattr(item, key): item for item in new}
        kept = [changed.pop(getattr(i, key), i) for i in current if getattr(i, key) not in removed]
        return (*kept, *changed.values())

    return old.model_copy(
        update={
            "nodes": merged(old.nodes, change.nodes, "path"),
            "points": merged(old.points, change.points, "path"),
            "settings": merged(old.settings, change.settings, "path"),
            "series": merged(old.series, change.series, "id"),
            "provider": change.provider or old.provider,
        }
    )
