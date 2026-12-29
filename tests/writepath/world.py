"""A device, its gateway and its plugin, simulated.

The device and what its gateway has queued outlive the plugin and Thermaestro: a request is carried
out when its time comes, whoever is still there to hear of it. Everything that happens is reported
to the model: what lands, to `Reality`; what is sent and told, to `Knowledge`.
"""

import asyncio
import contextlib
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, ClassVar, cast

import settingfake

from thermaestro import clock
from thermaestro.cap import Message, Send
from thermaestro.cap.messages import (
    Act,
    Describe,
    Described,
    Error,
    FailsafeTriggered,
    Fate,
    ForeignWrite,
    Health,
    Read,
    Subscribe,
    Update,
    Write,
)
from thermaestro.cap.messages import Values as Answer
from thermaestro.cap.model import (
    Ack,
    ControlledSetting,
    Delivery,
    Envelope,
    Node,
    Persistence,
    Point,
    Presence,
    Promises,
)
from thermaestro.cap.model import (
    Knowledge as Known,
)

from .model import GATEWAY, PERSON, Knowledge, Landed, Reality, Sent

PUSH_S = 5.0
OFFSET, TWIN, BLOCK, LEASED, BOOST = (
    f"dev:hp1/{name}" for name in ("offset", "twin", "block", "leased", "boost")
)
REFS = (OFFSET, TWIN, BLOCK, LEASED, BOOST)
R_OFFSET, R_START, R_LEASED, R_BOOST, R_CURVE = (
    f"x.fake.{name}" for name in ("offset", "start", "leased", "boost", "curve")
)
FOUND = {R_OFFSET: -4, R_START: 45, R_LEASED: 0, R_BOOST: 0, R_CURVE: 7}
REGISTER = {OFFSET: R_OFFSET, TWIN: R_OFFSET, BLOCK: R_START, LEASED: R_LEASED, BOOST: R_BOOST}
BLOCKED, STARTED = 25, 1
HELD = f"hp1/{settingfake.HELD}"
TANK = "dev:hp1"
TOP = "temp.top"
WARM, COOL, LEAST = 50.0, 39.0, 40.0
"""A tank's top well above, and below, its minimum temperature."""
STALE_S = 30.0
"""How old what a lying plugin gives as read now is."""


@dataclass(frozen=True)
class Fated:
    """What becomes of requests for now."""

    how: str = "ok"
    after: float = 0.05


class Wire:
    """All that `Knowledge` is told, taken from the messages that cross to Thermaestro and back. It
    is given nothing else, so what only the device knows can't slip into what is known."""

    def __init__(self, knowledge: Knowledge) -> None:
        self.knowledge = knowledge
        self.baselines: dict[str, int] = {}
        """What each setting's last change said it is to be restored to."""
        self._ids = 0

    def request(self, message: Act | Write, registers: tuple[str, ...], now: float) -> Sent:
        """A request, as its own message says it. `registers`: as the setting was described."""
        self._ids += 1
        if isinstance(message, Write):
            value = int(message.value)
            op = Sent(self._ids, PERSON, registers, value, now, changes=False, kind="write")
        else:
            asked: Any = message.params.get("value")
            known = {"set": asked, "activate": BLOCKED, "start": STARTED}.get(message.op)
            if message.op == "set" and message.baseline is not None:
                self.baselines[message.setting] = int(cast(Any, message.baseline))
            op = Sent(
                self._ids,
                message.setting,
                registers,
                None if known is None else int(known),
                now,
                changes=message.op in ("set", "activate"),
                kind=message.op,
                restores=message.op == "release"
                or (message.op == "set" and asked == message.baseline),
                renews=message.op == "renew",
            )
        self.knowledge.request(op)
        return op

    def fate(self, op: Sent, message: Fate) -> None:
        self.knowledge.said(op.id, message.stage, message.t.timestamp())

    def values(
        self, envelopes: tuple[Envelope, ...], now: float, asked: Read | None = None
    ) -> None:
        """Readings. One with no time says nothing, but as an answer to a read (`asked`) for
        one taken since a moment: then that it is from after that."""
        for envelope in envelopes:
            since = envelope.t_observed is None
            taken = envelope.t_observed or (asked.after if asked is not None else None)
            if taken is None:
                continue
            register, value, isnt = envelope.point.removeprefix("hp1/"), envelope.value, None
            if envelope.point == HELD:  # it says whether the block is in place, and no more
                register = R_START
                value, isnt = (BLOCKED, None) if value else (None, BLOCKED)
            self.knowledge.read(
                register, cast(Any, value), taken.timestamp(), now, isnt=isnt, since=since
            )

    def foreign(self, message: ForeignWrite, now: float) -> None:
        made = message.t.timestamp()
        self.knowledge.told_change(message.datapoint, int(cast(Any, message.value)), now, made)

    def failsafe(self, message: FailsafeTriggered, register: str, now: float) -> None:
        """What the gateway did when its timeout triggered, not when it could say so. It names each
        value it may have written (`put`); where it doesn't, it is the one it was last sent."""
        triggered = None if message.triggered is None else message.triggered.timestamp()
        if message.outcome == "skipped" and message.found is not None:
            found, until = int(cast(Any, message.found)), triggered is None
            self.knowledge.told_change(register, found, now, triggered, until=until)
        elif message.outcome == "restored":
            put: Any = message.put
            baseline = self.baselines.get(message.setting)
            if put is not None:
                values = [int(v) for v in (put if isinstance(put, list) else [put])]
            else:
                values = [baseline] if baseline is not None and register != R_START else []
            if values or register == R_START:
                isnt = None if values else BLOCKED
                self.knowledge.told_put_back(register, values, now, triggered, isnt)


