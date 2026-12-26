"""The Nibe plugin: the bus family (F-series, VVM, SMO, MHB) through a gateway, and the
S-series over its own Modbus TCP.

On the bus it connects to the pump's gateway, identifies the pump (its model from the
product information it sends every 15 s, its firmware from 43001/44331, the word order of
32-bit values from 48852), finds the climate systems and pools it has, and then keeps
every point fresh: registers the pump pushes (its LOG.SET) as they come, the rest polled
one at a time.

An S-series pump names neither its model nor its firmware in a documented register, so
its model is set by the user. Modbus's own device identification is asked for and shown,
not relied on. Every point is polled, one value per request. Its controlled settings are
described as unavailable: none has been tried on a real S-series pump.

It writes only when the core asks: with an `act` on a controlled setting, never a register
outside that setting's own; or, on the bus, with a `write` of one of the pump's built-in
settings, which the core sends only for a person. Any register of the model can be read as
`x.nibe.<register>`, described or not. What a block's release restores is stored across
restarts. Where the route shows other clients' writes, each is reported as a
`foreign_write`.

Through the gateway protocol with a key, the gateway's fail-safe timeout is armed with each
change of a controlled setting: should Thermaestro stop responding, the gateway restores it
to its original value, if it still holds what Thermaestro wrote. What it did is passed on as
`failsafe.triggered`.
"""

import asyncio
import contextlib
import logging
import math
import os
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Literal

from thermaestro_gateway import nibe
from thermaestro_gateway.protocol import (
    Armed,
    ArmRefusal,
    ArmResult,
    Origin,
    Stage,
    Triggered,
    TriggeredOutcome,
)

from .. import clock, durations
from ..cap import Message, Send
from ..cap.messages import (
    Act,
    Describe,
    Described,
    DeviceEvent,
    Error,
    FailsafeTriggered,
    Fate,
    FateStage,
    ForeignWrite,
    Health,
    Read,
    Subscribe,
    Update,
    Values,
    Write,
)
from ..cap.model import (
    Ack,
    Delivery,
    Envelope,
    Identity,
    Knowledge,
    Node,
    Point,
    Presence,
    Promises,
    Quality,
    Range,
)
from ..cap.vocabulary import point as standard_point
from ..core.plugins import PluginContext, PluginStore
from ..store import NibeGateway, SecretStore
from . import profile, sprofile
from .maps import ModelMap, Register, RegisterMap, Status, decode, load, words
from .maps.codec import EncodeError, encode
from .transport import GatewayConfig, ModbusConfig, connect
from .transport.base import (
    FateKind,
    Observed,
    ReadFailed,
    RegisterRefused,
    Transport,
    WriteOutcome,
    WriteResult,
    stage_after_reply,
)
from .transport.nibegw import PlainConfig
from .transport.tgw import TgwClient

log = logging.getLogger(__name__)

PRODUCT_INFO = 0x6D
LOG_SET = 0x68
READ_TIMEOUT_S = 5.0
IDENTIFY_TRIES = 3
"""How often a register that identifies the pump is asked for before it counts as
one the pump hasn't got: a read lost on the bus mustn't shape the whole session (a
climate system left out, or the word order of 32-bit values unknown)."""
PUSHED_FRESHNESS_S = 30.0
PUSH_LAPSE_S = 120.0
"""A register the pump hasn't pushed for this long is polled again: its LOG.SET may
have changed."""
POLLED_FRESHNESS_S = 900.0
STALE_CHECK_S = 15.0
"""How often a subscription looks again when nothing arrives: so values the bus stopped
bringing are sent as stale, not left as they last were."""
METER_SAVE_S = 60.0
"""How often the heat meters' counts are stored, at most, for a restart."""
FAILSAFE_RETRY_S = 30.0
"""How soon a fail-safe timeout entry the gateway didn't confirm disarmed, or armed, is sent
again: well within the shortest timeout (300 s), so an entry for a released value doesn't
trigger, and one for the value the pump holds is there if Thermaestro stops responding."""
PLAIN_READS_ONLY = (
    "a plain NibeGW gateway only reads: it can't say whether a change reached the pump, nor"
    " when a reply was read, so no change can be checked. Changes need the Thermaestro gateway"
    " protocol: thermaestro-gateway, or the esphome-nibe fork that speaks it"
)
"""Why nothing is changed over plain NibeGW: what Shadow shows and Active refuses with."""
COUNTERS = ("heat.produced", "elec.used")
"""Points that only count up, and start over from 0 at their register's size."""
IDENTIFICATION = "x.nibe.identification"
REGISTER = re.compile(r"^x\.nibe\.(\d+)$")
"""Any register of the model, as a point directly under the unit."""
"""What an S-series pump answers to Modbus's device identification, as text."""
WRITE_TIMEOUT_S = 30.0
"""The longest a write waits for its turn on the bus and the pump's answer."""
WRITE_BY_S = 20.0
"""How long after it was asked for a change may still be sent. With the longest a write
takes it is over within the minute the core takes a request to need, so one it has given
up on never lands later. What restores may always be sent."""
FATES: dict[WriteResult, FateStage] = {
    WriteResult.ACCEPTED: "device_accepted",
    WriteResult.REFUSED: "device_refused",
    WriteResult.NOT_TAKEN: "dropped",
    WriteResult.UNKNOWN: "unknown",
}
OUTCOMES: dict[int, Literal["restored", "refused", "skipped", "no_answer"]] = {
    TriggeredOutcome.RESTORED: "restored",
    TriggeredOutcome.REFUSED: "refused",
    TriggeredOutcome.SKIPPED: "skipped",
    TriggeredOutcome.NO_ANSWER: "no_answer",
}
"""A TRIGGERED report's outcome, as the core is sent it."""


class Refused(Exception):
    """A request the plugin won't send, and why."""


@dataclass(frozen=True, slots=True)
class Sample:
    words: tuple[int, int]
    t: float
    """Monotonic seconds."""
    wall: datetime
    """When it came in by the wall clock: the time its values say they were received, the
    same each time they are sent. When they were observed is when the pump took the read
    (`taken`), not this."""
    taken: float | None = None
    """When the pump took the request it answers (monotonic seconds; a push: when it came);
    None where the route didn't see that. An answer can come after a write's 0x6C and
    still carry the value from before it: what was read since a write is told by this."""


class NotIdentified(Exception):
    pass


def model_for(product: str, maps: RegisterMap) -> str | None:
    """The register map's model a product name stands for: `F1245-6 CU` → `F1245`."""
    squeezed = re.sub(r"\s+", "", product)
    matches = [m for m in maps.models if squeezed.upper().startswith(m.upper())]
    return max(matches, key=len) if matches else None


