"""Coming from NibePi: its config.json read into a draft, stored for a while for the
household to check, and the parts it ticks made through the same operations setup uses.
Nothing is made until then, and nothing is written to the pump.

Then, once the household says NibePi is stopped, the review of the pump's built-in
settings: the registers NibePi changes, read from the pump in the background, and on
request every writable register alongside its factory default. A change is a person's, through the
executor."""

import asyncio
import functools
import secrets
import time
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime, tzinfo
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .. import clock
from ..auth import AccountError, Forbidden
from ..cap import Closed
from ..cap.client import CapError
from ..core.executor import TAKEN
from ..learn import Learned, mark
from ..learn.hotwater import DEMAND
from ..learn.tank import Demand
from ..migrate import profile, review
from ..migrate.nibepi import LOCALHOSTS, Draft, NotNibePi, read
from ..nibe.maps import ModelMap, RegisterMap, load
from ..spotsources import choices
from ..store import Location, NibePiReview, Plugin, PriceLayer

if TYPE_CHECKING:
    from ..core import Executor, PluginHost
    from ..core.audit import AuditLog
    from ..learn import Learning
    from ..store import Database
    from .operations import Caller

DRAFT_S = 1800.0
"""How long a draft is stored for confirming."""
BROKER_WAIT_S = 2.0
READ_S = 15.0
"""The longest wait for one register: a read waits its turn on the bus."""
REVIEWED = "the review of the pump's settings after NibePi"
SEEDED = mark("Started from NibePi's hot-water profile; learning continues from there.")


@dataclass
class Reading:
    """Registers being read from the pump in the background, and what came back."""

    registers: list[int]
    observed: dict[int, review.Observed] = field(default_factory=dict)
    task: "asyncio.Task[None] | None" = None

    @property
    def finished(self) -> bool:
        return self.task is None or self.task.done()


@dataclass
class StoredProfile:
    week: Demand
    scope: str
    """The tank it is for."""
    timezone: str
    """The time zone NibePi ran in, as the household said."""
    user: str
    made: float
    empty: bool
    """Every hour 0: NibePi learned nothing."""


@dataclass
class Stored:
    draft: Draft
    user: str
    made: float
    broker: bool | None
    """Whether a broker answered on this host, where NibePi's was on its own."""