@dataclass
class World:
    blind: bool = False
    """Nothing says whether the block is in place."""
    guarded: bool = False
    """Its gateway has a fail-safe timeout."""
    fated: Fated = field(default_factory=Fated)
    readable: str = "yes"
    """`yes`, `old` (only readings from an hour ago), `untimed`, `lagging` (after 3 s, in time for
    whoever asked), `slow` (after 12 s, when they have given up), `no`, or `lying`: what it had
    `STALE_S` ago, given as read now."""
    tank: bool = False
    """It has a tank, for a planner to decide by."""
    top: float = WARM
    tops: list[tuple[float, float]] = field(default_factory=lambda: [(-math.inf, WARM)])
    """What its top has been, and since when."""

    def __post_init__(self) -> None:
        self.reality = Reality(dict(FOUND))
        self.knowledge = Knowledge(frozenset({R_START}) if self.blind else frozenset())
        self.wire = Wire(self.knowledge)
        self.settings: dict[str, ControlledSetting] = {}
        self.arrivals: list[Callable[[Sent, Act | Write], None]] = []
        """Told of each request as it comes in, before anything becomes of it."""
        self.doing: set[asyncio.Task[None]] = set()
        self.before_block: int | None = None
        """What the block's activation replaced, kept by the gateway until it is released."""
        self.armed: dict[str, int] = {}
        """What the gateway's fail-safe timeout would restore each setting to: what it was sent."""
        self.readability = [(-1.0, "yes")]
        """What `readable` was, and since when."""
        self.asked: list[tuple[float, str]] = []
        """When a reading was asked for, and of which register."""
        for setting in settingfake.SETTINGS:
            if f"dev:{setting.path}" not in REFS:
                continue
            if setting.kind == "block" and self.blind:
                setting = setting.model_copy(update={"held": None})
            if setting.path == "hp1/leased":
                period: Known[Persistence] = Known(
                    value=Persistence(kind="leased", period_s=40.0), **settingfake.DOCUMENTED
                )
                setting = setting.model_copy(update={"persistence": period})
            self.settings[setting.path] = setting
        self.original = dict(self.settings)

    def lands(self, register: str, value: int, by: str, op: Sent | None = None) -> None:
        id, restores = (op.id, op.restores) if op is not None else (None, by == GATEWAY)
        self.reality.log.append(Landed(clock.time(), register, value, by, id, restores))

    def top_is(self, value: float) -> None:
        self.top = value
        self.tops.append((clock.time(), value))

    def read_as(self, how: str) -> None:
        self.readable = how
        self.readability.append((clock.time(), how))

    def could_be_read(self, register: str, start: float, end: float) -> bool:
        """Whether a read asked for from `start` on would have been answered by `end`, from then."""
        if register in self.knowledge.blind:
            return False
        takes = {"yes": 0.1, "untimed": 0.1, "slow": 12.1, "lagging": 3.1}
        ends = [t for t, _ in self.readability[1:]] + [math.inf]
        return any(
            how in takes and min(end, until) - max(start, since) >= takes[how]
            for (since, how), until in zip(self.readability, ends, strict=True)
        )

    def shown(self, register: str) -> int:
        """What a reading of it now gives."""
        if self.readable != "lying":
            return self.reality.value(register)
        then = clock.time() - STALE_S
        before = [e for e in self.reality.log if e.register == register and e.t <= then]
        return before[-1].value if before else self.reality.found[register]

    def to_put_back(self, ref: str) -> int | None:
        """What the gateway's fail-safe timeout would restore now, if anything: what this setting
        left, to what it was sent with it. It knows no better, also where that isn't what should be
        there."""
        path, register = ref.partition(":")[2], REGISTER[ref]
        last = next((e for e in reversed(self.reality.log) if e.register == register), None)
        value = self.before_block if register == R_START else self.armed.get(path)
        return None if last is None or last.by != path or last.restores else value

    def puts_back(self, ref: str, value: int | None = None) -> bool:
        """It does so: now, or having decided on `value` before."""
        register = REGISTER[ref]
        value = self.to_put_back(ref) if value is None else value
        if value is None:
            return False
        self.lands(register, value, GATEWAY)
        if register == R_START:
            self.before_block = None
        return True

    def _carried_out(self, op: Sent, kind: str) -> None:
        for register in op.registers:
            now = self.reality.value(register)
            if kind == "renew":
                continue  # what is in force stays so
            if kind == "activate":
                if now != BLOCKED:
                    self.before_block = now
                self.lands(register, BLOCKED, op.by, op)
            elif kind == "release":
                # Not in place any more, there is nothing to undo.
                if now == BLOCKED and self.before_block is not None:
                    self.lands(register, self.before_block, op.by, op)
                    self.before_block = None
            else:
                assert op.value is not None
                self.lands(register, op.value, op.by, op)

    def take(
        self,
        op: Sent,
        kind: str,
        send: Callable[[Message], Awaitable[None]],
        cut: Callable[[], None],
    ) -> Callable[[int], Awaitable[None]]:
        """A request come in, and what becomes of it, as fated now."""
        how, after = self.fated.how, self.fated.after

        async def doing(request: int) -> None:
            async def say(stage: Any) -> None:
                with contextlib.suppress(Exception):  # nobody there to hear it
                    fate = Fate(id=request, stage=stage, t=clock.now())
                    await send(fate)
                    self.wire.fate(op, fate)

            await asyncio.sleep(0.05 if how in ("ok", "refused", "unkept", "unknown") else after)
            if how == "unknown":
                await say("unknown")
                await asyncio.sleep(after)
            if how in ("ok", "slow", "late", "unknown", "cut"):
                self._carried_out(op, kind)
            if how in ("ok", "slow", "unkept"):
                await say("device_accepted")
            elif how == "refused":
                await say("device_refused")
            elif how == "cut":
                cut()

        async def start(request: int) -> None:
            task = asyncio.ensure_future(doing(request))
            self.doing.add(task)
            task.add_done_callback(self.doing.discard)

        return start


