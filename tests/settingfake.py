"""An invented device with one setting of each kind, for the write path's tests.

Its registers are plain numbers. Switches make it misbehave one way at a time: a write
accepted but not kept, a refused one, a slow one, a change made by someone else, one taken
whose connection then ends, one queued and never done, one done and never answered, one
whose fate the plugin says it doesn't know.
"""

import asyncio
from datetime import UTC, datetime, timedelta

from thermaestro.cap import Message, Send
from thermaestro.cap.messages import (
    Act,
    Describe,
    Described,
    Error,
    Fate,
    ForeignWrite,
    Health,
    Read,
    Subscribe,
    Update,
    Values,
    Write,
)
from thermaestro.cap.model import (
    CompetingFeature,
    ControlledSetting,
    Delivery,
    Envelope,
    Identity,
    Knowledge,
    Node,
    Param,
    Persistence,
    Point,
    Presence,
    Promises,
    Range,
    Verify,
)

PUSH_S = 0.05
DOCUMENTED = {"known": "documented", "basis": "the fake's manual"}


def number(low: float, high: float) -> Param:
    return Param(
        type="number", range=Knowledge(value=Range(min=low, max=high, step=1), **DOCUMENTED)
    )


WORKS = Knowledge[bool](value=True, known="documented", basis="the fake's manual")

SETTINGS = (
    ControlledSetting(
        path="hp1/offset",
        kind="setting",
        params={"value": number(-10, 10)},
        works=WORKS,
        verify=Verify(kind="readback", point="hp1/x.fake.offset"),
        touches=("x.fake.offset",),
    ),
    ControlledSetting(
        path="hp1/twin",
        kind="setting",
        params={"value": number(-10, 10)},
        works=WORKS,
        verify=Verify(kind="readback", point="hp1/x.fake.offset"),
        touches=("x.fake.offset",),
    ),
    ControlledSetting(
        path="hp1/curve",
        kind="setting",
        params={"value": number(0, 15)},
        works=WORKS,
        preconditions=Knowledge(value=("hp1/x.fake.room_control == 0",), **DOCUMENTED),
        verify=Verify(kind="readback", point="hp1/x.fake.curve"),
        touches=("x.fake.curve",),
    ),
    ControlledSetting(
        path="hp1/mode",
        kind="setting",
        params={
            "value": Param(type="enum", enum=Knowledge(value={"eco": 0, "normal": 1}, **DOCUMENTED))
        },
        works=WORKS,
        verify=Verify(kind="readback", point="hp1/x.fake.mode"),
        competing_features=(CompetingFeature(name="the schedule"),),
        touches=("x.fake.mode",),
    ),
    ControlledSetting(
        path="hp1/untested",
        kind="setting",
        params={"value": number(0, 5)},
        verify=Verify(kind="readback", point="hp1/x.fake.untested"),
        touches=("x.fake.untested",),
    ),
    ControlledSetting(
        path="hp1/block",
        kind="block",
        works=WORKS,
        verify=Verify(kind="effect", point="hp1/x.fake.start", expectation="no charge"),
        touches=("x.fake.start",),
        held="hp1/x.fake.held",
    ),
    ControlledSetting(
        path="hp1/boost",
        kind="one_shot",
        works=WORKS,
        verify=Verify(kind="none"),
        touches=("x.fake.boost",),
    ),
    ControlledSetting(
        path="hp1/alarm.reset",
        kind="one_shot",
        works=WORKS,
        verify=Verify(kind="none"),
        touches=("x.fake.alarm",),
    ),
    ControlledSetting(
        path="hp1/leased",
        kind="setting",
        params={"value": number(0, 100)},
        works=WORKS,
        persistence=Knowledge(value=Persistence(kind="leased", period_s=0.4), **DOCUMENTED),
        verify=Verify(kind="readback", point="hp1/x.fake.leased"),
        touches=("x.fake.leased",),
    ),
)

REGISTERS = {
    "x.fake.offset": -4,
    "x.fake.curve": 7,
    "x.fake.mode": 1,
    "x.fake.untested": 2,
    "x.fake.start": 45,
    "x.fake.room_control": 0,
    "x.fake.leased": 0,
    "x.fake.held": 0,
}
HELD = "x.fake.held"
"""Whether the block is in place: read as True or False, from what the device has."""