class NibePlugin:
    name = "nibe"
    version = "0.1.0"
    features: tuple[str, ...] = ("subscribe",)

    def __init__(
        self,
        gateway: NibeGateway,
        *,
        secrets: SecretStore | None = None,
        maps: RegisterMap | None = None,
        connect_fn: Callable[..., Awaitable[Transport]] = connect,
        transport_config: dict[str, Any] | None = None,
        identify_timeout_s: float = 40.0,
        health_interval_s: float = 10.0,
        read_timeout_s: float = READ_TIMEOUT_S,
        state: PluginStore | None = None,
        poll_round_s: float | None = None,
    ) -> None:
        self.gateway = gateway
        self.family = sprofile.S_SERIES if gateway.protocol == "modbus-tcp" else profile.BUS
        if gateway.protocol == "thermaestro-gw":  # plain NibeGW only reads (PLAIN_READS_ONLY)
            self.features = ("subscribe", "write")
        self._poll_round = self.family.poll_round_s if poll_round_s is None else poll_round_s
        self._state = state
        self._secrets = secrets
        self.maps = maps or load(self.family.name)
        self._connect = connect_fn
        self._transport_config = transport_config or {}
        self._identify_timeout = identify_timeout_s
        self._health_interval = health_interval_s
        self._read_timeout = read_timeout_s
        self._transport: Transport | None = None
        self._identified: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        # A failure is also reported by `events`; nobody may be waiting to retrieve it here.
        self._identified.add_done_callback(lambda f: f.cancelled() or f.exception())
        self._product: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self.model: ModelMap | None = None
        self.firmware: str | None = None
        self.high_word_first: bool | None = None
        self.identification: dict[str, str] | None = None
        """An S-series pump's answer to Modbus device identification, where it gave one."""
        self.layout: profile.Layout | None = None
        self._samples: dict[int, Sample] = {}
        self._decoded: dict[int, float | int | None] | None = None
        """The samples decoded, until the next is stored."""
        self.pushed: set[int] = set()
        self.absent: set[int] = set()
        """Registers that gave no value, whose points were removed."""
        self._refused: set[int] = set()
        """Registers the pump said it hasn't got."""
        self._tick = asyncio.Event()
        self._read_lock = asyncio.Lock()
        self._charge_started: float | None = None
        self._returned: float | None = None
        """When the demand last left hot water or pool."""
        self._meter_idle: dict[int, float] = {}
        """Per heat meter: seconds of production for its purpose since it last changed."""
        self._last_store: float | None = None
        self._restored: dict[int, tuple[tuple[int, int], float]] = {}
        """Per heat meter, as stored before a restart: its words then, and its count."""
        self._saved_at = 0.0
        self._last_saved: dict[str, Any] = {}
        self._saving: asyncio.Task[None] | None = None
        self._save_lock = asyncio.Lock()
        self.blocks: dict[str, dict[str, Any]] = {}
        """Per block activated: the register written and the value to restore (and for the
        hot-water block, the mode it was activated in). Stored across restarts. A release
        the pump accepted is `released` until a reading of the register taken since says
        what the pump has: the block is over, or still in place and released again."""
        self._released: dict[str, float] = {}
        """Per block `released` in this run, when the pump accepted its release (monotonic
        seconds). One released before a restart is settled by any reading since."""
        self._unsettled: set[str] = set()
        """Blocks stored `released` before a restart: whether the release took isn't known
        until a reading of the register in this run says."""
        self._ended: dict[str, int] = {}
        """Per block over in this run, the register it lowered: the reading that said so is
        what whether it is in place is read from, until another is activated."""
        self.failsafe_restored: dict[str, dict[str, Any]] = {}
        """Per block the gateway's fail-safe timeout restored in this run, the block it
        ended: a release asked before the core heard of it finds nothing left to do."""
        self.armed: dict[str, list[dict[str, int]]] = {}
        """Per controlled setting the gateway's fail-safe timeout is armed for, its entries:
        each its `entry`, the `register`, the word the register holds as Thermaestro wrote it
        (`expected`), and the raw value that restores it (`back`). The last is for the value
        written last; any before it, for earlier values the pump may still hold until that
        write is known to have replaced them. Stored across restarts."""
        self.reported: dict[int, dict[str, Any]] = {}
        """Per entry, a fail-safe timeout report taken in and not yet both sent to the core
        and acknowledged: the controlled setting's `path`, the `register`, the `outcome`, the
        value `found`, what it may have restored (`put`) instead of the baseline, and when it
        triggered (`triggered`) and when it came in (`t`). Stored across restarts."""
        self.may_hold: dict[int, list[int]] = {}
        """Per entry, values to restore that it was armed with and the gateway didn't
        answer: until it confirms what it holds, it may restore any of them instead of the
        entry's own. Stored across restarts."""
        self.disarming: set[int] = set()
        """Entries no controlled setting has any more that the gateway hasn't confirmed
        dropped: none is given to another value until it has, as it may still restore what
        it holds. Stored across restarts."""
        self._confirmed: dict[int, tuple[int, int, int]] = {}
        """Per entry, what the gateway confirmed armed in this session (`_armed_as`). A new
        session, or an answer not had, forgets it."""
        self._client_id = b""
        """Who this instance is to the gateway's fail-safe timeout: made once, stored with the
        state."""
        self._mending = False
        self._granted = False
        """Whether the gateway granted the fail-safe timeout when the units were last
        described."""
        self._failsafe_lock = asyncio.Lock()
        self._failsafe_stops: list[Callable[[], None]] = []
        self._act_lock = asyncio.Lock()
        self._write_by = math.inf
        """Until when the request being carried out may send a change (`WRITE_BY_S`)."""
        self._mine: Counter[bytes] = Counter()
        """The write requests this plugin has on their way, to tell other clients' apart."""
        self.writes_sent = 0
        """The write requests it has sent the pump since it started."""
        self._send_event: Send | None = None
        self._described_mode: int | None = None
        """The hot-water mode the block's description was last given for."""
        self._placed_on: int | None = None
        """The mode whose start a block from before a restart lowers, where the description
        was given for another: the core is told it moved at the next reading of the mode."""
        self._block_described = False
        self._tasks: set[asyncio.Future[None]] = set()
        self._extracted_kwh = 0.0
        """The estimated heat taken from the ground, kWh, while Thermaestro runs."""
        self._integrated_at: float | None = None
        self._brine_warned = False

    # --- the plugin interface --------------------------------------------------------------

    async def events(self, send: Send) -> None:
        if self._transport is not None or self._identified.done():
            raise RuntimeError("a Nibe plugin instance serves one connection")
        self._send_event = send
        await self._restore()
        try:
            self._transport = await self._connect_transport()
        except NotIdentified as e:
            await send(Health(t=_now(), unit=profile.UNIT, state="down", needs_user_action=None))
            self._identified.set_exception(e)
            raise
        except Exception as e:
            await send(Health(t=_now(), unit=profile.UNIT, state="down", needs_user_action=None))
            reached = "the pump" if self.family.name == "s-series" else "the gateway"
            self._identified.set_exception(NotIdentified(f"can't reach {reached}: {e}"))
            raise
        stop = self._transport.observe(self._observed)
        self._hook_failsafe()
        poller: asyncio.Task[None] | None = None
        try:
            await self._identify()
            self._identified.set_result(None)
            poller = asyncio.create_task(self._poll(send))
            while True:
                if poller.done():
                    # Polling stopped: the connection ends, and the core starts this again.
                    poller.result()
                    raise RuntimeError("polling the pump stopped")
                await send(self._health())
                if (event := self._brine_warning()) is not None:
                    await send(event)
                await asyncio.sleep(self._health_interval)
        except Exception as e:
            if not self._identified.done():
                self._identified.set_exception(NotIdentified(str(e)))
            raise
        finally:
            stop()
            for unhook in self._failsafe_stops:
                unhook()
            self._failsafe_stops = []
            try:
                if poller is not None:
                    poller.cancel()
                    # A poller that failed has said so above: the connection is closed anyway.
                    await asyncio.gather(poller, return_exceptions=True)
            finally:
                # Also when canceled again while the poller stops.
                await self._transport.close()

    async def handle(self, request: Message, send: Send) -> None:
        offered = isinstance(request, Describe | Read | Subscribe | Act) or (
            isinstance(request, Write) and "write" in self.features
        )
        if not offered:
            await send(
                Error(id=getattr(request, "id", None), code="unsupported", detail="not offered")
            )
            return
        write_by = clock.monotonic() + WRITE_BY_S
        await asyncio.shield(self._identified)
        if isinstance(request, Act):
            async with self._act_lock:  # one change at a time: the bus carries one anyway
                self._write_by = write_by
                await self._act(request, send)
        elif isinstance(request, Write):
            async with self._act_lock:
                self._write_by = write_by
                await self._write_register(request, send)
        elif isinstance(request, Describe):
            await send(self.describe(request.id))
        elif isinstance(request, Read):
            await send(Values(id=request.id, values=tuple(await self._read_points(request))))
        elif isinstance(request, Subscribe):
            await self._subscription(request, send)

    # --- connecting and identifying ---------------------------------------------------------

    async def _connect_transport(self) -> Transport:
        if self.family.name == "s-series":
            # The model is the user's: a Modbus TCP pump doesn't name it.
            try:
                model = self.maps.model(self.gateway.model or "")
            except KeyError as e:
                raise NotIdentified(f"{e.args[0]}; choose one of the S-series models") from None
            wide = frozenset(
                r for r in model if (size := model.register(r).size) is not None and size.bits == 32
            )
            modbus = ModbusConfig(self.gateway.host, self.gateway.modbus_port, wide=wide)
            return await self._connect(modbus, **self._transport_config)
        psk = None
        if self.gateway.protocol == "thermaestro-gw" and self.gateway.psk and self._secrets:
            secret = await self._secrets.get(self.gateway.psk)
            if secret is None:
                raise NotIdentified(f"the gateway key {self.gateway.psk!r} isn't in the secrets")
            psk = bytes.fromhex(secret.get_secret_value())
        config = GatewayConfig(
            host=self.gateway.host,
            read_port=self.gateway.read_port,
            write_port=self.gateway.write_port,
            control_port=self.gateway.control_port
            if self.gateway.protocol == "thermaestro-gw"
            else None,
            psk=psk,
            client_id=self._client_id if psk is not None else None,
        )
        options = dict(self._transport_config)
        options.setdefault("plain_config", PlainConfig(local_port=self.gateway.local_port))
        return await self._connect(config, **options)

    async def _identify(self) -> None:
        if self.family.name == "s-series":
            await self._identify_modbus()
            return
        # Read first: a plain NibeGW gateway forwards the bus (and with it the product
        # information) only to clients that have sent it something. These registers are the
        # same on every bus-family model: 43001 u16, 44331 u8, 48852 u8.
        version = await self._read_word(profile.FIRMWARE[0], IDENTIFY_TRIES)
        release = await self._read_word(profile.FIRMWARE[1], IDENTIFY_TRIES)
        if version is not None:
            self.firmware = f"{version}R{release & 0xFF}" if release is not None else str(version)
        swap = await self._read_word(profile.WORD_SWAP, IDENTIFY_TRIES)
        self.high_word_first = None if swap is None else swap & 0xFF == 0
        name = self.gateway.model
        if name is None:
            product = await asyncio.wait_for(asyncio.shield(self._product), self._identify_timeout)
            name = model_for(product, self.maps)
            if name is None:
                raise NotIdentified(f"no register map for the product {product!r}; set the model")
        self.model = self.maps.model(name)
        systems = [1]
        for system in self.family.detectable(self.model):
            accessory = system.accessory
            if accessory is None or await self._read_value(accessory, IDENTIFY_TRIES) != 1:
                continue
            words_ = await self._tried(system.supply, IDENTIFY_TRIES)
            if words_ is not None:
                supply = decode(self.model.register(system.supply), *words_, high_word_first=True)
                if supply.status is not Status.NOT_CONNECTED:
                    systems.append(system.number)
        pools = []
        for pool in self.family.detectable_pools(self.model):
            if await self._read_value(pool.accessory, IDENTIFY_TRIES) != 1:
                continue
            words_ = await self._tried(pool.sensor, IDENTIFY_TRIES)
            if words_ is not None:
                sensor = decode(self.model.register(pool.sensor), *words_, high_word_first=True)
                if sensor.status is not Status.NOT_CONNECTED:
                    pools.append(pool.number)
        if (mode := self.family.hot_water_mode) is not None and mode in self.model:
            await self._read(mode)  # the hot-water block's description names it
        flow_sensor = await self._flow_sensor()
        self.layout = self.family.layout(self.model, systems, pools, flow_sensor)
        log.info(
            "pump %s, firmware %s, climate systems %s, pools %s, flow sensor %s",
            name,
            self.firmware,
            systems,
            pools or "none",
            {True: "yes", False: "none", None: "not known"}[flow_sensor],
        )

    async def _flow_sensor(self) -> bool | None:
        """Whether a flow sensor is fitted, as the pump reads it: built in on some models,
        an accessory on others. None where it didn't answer, or the model hasn't the
        register."""
        flow = self.family.flow
        if flow is None or self.model is None or flow in self._refused or flow not in self.model:
            return None
        words_ = await self._tried(flow, IDENTIFY_TRIES)
        if words_ is None:
            return None
        found = decode(self.model.register(flow), *words_, high_word_first=True)
        return found.status is not Status.NOT_CONNECTED

    async def _identify_modbus(self) -> None:
        """The user's model; a 32-bit value's words come back put in order by the transport.
        The pump answers its Modbus TCP, so it's there; what it says of itself is stored."""
        self.model = self.maps.model(self.gateway.model or "")
        self.high_word_first = True
        identify = getattr(self._transport, "identify", None)
        if identify is not None:
            self.identification = await identify()
        self.layout = self.family.layout(self.model, [1])
        log.info(
            "pump %s (set by the user), identification %s", self.model.name, self.identification
        )

    # --- reading ---------------------------------------------------------------------------

    def _observed(self, observed: Observed) -> None:
        telegram = observed.telegram
        if telegram is None:
            return
        if telegram.command == PRODUCT_INFO and not self._product.done():
            self._product.set_result(telegram.payload[3:].decode("ascii", errors="replace"))
            self._named()
        elif telegram.command == LOG_SET:
            payload = telegram.payload
            taken = observed.t if self._pushes_dated() else None
            for i in range(0, len(payload) - 3, 4):
                register = int.from_bytes(payload[i : i + 2], "little")
                if register == 0xFFFF:
                    continue  # an empty slot
                self.pushed.add(register)
                word = int.from_bytes(payload[i + 2 : i + 4], "little")
                self._store(register, (word, 0), taken)
        elif telegram.is_token and telegram.command == nibe.WRITE_TOKEN:
            self._observed_write(observed)

    def _observed_write(self, observed: Observed) -> None:
        """A write the pump took: another client's is reported, where the route shows it."""
        reply = observed.reply
        if len(reply) != 10 or reply[1] != nibe.WRITE_TOKEN:
            return
        if stage_after_reply(observed.trailer) is Stage.PUMP_NAK:
            return  # not taken
        if observed.origin is None:
            if self._mine[reply]:
                return
        elif observed.origin not in (Origin.PLAIN_CLIENT, Origin.OTHER_CLIENT):
            return
        register = int.from_bytes(reply[3:5], "little")
        raw = int.from_bytes(reply[5:9], "little")
        value: float | int | None = raw
        if self.model is not None and register in self.model:
            definition = self.model.register(register)
            if definition.size is not None and definition.size.bits <= 16:
                value = decode(definition, raw & 0xFFFF, high_word_first=True).value
        log.info("another client wrote %d = %s", register, value)
        if self._send_event is not None:
            event = ForeignWrite(
                t=_now(), unit=profile.UNIT, datapoint=f"x.nibe.{register}", value=value
            )
            self._spawn(self._send_event(event))
        for path, stored in list(self.blocks.items()):
            if int(stored["register"]) == register:
                self._spawn(self._block_overwritten(path, register, raw))

    async def _block_overwritten(self, path: str, register: int, raw: int) -> None:
        """Another client wrote a register a block of this plugin's lowers. A value of its own
        is someone else's: the block is over, as the core releases the controlled setting on
        the same write, and its fail-safe timeout entries are disarmed, so a timeout of this
        plugin's never writes over that value. The block's own value, or the one its release
        restores (a fail-safe timeout's restore, which its report says), changes nothing
        here. Nor does any over a route that only reads (plain NibeGW): what it shows may be a
        write from before the block, or this plugin's own, come in late, as the core takes
        it too."""
        if self._reads_only():
            return
        spec = self._specs().get(path)
        stored = self.blocks.get(path)
        if spec is None or stored is None or int(stored["register"]) != register:
            return
        activated = profile.block_start(self._timeout()) if spec.starts is not None else spec.active
        own = [self._encoded(register, v) for v in (activated, stored["value"]) if v is not None]
        if any(w is not None and self._same_word(register, w, raw) for w in own):
            return
        self._drop_block(path)
        await self._save()
        await self._disarm(path)
        log.info(
            "%s: another client wrote %d, so the block is over and its entries disarmed",
            path,
            register,
        )

    async def _read(self, register: int, after: float | None = None) -> tuple[int, int] | None:
        if self._transport is None:
            return None
        async with self._read_lock:
            try:
                reading = await self._transport.read(
                    register, after=after, timeout=self._read_timeout
                )
            except ReadFailed as e:
                log.debug("read %d failed: %s", register, e.why)
                if isinstance(e, RegisterRefused):
                    self._refused.add(register)
                return None
        first, second = words(reading.data)
        self._store(register, (first, second), reading.t_taken)
        following = register + 1
        if (
            self.family.answers_carry_next
            and self.model is not None
            and following in self.model
            and following not in self.pushed
        ):
            size = self.model.register(following).size
            if size is not None and size.bits <= 16:
                # The answer carries the next one too.
                self._store(following, (second, 0), reading.t_taken)
        return first, second

    async def _tried(self, register: int, tries: int) -> tuple[int, int] | None:
        """A read asked again where the pump didn't answer, up to `tries` times in all."""
        for _ in range(tries):
            words_ = await self._read(register)
            if words_ is not None or register in self._refused:
                return words_
        return None

    async def _read_word(self, register: int, tries: int = 1) -> int | None:
        words_ = await self._tried(register, tries)
        return None if words_ is None else words_[0]

    async def _read_value(self, register: int, tries: int = 1) -> float | int | None:
        words_ = await self._tried(register, tries)
        if words_ is None or self.model is None or register not in self.model:
            return None
        decoded = decode(self.model.register(register), *words_, high_word_first=True)
        return decoded.value

    def _store(self, register: int, words_: tuple[int, int], taken: float | None) -> None:
        now = clock.monotonic()
        self._watch_meters(register, words_, now)
        if register == self.family.prio:
            prio = words_[0] & 0xFF
            previous = self._samples.get(register)
            before = None if previous is None else previous.words[0] & 0xFF
            if prio != self.family.prio_hot_water:
                self._charge_started = None
            elif before != self.family.prio_hot_water:
                self._charge_started = now
            elsewhere = self.family.prio_elsewhere
            if prio in elsewhere:
                self._returned = None
            elif before in elsewhere:
                self._returned = now
        sample = Sample(words_, now, _now(), taken)
        self._samples[register] = sample
        self._decoded = None
        if any(stored.get("released") for stored in self.blocks.values()):
            self._settle(register, sample)
        if self.armed:
            self._learn_word(register, words_[0])
        if register in (self.family.brine_in, self.family.brine_out, self.family.brine_pump_speed):
            self._integrate(now)
        if register == self.family.hot_water_mode:
            self._mode_observed(words_[0] & 0xFF)
        tick, self._tick = self._tick, asyncio.Event()
        tick.set()

    def _placed_mode(self) -> int | None:
        """The mode whose start a block of this plugin's lowers, released or not, until a
        reading says it is over; None with none."""
        path = f"{profile.UNIT}/{profile.HOT_WATER_BLOCK}"
        stored, spec = self.blocks.get(path), self._specs().get(path)
        if stored is None or spec is None or spec.starts is None:
            return None
        register = int(stored["register"])
        return next((m for m, r in spec.starts.items() if r == register), None)

    def _mode_observed(self, mode: int) -> None:
        """The hot-water block lowers the current mode's start: when the mode changes, or a
        block from before a restart lowers another mode's, the block is described anew, so
        the core can move it. One released before the restart waits for a reading of its
        start, which says whether it is still there to move."""
        block_path = f"{profile.UNIT}/{profile.HOT_WATER_BLOCK}"
        if not self._block_described or block_path in self._unsettled:
            return
        if mode == self._described_mode and self._placed_on is None:
            return
        self._described_mode, self._placed_on = mode, None
        block = self._specs().get(block_path)
        if block is not None and self._send_event is not None:
            log.info("hot-water mode now %s: the block is described anew", mode)
            self._spawn(self._send_event(Described(complete=False, settings=(block.setting,))))

    def _watch_meters(self, register: int, words_: tuple[int, int], now: float) -> None:
        """Count the production each heat meter should have counted since it last moved:
        the time the compressor ran while the demand was the meter's purpose."""
        if self._last_store is not None:
            elapsed = min(now - self._last_store, 60.0)  # a gap in reading isn't production
            prio = self._samples.get(self.family.prio)
            compressor = self._samples.get(self.family.compressor)
            running = (
                compressor is not None
                and compressor.words[0] & 0xFF == self.family.compressor_running
            )
            demand = self.family.demand.get(prio.words[0] & 0xFF) if prio is not None else None
            if running and demand is not None:
                for meter, purpose in self.family.meters.items():
                    if purpose == demand and meter in self._samples:
                        self._meter_idle[meter] = self._meter_idle.get(meter, 0.0) + elapsed
        self._last_store = now
        if register in self.family.meters:
            previous = self._samples.get(register)
            if previous is None:
                # The count stored before a restart holds if the meter still reads the same.
                stored = self._restored.pop(register, None)
                if stored is not None and stored[0] == words_:
                    self._meter_idle[register] = stored[1]
            elif previous.words != words_:
                self._meter_idle[register] = 0.0
        if self._state is not None and now - self._saved_at >= METER_SAVE_S:
            self._save_meters(now)

    async def _restore(self) -> None:
        if self._state is None:
            self._client_id = os.urandom(16)  # nothing stored: this run is a client of its own
            return
        data = await self._state.load()
        stored_id = data.get("failsafe_client")
        try:
            self._client_id = bytes.fromhex(stored_id) if isinstance(stored_id, str) else b""
        except ValueError:
            self._client_id = b""
        if len(self._client_id) != 16:
            if stored_id is not None:
                log.error("the gateway client id kept can't be read, so a new one is made")
            # Made once and stored before the gateway hears it: a restart is the same client,
            # whose entries the gateway still holds.
            self._client_id = os.urandom(16)
            await self._state.save({**data, "failsafe_client": self._client_id.hex()})
        try:
            self._restored = {
                int(register): ((int(m["words"][0]), int(m["words"][1])), float(m["idle"]))
                for register, m in data.get("meters", {}).items()
            }
            self._extracted_kwh = float(data.get("brine_kwh", 0.0))
        except (LookupError, TypeError, ValueError, AttributeError) as e:
            log.warning("what was stored couldn't be read, so the counts start over: %s", e)
        blocks = data.get("blocks", {})
        for path, block in blocks.items() if isinstance(blocks, dict) else ():
            if (
                isinstance(block, dict)
                and isinstance(block.get("register"), int)
                and isinstance(block.get("value"), int | float)
            ):
                self.blocks[str(path)] = dict(block)
                if block.get("released"):
                    self._unsettled.add(str(path))
            else:
                log.error("the block stored for %s can't be read: %r", path, block)
        armed = data.get("failsafe", {})
        fields = ("entry", "register", "expected", "back")
        for path, stored in armed.items() if isinstance(armed, dict) else ():
            entries = (
                [stored] if isinstance(stored, dict) else stored
            )  # an earlier version stored one
            if (
                isinstance(entries, list)
                and entries
                and all(
                    isinstance(e, dict) and all(isinstance(e.get(f), int) for f in fields)
                    for e in entries
                )
            ):
                self.armed[str(path)] = [{f: int(e[f]) for f in fields} for e in entries]
            else:
                log.error("the fail-safe timeout stored for %s can't be read: %r", path, stored)
        reported = data.get("failsafe_reported", {})
        for entry, stored in reported.items() if isinstance(reported, dict) else ():
            if (
                str(entry).isdigit()
                and isinstance(stored, dict)
                and isinstance(stored.get("path"), str)
                and isinstance(stored.get("t"), str)
                and stored.get("outcome") in OUTCOMES.values()
            ):
                stored = dict(stored)
                others = stored.pop("others", ())  # an earlier version stored them with the report
                self.disarming.update(o for o in others if isinstance(o, int))
                self.reported[int(entry)] = stored
            else:
                log.error(
                    "the fail-safe timeout report stored for entry %s can't be read: %r",
                    entry,
                    stored,
                )
        disarming = data.get("failsafe_disarming", [])
        if isinstance(disarming, list) and all(isinstance(e, int) for e in disarming):
            self.disarming.update(disarming)
        else:
            log.error("the fail-safe entries stored to disarm can't be read: %r", disarming)
        may_hold = data.get("failsafe_may_hold", {})
        for entry, values in may_hold.items() if isinstance(may_hold, dict) else ():
            if (
                str(entry).isdigit()
                and isinstance(values, list)
                and values
                and all(isinstance(v, int) for v in values)
            ):
                self.may_hold[int(entry)] = list(values)
                continue
            log.error(
                "what the fail-safe timeout may leave for entry %s can't be read: %r",
                entry,
                values,
            )

    def _save_meters(self, now: float) -> None:
        """Store the heat meters' counts and the heat taken from the ground for a restart,
        at most once a minute."""
        if self._state is None or (self._saving is not None and not self._saving.done()):
            return
        self._saved_at = now
        self._saving = asyncio.get_running_loop().create_task(self._save())

    async def _save(self) -> None:
        """Store what outlives a restart. What is saved is put together under the lock, so
        a later save never carries older blocks than an earlier one."""
        if self._state is None:
            return
        async with self._save_lock:
            meters = {
                str(register): {
                    "words": list(self._samples[register].words),
                    "idle": round(idle, 1),
                }
                for register, idle in self._meter_idle.items()
                if register in self._samples
            }
            data: dict[str, Any] = {
                "failsafe_client": self._client_id.hex(),
                "meters": meters,
                "brine_kwh": round(self._extracted_kwh, 3),
                "blocks": {path: dict(hold) for path, hold in self.blocks.items()},
                "failsafe": {
                    path: [dict(k) for k in stored] for path, stored in self.armed.items()
                },
                "failsafe_reported": {
                    str(entry): dict(stored) for entry, stored in self.reported.items()
                },
                "failsafe_disarming": sorted(self.disarming),
                "failsafe_may_hold": {
                    str(entry): list(values) for entry, values in self.may_hold.items()
                },
            }
            if data == self._last_saved:
                return  # nothing new: no write, which on a Pi's SD card counts
            await self._state.save(data)
            self._last_saved = data

    def _brine_warning(self) -> DeviceEvent | None:
        """A warning when brine out comes within `BRINE_WARNING_K` of the pump's built-in low
        brine-out alarm limit while the compressor runs, before the pump's alarm; it ends
        a little above that, so it doesn't flicker. None when nothing changed."""
        if self.layout is None:
            return None
        values = self._snapshot().values
        brine_out = values.get(self.family.brine_out)
        limit = values.get(self.family.brine_out_limit)
        compressor = values.get(self.family.compressor)
        if brine_out is None or limit is None:
            return None
        running = compressor is not None and int(compressor) == self.family.compressor_running
        if not self._brine_warned and running and brine_out <= limit + profile.BRINE_WARNING_K:
            self._brine_warned = True
        elif self._brine_warned and brine_out > limit + profile.BRINE_WARNING_CLEAR_K:
            self._brine_warned = False
        else:
            return None
        return DeviceEvent(
            t=_now(),
            unit=profile.UNIT,
            code="brine.out.low",
            text=(
                f"Brine out is {brine_out:.1f} °C, within {profile.BRINE_WARNING_K:g} °C of the"
                f" pump's own low brine-out alarm limit ({limit:.1f} °C)"
            ),
            active=self._brine_warned,
        )

    def _integrate(self, now: float) -> None:
        """Add up the estimated heat taken from the ground, between readings."""
        last, self._integrated_at = self._integrated_at, now
        if self.gateway.brine_flow is None or last is None or self.layout is None:
            return
        brine = self._brine()
        if isinstance(brine, str) or brine[2] == 0:
            return
        hours = min(now - last, 60.0) / 3600  # a gap in reading isn't counted
        self._extracted_kwh += max(0.0, self._extraction_kw(*brine)) * hours

    def _pump(self) -> tuple[ModelMap, profile.Layout]:
        if self.model is None or self.layout is None:
            raise NotIdentified("the pump isn't identified yet")
        return self.model, self.layout

    async def _poll(self, send: Send) -> None:
        model, layout = self._pump()
        watched = {r for r in self.family.watched if r in model}
        wanted = sorted({p.register for p in layout.points.values()} | watched)
        while True:
            started = clock.monotonic()
            self._lapsed(started)
            # Where what the pump pushes isn't dated, a register only a dated reading settles
            # is read even where it is pushed.
            dated = set() if self._pushes_dated() else self._to_date()
            polled = [
                r
                for r in sorted(set(wanted) | dated)
                if (r not in self.pushed or r in dated) and r not in self.absent
            ]
            if not polled:
                await asyncio.sleep(1.0)
            for register in polled:
                if register not in self.pushed or register in dated:
                    await self._read(register)
                    await self._drop_if_absent(register, send)
            await asyncio.sleep(max(0.0, self._poll_round - (clock.monotonic() - started)))

    def _pushes_dated(self) -> bool:
        """Whether a pushed value says when the pump sent it: only where the gateway gives
        its own time. When one came in doesn't, as a telegram can come in late."""
        promises = self._transport.promises if self._transport else None
        return bool(promises and promises.gateway_timestamps)

    def _to_date(self) -> set[int]:
        """The registers released blocks lowered: only a reading the pump took since says
        whether such a block is over."""
        return {int(s["register"]) for s in self.blocks.values() if s.get("released")}

    def _lapsed(self, now: float) -> None:
        """Registers the pump stopped pushing are polled again."""
        for register in sorted(self.pushed):
            sample = self._samples.get(register)
            if sample is None or now - sample.t > PUSH_LAPSE_S:
                self.pushed.discard(register)
                log.info("register %d isn't pushed any more: polled again", register)

    async def _drop_if_absent(self, register: int, send: Send) -> None:
        """A point whose register the pump refuses (an S-series pump without the accessory),
        that gives no value (a 32-bit heat meter this pump doesn't keep), or a heat meter
        that hasn't counted through its production (no flow meter behind it) is removed
        from the description and not read again, with what is worked out from it. The pump
        is described before this is known, so start-up never waits on these reads; a point
        that later starts giving values is found at the next start."""
        model, layout = self._pump()
        idle = self._meter_idle.get(register, 0.0)
        if register in self._refused:
            why = "the pump hasn't got it"
        elif register in self.family.meters and idle >= profile.METER_IDLE_S:
            span = durations.text(idle // 60 * 60)
            purpose = self.family.meters[register]
            why = f"hasn't changed in {span} of {purpose} production: no heat meter counts it"
        else:
            definition = model.register(register)
            sample = self._samples.get(register)
            if sample is None or definition.size is None or definition.size.bits != 32:
                return
            if self.high_word_first is None:
                return
            decoded = decode(definition, *sample.words, high_word_first=self.high_word_first)
            if decoded.status is not Status.NO_VALUE:
                return
            why = "gives no value"
        gone = [path for path, d in layout.points.items() if d.register == register]
        for path in gone:
            del layout.points[path]
            log.info("%s (register %d) %s: left out", path, register, why)
        for path in [path for path, d in layout.derived.items() if register in d.inputs]:
            del layout.derived[path]
            gone.append(path)
        self.absent.add(register)
        if gone:
            removed = tuple(f"{profile.UNIT}/{path}" for path in gone)
            await send(Described(complete=False, removed=removed))

    async def _read_points(self, request: Read) -> list[Envelope]:
        if request.after is not None:
            after = clock.monotonic() - (_now() - request.after).total_seconds()
            for path in request.points:
                derived = self._derived(path) if self._definition(path) is None else None
                # Only what decides the point is read anew, the mode first, as the register
                # it decides is the current mode's once the mode is read: each read waits its
                # turn behind the polls, and a check that read the rest too outran its window.
                asked: set[int] = set()
                while (deciding := self._deciding(path)) is not None:
                    pending = [r for r in deciding if r not in asked]
                    if not pending:
                        break
                    register = pending[0]
                    asked.add(register)
                    sample = self._samples.get(register)
                    taken = None if sample is None else sample.taken
                    if derived is not None and taken is not None and taken > after:
                        continue  # read since: what is worked out from it is as fresh
                    if register in self.pushed and self._pushes_dated():
                        await self._wait_for(register, after)
                    else:
                        await self._read(register, after=after)
        found = [self.envelope(path) for path in request.points]
        if request.after is None:
            return found
        # A read that failed leaves the older sample: that is no answer to this read. Nor is
        # a reply that came in since to a request the pump took before.
        return [
            _missing(e.point, _now(), "no value read since it was asked")
            if (e.t_observed is not None and e.t_observed < request.after)
            or not self._taken_since(e.point, after)
            else e
            for e in found
        ]

    def _deciding(self, path: str) -> tuple[int, ...] | None:
        """The registers whose readings make a point, as they stand now: for one that follows
        the hot-water mode, the mode and the current mode's register; for whether the block
        is in place, what it is read from. None for a point that isn't this plugin's."""
        definition = self._definition(path)
        derived = self._derived(path) if definition is None else None
        if definition is not None:
            return (definition.register,)
        if derived is not None and derived.held:
            return self._held_registers(derived)
        if derived is not None and derived.by_mode is not None:
            mode = self._snapshot().values.get(derived.inputs[0])
            current = None if mode is None else derived.by_mode.get(int(mode))
            return (derived.inputs[0],) + (() if current is None else (current,))
        if derived is not None:
            return derived.inputs
        return None

    def _taken_since(self, path: str, after: float) -> bool:
        """Whether the pump took every reading a point is made from after `after` (monotonic
        seconds). A reading whose route didn't show when the pump took it isn't since
        anything: when it came in says nothing, as a reply can come late, to a request
        taken before."""
        registers = self._deciding(path)
        if registers is None:
            return True  # not one of this plugin's: its envelope says
        for register in registers:
            sample = self._samples.get(register)
            taken = None if sample is None else sample.taken
            if taken is None or taken <= after:
                return False
        return True

    async def _wait_for(self, register: int, after: float) -> None:
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(self._read_timeout):
                while (s := self._samples.get(register)) is None or s.t <= after:
                    await self._tick.wait()

    async def _subscription(self, request: Subscribe, send: Send) -> None:
        sent: dict[str, tuple[object, ...]] = {}
        made: dict[str, tuple[object, ...]] = {}
        """Per point: what its last envelope was made from, where only its own sample and
        its age decide it; such a point isn't made again until either changes."""
        while True:
            # Taken before the values are made: one stored while they are made or sent sets
            # it, so the next round comes at once, not at the store after.
            tick = self._tick
            values = []
            for path in request.points:
                basis = self._basis(path) if request.on_change else None
                if basis is not None:
                    if made.get(path) == basis:
                        continue
                    made[path] = basis
                envelope = self.envelope(path)
                state = (envelope.value, envelope.quality, envelope.why)
                if not request.on_change or sent.get(path) != state:
                    values.append(envelope)
                    sent[path] = state
            if values:
                await send(Update(id=request.id, values=tuple(values)))
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(tick.wait(), STALE_CHECK_S)
            if request.min_interval_s:
                await asyncio.sleep(request.min_interval_s)

    def _basis(self, path: str) -> tuple[object, ...] | None:
        """What a point's envelope depends on, where that is only its own sample and
        whether it is stale; None where rules or other registers come into it."""
        definition = self._definition(path)
        if definition is None or definition.rules or self._derived(path) is not None:
            return None
        sample = self._samples.get(definition.register)
        if sample is None:
            return None
        freshness = PUSHED_FRESHNESS_S if definition.register in self.pushed else POLLED_FRESHNESS_S
        return sample, clock.monotonic() - sample.t > freshness, self.high_word_first

    # --- values ----------------------------------------------------------------------------

    def _definition(self, path: str) -> profile.PointDef | None:
        """A described point, or any register of the model directly under the unit."""
        prefix = f"{profile.UNIT}/"
        if self.layout is None or not path.startswith(prefix):
            return None
        below = path[len(prefix) :]
        found = self.layout.points.get(below)
        if found is not None:
            return found
        match = REGISTER.match(below)
        if match is None or self.model is None or int(match[1]) not in self.model:
            return None
        return profile.PointDef(below, int(match[1]))

    def _derived(self, path: str) -> profile.Derived | None:
        """A point worked out from the pump's values: the brine's delta-T always; the
        heat taken from the ground only with a brine flow entered."""
        prefix = f"{profile.UNIT}/"
        if self.layout is None or not path.startswith(prefix):
            return None
        found = self.layout.derived.get(path[len(prefix) :])
        if found is None or (found.source == "estimated" and self.gateway.brine_flow is None):
            return None
        return found

    def _brine(self) -> tuple[float, float, float] | str:
        """Brine in, brine out and the brine pump's speed, or why there are none."""
        values = self._snapshot().values
        found = [values.get(r) for r in (self.family.brine_in, self.family.brine_out)]
        speed = values.get(self.family.brine_pump_speed)
        if any(r not in self._samples for r in self.family.brine_derived[0].inputs):
            return "not read yet"
        if found[0] is None or found[1] is None or speed is None:
            return "a brine sensor gives no value"
        return float(found[0]), float(found[1]), float(speed)

    def _extraction_kw(self, brine_in: float, brine_out: float, speed: float) -> float:
        """The heat taken from the ground now: the entered flow scaled by the brine pump's
        speed, times what a liter of the brine carries per kelvin, times the delta-T."""
        flow = self.gateway.brine_flow or 0.0
        liters_per_s = flow * speed / self.gateway.brine_flow_at / 60
        return liters_per_s * profile.BRINE_HEAT[self.gateway.brine_mix] * (brine_in - brine_out)

    def _held_registers(self, d: profile.Derived) -> tuple[int, ...]:
        """What whether the hot-water block is in place is read from: the start a block of
        this plugin's lowered, whichever mode the pump is in now, since that is what its
        release restores; with none, the start the last one in this run lowered, whose
        reading said it is over; with neither, the mode, so a reading since says so too."""
        path = f"{profile.UNIT}/{profile.HOT_WATER_BLOCK}"
        stored = self.blocks.get(path)
        if stored is not None:
            return (int(stored["register"]),)
        ended = self._ended.get(path)
        return (d.inputs[0],) if ended is None else (ended,)

    def _held_envelope(self, path: str, d: profile.Derived) -> Envelope:
        """Whether the hot-water block is in place: the start a block of this plugin's lowered
        still reads as the block left it, behind either route, in whichever mode. After a
        mode change the block stays in place on the start it lowered until its release is
        read there; that it no longer blocks the mode now is its description's to say (the
        core moves it), not this point's."""
        now = _now()
        values = self._snapshot().values
        block = f"{profile.UNIT}/{profile.HOT_WATER_BLOCK}"
        stored = self.blocks.get(block)
        [register] = self._held_registers(d)
        value = values.get(register)
        if register not in self._samples or value is None:
            what = "the hot-water mode" if register == d.inputs[0] else "the start temperature"
            return _missing(path, now, f"{what} isn't read yet")
        held = stored is not None and self._in_place(block, stored, value)
        read = [register]
        oldest = min((self._samples[r] for r in read), key=lambda s: s.t)
        quality: Quality = "good"
        why = None
        if clock.monotonic() - oldest.t > POLLED_FRESHNESS_S:
            ago = durations.text(int(clock.monotonic() - oldest.t))
            quality, why = "stale", f"last read {ago} ago"
        return Envelope(
            point=path,
            value=held,
            unit=None,
            t_observed=_taken(self._samples[r] for r in read),
            t_received=oldest.wall,
            quality=quality,
            source=d.source,
            resolution=d.resolution,
            why=why,
        )

    def _register_envelope(self, path: str, d: profile.Derived) -> Envelope:
        """A setting under its standard name: for one that follows the hot-water mode, the
        current mode's; while a block of this plugin's lowers it, what its release
        restores."""
        now = _now()
        values = self._snapshot().values
        register = d.inputs[0]
        if d.by_mode is not None:
            mode = values.get(register)
            if register not in self._samples or mode is None:
                return _missing(path, now, "the hot-water mode isn't read yet")
            found = d.by_mode.get(int(mode))
            if found is None:
                title = profile.MODE_TITLES.get(int(mode), f"mode {mode:g}")
                return _missing(path, now, f"{title} has no setting of its own")
            register = found
        value = values.get(register)
        if register not in self._samples or value is None:
            return _missing(path, now, "not read yet")
        for hold in self.blocks.values():
            if hold.get("register") == register:
                value = hold["value"]
        made_of = [self._samples[r] for r in {d.inputs[0], register}]
        oldest = min(made_of, key=lambda s: s.t)
        t, received = oldest.t, oldest.wall
        quality: Quality = "good"
        why = None
        if clock.monotonic() - t > POLLED_FRESHNESS_S:
            quality, why = "stale", f"last read {durations.text(int(clock.monotonic() - t))} ago"
        return Envelope(
            point=path,
            value=bool(value) if d.switch else round(float(value), 1),
            unit=None if d.switch else d.unit,
            t_observed=_taken(made_of),
            t_received=received,
            quality=quality,
            source=d.source,
            resolution=d.resolution,
            why=why,
        )

    def _derived_envelope(self, path: str, d: profile.Derived) -> Envelope:
        if d.held:
            return self._held_envelope(path, d)
        if d.register:
            return self._register_envelope(path, d)
        now = _now()
        brine = self._brine()
        if isinstance(brine, str):
            return _missing(path, now, brine)
        brine_in, brine_out, speed = brine
        made_of = [self._samples[r] for r in d.inputs]
        received = max(made_of, key=lambda s: s.t).wall
        quality: Quality = "good"
        why: str | None = None
        value: float
        if d.source == "estimated":
            why = (
                f"estimated from {self.gateway.brine_flow:g} L/min at "
                f"{self.gateway.brine_flow_at} % and the brine's delta-T"
            )
        if d.path.endswith("heat.extracted"):
            value = round(self._extracted_kwh, 1)
        elif d.path.endswith("power"):
            # A brine pump standing still takes no heat from the ground.
            value = 0.0 if speed == 0 else round(self._extraction_kw(brine_in, brine_out, speed), 2)
        else:
            value = round(brine_in - brine_out, 1)
            if speed == 0:
                # No flow: the two sensors measure standing brine, as their own values say.
                quality, why = "no_flow", profile.BRINE_STOPPED
            elif (verdict := self.family.compressor_changing(self._snapshot())) is not None:
                quality, why = verdict
        return Envelope(
            point=path,
            value=value,
            unit=d.unit,
            t_observed=_taken(made_of),
            t_received=received,
            quality=quality,
            source=d.source,
            resolution=d.resolution,
            why=why,
        )

    def envelope(self, path: str) -> Envelope:
        derived = self._derived(path)
        if derived is not None:
            return self._derived_envelope(path, derived)
        if path == f"{profile.UNIT}/{IDENTIFICATION}" and self.family.name == "s-series":
            return self._identification_envelope(path)
        definition = self._definition(path)
        now = _now()
        if definition is None or self.model is None:
            return _missing(path, now, "no such point")
        register = self.model.register(definition.register)
        sample = self._samples.get(definition.register)
        unit = self._unit(definition)
        if sample is None:
            return _missing(path, now, "not read yet")
        if register.size is None:
            return _missing(path, now, "the register's size isn't known")
        if register.size.bits == 32 and self.high_word_first is None:
            return _missing(path, now, "the word order (48852) couldn't be read")
        decoded = decode(register, *sample.words, high_word_first=bool(self.high_word_first))
        quality: Quality = "good"
        why: str | None = None
        value: bool | int | float | str | None = decoded.value
        if decoded.status is Status.NOT_CONNECTED:
            quality, why, value = "not_connected", "the pump reports no sensor", None
        elif decoded.status is Status.NO_VALUE:
            quality, why, value = "unknown", "the pump gives no value", None
        elif decoded.status is Status.OUT_OF_RANGE:
            quality, why = "out_of_range", f"outside {register.min}..{register.max}"
        elif is_switch(register) and definition.enum is None:
            value = bool(decoded.raw)
        elif (enum := definition.enum or value_texts(register)) is not None:
            name = enum.get(int(decoded.raw or 0))
            if name is None:
                quality, value = "unknown", None
                why = definition.unknown_why or f"unknown value {decoded.raw}"
            else:
                value = name
        if quality == "good" and definition.rules:
            snapshot = self._snapshot()
            for rule in definition.rules:
                verdict = rule(snapshot)
                if verdict is not None:
                    quality, why = verdict
                    break
        freshness = PUSHED_FRESHNESS_S if definition.register in self.pushed else POLLED_FRESHNESS_S
        if quality == "good" and clock.monotonic() - sample.t > freshness:
            age = durations.text(int(clock.monotonic() - sample.t))
            quality, why = "stale", f"last read {age} ago"
        return Envelope(
            point=path,
            value=value,
            unit=unit if value is not None else None,
            raw=decoded.raw,
            t_observed=_taken((sample,)),
            t_received=sample.wall,
            quality=quality,
            source=definition.source,
            resolution=1 / register.factor if definition.enum is None else None,
            why=why,
        )

    def _identification_envelope(self, path: str) -> Envelope:
        now = _now()
        if not self._identified.done():
            return _missing(path, now, "not read yet")
        if self.identification is None:
            return _missing(path, now, "the pump doesn't answer Modbus device identification")
        text = ", ".join(f"{k}: {v}" for k, v in self.identification.items())
        return Envelope(
            point=path,
            value=text,
            unit=None,
            t_observed=None,
            t_received=now,
            quality="good",
            source="measured",
            why="what the pump says of itself; the model used is the one set",
        )

    def _snapshot(self) -> profile.Snapshot:
        """What was last read, decoded; decoded again only after a register was stored."""
        if self._decoded is None:
            model, _ = self._pump()
            values: dict[int, float | int | None] = {}
            for register, sample in self._samples.items():
                if register in model:
                    definition = model.register(register)
                    if definition.size is not None and definition.size.bits <= 16:
                        decoded = decode(definition, *sample.words, high_word_first=True)
                        values[register] = decoded.value
            self._decoded = values
        return profile.Snapshot(
            self._decoded,
            self._charge_started,
            clock.monotonic(),
            dict(self._meter_idle),
            self._returned,
        )

    def _unit(self, definition: profile.PointDef) -> str | None:
        if definition.enum is not None or self.model is None:
            return None
        name = definition.path.rsplit("/", 1)[-1]
        node = definition.path.rsplit("/", 1)[0] if "/" in definition.path else ""
        kind = self.layout.nodes.get(node, "unit") if self.layout else "unit"
        standard = None if name.startswith("x.") else standard_point(kind, name)
        if standard is not None and standard.unit is not None:
            return standard.unit
        return profile.unit(self.model.register(definition.register).unit)

    @property
    def problem(self) -> str | None:
        """Why the pump couldn't be identified, once that is known."""
        f = self._identified
        if not f.done() or f.cancelled() or f.exception() is None:
            return None
        return str(f.exception())

    # --- changing settings -----------------------------------------------------------------

    def _specs(self) -> dict[str, profile.Spec]:
        model, layout = self._pump()
        specs = self.family.settings(
            model, layout.points, self._snapshot().values, self.firmware, timeout=self._timeout()
        )
        specs = [*specs, *self._retired(layout)]
        if self._reads_only():
            shadow = {"shadow_only": PLAIN_READS_ONLY}
            specs = [replace(s, setting=s.setting.model_copy(update=shadow)) for s in specs]
        return {spec.path: spec for spec in specs}

    def _reads_only(self) -> bool:
        """Whether the route only reads: one that can't say what became of a change (plain
        NibeGW), nor when a reply was read, as replies can come in late."""
        promises = self._transport.promises if self._transport else None
        return promises is not None and promises.fate is FateKind.BEST_EFFORT

    def _timeout(self) -> bool:
        """Whether the gateway's fail-safe timeout covers this pump's controlled settings:
        it sets how far the block lowers the start (`profile.block_start`)."""
        promises = self._transport.promises if self._transport else None
        return bool(promises and promises.failsafe)

    def _retired(self, layout: profile.Layout) -> list[profile.Spec]:
        """Controlled settings no longer offered, for releasing what an earlier version left
        activated."""
        if self.family.name != "bus":
            return []
        return profile.retired_pool_blocks(layout.points, self.blocks)

    async def _act(self, request: Act, send: Send) -> None:
        spec = self._specs().get(request.setting)
        try:
            if spec is None:
                raise Refused("no such controlled setting")
            if spec.setting.unavailable is not None:
                raise Refused(spec.setting.unavailable)
            if spec.setting.shadow_only is not None:
                raise Refused(spec.setting.shadow_only)
            await send(Fate(id=request.id, stage="queued", t=_now()))
            outcome = await self._carry_out(spec, request)
        except Refused as e:
            log.info("%s %s not sent: %s", request.setting, request.op, e)
            await send(Fate(id=request.id, stage="dropped", t=_now(), detail=str(e)))
            return
        await self._report(request.id, f"{request.setting} {request.op}", outcome, send)

    async def _write_register(self, request: Write, send: Send) -> None:
        """A person's change of one of the pump's built-in settings: any writable register
        but the word order, and none a block of this plugin's has activated. One whose
        release isn't confirmed yet is theirs once the pump may have their value: the block
        is over, so it is never released again over it."""
        try:
            register = self._writable(request.point)
            await send(Fate(id=request.id, stage="queued", t=_now()))
            model, _ = self._pump()
            try:
                raw = encode(model.register(register), request.value)
            except EncodeError as e:
                raise Refused(str(e)) from None
            self._in_time()
            outcome = await self._send_write(register, raw)
        except Refused as e:
            log.info("write %s not sent: %s", request.point, e)
            await send(Fate(id=request.id, stage="dropped", t=_now(), detail=str(e)))
            return
        if outcome.result in (WriteResult.ACCEPTED, WriteResult.UNKNOWN):
            for path, stored in list(self.blocks.items()):
                if stored.get("released") and int(stored["register"]) == register:
                    self._block_over(path)
                    log.info("%s: a person wrote %d, so the block is over", path, register)
        await self._report(request.id, f"write {request.point}", outcome, send)

    def _writable(self, point: str) -> int:
        definition = self._definition(point)
        if definition is None or not point.rpartition("/")[2].startswith("x.nibe."):
            raise Refused("not one of the pump's registers")
        register = definition.register
        if register == self.family.word_swap:
            raise Refused("the word order other clients decode by is never written")
        for path, stored in self.blocks.items():
            if int(stored["register"]) == register and not stored.get("released"):
                raise Refused(f"{path} has it now")
        return register

    async def _report(self, id: int, what: str, outcome: WriteOutcome, send: Send) -> None:
        log.info(
            "%s: %d = %d, %s (%s)",
            what,
            outcome.register,
            outcome.value,
            outcome.result.value,
            outcome.why,
        )
        t = _now()
        if outcome.t_result is not None:
            t -= timedelta(seconds=max(0.0, clock.monotonic() - outcome.t_result))
        await send(Fate(id=id, stage=FATES[outcome.result], t=t, detail=outcome.why))

    async def _carry_out(self, spec: profile.Spec, request: Act) -> WriteOutcome:
        kind, op = spec.setting.kind, request.op
        if kind == "setting" and op == "set":
            value = _register_value(spec, request.params.get("value"))
            return await self._set(
                spec, value, request.baseline, required=request.failsafe_required
            )
        if kind == "setting" and op == "baseline":
            return await self._rebase(spec, request.params.get("value"))
        if kind == "one_shot" and op == "start" and spec.start is not None:
            return await self._write(spec, spec.register, spec.start)
        if kind == "one_shot" and op == "cancel" and spec.cancel is not None:
            return await self._write(spec, spec.register, spec.cancel, undo=True)
        if kind == "block" and op == "activate" and spec.retired:
            raise Refused("no longer activated; offered only to release what was activated before")
        if kind == "block" and op == "activate":
            return await self._activate(spec)
        if kind == "block" and op == "release":
            return await self._release(spec)
        raise Refused(f"{spec.path} doesn't take {op}")

    async def _activate(self, spec: profile.Spec) -> WriteOutcome:
        """Activate a block, storing first what its release restores. The hot-water block
        lowers the current mode's start temperature."""
        extra: dict[str, Any] = {}
        if spec.starts is not None:
            assert self.family.hot_water_mode is not None  # noqa: S101 - the block needs it
            mode = int(await self._fresh(self.family.hot_water_mode))
            register: int | None = spec.starts.get(mode)
            if register is None:
                title = profile.MODE_TITLES.get(mode, f"mode {mode}")
                raise Refused(f"{title} has no start temperature of its own to lower")
            activated: float | None = profile.block_start(self._timeout())
            extra["mode"] = mode
        else:
            register, activated = spec.register, spec.active
        if register is None or activated is None:
            raise Refused(f"{spec.path} has nothing to activate")
        stored = self.blocks.get(spec.path)
        if stored is not None and stored["register"] != register:
            # Still activated on another mode's start (its release went astray, or isn't
            # confirmed yet): that one is restored first, and read again, or it would stay
            # lowered with nothing to undo it.
            old = int(stored["register"])
            if self._in_place(spec.path, stored, await self._fresh(old)):
                outcome = await self._release(spec)
                if outcome.result is not WriteResult.ACCEPTED:
                    return outcome
                now = await self._fresh(old)
                if self._in_place(spec.path, stored, now):
                    raise Refused(f"the pump accepted restoring {old}, but it still reads {now:g}")
            self._drop_block(spec.path)
            await self._disarm(spec.path)
            stored = None
        now = await self._fresh(register)
        still = (
            stored is not None
            and stored["register"] == register
            and self._in_place(spec.path, stored, now)
        )
        if stored is not None and still:
            restore_value = stored["value"]  # activated before, and still: what was found then
        elif spec.starts is not None and now <= activated:
            raise Refused(
                f"the start temperature already reads {now:g} °C, so what to restore isn't known"
            )
        else:
            restore_value = now
        self.blocks[spec.path] = {"register": register, "value": restore_value, **extra}
        self._released.pop(spec.path, None)  # activated again: no longer released
        self._unsettled.discard(spec.path)
        self.failsafe_restored.pop(spec.path, None)
        await self._save()  # before the write: a crash right after it still knows
        written, back = self._encoded(register, activated), self._encoded(register, restore_value)
        # A start lower than plain NibeGW's is safe only while the gateway can restore it:
        # written only armed, and only in the session it was armed in.
        required = spec.starts is not None and activated != profile.block_start(False)
        client = self._failsafe_client()
        session = client.session if client is not None else None
        armed = None
        try:
            if written is not None and back is not None and written != back:
                armed = await self._arm(spec.path, register, written, back)
            if armed is None and required:
                raise Refused(f"{spec.path}: no fail-safe timeout is armed to restore it")
            tied = session if armed is not None else None
            outcome = await self._write(spec, register, activated, session=tied)
        except Refused:
            if not still:
                self._drop_block(spec.path)
                await self._save()
            await self._settled(spec.path, armed, WriteResult.NOT_TAKEN)
            raise
        if outcome.result in (WriteResult.REFUSED, WriteResult.NOT_TAKEN) and not still:
            self._drop_block(spec.path)
            await self._save()
        await self._settled(spec.path, armed, outcome.result)
        return outcome

    async def _release(self, spec: profile.Spec) -> WriteOutcome:
        stored = self.blocks.get(spec.path)
        ended = self.failsafe_restored.pop(spec.path, None)
        if stored is None and ended is not None:
            return WriteOutcome(
                int(ended["register"]),
                int(ended["value"]),
                WriteResult.ACCEPTED,
                "restored by the gateway's fail-safe timeout: nothing written",
                clock.monotonic(),
                (),
            )
        if stored is None:
            raise Refused("no block activated by this plugin is active here")
        if spec.retired and _same(await self._fresh(int(stored["register"])), stored["value"]):
            # Someone restored it meanwhile: nothing left to write, nor to write over.
            self._drop_block(spec.path)
            await self._save()
            await self._disarm(spec.path)
            return WriteOutcome(
                int(stored["register"]),
                int(stored["value"]),
                WriteResult.ACCEPTED,
                "already as found: nothing written",
                clock.monotonic(),
                (),
            )
        outcome = await self._write(spec, int(stored["register"]), stored["value"], undo=True)
        if outcome.result in (WriteResult.ACCEPTED, WriteResult.UNKNOWN):
            # Accepted isn't applied, and an unknown fate may be either: the block stays this
            # plugin's, and its fail-safe timeout armed, until a reading the pump takes after
            # this says it is over (`_settle`).
            answered = outcome.t_result
            self.blocks[spec.path] = {**stored, "released": True}
            self._released[spec.path] = clock.monotonic() if answered is None else answered
            await self._save()
        return outcome

    def _in_place(self, path: str, stored: dict[str, Any], value: float | int) -> bool:
        """Whether a block's register reads as the block left it."""
        spec = self._specs().get(path)
        if spec is not None and spec.starts is None:
            return spec.active is not None and _same(value, spec.active)
        return _lowered(value, stored)

    def _settle(self, register: int, sample: Sample) -> None:
        """A reading of a register a released block lowered. Taken by the pump after the
        release's answer came, it says whether the block is over. Over, the block and its
        fail-safe timeout entries are forgotten at once, so none armed after this is taken
        with them; only the gateway's disarming waits. Still in place, it is kept: its `held`
        point says so, and the core releases it again. Of one released before a restart, the
        first such reading also says whether the hot-water block is still there to move.
        One that comes before the pump is identified can't be decoded yet: a later one settles
        it, as the pump pushes it again and it is read once the pump is identified. None
        settles it over a route that only reads (`_reads_only`): it may be a reply put to the
        wrong request, from before the release, so the block is kept until a route that can
        tell says it is over."""
        if self.model is None or self._reads_only():
            return
        for path, stored in list(self.blocks.items()):
            if not stored.get("released") or int(stored["register"]) != register:
                continue
            since = self._released.get(path)  # none in this run: every reading is since
            if sample.taken is None or (since is not None and sample.taken <= since):
                continue
            value = self._snapshot().values.get(register)
            if value is None:
                continue
            self._unsettled.discard(path)  # the next reading of the mode tells a move
            if not self._in_place(path, stored, value):
                self._block_over(path)
                log.info("%s: the pump reads %s, so the block's release took", path, value)

    def _block_over(self, path: str) -> None:
        """A block that is over: it and its fail-safe timeout entries go now, the gateway's
        disarming after."""
        self._drop_block(path)
        gone = self.armed.pop(path, None)
        self._spawn(self._forgotten(gone or []))

    def _drop_block(self, path: str) -> dict[str, Any] | None:
        """A block no longer this plugin's: whether it is in place is read from the register
        it lowered, and a move it waited for is no longer to be made."""
        stored = self.blocks.pop(path, None)
        self._released.pop(path, None)
        self._unsettled.discard(path)
        if stored is not None:
            self._ended[path] = int(stored["register"])
        if path == f"{profile.UNIT}/{profile.HOT_WATER_BLOCK}":
            self._placed_on = None
        return stored

    async def _forgotten(self, gone: list[dict[str, int]]) -> None:
        await self._save()
        if gone:
            async with self._failsafe_lock:
                await self._retire(self._failsafe_client(), [k["entry"] for k in gone])

    async def _set(
        self,
        spec: profile.Spec,
        value: float | int,
        baseline: object | None,
        *,
        required: bool = False,
    ) -> WriteOutcome:
        """A setting's change. With a fail-safe timeout in the route and the setting's
        original value given, armed before it is written, so a timeout right after the write
        is covered, and not written where it can't be armed; restored to its original value,
        disarmed. `required`: written only armed, also where the route has no fail-safe
        timeout (any more): a value the house can't live with if it is left behind."""
        written = self._encoded(spec.register, value)
        back = None
        if baseline is not None:
            with contextlib.suppress(Refused):
                back = self._encoded(spec.register, _register_value(spec, baseline))
        unprotected = Refused(f"{spec.path}: no fail-safe timeout is armed to restore it")
        if spec.register is None or written is None or back is None:
            if required:
                raise unprotected
            return await self._write(spec, spec.register, value)
        if written == back:
            outcome = await self._write(spec, spec.register, value, undo=True)
            if outcome.result is WriteResult.ACCEPTED:
                await self._disarm(spec.path)
            return outcome
        # Taken before arming: what is armed in this session is written in it alone, never
        # retried in another, which may not restore it.
        client = self._failsafe_client()
        session = client.session if client is not None else None
        armed = await self._arm(spec.path, spec.register, written, back)
        if armed is None and required:
            raise unprotected  # the route has no fail-safe timeout now: nothing is written
        try:
            tied = session if armed is not None else None
            outcome = await self._write(spec, spec.register, value, session=tied)
        except Refused:
            await self._settled(spec.path, armed, WriteResult.NOT_TAKEN)
            raise
        await self._settled(spec.path, armed, outcome.result)
        return outcome

    async def _rebase(self, spec: profile.Spec, baseline: object) -> WriteOutcome:
        """A setting's baseline chosen anew: what the fail-safe timeout restores from now on.
        Nothing is written; an entry for a value that is now the baseline is disarmed. Refused
        when the gateway doesn't confirm it all, and the entries then left as they were."""
        register = spec.register
        back = self._encoded(register, _register_value(spec, baseline))
        if register is None or back is None:
            raise Refused(f"{spec.path} can't be restored to {baseline!r}")
        client = self._failsafe_client()
        async with self._failsafe_lock:
            entries = self.armed.get(spec.path, [])
            adopted = [k for k in entries if self._same_word(register, k["expected"], back)]
            moved = [k for k in entries if k not in adopted and k["back"] != back]
            if client is None:
                for stored in moved:
                    stored["back"] = back  # armed so when a session grants it again
                self._drop(spec.path, adopted)
                await self._retire(None, [k["entry"] for k in adopted])
            else:
                await self._rebased_all(client, spec.path, moved, adopted, back)
        return WriteOutcome(
            register, back, WriteResult.ACCEPTED, "nothing written", clock.monotonic(), ()
        )

    def _encoded(self, register: int | None, value: float | int) -> int | None:
        """What a write of `value` sends, where it can be written; else None."""
        if register is None or self.model is None or register not in self.model:
            return None
        try:
            return encode(self.model.register(register), value)
        except EncodeError:
            return None

    # --- the gateway's fail-safe timeout (docs/gateway-protocol.md §15) --------------------

    def _failsafe_client(self) -> TgwClient | None:
        """The gateway protocol with a key, its fail-safe timeout granted: the route that has
        one."""
        transport = self._transport
        if (
            isinstance(transport, TgwClient)
            and transport.psk is not None
            and transport.failsafe is not None
        ):
            return transport
        return None

    def _hook_failsafe(self) -> None:
        """Over the protocol with a key, the gateway's fail-safe timeout is used in each
        session that grants it: also where it is granted only later (a gateway updated
        meanwhile, or without one when the plugin started)."""
        transport = self._transport
        if not isinstance(transport, TgwClient) or transport.psk is None:
            return
        self._granted = transport.failsafe is not None
        self._failsafe_stops = [
            transport.on_triggered(
                lambda report: self._spawn(self._take_triggered(report, _now()))
            ),
            transport.on_session(self._new_session),
        ]
        if self._granted:
            self._spawn(self._rearm())

    def _new_session(self) -> None:
        """The gateway may have restarted without its state: nothing is taken as armed there
        until it is armed again, and what it confirmed it may still restore until then.
        A fail-safe timeout granted now and not before, or the other way round, is described
        anew, so the core knows which settings it covers."""
        granted = self._failsafe_client() is not None
        if granted != self._granted:
            self._granted = granted
            log.info(
                "the gateway's fail-safe timeout is %s",
                "granted" if granted else "no longer granted",
            )
            self._describe_units()
        for entry, armed_as in self._confirmed.items():
            held = self.may_hold.get(entry, [])
            if armed_as[2] not in held:
                self.may_hold[entry] = [*held, armed_as[2]]
        self._confirmed.clear()
        self._spawn(self._save())
        self._spawn(self._rearm())

    async def _arm(
        self, path: str, register: int, written: int, back: int
    ) -> tuple[int, bool] | None:
        """Have the gateway write `back` to `register` should Thermaestro stop responding, if
        it still holds what is written now. Its own entry, alongside any armed for the
        controlled setting's earlier values: the pump holds one of those until the write is
        known to have replaced it (`_settled`). Stored before it is sent: a new session arms
        it again.

        The entry, and whether it is new; None without a fail-safe timeout in the route.
        Refused when the gateway doesn't confirm it: on a route that has one, nothing is
        changed without it, also where an entry for the value is stored but not confirmed
        armed in this session."""
        client = self._failsafe_client()
        if client is None:
            return None
        async with self._failsafe_lock:
            await self._flush_disarming(client)
            entries = self.armed.get(path, [])
            stored = next(
                (
                    k
                    for k in entries
                    if k["register"] == register
                    and self._same_word(register, k["expected"], written)
                ),
                None,
            )
            if stored is not None and stored["back"] == back:
                if self._confirmed.get(stored["entry"]) != _armed_as(stored):
                    why = await self._send_arm(client, path, stored)
                    if why is not None:
                        raise Refused(f"the gateway didn't arm its fail-safe timeout for it: {why}")
                return stored["entry"], False  # armed for this value already
            if stored is not None:
                return await self._rebased(client, path, stored, back), False
            entry = self._free_entry(client)
            if entry is None:
                raise Refused("the gateway has no fail-safe entry left for it")
            record = {
                "entry": entry,
                "register": register,
                "expected": written & 0xFFFF,
                "back": back,
            }
            self.may_hold.pop(entry, None)  # a number the gateway confirmed it released
            self.armed[path] = [*entries, record]
            await self._save()
            why = await self._send_arm(client, path, record)
            if why is not None:
                self._drop(path, [record])
                await self._retire(client, [entry])  # its answer may be what was lost
                raise Refused(f"the gateway didn't arm its fail-safe timeout for it: {why}")
            return entry, True

    async def _rebased(
        self, client: TgwClient, path: str, stored: dict[str, int], back: int
    ) -> int:
        """An entry armed again for the value it has, to restore another. Under the lock."""
        before, stored["back"] = stored["back"], back
        await self._save()
        why = await self._send_arm(client, path, stored)
        if why is not None:
            stored["back"] = before
            await self._save()
            await self._send_arm(client, path, stored)
            raise Refused(f"the gateway didn't arm its fail-safe timeout anew: {why}")
        return stored["entry"]

    async def _rebased_all(
        self,
        client: TgwClient,
        path: str,
        moved: list[dict[str, int]],
        adopted: list[dict[str, int]],
        back: int,
    ) -> None:
        """A controlled setting's entries armed again to restore `back`, and those for the
        value that now is it disarmed, all or none. Under the lock."""
        done: list[tuple[dict[str, int], int]] = []
        try:
            for stored in moved:
                before = stored["back"]
                await self._rebased(client, path, stored, back)
                done.append((stored, before))
            for stored in adopted:
                why = await self._send_disarm(client, stored["entry"])
                if why is not None:
                    await self._send_arm(client, path, stored)  # it may have been dropped
                    raise Refused(f"the gateway didn't disarm its fail-safe timeout: {why}")
                self._drop(path, [stored])
                await self._save()
        except Refused:
            for stored, before in done:  # the baseline stays as it was: so do these
                stored["back"] = before
                await self._save()
                await self._send_arm(client, path, stored)
            raise

    def _free_entry(self, client: TgwClient) -> int | None:
        """An entry no controlled setting has, nor a report not yet acknowledged, nor one the
        gateway may still hold."""
        used = {k["entry"] for stored in self.armed.values() for k in stored}
        used |= set(client.triggered) | set(self.reported) | self.disarming
        limit = client.failsafe.entries if client.failsafe is not None else 0
        return next((n for n in range(limit) if n not in used), None)

    def _drop(self, path: str, gone: list[dict[str, int]]) -> None:
        left = [k for k in self.armed.get(path, []) if all(k is not g for g in gone)]
        if left:
            self.armed[path] = left
        else:
            self.armed.pop(path, None)

    async def _settled(
        self, path: str, armed: tuple[int, bool] | None, result: WriteResult
    ) -> None:
        """What a write's outcome says of the controlled setting's entries. Taken, the pump
        holds the new value: the entries for earlier ones go. Not taken, the new entry goes.
        Not known, all stay, so the gateway restores the setting from whichever value it finds."""
        if armed is None:
            return
        entry, new = armed
        async with self._failsafe_lock:
            entries = self.armed.get(path, [])
            if result is WriteResult.ACCEPTED:
                gone = [k for k in entries if k["entry"] != entry]
            elif result in (WriteResult.REFUSED, WriteResult.NOT_TAKEN) and new:
                gone = [k for k in entries if k["entry"] == entry]
            else:
                return
            if not gone:
                return
            self._drop(path, gone)
            await self._retire(self._failsafe_client(), [k["entry"] for k in gone])

    async def _disarm(self, path: str) -> None:
        async with self._failsafe_lock:
            gone = self.armed.pop(path, None)
            if gone is None:
                return
            await self._retire(self._failsafe_client(), [k["entry"] for k in gone])

    async def _retire(self, client: TgwClient | None, entries: Iterable[int]) -> None:
        """Entries no controlled setting has any more: disarmed at the gateway, and given to
        no other value until it confirms that. Under the lock."""
        self.disarming.update(entries)
        await self._save()
        await self._flush_disarming(client)

    async def _flush_disarming(self, client: TgwClient | None) -> None:
        """Disarm at the gateway what is left to; what still is, again soon. Under the
        lock."""
        if client is None or not self.disarming:
            return
        dropped = set()
        for entry in sorted(self.disarming):
            if await self._send_disarm(client, entry) is None:
                dropped.add(entry)
        if dropped:
            self.disarming -= dropped
            for entry in dropped:
                self.may_hold.pop(entry, None)
            await self._save()
        if self.disarming:
            self._mend_soon()

    def _unarmed(self, client: TgwClient) -> list[tuple[str, dict[str, int]]]:
        """The controlled settings' entries not confirmed armed in this session, but for
        those triggered and not yet acknowledged, which the gateway refuses until they are."""
        return [
            (path, k)
            for path, entries in self.armed.items()
            for k in entries
            if self._confirmed.get(k["entry"]) != _armed_as(k)
            and k["entry"] not in client.triggered
            and k["entry"] not in self.reported
        ]

    def _mend_soon(self) -> None:
        if not self._mending:
            self._mending = True
            self._spawn(self._mend_later())

    async def _mend_later(self) -> None:
        """Until the gateway holds what this plugin stores: what is left to disarm is
        disarmed, and what isn't confirmed armed is armed, every `FAILSAFE_RETRY_S`."""
        try:
            while True:
                await asyncio.sleep(FAILSAFE_RETRY_S)
                client = self._failsafe_client()
                if client is None:
                    return
                async with self._failsafe_lock:
                    await self._flush_disarming(client)
                    for path, stored in self._unarmed(client):
                        await self._send_arm(client, path, stored)
                    if not self.disarming and not self._unarmed(client):
                        return
        finally:
            self._mending = False

    async def _send_arm(self, client: TgwClient, path: str, stored: dict[str, int]) -> str | None:
        """Arm an entry at the gateway: why it isn't armed (and it is tried again soon), or
        None. Until the gateway confirms what it holds, it may restore what it held
        before, or what it is sent (`may_hold`): stored before it is sent, so a stop while
        the answer is awaited still knows it. Refused, it holds what it held."""
        entry = stored["entry"]
        before = self._confirmed.pop(entry, None)
        held = [*self.may_hold.get(entry, []), *([] if before is None else [before[2]])]
        await self._unsure(entry, *held, stored["back"])
        frame = nibe.write_request(stored["register"], stored["back"])
        answer = await client.arm(entry, 2, stored["register"], stored["expected"], frame)
        why = _unless(answer, ArmResult.ARMED)
        if why is None:
            self._confirmed[entry] = _armed_as(stored)
            self.may_hold.pop(entry, None)
            await self._save()
            return None
        if answer is not None:
            if held:
                self.may_hold[entry] = list(dict.fromkeys(held))
            else:
                self.may_hold.pop(entry, None)
            await self._save()
        self._mend_soon()
        log.warning("%s: the gateway didn't arm its fail-safe timeout (%s)", path, why)
        return why

    async def _unsure(self, entry: int, *values: int) -> None:
        """Values the gateway may restore for an entry, stored until it confirms one."""
        held = self.may_hold.get(entry, [])
        added = [v for v in dict.fromkeys(values) if v not in held]
        if added:
            self.may_hold[entry] = [*held, *added]
            await self._save()

    async def _send_disarm(self, client: TgwClient, entry: int) -> str | None:
        """Disarm an entry at the gateway: why it isn't disarmed, or None."""
        self._confirmed.pop(entry, None)
        why = _unless(await client.disarm(entry), ArmResult.DISARMED)
        if why is not None:
            log.warning("fail-safe entry %d: the gateway didn't disarm it (%s)", entry, why)
        return why

    async def _rearm(self) -> None:
        """A new session: what this plugin armed is armed again (a gateway restarted
        without its state has forgotten it), and entries it doesn't know are disarmed."""
        client = self._failsafe_client()
        if client is None or client.failsafe is None:
            return
        grant = client.failsafe
        if grant.triggered:
            # Its reports first: an entry that triggered isn't armed again before it is reported.
            await client.reports_in()
        async with self._failsafe_lock:
            if grant.triggered == 0 and self.reported:
                # Nothing is waiting there: what was stored was sent and acknowledged.
                self.reported.clear()
                await self._save()
            await self._flush_disarming(client)
            reported = set(client.triggered)  # triggered: no longer armed there
            for path, entries in list(self.armed.items()):
                for stored in entries:
                    if stored["entry"] not in reported:
                        await self._send_arm(client, path, stored)
            ours = {k["entry"] for stored in self.armed.values() for k in stored}
            if grant.armed > len(ours):
                stray = [e for e in range(grant.entries) if e not in ours | reported]
                await self._retire(client, stray)

    async def _take_triggered(self, report: Triggered, arrived: datetime | None = None) -> None:
        """The gateway triggered an entry while Thermaestro was offline, and its report
        `arrived`. What it says is stored until the core is notified and the gateway has been
        notified it was taken in, so a stop in between sends it again (`_tell`)."""
        arrived = arrived or _now()
        with contextlib.suppress(Exception):
            await asyncio.shield(self._identified)  # the setting's register, and the core's
        async with self._failsafe_lock:
            if report.entry not in self.reported:
                self._took_in(report, arrived)
                await self._save()
        await self._tell(report.entry)

    def _took_in(self, report: Triggered, arrived: datetime) -> None:
        """A report for one of the controlled setting's entries. Restored, or someone else's
        value found, all its entries go, and a block is no longer activated. Found one of the
        setting's own values that another of its entries covers, it says nothing new. Refused
        or not answered, the value is still Thermaestro's: the entry is armed again once
        reported."""
        found = next(
            (
                (path, k)
                for path, stored in self.armed.items()
                for k in stored
                if k["entry"] == report.entry and k["register"] == report.register
            ),
            None,
        )
        self._confirmed.pop(report.entry, None)  # triggered: no longer armed there
        outcome = OUTCOMES.get(report.outcome)
        if found is None or outcome is None:
            log.info(
                "a fail-safe timeout report for entry %d, not one this plugin armed",
                report.entry,
            )
            return
        path, record = found
        others = [k for k in self.armed[path] if k is not record]
        if outcome == "skipped" and any(
            self._same_word(report.register, k["expected"], report.read) for k in others
        ):
            self._drop(path, [record])
            return
        put: list[float | int] | None = None
        if outcome in ("restored", "skipped"):
            self.armed.pop(path, None)
            ended = self._drop_block(path)
            if ended is not None and outcome == "restored":
                self.failsafe_restored[path] = ended
            self.disarming.update(k["entry"] for k in others)
            may = self.may_hold.pop(report.entry, [])
            if outcome == "restored":
                # Every value it may have written, its own first: an edit that stopped
                # half-way may have left the entry's own one not the core's baseline.
                values = (self._read_value_of(report.register, v) for v in [record["back"], *may])
                put = list(dict.fromkeys(v for v in values if v is not None)) or None
        client = self._failsafe_client()
        triggered = self._triggered_at(client, report)
        self.reported[report.entry] = {
            "path": path,
            "register": report.register,
            "outcome": outcome,
            "found": self._read_value_of(report.register, report.read)
            if outcome == "skipped"
            else None,
            "put": put,
            "triggered": None if triggered is None else triggered.isoformat(),
            "t": arrived.isoformat(),
        }

    async def _tell(self, entry: int) -> None:
        """Send the core a stored report, then notify the gateway it was taken in. A refused
        or unanswered entry is armed again; what is left to disarm is disarmed."""
        stored = self.reported.get(entry)
        if stored is not None and self._send_event is not None:
            triggered = stored.get("triggered")
            await self._send_event(
                FailsafeTriggered(
                    t=datetime.fromisoformat(stored["t"]),
                    setting=stored["path"],
                    outcome=stored["outcome"],
                    found=stored.get("found"),
                    triggered=None if triggered is None else datetime.fromisoformat(triggered),
                    put=stored.get("put"),
                )
            )
        client = self._failsafe_client()
        if client is not None:
            await client.ack_triggered(entry)
        async with self._failsafe_lock:
            if stored is not None:
                self.reported.pop(entry, None)
                await self._save()
            await self._flush_disarming(client)
            if stored is None or client is None:
                return
            for k in self.armed.get(stored["path"], []):
                if k["entry"] == entry:
                    await self._send_arm(client, stored["path"], k)

    def _read_value_of(self, register: int, raw: int) -> float | int | None:
        if self.model is None or register not in self.model:
            return None
        decoded = decode(
            self.model.register(register), raw & 0xFFFF, raw >> 16, high_word_first=False
        )
        return decoded.value

    @staticmethod
    def _triggered_at(client: TgwClient | None, report: Triggered) -> datetime | None:
        if client is None or not report.triggered_us:
            return None  # before the gateway restarted: when isn't known
        try:
            local = client.local_time(report.triggered_us)
        except RuntimeError:
            return None
        return _now() - timedelta(seconds=max(0.0, clock.monotonic() - local))

    def _bits(self, register: int) -> int | None:
        if self.model is None or register not in self.model:
            return None
        size = self.model.register(register).size
        return None if size is None else size.bits

    def _same_word(self, register: int, a: int, b: int) -> bool:
        """Whether two words are the same value of the register: of an 8-bit one, its byte,
        as a pump may give a negative one either way."""
        mask = 0xFF if self._bits(register) == 8 else 0xFFFF
        return (a & mask) == (b & mask)

    def _learn_word(self, register: int, word: int) -> None:
        """A pump may give a negative 8-bit value as a byte or sign-extended: the gateway
        compares the word as the pump gives it."""
        if self._bits(register) != 8:
            return
        for path, entries in self.armed.items():
            for stored in entries:
                if stored["register"] != register or stored["expected"] == word:
                    continue
                if self._same_word(register, stored["expected"], word):
                    stored["expected"] = word
                    self._spawn(self._rearmed(path, stored["entry"]))

    async def _rearmed(self, path: str, entry: int) -> None:
        client = self._failsafe_client()
        async with self._failsafe_lock:
            stored = next((k for k in self.armed.get(path, []) if k["entry"] == entry), None)
            if stored is None:
                return
            await self._save()
            if client is not None:
                await self._send_arm(client, path, stored)

    async def _fresh(self, register: int) -> float | int:
        """A register's value, from a request the pump takes from now on."""
        model, _ = self._pump()
        words_ = await self._read(register, after=clock.monotonic())
        if words_ is None:
            raise Refused(f"{register} can't be read now")
        decoded = decode(model.register(register), *words_, high_word_first=True)
        if decoded.status is not Status.OK or decoded.value is None:
            raise Refused(f"{register} gives no good value now")
        return decoded.value

    async def _write(
        self,
        spec: profile.Spec,
        register: int | None,
        value: float | int,
        *,
        session: int | None = None,
        undo: bool = False,
    ) -> WriteOutcome:
        """Write one of the controlled setting's own registers; never one outside it, nor one
        that is never written. `session`: the gateway session its restore was armed in, the
        only one it is sent in. `undo`: it restores, so it is never too late."""
        model, _ = self._pump()
        if register is None or f"x.nibe.{register}" not in spec.setting.touches:
            raise Refused(f"register {register} isn't one {spec.path} changes")
        if register in profile.NEVER_WRITTEN:
            raise Refused(f"register {register} is never written")
        try:
            raw = encode(model.register(register), value)
        except EncodeError as e:
            raise Refused(str(e)) from None
        if not undo:
            self._in_time()
        return await self._send_write(register, raw, session=session)

    def _in_time(self) -> None:
        """Refuse a change whose turn came so late that who asked may have given it up."""
        if clock.monotonic() > self._write_by:
            raise Refused("its turn came too late: nothing was sent")

    async def _send_write(
        self, register: int, raw: int, *, session: int | None = None
    ) -> WriteOutcome:
        transport = self._transport
        if transport is None:
            raise Refused("not connected")
        if self._reads_only():
            raise Refused(PLAIN_READS_ONLY)
        if session is not None and not isinstance(transport, TgwClient):
            raise Refused("the route its restore was armed in is gone")
        frame = nibe.write_request(register, raw)
        self.writes_sent += 1
        self._mine[frame] += 1
        # Stored a while: a gateway may still send a request whose fate was unknown.
        asyncio.get_running_loop().call_later(2 * WRITE_TIMEOUT_S, self._forget, frame)
        if session is not None and isinstance(transport, TgwClient):
            return await transport.write(register, raw, timeout=WRITE_TIMEOUT_S, session=session)
        return await transport.write(register, raw, timeout=WRITE_TIMEOUT_S)

    def _forget(self, frame: bytes) -> None:
        self._mine[frame] -= 1
        if self._mine[frame] <= 0:
            del self._mine[frame]

    def _spawn(self, sending: Awaitable[None]) -> None:
        task = asyncio.ensure_future(sending)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # --- describing ------------------------------------------------------------------------

    def describe(self, id: int | None = None) -> Described:
        model, layout = self._pump()
        unit = profile.UNIT
        nodes = self._nodes(model, layout)
        points = [self._point(d) for d in layout.points.values()]
        points += [
            Point(
                path=f"{unit}/{d.path}",
                unit=None if d.switch else d.unit,
                wraps_at=None,
                resolution=Knowledge(value=d.resolution, known="documented"),
                delivery=Delivery(how="on_change"),
                validity=d.validity,
            )
            for d in layout.derived.values()
            if self._derived(f"{unit}/{d.path}") is not None
        ]
        if self.family.name == "s-series":
            points.append(
                Point(
                    path=f"{unit}/{IDENTIFICATION}",
                    label="Modbus device identification",
                    description="What the pump answers to Modbus's read device identification;"
                    " shown, not relied on.",
                    category="diagnostic",
                    delivery=Delivery(how="on_change"),
                )
            )
        values = self._snapshot().values
        if self.family.hot_water_mode is not None:
            mode = values.get(self.family.hot_water_mode)
            self._described_mode = None if mode is None else int(mode)
            # A block left on another mode's start, from before a restart, released or not:
            # it is described as the mode now has it, but the core moves it only once told it
            # moved. The next reading of the mode tells it; of one released, only once a
            # reading of its start says it is still there.
            placed = self._placed_mode()
            self._placed_on = placed if placed != self._described_mode else None
            self._block_described = True
        settings = tuple(spec.setting for spec in self._specs().values())
        return Described(id=id, nodes=tuple(nodes), points=tuple(points), settings=settings)

    def _named(self) -> None:
        """The pump named its product after it was identified by the model set: the unit's
        label and the documented ratings that come with the product are described anew."""
        self._describe_units()

    def _describe_units(self) -> None:
        """The units described anew, once they have been described."""
        if self.model is None or self.layout is None or self._send_event is None:
            return
        nodes = tuple(self._nodes(self.model, self.layout))
        self._spawn(self._send_event(Described(complete=False, nodes=nodes)))

    def _nodes(self, model: ModelMap, layout: profile.Layout) -> list[Node]:
        unit = profile.UNIT
        promises = self._transport.promises if self._transport else None
        nodes = [
            Node(
                path=unit,
                kind="unit",
                presence=Presence(how="configured"),
                label=self._product.result() if self._product.done() else model.name,
                identity=Identity(
                    vendor="Nibe",
                    model=model.name,
                    firmware=self.firmware,
                    map=f"nibe-{self.family.name}-{model.name}",
                ),
                transport=Promises(
                    fate="exact"
                    if promises is not None and promises.fate is FateKind.EXACT
                    else "best_effort",
                    ack=Ack(means="accepted", detail="0x6C: 1 accepted, 0 refused")
                    if self.family.name == "bus"
                    else Ack(means="none", detail="writing isn't built for Modbus TCP yet"),
                    sees_other_writers=Knowledge(
                        value="yes" if promises and promises.sees_other_writers else "no",
                        known="reported",
                    ),
                    failsafe="supported" if promises and promises.failsafe else "unsupported",
                ),
            )
        ]
        product = self._product.result() if self._product.done() else ""
        tank, compressor = profile.ratings(product)
        rated = {"dhw_tank": tank, "compressor": compressor, "climate_system": profile.OFFSET_STEP}
        for path, kind in layout.nodes.items():
            nodes.append(
                Node(
                    path=f"{unit}/{path}",
                    kind=kind,
                    presence=self._presence(path, kind),
                    rating=rated.get(kind),
                )
            )
        return nodes

    def _presence(self, path: str, kind: str) -> Presence:
        if kind == "pool":
            pool = self.family.pools[int(path.removeprefix("pool")) - 1]
            return Presence(
                how="detected",
                rule=f"{pool.accessory} = 1 and pool sensor {pool.sensor} connected",
            )
        if kind != "climate_system":
            return Presence(how="assumed")
        number = int(path.removeprefix("cs"))
        if number == 1:
            return Presence(how="detected", rule="climate system 1 is always there")
        system = self.family.systems[number - 1]
        return Presence(
            how="detected",
            rule=f"{system.accessory} = 1 and supply sensor {system.supply} connected",
        )

    def _point(self, definition: profile.PointDef) -> Point:
        model, _ = self._pump()
        register = model.register(definition.register)
        unit = self._unit(definition)
        pushed = definition.register in self.pushed
        range_ = Knowledge[Range]()
        if register.min is not None and register.max is not None and definition.enum is None:
            range_ = Knowledge(
                value=Range(min=register.min / register.factor, max=register.max / register.factor),
                known="documented",
                basis="Nibe register database",
            )
        enum = Knowledge[dict[str, int | str]]()
        texts = definition.enum or (None if is_switch(register) else value_texts(register))
        if texts is not None:
            enum = Knowledge(
                value={name: raw for raw, name in texts.items()},
                known="documented",
                basis="Nibe register database",
            )
        whole = texts is None and not is_switch(register)
        wraps_at = None
        if definition.path.startswith(COUNTERS) and register.size is not None:
            wraps_at = (1 << register.size.bits) / register.factor
        return Point(
            path=f"{profile.UNIT}/{definition.path}",
            label=register.title if definition.path.rpartition("/")[2].startswith("x.") else None,
            description=(register.info or "").strip() or None,
            category=_category(definition, register, self.family.word_swap),
            unit=unit,
            wraps_at=wraps_at,
            resolution=Knowledge(value=1 / register.factor, known="documented")
            if whole
            else Knowledge[float](),
            range=range_,
            enum=enum,
            delivery=Delivery(how="pushed", interval_s=0.5)
            if pushed
            else Delivery(how="polled", cost_s=1.0),
            freshness_s=Knowledge(
                value=PUSHED_FRESHNESS_S if pushed else POLLED_FRESHNESS_S,
                known="documented",
                basis="this plugin's reading schedule",
            ),
            validity=definition.validity,
        )

    def _health(self) -> Health:
        if self._transport is None:
            return Health(t=_now(), unit=profile.UNIT, state="down")
        health = self._transport.health()
        last = None
        if health.last_traffic is not None:
            last = _now() - timedelta(seconds=clock.monotonic() - health.last_traffic)
        return Health(
            t=_now(),
            unit=profile.UNIT,
            state="up" if health.up else "down",
            last_traffic=last,
            counters=dict(health.detail),
        )


def _category(
    definition: profile.PointDef, register: Register, word_swap: int | None
) -> Literal["config", "diagnostic"] | None:
    """A standard point is worth seeing every day; a pump setting read back is `config`;
    any other register of the pump is `diagnostic`, and so is the word order."""
    if definition.register == word_swap:
        return "diagnostic"
    if not definition.path.rpartition("/")[2].startswith("x."):
        return None
    return "config" if register.writable else "diagnostic"


_TEXT = re.compile(r"(-?\d+)\s*=\s*([^,=]+?)\s*(?=,|\s+-?\d+\s*=|$)")


def value_texts(register: Register) -> dict[int, str] | None:
    """What a register's values mean, from its notes in the register database: "0=Auto
    1=Manual 2=Add. heat only", "0=Off, 1=3h, 2=6h". None where the notes don't say."""
    if register.factor != 1:
        return None
    out: dict[int, str] = {}
    for raw, text in _TEXT.findall(register.info or ""):
        out.setdefault(int(raw), text.strip().rstrip("."))
    return out if len(out) >= 2 else None


def is_switch(register: Register) -> bool:
    """A setting that is only off or on: 0 and 1, with no other meanings given (or just
    "0=Off 1=On")."""
    if register.factor != 1 or (register.min, register.max) != (0, 1):
        return False
    texts = value_texts(register)
    return texts is None or {k: v.lower() for k, v in texts.items()} == {0: "off", 1: "on"}


def _register_value(spec: profile.Spec, value: object) -> float | int:
    """What a setting is set to: a number, or one of its values by name (or the pump's
    own number for it, as a baseline may be stored)."""
    if spec.names is not None:
        if isinstance(value, str) and value in spec.names:
            return spec.names[value]
        if isinstance(value, int) and not isinstance(value, bool) and value in spec.names.values():
            return value
        raise Refused(f"{value!r} isn't one of {', '.join(spec.names)}")
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise Refused(f"{value!r} isn't a number")
    return value


def _same(a: float | int, b: float | int) -> bool:
    return abs(a - b) < 1e-6


def _lowered(start: float | int, stored: dict[str, Any]) -> bool:
    """Whether a start under a stored block reads as the block left it: a block's start,
    behind either route (it may have changed since), and not the one its release restores,
    which may be a block's start too: then a block whose write didn't take isn't in place."""
    starts = (profile.block_start(True), profile.block_start(False))
    return not _same(start, stored["value"]) and any(_same(start, s) for s in starts)


def _now() -> datetime:
    return clock.now()


def _armed_as(stored: dict[str, int]) -> tuple[int, int, int]:
    """What an entry is armed with: its register, the word expected and the value restored."""
    return stored["register"], stored["expected"], stored["back"]


def _unless(answer: Armed | None, wanted: ArmResult) -> str | None:
    """Why the gateway's answer isn't `wanted`; None where it is."""
    if answer is None:
        return "no answer"
    if answer.result == wanted:
        return None
    try:
        return ArmRefusal(answer.detail).name
    except ValueError:
        return str(answer.detail)


def _taken(samples: Iterable[Sample]) -> datetime | None:
    """When the pump took the oldest of these readings, by the wall clock: when a value made
    from them was observed. None where the route didn't show when it took one: when an
    answer came in says nothing of when it was read, as a reply can come late, to a request
    taken before a change."""
    oldest: datetime | None = None
    for sample in samples:
        if sample.taken is None:
            return None
        at = sample.wall - timedelta(seconds=sample.t - sample.taken)
        oldest = at if oldest is None else min(oldest, at)
    return oldest


def _missing(path: str, now: datetime, why: str) -> Envelope:
    return Envelope(
        point=path,
        value=None,
        unit=None,
        t_observed=None,
        t_received=now,
        quality="unknown",
        source="measured",
        why=why,
    )


def create(context: PluginContext) -> NibePlugin:
    """The entry point: a plugin instance from its settings."""
    return NibePlugin(
        NibeGateway.model_validate(dict(context.config)),
        secrets=context.secrets,
        state=context.state,
    )