class MigrateOperations:
    """Mixed into the services, whose parts it uses."""

    if TYPE_CHECKING:
        db: Database
        host: PluginHost | None
        executor: Executor | None
        audit: AuditLog
        learning: Learning | None
        zone: tzinfo
        _drafts: dict[str, Stored]
        _profiles: dict[str, StoredProfile]

        def _require(self, caller: Caller, permission: str, *, step_up: bool = False) -> None: ...

        async def set_location(self, caller: Caller, body: dict[str, Any]) -> Any: ...
        async def set_secret(self, caller: Caller, name: str, value: str) -> None: ...
        async def set_mqtt(self, caller: Caller, body: dict[str, Any]) -> Any: ...
        async def set_discovery(self, caller: Caller, body: dict[str, Any]) -> Any: ...
        async def set_pump(self, caller: Caller, id: str, body: dict[str, Any]) -> Any: ...
        async def set_room(self, caller: Caller, id: str | None, body: dict[str, Any]) -> Any: ...
        async def set_sensor(self, caller: Caller, id: str | None, body: dict[str, Any]) -> Any: ...
        async def set_price_source(
            self, caller: Caller, plugin: str, id: str, config: dict[str, Any]
        ) -> Any: ...
        async def choose_spot(
            self, caller: Caller, zone: str, source: str, fallback: str | None = None
        ) -> Any: ...
        async def set_price_layer(
            self, caller: Caller, id: str | None, body: dict[str, Any]
        ) -> Any: ...
        async def set_vat(self, caller: Caller, body: dict[str, Any]) -> Any: ...
        async def price_sources(self, caller: Caller) -> dict[str, dict[str, Any]]: ...
        async def write_device(
            self, caller: Caller, instance: str, point: str, value: float, why: str | None = None
        ) -> dict[str, Any]: ...
        async def set_baseline(self, caller: Caller, ref: str, value: Any) -> None: ...

    def _stored(self) -> dict[str, Stored]:
        if not hasattr(self, "_drafts"):
            self._drafts = {}
        now = time.monotonic()
        for token in [t for t, k in self._drafts.items() if now - k.made > DRAFT_S]:
            del self._drafts[token]
        return self._drafts

    async def read_nibepi(self, caller: "Caller", text: str) -> tuple[str, Stored]:
        """Read NibePi's config.json into a draft, stored for this user for half an hour."""
        self._require(caller, "config.write")
        try:
            draft = read(text)
        except NotNibePi as e:
            raise AccountError(str(e)) from None
        broker = None
        mqtt = next((i for i in draft.items if i.kind == "mqtt"), None)
        if mqtt is not None and mqtt.body.get("host") in LOCALHOSTS:
            broker = await _answers("127.0.0.1", int(mqtt.body.get("port", 1883)))
        token = secrets.token_urlsafe(16)
        stored = Stored(draft, caller.principal.name, time.monotonic(), broker)
        self._stored()[token] = stored
        return token, stored

    # --- the hot-water profile --------------------------------------------------------------

    def _stored_profiles(self) -> dict[str, StoredProfile]:
        if not hasattr(self, "_profiles"):
            self._profiles = {}
        now = time.monotonic()
        for token in [t for t, k in self._profiles.items() if now - k.made > DRAFT_S]:
            del self._profiles[token]
        return self._profiles

    async def read_profile(
        self, caller: "Caller", text: str, *, timezone: str | None, tank: str | None
    ) -> tuple[str, StoredProfile]:
        """Read NibePi's vv_ai_profile.json into the tank's week as it would start, stored
        for this user for half an hour."""
        self._require(caller, "config.write")
        if self.learning is None:
            raise AccountError("learning isn't running here")
        try:
            hours = profile.read(text)
        except profile.NotProfile as e:
            raise AccountError(str(e)) from None
        tanks = [k.scope for k in self.learning.hot_water.tanks()]
        if not tanks:
            raise AccountError("no hot-water tank is connected yet: connect the pump first")
        scope = tank or tanks[0]
        if scope not in tanks:
            raise AccountError(f"no hot-water tank {scope}")
        if await self.db.get(Location) is None:
            # The week is stored in the house's time: read before it is known, it would be
            # shifted by however far the house is from UTC.
            raise AccountError("set the house's location first, under Setup → House")
        name: str = timezone or str(getattr(self.zone, "key", None) or "UTC")
        try:
            stored_in = ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            raise AccountError(f"unknown time zone {name!r}") from None
        week = profile.week(hours, stored_in, self.zone, clock.now().astimezone(self.zone).date())
        stored = StoredProfile(
            week, scope, name, caller.principal.name, time.monotonic(), not any(hours)
        )
        token = secrets.token_urlsafe(16)
        self._stored_profiles()[token] = stored
        return token, stored

    def profile_draft(self, caller: "Caller", token: str) -> StoredProfile:
        self._require(caller, "config.write")
        stored = self._stored_profiles().get(token)
        if stored is None or stored.user != caller.principal.name:
            raise AccountError("that profile is gone: read the file again")
        return stored

    async def apply_profile(self, caller: "Caller", token: str) -> None:
        """Start the tank's week from the profile, where nothing has been learned yet."""
        stored = self.profile_draft(caller, token)
        if self.learning is None:
            raise AccountError("learning isn't running here")
        learnings = self.learning.learnings
        found = learnings.get(DEMAND, stored.scope)
        if found is not None and found.value is not None and found.n > 0:
            raise AccountError(
                f"the week has been learned from {found.n} days already: start it over under"
                " Setup → Learned first, to begin from NibePi's profile"
            )
        await learnings.put(
            Learned(
                name=DEMAND,
                scope=stored.scope,
                kind="model",
                value=stored.week.to_value(),
                unit="tank_c",
                state="learning",
                why=SEEDED,
                n=0,
                since=clock.time(),
            )
        )
        del self._stored_profiles()[token]
        await self.audit.record(
            caller.principal.name,
            "learned.seed",
            details={
                "learned": f"{DEMAND}@{stored.scope}",
                "from": "vv_ai_profile.json",
                "timezone": stored.timezone,
            },
        )

    def nibepi_draft(self, caller: "Caller", token: str) -> Stored:
        self._require(caller, "config.write")
        stored = self._stored().get(token)
        if stored is None or stored.user != caller.principal.name:
            raise AccountError("that draft is gone: read the file again")
        return stored

    async def apply_nibepi(
        self,
        caller: "Caller",
        token: str,
        chosen: Collection[str],
        *,
        timezone: str | None = None,
        model: str | None = None,
    ) -> dict[str, list[str]]:
        """Make the ticked parts of a draft (`<kind>:<id>`), each as setup would; one that is
        refused doesn't stop the others. The password is asked again first, since the pump
        and secrets are among them."""
        stored = self.nibepi_draft(caller, token)
        self._require(caller, "plugins.manage", step_up=True)
        draft = stored.draft
        picked = [i for i in draft.items if f"{i.kind}:{i.id}" in set(chosen)]
        kinds = {i.kind for i in picked}
        done: list[str] = []
        problems: list[str] = []
        rooms = {i.id for i in picked if i.kind == "room"}
        made_rooms: dict[str, str] = {}

        async def attempt(what: str, work: Any) -> Any:
            try:
                result = await work
            except (AccountError, Forbidden) as e:
                problems.append(f"{what}: {e}")
                return None
            done.append(what)
            return result

        for name, value in draft.secrets.items():
            needed = "mqtt" if name.startswith("mqtt.") else "tibber"
            if needed in kinds:
                await attempt(f"the secret {name}", self.set_secret(caller, name, value))
        for item in picked:
            body = dict(item.body)
            match item.kind:
                case "location":
                    if timezone:
                        body["timezone"] = timezone
                    await attempt(item.what, self.set_location(caller, body))
                case "mqtt":
                    await attempt(item.what, self.set_mqtt(caller, body))
                case "discovery":
                    await attempt(item.what, self.set_discovery(caller, body))
                case "pump":
                    if model and body.get("protocol") == "modbus-tcp":
                        body["model"] = model
                    await attempt(item.what, self.set_pump(caller, item.id, body))
                case "room":
                    made = await attempt(item.what, self.set_room(caller, None, body))
                    if made is not None:
                        made_rooms[item.id] = made[0]
                case "tibber":
                    await attempt(item.what, self.set_price_source(caller, "tibber", item.id, body))
        for item in picked:
            if item.kind == "sensor":
                body = dict(item.body)
                room = body.pop("room", None)
                if room in rooms and room in made_rooms:
                    body["room"] = made_rooms[room]
                await attempt(item.what, self.set_sensor(caller, None, body))
        for item in picked:
            if item.kind == "spot":
                has = {p["plugin"] for p in (await self.price_sources(caller)).values()}
                offered = choices(item.id, tibber="tibber" in has, entsoe="entsoe" in has)
                if not offered:
                    problems.append(f"{item.what}: no source offers it")
                    continue
                fallback = offered[1].plugin if len(offered) > 1 else None
                await attempt(
                    item.what, self.choose_spot(caller, item.id, offered[0].plugin, fallback)
                )
        layers = await self.db.all(PriceLayer)
        for item in picked:
            if item.kind == "layer":
                if any(x.role == item.body["role"] for x in layers.values()):
                    problems.append(f"{item.what}: the stack has a layer for it already")
                    continue
                await attempt(item.what, self.set_price_layer(caller, None, dict(item.body)))
        for item in picked:
            if item.kind == "vat":
                ids = sorted(await self.db.all(PriceLayer))
                await attempt(
                    item.what, self.set_vat(caller, {"rate": item.body["rate"], "applies_to": ids})
                )
        pump = draft.item("pump:pump")
        stored_review = await self.db.get(NibePiReview)
        await self.db.put(
            NibePiReview(
                pump=pump.id if pump is not None and pump in picked else self._nibe_instance(),
                before=draft.before,
                offsets=draft.offsets,
                stopped=stored_review.stopped if stored_review is not None else None,
            )
        )
        del self._stored()[token]
        return {"done": done, "problems": problems}

    # --- the review of the pump's settings ------------------------------------------------

    def _nibe_instance(self) -> str:
        """The first Nibe pump's instance, or `pump`."""
        host = self.host
        for id, instance in sorted((host.instances if host else {}).items()):
            if isinstance(instance.config, Plugin) and instance.config.plugin == "nibe":
                return id
        return "pump"

    def _readings(self) -> dict[str, Reading]:
        if not hasattr(self, "_readings_stored"):
            self._readings_stored: dict[str, Reading] = {}
        return self._readings_stored

    async def _reviewed_pump(self) -> tuple[str, ModelMap | None, str | None]:
        """The pump the review is of: its instance, its register map, and why there is no
        review, where there isn't."""
        config = await self.db.get(NibePiReview)
        id = config.pump if config is not None else self._nibe_instance()
        instance = (self.host.instances if self.host else {}).get(id)
        if instance is None or instance.described is None:
            return id, None, "the pump isn't connected"
        unit = next((n for n in instance.described.nodes if n.kind == "unit"), None)
        identity = unit.identity if unit is not None else None
        if identity is None or identity.vendor != "Nibe" or not identity.map:
            return id, None, "this isn't a Nibe pump"
        if not identity.map.startswith("nibe-bus-"):
            return id, None, "changing an S-series pump's settings isn't built yet"
        try:
            return id, _bus().model(identity.model or ""), None
        except (KeyError, ValueError):
            return id, None, f"the register map has no {identity.model}"

    def _settings_by_register(self, id: str) -> dict[int, str]:
        instance = (self.host.instances if self.host else {}).get(id)
        if instance is None or instance.described is None:
            return {}
        return review.touched(
            (f"{id}:{lv.path}", lv.touches)
            for lv in instance.described.settings
            if lv.kind == "setting" and lv.unavailable is None
        )

    async def nibepi_review(self, caller: "Caller") -> dict[str, Any]:
        """The review of the pump's settings: whether NibePi is said to be stopped, the
        listed registers with what is known of each, and the full comparison so far."""
        self._require(caller, "config.read")
        config = await self.db.get(NibePiReview) or NibePiReview()
        id, model, why = await self._reviewed_pump()
        out: dict[str, Any] = {
            "pump": id,
            "why": why,
            "stopped": config.stopped,
            "rows": [],
            "reading": None,
            "compared": None,
            "settings": {},
        }
        if model is None:
            return out
        settings = self._settings_by_register(id)
        listed = self._readings().get("list")
        everything = self._readings().get("all")
        out["rows"] = review.review(
            model,
            listed.observed if listed else {},
            before=config.before,
            usual=review.offsets_by_register(config.offsets),
            settings=settings,
        )
        if listed is not None:
            out["reading"] = _progress(listed)
        if everything is not None:
            out["compared"] = {
                **_progress(everything),
                "unread": sum(1 for s in everything.observed.values() if s.why),
                "rows": review.compared(model, everything.observed, settings),
            }
        executor = self.executor
        for ref in set(settings.values()):
            setting = executor.setting(ref) if executor else None
            claim = executor.claims.get(ref) if executor else None
            param = setting.params.get("value") if setting else None
            names = param.enum.value if param is not None and param.enum.trusted else None
            out["settings"][ref] = {
                "baseline": claim.baseline if claim else None,
                "choices": list(names) if names else None,
            }
        return out

    async def nibepi_stopped(self, caller: "Caller") -> None:
        """The household says NibePi is stopped: its values are final, and can be reviewed."""
        self._require(caller, "config.write")
        config = await self.db.get(NibePiReview) or NibePiReview(pump=self._nibe_instance())
        await self.db.put(config.model_copy(update={"stopped": datetime.now(UTC)}))
        await self.audit.record(
            caller.principal.name, "nibepi_import.stopped", source=caller.source
        )

    async def read_pump_registers(self, caller: "Caller", *, everything: bool = False) -> None:
        """Read the listed registers from the pump in the background; with `everything`,
        every register of the full comparison (about a second each)."""
        self._require(caller, "config.write")
        config = await self.db.get(NibePiReview)
        if config is None or config.stopped is None:
            raise AccountError("first say that NibePi is stopped: while it runs, it keeps writing")
        id, model, why = await self._reviewed_pump()
        if model is None:
            raise AccountError(why or "no pump to review")
        key = "all" if everything else "list"
        running = self._readings().get(key)
        if running is not None and not running.finished:
            return
        registers = review.comparable(model) if everything else review.listed(model)
        reading = Reading(registers)
        reading.task = asyncio.create_task(self._read_into(id, reading))
        self._readings()[key] = reading

    async def _read_into(self, id: str, reading: Reading) -> None:
        for register in reading.registers:
            try:
                reading.observed[register] = await self._read_register(id, register)
            except Exception as e:  # noqa: BLE001 - shown with the register; the others continue
                reading.observed[register] = review.Observed(None, None, f"the read failed: {e}")

    async def _read_register(self, id: str, register: int) -> review.Observed:
        instance = (self.host.instances if self.host else {}).get(id)
        link = instance.link if instance is not None else None
        if link is None:
            return review.Observed(None, None, "the pump isn't connected")
        try:
            answer = await link.read(
                [review.point(register)], after=datetime.now(UTC), timeout=READ_S
            )
        except (TimeoutError, CapError, Closed):
            return review.Observed(None, None, "no answer")
        envelope = answer.values[0]
        if envelope.quality != "good":
            return review.Observed(None, None, envelope.why or envelope.quality)
        raw = envelope.raw if isinstance(envelope.raw, int) else None
        return review.Observed(envelope.value, raw)

    async def review_write(self, caller: "Caller", register: int, value: float) -> None:
        """Change one of the pump's built-in settings from the review, then read it again."""
        id, model, why = await self._reviewed_pump()
        if model is None:
            raise AccountError(why or "no pump to review")
        if register not in model:
            raise AccountError(f"the pump has no register {register}")
        result = await self.write_device(caller, id, review.point(register), value, REVIEWED)
        observed = await self._read_register(id, register)
        for reading in self._readings().values():
            if register in reading.registers:
                reading.observed[register] = observed
        if result["outcome"] not in TAKEN:
            detail = f": {result['detail']}" if result["detail"] else ""
            raise AccountError(f"{register} wasn't changed ({result['outcome']}){detail}")


@functools.cache
def _bus() -> RegisterMap:
    return load("bus")


def _progress(reading: Reading) -> dict[str, Any]:
    return {
        "done": len(reading.observed),
        "total": len(reading.registers),
        "finished": reading.finished,
    }


async def _answers(host: str, port: int) -> bool:
    """Whether something listens on the port: a broker, most likely."""
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), BROKER_WAIT_S)
    except (OSError, TimeoutError):
        return False
    writer.close()
    return True