def now() -> datetime:
    return datetime.now(UTC)


class SettingDevice:
    name = "settingfake"
    version = "0.1.0"
    features: tuple[str, ...] = ("subscribe", "write")

    def __init__(self) -> None:
        self.registers = dict(REGISTERS)
        self.settings: tuple[ControlledSetting, ...] = SETTINGS
        """What it describes."""
        self.acts: list[Act] = []
        self.writes: list[Write] = []
        self.not_retained: set[str] = set()
        """Setting paths whose writes are accepted and then dropped."""
        self.refused: set[str] = set()
        self.delay_s = 0.0
        self.late: asyncio.Event | None = None
        """What a write taken while this is set waits for, queued: then the plugin does it,
        whoever asked for it still there or not."""
        self.late_read: asyncio.Event | None = None
        """What the next read asked for one after a time waits for, its values taken already:
        an answer slow to come."""
        self.late_write: asyncio.Event | None = None
        """As `late`, for a person's write."""
        self.active: set[str] = set()
        self.cut_off: set[str] = set()
        """Setting paths whose next write is taken, and then the connection ends."""
        self.stalled: set[str] = set()
        """Setting paths whose writes are queued and never done."""
        self.unanswered: set[str] = set()
        """Setting paths whose writes are done, and never answered."""
        self.unknowing: set[str] = set()
        """Setting paths whose writes end `unknown`, the device unchanged."""
        self.unknown_after_apply: set[str] = set()
        """Setting paths whose writes are done, and end `unknown`."""
        self.identity = Identity(vendor="Fake", model="LF-1", firmware="1.0", serial="A1")
        self.transport: Promises | None = None
        """What its connection promises, as described."""
        self.quiet = False
        """Whether its subscriptions send nothing for now."""
        self.stale: dict[str, float] = {}
        """Registers it reports as read an hour ago, with these values: what a plugin may
        send after a restart."""
        self.push_before_read = False
        """Whether a read is answered only after a fresh push on every subscription."""
        self.outbox: list[Message] = []
        """Sent as soon as it is up, once: what a plugin tells of its own accord, such as
        what a fail-safe timeout did while the core was offline."""
        self._subscriptions: dict[int, tuple[Send, tuple[str, ...]]] = {}
        self.read_after: list[datetime] = []
        """The `after` of each read asked for one."""
        self._send: Send | None = None
        self._cut = asyncio.Event()

    async def handle(self, request: Message, send: Send) -> None:
        match request:
            case Describe():
                points = tuple(
                    Point(path=f"hp1/{r}", delivery=Delivery(how="pushed", interval_s=PUSH_S))
                    for r in REGISTERS
                )
                nodes = (
                    Node(
                        path="hp1",
                        kind="unit",
                        presence=Presence(how="configured"),
                        identity=self.identity,
                        transport=self.transport,
                    ),
                )
                await send(
                    Described(id=request.id, nodes=nodes, points=points, settings=self.settings)
                )
            case Read():
                if request.after is not None:
                    self.read_after.append(request.after)
                if self.push_before_read:
                    for sub, (pushed, paths) in list(self._subscriptions.items()):
                        await pushed(Update(id=sub, values=tuple(map(self.envelope, paths))))
                    await asyncio.sleep(3 * PUSH_S)  # the core takes the push in first
                read = tuple(map(self.envelope, request.points))
                if request.after is not None and self.late_read is not None:
                    late, self.late_read = self.late_read, None
                    await late.wait()
                await send(Values(id=request.id, values=read))
            case Subscribe():
                self._subscriptions[request.id] = (send, tuple(request.points))
                try:
                    while True:
                        await asyncio.sleep(PUSH_S)
                        if self.quiet:
                            continue
                        await send(
                            Update(id=request.id, values=tuple(map(self.envelope, request.points)))
                        )
                finally:
                    self._subscriptions.pop(request.id, None)
            case Act():
                await self.act(request, send)
            case Write():
                await self.write(request, send)
            case _:
                await send(Error(id=getattr(request, "id", None), code="unsupported"))

    async def events(self, send: Send) -> None:
        self._send = send
        self._cut = asyncio.Event()
        await send(Health(t=now(), unit="hp1", state="up", last_traffic=now()))
        outbox, self.outbox = self.outbox, []
        for message in outbox:
            await send(message)
        await self._cut.wait()
        raise ConnectionError("the connection was cut")  # ends it

    def envelope(self, point: str) -> Envelope:
        register = point.removeprefix("hp1/")
        if register not in self.registers:
            return Envelope(
                point=point,
                value=None,
                t_observed=None,
                t_received=now(),
                quality="unknown",
                source="measured",
            )
        if register in self.stale:
            return Envelope(
                point=point,
                value=self.stale[register],
                t_observed=now() - timedelta(hours=1),
                t_received=now(),
                quality="good",
                source="measured",
            )
        return Envelope(
            point=point,
            value="hp1/block" in self.active if register == HELD else self.registers[register],
            t_observed=now(),
            t_received=now(),
            quality="good",
            source="measured",
        )

    async def act(self, request: Act, send: Send) -> None:
        self.acts.append(request)
        setting = next((lv for lv in SETTINGS if lv.path == request.setting), None)
        if setting is None:
            await send(Fate(id=request.id, stage="dropped", t=now(), detail="no such setting"))
            return
        late = self.late
        await send(Fate(id=request.id, stage="queued", t=now()))
        await asyncio.sleep(self.delay_s)
        if late is not None:
            await late.wait()
        if request.setting in self.stalled:
            await asyncio.Event().wait()
        if request.setting in self.cut_off or request.setting in self.unanswered:
            self._apply(setting, request)
            if request.setting in self.cut_off:
                self.cut_off.discard(request.setting)
                self._cut.set()
            await asyncio.Event().wait()
        if request.setting in self.unknowing or request.setting in self.unknown_after_apply:
            if request.setting in self.unknown_after_apply:
                self._apply(setting, request)
            await send(Fate(id=request.id, stage="unknown", t=now(), detail="no answer came"))
            return
        if request.setting in self.refused:
            await send(Fate(id=request.id, stage="device_refused", t=now()))
            return
        await send(Fate(id=request.id, stage="device_accepted", t=now()))
        if request.setting in self.not_retained:
            return
        self._apply(setting, request)

    def _apply(self, setting: ControlledSetting, request: Act) -> None:
        register = setting.touches[0]
        if request.op == "set":
            value = request.params["value"]
            enum = setting.params["value"].enum.value
            self.registers[register] = enum[str(value)] if enum else value  # type: ignore[assignment]
        elif request.op == "activate":
            self.active.add(request.setting)
            self.registers[register] = 25
        elif request.op == "release":
            self.active.discard(request.setting)
            self.registers[register] = REGISTERS[register]

    async def write(self, request: Write, send: Send) -> None:
        """A person's change of one of its registers, by its point."""
        self.writes.append(request)
        register = request.point.removeprefix("hp1/")
        if register not in self.registers:
            await send(Fate(id=request.id, stage="dropped", t=now(), detail="no such register"))
            return
        if self.late_write is not None:
            await self.late_write.wait()
        if request.point in self.refused:
            await send(Fate(id=request.id, stage="device_refused", t=now()))
            return
        await send(Fate(id=request.id, stage="device_accepted", t=now()))
        self.registers[register] = request.value  # type: ignore[assignment]

    async def redescribe(self, path: str) -> None:
        """Describe a setting anew, as a plugin does when what a block acts on has moved."""
        setting = next(lv for lv in SETTINGS if lv.path == path)
        if self._send is not None:
            await self._send(Described(complete=False, settings=(setting,)))

    async def someone_writes(self, register: str, value: int, *, tell: bool) -> None:
        """Another client, or the pump's menu, changes a register. Over a route that sees
        other writers, the plugin says so."""
        self.registers[register] = value
        if tell and self._send is not None:
            await self._send(ForeignWrite(t=now(), unit="hp1", datapoint=register, value=value))