class Connected:
    """The plugin: a new one for each run of Thermaestro, all on the one device."""

    name = "settingfake"
    version = "0.1.0"
    features: tuple[str, ...] = ("subscribe", "write")
    _tank: ClassVar[dict[str, Any]] = {
        TOP: WARM,
        "temp.start": 45.0,
        "temp.stop": 50.0,
        "temp.charge": 44.0,
        "demand": "idle",
    }

    def __init__(self, world: World) -> None:
        self.world = world
        self.send: Send | None = None
        self._cut = asyncio.Event()
        self.subscribed: Subscribe | None = None

    def _envelope(self, point: str) -> Envelope:
        register, world = point.removeprefix("hp1/"), self.world
        value: Any
        if register in self._tank:
            value = world.top if register == TOP else self._tank[register]
        elif point == HELD:
            value = world.shown(R_START) == BLOCKED
        else:
            value = world.shown(register)
        now, how = clock.now(), world.readable
        observed = now - timedelta(hours=1) if how == "old" else None if how == "untimed" else now

        return Envelope(
            point=point,
            value=value,
            t_observed=observed,
            t_received=now,
            quality="good",
            source="measured",
        )

    async def handle(self, request: Message, send: Send) -> None:
        world = self.world
        match request:
            case Describe():
                points = tuple(
                    Point(path=p, delivery=Delivery(how="pushed", interval_s=PUSH_S))
                    for p in (
                        *(f"hp1/{r}" for r in FOUND),
                        HELD,
                        *(f"hp1/{r}" for r in self._tank if world.tank),
                    )
                )
                promises = Promises(fate="exact", ack=Ack(means="accepted"), failsafe="supported")
                node = Node(
                    path="hp1",
                    kind="unit",
                    presence=Presence(how="configured"),
                    transport=promises if world.guarded else None,
                )
                await send(
                    Described(
                        id=request.id,
                        nodes=(node,),
                        points=points,
                        settings=tuple(world.settings.values()),
                    )
                )
            case Read():
                for point in request.points:
                    read_of = R_START if point == HELD else point.removeprefix("hp1/")
                    world.asked.append((clock.time(), read_of))
                if world.readable == "no":
                    await send(Error(id=request.id, code="invalid"))
                    return
                read = tuple(self._envelope(p) for p in request.points)
                await asyncio.sleep({"slow": 12.0, "lagging": 3.0}.get(world.readable, 0.05))
                await send(Answer(id=request.id, values=read))
                world.wire.values(read, clock.time(), request)
            case Subscribe():
                self.subscribed = request
                while True:
                    if world.readable not in ("no", "slow", "lagging"):
                        read = tuple(self._envelope(p) for p in request.points)
                        await send(Update(id=request.id, values=read))
                        world.wire.values(read, clock.time())
                    await asyncio.sleep(PUSH_S)
            case Act():
                setting = world.settings.get(request.setting)
                if setting is None or request.op == "baseline":
                    await send(Fate(id=request.id, stage="dropped", t=clock.now()))
                    return
                if request.op == "set" and request.baseline is not None:
                    world.armed[request.setting] = int(cast(Any, request.baseline))
                await self._takes(request, tuple(setting.touches), request.op, send)
            case Write():
                await self._takes(request, (request.point.removeprefix("hp1/"),), "write", send)

    async def _takes(
        self, request: Act | Write, registers: tuple[str, ...], kind: str, send: Send
    ) -> None:
        op = self.world.wire.request(request, registers, clock.time())
        for heard in self.world.arrivals:
            heard(op, request)
        await self.world.take(op, kind, send, self.cut)(request.id)

    async def events(self, send: Send) -> None:
        self.send, self._cut = send, asyncio.Event()
        now = clock.now()
        await send(Health(t=now, unit="hp1", state="up", last_traffic=now))
        await self._cut.wait()
        raise ConnectionError("the connection was cut")

    def cut(self) -> None:
        self._cut.set()

    async def tell_late(self, age: float) -> bool:
        """A reading of the tank's top `age` seconds ago, come only now: what it had then."""
        point = f"hp1/{TOP}"
        if self.subscribed is None or point not in self.subscribed.points:
            return False
        observed = clock.now() - timedelta(seconds=age)
        value = [v for t, v in self.world.tops if t <= observed.timestamp()][-1]
        late = self._envelope(point).model_copy(update={"value": value, "t_observed": observed})
        told = await self.tell(Update(id=self.subscribed.id, values=(late,)))
        if told:
            self.world.wire.values((late,), clock.time())
        return told

    async def tell(self, message: Message) -> bool:
        """Whether anyone was there to hear it."""
        if self.send is None:
            return False
        try:
            await self.send(message)
        except Exception:  # noqa: BLE001 - nobody there
            return False
        return True
