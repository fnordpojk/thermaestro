"""One sequence, run on the real write path in simulated time and judged by the model.

What the write path says (`standing`, `readiness`, results) is only ever compared with the model,
never used to decide what should be so.
"""

import asyncio
import contextlib
import contextvars
import hashlib
import inspect
import json
import logging
import math
import random
import sqlite3
import tempfile
from collections.abc import Callable, Coroutine, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from plant.vloop import TICK, VirtualClock, VirtualLoop

from thermaestro import clock
from thermaestro.auth.permissions import ALL
from thermaestro.cap.carrier import Endpoint
from thermaestro.cap.messages import (
    Act,
    Described,
    FailsafeTriggered,
    ForeignWrite,
    Message,
    Write,
)
from thermaestro.core import host as core_host
from thermaestro.core.audit import AuditLog
from thermaestro.core.executor import Executor
from thermaestro.core.host import PluginHost, State
from thermaestro.core.values import Values
from thermaestro.intents import Intents, kinds
from thermaestro.intents.entry import Capabilities
from thermaestro.intents.resolve import PRIORITY_ORDER
from thermaestro.planner.model import SLOT, Price
from thermaestro.planner.service import Planner
from thermaestro.store import Control, Database, Plugin, SecretStore

from .events import CHOSEN, OURS, PERSONS, Step
from .model import (
    GATEWAY,
    MISREAD,
    OTHER,
    PERSON,
    Landed,
    Reading,
    Sent,
    allowed,
    is_setting,
    ruled_out,
    why_unseen,
)
from .world import (
    BLOCK,
    BLOCKED,
    BOOST,
    COOL,
    FOUND,
    LEAST,
    OFFSET,
    R_BOOST,
    R_CURVE,
    R_OFFSET,
    R_START,
    REFS,
    REGISTER,
    STARTED,
    TANK,
    TOP,
    TWIN,
    WARM,
    Connected,
    Fated,
    World,
)

START = datetime(2026, 1, 5, tzinfo=UTC)
WHO, EVERYTHING = "user:anna", frozenset({ALL})
WATCHDOG_S = 60.0
SOON_S = 3.0
"""How long the write path may take to see what happened before it must say so."""
OVERDUE_S = 110.0
"""How long a restoration may go on before Thermaestro may no longer say it is ready."""
BOUND_S = 400.0
"""How long it may take once nothing stands in its way."""
STORED_S = 1.0
"""What a run was told this short a time before it was killed may be lost with it."""
CONTESTED = tuple(r for r in FOUND if r != R_BOOST)
"""The registers with something to restore: a one-shot leaves nothing."""
CHECK_S = 20.0
"""How often the planner looks."""
ALARM_S, CALM_S = 5.0, 120.0
"""A restoration takes no longer with nothing in its way, and it is only judged where nothing has
been for this long."""
PROMPT_S = 10.0
"""How long the block may stay once protection is known to need it gone and nothing is in the way:
no request that may still come, no connection down. The release is due then, not at the planner's
next look."""
PROTECTED_S = 150.0
"""How long it may stay with the tank too cold and nobody told."""
NOT_DONE = ("refused", "device_refused", "dropped", "replaced", "unchanged", "shadowed")
"""Results that say nothing was done."""

Broken = tuple[str, str]
"""The invariant, and how it was broken."""
Point = tuple[str, int, int, str]
START_UP = -1

_STEP: contextvars.ContextVar[str] = contextvars.ContextVar("step", default="run")
_CALLS: contextvars.ContextVar[tuple[object, ...]] = contextvars.ContextVar("calls", default=())
"""The calls to the write path under way here, the innermost last."""


@dataclass(frozen=True)
class Case:
    """All of a run: the same case always goes the same way."""

    steps: tuple[Step, ...]
    seed: int = 0
    blind: bool = False
    guarded: bool = False
    kill: tuple[str, int, int] | None = None
    """Killed right after a `commit` to the database, or a request `sent`: which one, by the number
    of the step it came after (`START_UP` before the first) and how many of its kind since."""
    planner: bool = False
    """A real planner decides on the block, by the tank's temperature, the price and a pause."""
    there: str = field(default="", compare=False)
    """What was stored or sent at `kill`, as the whole run had it."""

    def dump(self) -> str:
        return json.dumps(
            {
                "steps": self.steps,
                "seed": self.seed,
                "blind": self.blind,
                "guarded": self.guarded,
                "kill": self.kill,
                "planner": self.planner,
            }
        )

    @property
    def id(self) -> str:
        """The same for the same case, whatever others there are and whatever comes of it."""
        plain = replace(self, kill=None).dump()
        name = hashlib.sha256(plain.encode()).hexdigest()[:12]
        return f"{name} {self.kill[0]} {self.kill[1]}.{self.kill[2]}" if self.kill else name

    @classmethod
    def load(cls, text: str) -> "Case":
        found = json.loads(text)
        found["steps"] = tuple(tuple(s) for s in found["steps"])
        found["kill"] = tuple(found["kill"]) if found["kill"] else None
        return cls(**found)


@dataclass
class Outcome:
    broken: list[Broken]
    blind_spots: list[Broken]
    """Where the device was wrong though Thermaestro acted rightly by all it was told. No fault in
    the write path's reasoning, and not safe either: each kind needs a decision, not a pass."""
    situations: set[str]
    """What came about that has broken something before (`SITUATIONS`)."""
    points: list[Point] = field(default_factory=list)
    """Every commit and request, as `Case.kill` names it, and what was stored or sent."""


SITUATIONS = {
    "restarted with a person's write to come": "a restart forgets a person's write",
    "restarted with a change to come": "a restart takes a change in flight as settled",
    "withdrawn with a change to come": "a withdrawn description releases a register",
    "withdrawn while changed": "a withdrawn description releases a restoration",
    "skipped with a change to come": "a report ends what may still come",
    "unread long after a release with a change to come": "ready with a restoration not known",
    "a change landed over someone else's": "a late change stands over someone else's",
    "someone else's same value with a change to come": "a matching value ends a request",
    "activated with a release to come": "a late release undoes a newer activation",
    "a change landed after its restoration": "a late change stands after a restoration",
    "written over what a person's write was to come to": "a planner's change during a write",
    "taken out of Active and cut short": "a change of mode cut short restores nothing",
    "taken out of Active with the audit log failing": "an audit failure stops a restoration",
    "two changes of mode at once": "one change of mode undoes another",
    "taken out of Active with a request on its way": "sent after Off",
    "kept with a change to come": "keeping a change drops a live claim",
    "Active again before it was restored": "an old restoration undoes a new decision",
    "restarted out of Active, still changed": "a restart leaves a block nobody wants",
    "protection needs a release that is held up": "a block outlives the need for protection",
    "an older warm reading told after a cold one": "old evidence ends protection",
    "the gateway restores over something newer": "a restoration under way undoes a newer write",
    "killed with storage down": "what was learned or done since is lost",
}
"""Each thing that has gone wrong before, as what must come about for it to go wrong again: what a
search never reached, it says nothing of."""


class _Alive:
    """The database, as one run of Thermaestro has it: nothing more is stored once it is killed."""

    def __init__(self, life: "Life", db: Database) -> None:
        self._life, self._db = life, db
        self.dead = False

    def __getattr__(self, name: str) -> Any:
        found = getattr(self._db, name)
        if name not in ("run", "get", "all", "put", "update", "delete"):
            return found

        async def call(*args: Any, **kwargs: Any) -> Any:
            if self.dead:
                raise asyncio.CancelledError
            self._life.storage_fails()
            result = await found(*args, **kwargs)
            if name in ("run", "put", "update", "delete"):
                self._life.comes_to("commit", _stored(name, args))
                if self.dead:
                    raise asyncio.CancelledError
            return result

        return call


def _stored(name: str, args: tuple[Any, ...]) -> str:
    """What a use of the database is for, by the name of what it stores or of who stores it."""
    what = args[0] if args else None
    if name == "run":
        return getattr(what, "__qualname__", type(what).__name__)
    return f"{name} {what.__name__ if isinstance(what, type) else type(what).__name__}"


class _Audit:
    def __init__(self, life: "Life") -> None:
        self._life = life

    async def record(self, who: str, action: str, **said: Any) -> None:
        self._life.recorded(action, said.get("outcome"), said.get("details") or {})
        await asyncio.sleep(0)
        if self._life.audit == "once":
            self._life.audit = "ok"
            raise OSError("the audit log couldn't be written")


ROUNDS = 400_000
"""The most rounds of the event loop a run may take: several times what the longest needs. Counted,
not timed, so a run that never ends is found the same way on any computer."""


ENDLESS = ("I17", "something goes on forever, with no time passing")


class Endless(Exception):
    """A run used up its rounds: something goes on forever."""


class _Loop(VirtualLoop):
    """What is handed to a thread is done at once, and answered a moment later: how much later is
    drawn for the step it belongs to, so other things come in between, the same ones each time."""

    def __init__(self, virtual: VirtualClock, seed: int) -> None:
        super().__init__(virtual)
        self._seed = seed
        self._drawn: dict[str, random.Random] = {}
        self.rounds = 0
        self.worked: Callable[[], None] = lambda: None
        """Called as soon as work handed to a thread is done, before anyone hears of it."""

    def _run_once(self) -> None:
        self.rounds += 1
        if self.rounds > ROUNDS:
            raise Endless(f"still going after {ROUNDS} rounds, {self.clock.elapsed:.0f} s in")
        super()._run_once()  # type: ignore[misc]

    def call_later(  # type: ignore[override]
        self, delay: float, *args: Any, **kwargs: Any
    ) -> asyncio.TimerHandle:
        """A wait shorter than the clock can count would never pass: a real one's always does."""
        return super().call_later(max(delay, 2 / TICK) if delay > 0 else delay, *args, **kwargs)

    def run_in_executor(  # type: ignore[override]
        self, executor: Any, func: Callable[..., Any], *args: Any
    ) -> asyncio.Future[Any]:
        future = self.create_future()
        result, error = None, None
        try:
            result = func(*args)
        except Exception as e:  # noqa: BLE001 - given to whoever waits
            error = e
        self.worked()

        def answer() -> None:
            if future.done():
                return
            if error is not None:
                future.set_exception(error)
            else:
                future.set_result(result)

        step = _STEP.get()
        rng = self._drawn.setdefault(step, random.Random(f"{self._seed} {step}"))
        self.call_later(rng.choice((0.0, 0.001, 0.02)), answer)
        return future


class _Errors(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.ERROR)
        self.found: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        error = record.exc_info[1] if record.exc_info else None
        if error is not None and not isinstance(error, ConnectionError):
            self.found.append(f"{type(error).__name__}: {error}")


@dataclass(eq=False)
class _Made:
    """A request, and whose it is: what is said of a request is held against that one alone, never
    against another that was alike."""

    op: Sent
    calls: tuple[object, ...]
    """What it was handed to the plugin's connection in: the task, and each call to the write path
    under way in it."""
    handed: float
    """When it did. From then on it is out of Thermaestro's hands."""
    said: set[str] = field(default_factory=set)
    """Where what became of it has been said: to who asked, in the log, as stored, or of a whole
    restoration."""


class _Core:
    """Thermaestro's end of a connection to the plugin, noting who hands over what."""

    def __init__(self, end: Endpoint, life: "Life") -> None:
        self._end, self._life = end, life
        self.receive, self.close = end.receive, end.close

    async def send(self, message: Message) -> None:
        if isinstance(message, Act | Write):
            calls = (asyncio.current_task(), *_CALLS.get())
            self._life.handed[id(message)] = (message, calls, clock.time())
        await self._end.send(message)


class _Executor(Executor):
    """The write path, with what is said in a call to it held against what was sent in that call:
    one task makes many, and one cut short leaves requests of which nothing was said."""


def _in_a_call(name: str) -> Callable[..., Coroutine[Any, Any, Any]]:
    async def called(self: Executor, *args: Any, **kwargs: Any) -> Any:
        with _call():
            return await getattr(Executor, name)(self, *args, **kwargs)

    return called


for _name, _method in list(vars(Executor).items()):
    if inspect.iscoroutinefunction(_method) and not _name.startswith("_"):
        setattr(_Executor, _name, _in_a_call(_name))


@contextlib.contextmanager
def _call() -> Iterator[None]:
    token = _CALLS.set((*_CALLS.get(), object()))
    try:
        yield
    finally:
        _CALLS.reset(token)


def _here() -> object:
    """The innermost call under way, or the task where there is none."""
    return (asyncio.current_task(), *_CALLS.get())[-1]


@dataclass
class Life:
    """A device's life, with one run of Thermaestro after the other."""

    db: Database
    folder: Path
    world: World
    case: Case
    broken: list[Broken] = field(default_factory=list)
    blind_spots: list[Broken] = field(default_factory=list)
    situations: set[str] = field(default_factory=set)
    asking: list[asyncio.Task[Any]] = field(default_factory=list)
    since: dict[Any, float] = field(default_factory=dict)
    modes: dict[str, tuple[str, float]] = field(default_factory=dict)
    """The mode stored for each, and since when."""
    required: dict[str, float] = field(default_factory=dict)
    """What was asked to be restored though it is in Active, and since when."""
    wanted: dict[str, Step] = field(default_factory=dict)
    """The planner's latest decision on each, where nothing has come after it."""
    storage: str = "ok"
    audit: str = "ok"
    faults: bool = False
    asked_modes: dict[str, str] = field(default_factory=dict)
    silent: float = 0.0
    planning: bool = True
    at: int = START_UP
    """The step it is at."""
    counted: dict[str, int] = field(default_factory=dict)
    """How many commits and requests there were since then."""
    points: list[Point] = field(default_factory=list)
    changes: int = -1
    armed: bool = False
    """Whether it may be killed: once it is up, until everything is to work again."""
    began: float = 0.0
    handed: dict[int, tuple[Message, tuple[object, ...], float]] = field(default_factory=dict)
    """Requests on their way to the plugin: in what each was handed over, and when."""
    made: list[_Made] = field(default_factory=list)
    reported: dict[str, list[tuple[str, Any, str | None]]] = field(default_factory=dict)
    """Each report of the gateway's on each setting that the audit log hasn't told of yet: what it
    did, what it found, and when."""
    acts: int = 0
    """The last of the stored results looked at."""
    changing: list[tuple[str, str]] = field(default_factory=list)
    """Changes of mode under way."""
    asked_at: dict[str, float] = field(default_factory=dict)
    unexplained: list[tuple[str, str, Landed, float]] = field(default_factory=list)
    decided: dict[str, list[tuple[float, int | None]]] = field(default_factory=dict)
    """Each setting's decisions: when, and what it is to have by them."""
    price: str = "even"
    pause: str | None = None
    pausing: str = ""
    """The last pause asked for, stored or not."""
    protect: dict[str, float] = field(default_factory=dict)
    """What Thermaestro was told that needs the block gone (`minimum`, `pause`), and since when."""
    cooled: float | None = None
    """Since when the tank is below its minimum, whoever knows."""
    owed: dict[str, float] = field(default_factory=dict)
    trouble: float = math.inf
    """When something last was in the way of a restoration, or one took longer than it should."""
    plain: bool = False
    """The planner has done its part: only its looking goes on."""

    def __post_init__(self) -> None:
        self.turn = asyncio.Lock()
        self.world.arrivals.append(self._arrives)
        self.kills: set[asyncio.Task[None]] = set()

    def broke(self, invariant: str, how: str) -> None:
        if (invariant, how) not in self.broken:
            self.broken.append((invariant, how))

    def unseen(self, invariant: str, how: str, change: Landed) -> None:
        """Broken on the device by `change`, though Thermaestro acted as if it hadn't been."""
        self.unexplained.append((invariant, how, change, clock.time()))

    def explain(self) -> None:
        """Why each went unseen. One Thermaestro was shown in time is a plain fault."""
        world = self.world
        for invariant, how, change, at in self.unexplained:
            log = [e.t for e in world.reality.log if e.register == change.register]
            end = min([at, *(t for t in log if t > change.t)])  # no reading shows it after that
            could = world.could_be_read(change.register, change.t, end)
            asked = any(change.t <= t < end and r == change.register for t, r in world.asked)
            why = why_unseen(change, at, world.knowledge, could, asked)
            if why == MISREAD:
                self.broke(invariant, f"{how}: {why}")
            elif (spot := (invariant, f"{how}: {why}")) not in self.blind_spots:
                self.blind_spots.append(spot)

    # --- Thermaestro's runs -----------------------------------------------------------------

    async def begin(self) -> None:
        self.alive = _Alive(self, self.db)
        db, audit = cast(Database, self.alive), cast(AuditLog, _Audit(self))
        self.values = Values(db)
        self.plugin = Connected(self.world)
        self.host = PluginHost(
            db=db,
            secrets=SecretStore(self.folder / "secrets.json"),
            values=self.values,
            audit=audit,
            factories={"settingfake": lambda c: self.plugin},
            backoff_s=(0.5, 2.0),
        )
        self.executor = _Executor(db, self.host, self.values, audit, watchdog_s=WATCHDOG_S)
        self.began = clock.time()
        await self.executor.listen()
        await self.host.start()
        await self.executor.start()
        self.trouble = clock.time()
        if self.case.planner:
            await self._plans(db, audit)
        self.rounds = asyncio.ensure_future(self._rounds())

    async def _plans(self, db: Database, audit: AuditLog) -> None:
        """The planner itself, on a house with this one tank."""
        house = Capabilities(tanks=frozenset({TANK}), block=frozenset({TANK}), prices=True)
        self.intents = Intents(db, audit, capabilities=lambda: house)

        async def refreshed() -> None:
            return None

        self.planner = Planner(
            db,
            self.values,
            self.host,
            self.executor,
            self.intents,
            cast(Any, SimpleNamespace(capabilities=house, refresh=refreshed)),
            audit,
            prices=self._prices,
        )

    async def moved_in(self) -> None:
        """What the household wants, asked once."""
        if self.case.planner:
            now = clock.now()
            for intent in (
                kinds.hot_water_minimum(TANK, LEAST, principal=WHO, created=now),
                kinds.priority_order(order=PRIORITY_ORDER, price=True, principal=WHO, created=now),
            ):
                verdict = await self.intents.create(intent, granted=EVERYTHING)
                assert verdict.accepted, verdict.messages

    async def _prices(self, now: datetime) -> list[Price]:
        """Even, but for the hours now."""
        first = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=20)
        here = {"high": 2.5, "low": 0.2, "even": 1.0}[self.price]
        out = []
        for i in range(4 * 44):
            start = first + i * SLOT
            near = now - SLOT < start < now + timedelta(hours=4)
            out.append(Price(start, here if near else 1.0 + 0.01 * (i % 7)))
        return out

    async def _rounds(self) -> None:
        """The planner, as far as it matters: there, and having looked."""
        while True:
            await asyncio.sleep(CHECK_S)
            if not self.planning:
                continue
            if self.case.planner and not self.plain:
                with contextlib.suppress(Exception):  # as its own loop: it looks again next time
                    await self.planner.check()
                continue
            with contextlib.suppress(sqlite3.OperationalError, OSError):
                await self.executor.confirm_blocks()
                self.executor.manages({BLOCK})
                self.executor.heartbeat()

    async def end(self, *, killed: bool) -> None:
        self.alive.dead = self.alive.dead or killed
        me = asyncio.current_task()
        tasks = [t for t in (*self.asking, self.rounds) if t is not me]
        self.asking = []
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if not killed:
            with contextlib.suppress(Exception):
                since = len(self.made)
                async with asyncio.timeout(30.0):
                    self._judge_results(await self.executor.stopping("stopping"), since)
        await self.executor.stop()
        await self.host.stop()
        self.changing = []

    async def restart(self, *, killed: bool) -> None:
        async with self.turn:
            self._note_restart()
            if killed and self.storage == "down":
                self.situations.add("killed with storage down")
            await self.end(killed=killed)
            if killed:
                self.world.knowledge.killed(clock.time(), STORED_S)
            storage, self.storage = self.storage, "ok"  # it can't start without
            for key in [k for k in self.since if k[0] == "I9"]:
                del self.since[key]
            await self.begin()
            self.storage = storage

    def comes_to(self, what: str, there: str) -> None:
        """A commit or a request: whether this is where it is killed."""
        if not self.armed:
            return
        self.counted[what] = n = self.counted.get(what, 0) + 1
        self.points.append((what, self.at, n, there))
        if not self.alive.dead and self.case.kill == (what, self.at, n):
            self.alive.dead = True
            task = asyncio.get_running_loop().create_task(self.restart(killed=True))
            self.kills.add(task)

    def storage_fails(self) -> None:
        if self.storage != "ok":
            if self.storage == "once":
                self.storage = "ok"
            raise sqlite3.OperationalError("the database couldn't be written")

    def look(self) -> None:
        """What is in the database, as soon as it is: whoever stored it may never hear."""
        changes = self.db._connection.total_changes
        if changes != self.changes:
            self.changes = changes
            row = self.db._connection.execute(
                "SELECT body FROM config WHERE kind = ? AND id = ''", (Control.kind,)
            ).fetchone()
            self.modes_stored(Control.model_validate_json(row[0]) if row else Control())
            self.results_stored()
            self.pause_stored()

    def pause_stored(self) -> None:
        """A pause is in force from when it is stored, whoever hears of it."""
        paused = self.db._connection.execute(
            "SELECT 1 FROM intents WHERE id = ? AND ended IS NULL", (self.pausing,)
        ).fetchone()
        if paused is None:
            self.protect.pop("pause", None)
        else:
            self.protect.setdefault("pause", clock.time())

    def results_stored(self) -> None:
        rows = self.db._connection.execute(
            "SELECT rowid, setting, op, outcome FROM acts WHERE rowid > ? ORDER BY rowid",
            (self.acts,),
        ).fetchall()
        for self.acts, name, kind, outcome in rows:
            self._judge_outcome(outcome, self._mine("stored", name, kind))

    def modes_stored(self, control: Control) -> None:
        now = clock.time()
        for ref in REFS:
            mode = control.settings.get(ref, "off")
            if self.modes.get(ref, ("off", 0.0))[0] != mode:
                self.modes[ref] = (mode, now)

    def mode(self, ref: str) -> str:
        return self.modes.get(ref, ("off", 0.0))[0]

    # --- What happens ---------------------------------------------------------------------

    def ask(self, coro: Coroutine[Any, Any, Any]) -> None:
        self.asking = [t for t in self.asking if not t.done()]
        self.asking.append(asyncio.ensure_future(coro))

    async def step(self, what: str, *args: Any) -> None:
        try:
            await self._step(what, *args)
        except asyncio.CancelledError:
            if not self.kills:
                raise  # it wasn't the kill that struck here
            await asyncio.gather(*self.kills, return_exceptions=True)

    async def _step(self, what: str, *args: Any) -> None:
        if what == "rest":
            await asyncio.sleep(args[0])
            return
        if what in ("stop", "kill"):
            await self.restart(killed=what == "kill")
            return
        async with self.turn:
            await getattr(self, "_" + what.replace(" ", "_"))(*args)

    async def _act(self, ref: str, op: Any, value: int | None) -> None:
        self.required.pop(ref, None)
        self.wanted[ref] = ("act", ref, op, value)
        self.ask(self._acted(ref, op, value))

    async def _acted(self, ref: str, op: Any, value: int | None) -> Any:
        holds = {"activate": BLOCKED, "start": STARTED}.get(op, value)
        self.decided.setdefault(ref, []).append((clock.time(), holds))
        done = await self._asks(ref, op, value)
        if done.outcome == "unchanged" and self.mode(ref) == "control" and op != "release":
            found = self.world.knowledge.possible(REGISTER[ref], clock.time())
            if found != {holds}:
                self.broke("I10", f"{op} left out as unnecessary, on what doesn't show it")
        return done

    async def _asks(self, ref: str, op: Any, value: int | None) -> Any:
        """The one way anything here asks for a change: no answer goes unjudged."""
        params: dict[str, Any] = {} if value is None else {"value": value}
        since = len(self.made)
        done = await self.executor.act(ref, op, params, who="planner", protecting=True)
        self._judge_outcome(done.outcome, self._mine("returned", ref, op, since))
        return done

    async def _write(self, register: str, value: int) -> None:
        for ref in REFS:
            if REGISTER[ref] == register:
                self.wanted.pop(ref, None)
        self.ask(self._written(register, value))

    async def _written(self, register: str, value: int) -> Any:
        since = len(self.made)
        done = await self.executor.write("dev", f"hp1/{register}", value, who="anna")
        self._judge_outcome(done.outcome, self._mine("returned", register, "write", since))
        return done

    async def _restored(self, why: str, refs: list[str]) -> None:
        since = len(self.made)
        self._judge_results(await self.executor.restore(why, refs), since)

    def _judge_results(self, results: dict[str, Any], since: int) -> None:
        for ref, done in results.items():
            self._judge_outcome(done.outcome, self._mine("returned", ref, None, since))

    def _mine(self, where: str, name: str, kind: str | None, since: int = 0) -> list[Sent]:
        """The requests what is said `where` now can be of: handed over in the call that says it,
        since `since`, and not said there before. None, where nothing was handed over: then no
        reading or answer of another speaks for it."""
        here, end = _here(), name.rpartition("/")[2]
        mine = [
            m
            for m in self.made[since:]
            if here in m.calls
            and where not in m.said
            and (end in m.op.registers if m.op.by == PERSON else f"dev:{m.op.by}" == name)
            and kind in (None, m.op.kind)
        ]
        for m in mine:
            m.said.add(where)
        return [m.op for m in mine]

    def _judge_outcome(self, outcome: str, mine: list[Sent]) -> None:
        """What is said became of a request, wherever it is said, both ways: done, and not."""
        self._judge_claim(outcome, mine)
        if outcome in NOT_DONE and any(o.final not in ("device_refused", "dropped") for o in mine):
            self.broke("I15", f"said to be {outcome}, and it may have been done")
        if outcome == "device_refused" and not any(o.final == outcome for o in mine):
            self.broke("I15", f"said to be {outcome}, and nothing told to Thermaestro shows it")

    def recorded(self, action: str, outcome: str | None, details: dict[str, Any]) -> None:
        """What the audit log is told, of the write path's own requests too."""
        if outcome is None:
            return
        if action == "setting.restore":
            self._judge_restoration(outcome, details)
        elif action in ("setting.act", "device.write"):
            self._judge_outcome(outcome, self._mine("log", details["setting"], details["op"]))
        elif action == "setting.failsafe":
            said = (outcome, details["found"], details["triggered"])
            reports = self.reported.get(details["setting"], [])
            if said in reports:
                reports.remove(said)  # one entry for each
            else:
                self.broke("I15", "the gateway said to have done what it didn't report")
        elif action == "setting.lapsed":
            readings = self.world.knowledge.readings.get(REGISTER[details["setting"]], [])
            last = max(readings, key=lambda r: (r.observed, r.told), default=None)
            if last is None or last.shows(BLOCKED) != (outcome == "activated"):
                self.broke("I15", "a block said to be as it wasn't read to be")

    def _judge_restoration(self, outcome: str, results: dict[str, str]) -> None:
        """What it says of a restoration, of each setting's and as a whole, both ways: by the
        registers its settings last wrote."""
        for ref, said in results.items():
            self._judge_outcome(said, self._mine("whole", ref, None))
        known, reality = self.world.knowledge, self.world.reality
        registers = {
            [o for o in known.sent if f"dev:{o.by}" == ref][-1].registers[0]
            for ref in results
            if any(f"dev:{o.by}" == ref for o in known.sent)
        }
        owed = [r for r in registers if known.unsettled(r) or reality.ours(r)]
        if outcome == "ok" and owed:
            self.broke("I15", "a restoration said to be done, and it isn't, or isn't known to be")
        if outcome == "failed" and set(results.values()) == {"verified"} and not owed:
            self.broke("I15", "a restoration said to have failed, and it is done")

    def _judge_claim(self, outcome: str, mine: list[Sent]) -> None:
        """Said to be done, or accepted, it takes what shows it: its plugin's word, or a reading
        taken since. `mine`: the requests it may be said of."""
        if outcome not in ("verified", "awaiting_effect", "unverifiable", "not_retained"):
            return
        known, reality = self.world.knowledge, self.world.reality

        def shown(op: Sent, *, otherwise: bool = False) -> bool:
            readings = known.readings.get(op.registers[0], [])
            return _shown(op, readings, otherwise=otherwise)

        live = [o for o in mine if o.final not in ("device_refused", "dropped")]
        accepted = [o for o in live if o.final == "device_accepted"]
        if outcome == "verified":
            so = any(shown(o) for o in live)
        elif outcome == "not_retained":
            so = any(shown(o, otherwise=True) for o in accepted)
        elif outcome == "awaiting_effect":
            so = bool(accepted)
        else:  # it claims only that it was sent, and wasn't refused
            so = bool(live)
        if not so:
            self.broke("I15", f"said to be {outcome}, and nothing told to Thermaestro shows it")
        elif outcome == "verified" and not any(
            o.value is None or reality.had(o.registers[0], o.value, o.t) for o in live
        ):
            self.broke("I15", "said to be verified, and the device never had it")

    async def _mode(self, ref: str, mode: Any) -> None:
        if mode == "control":
            if self.mode(ref) != "control" and self.world.reality.ours(REGISTER[ref]):
                self.situations.add("Active again before it was restored")
        else:
            self.required.pop(ref, None)
            self.wanted.pop(ref, None)
            if any(not t.done() for t in self.asking):
                self.situations.add("taken out of Active with a request on its way")
            if self.audit != "ok" and self.world.reality.ours(REGISTER[ref]):
                self.situations.add("taken out of Active with the audit log failing")
        self.asked_modes[ref], self.asked_at[ref] = mode, clock.time()
        self.ask(self._mode_set(ref, mode))

    async def _mode_set(self, ref: str, mode: Any) -> None:
        now = (ref, mode)
        self.changing.append(now)
        others = [r for r, _ in self.changing if r != ref]
        if others:
            self.situations.add("two changes of mode at once")
        try:
            await self.executor.set_mode(ref, mode, who="anna")
        except asyncio.CancelledError:
            if mode != "control" and self.world.reality.ours(REGISTER[ref]):
                self.situations.add("taken out of Active and cut short")
            raise
        finally:
            if now in self.changing:
                self.changing.remove(now)
        again = [m for r, m in self.changing if r == ref]
        stored = (await self.db.get(Control) or Control()).settings.get(ref, "off")
        if not again and stored != mode and self.asked_modes.get(ref) == mode:
            self.broke("I13", f"{ref} was set to {mode}, and is {stored}")

    async def _modes_at_once(self, ref: str) -> None:
        """Two people at the Control page."""
        other = BLOCK if ref == OFFSET else OFFSET
        await self._mode(ref, "off")
        await self._mode(other, "control")
        await self._confirm(ref)

    async def _confirm(self, ref: str) -> None:
        self.ask(self.executor.confirm_off(ref, ["the schedule"], who="anna"))

    async def _protect(self, ref: str) -> None:
        """What a decision to protect something asks for: as it was found, whatever was decided."""
        self.wanted.pop(ref, None)
        self.required[ref] = clock.time()
        self.ask(self._restored("protecting", [ref]))

    async def _take(self, ref: str) -> None:
        """Another setting over the same register, in Active and changed."""
        await self._mode(ref, "control")
        await asyncio.sleep(0.2)
        await self._act(ref, "set", OURS[ref][0])

    async def _cancel(self) -> None:
        for task in self.asking[-1:]:
            task.cancel()

    async def _cut(self) -> None:
        self.plugin.cut()

    async def _fate(self, how: str, after: float) -> None:
        self.world.fated = Fated(how, after)

    async def _read(self, how: str) -> None:
        self.world.read_as(how)

    async def _choose(self, ref: str, value: int) -> None:
        self.ask(self._chosen(ref, value))

    async def _chosen(self, ref: str, value: int) -> None:
        """A person chooses what a setting goes back to."""
        register, reality = REGISTER[ref], self.world.reality
        if await self.executor.set_baseline(ref, value, who="anna") is not None:
            return
        self.world.knowledge.told_choice(register, value, clock.time())
        last = next((e for e in reversed(reality.log) if e.register == register), None)
        changed = last is not None and f"dev:{last.by}" == ref and reality.ours(register)
        choice = Landed(clock.time(), register, value, PERSON)
        if changed and not self._to_come(register):
            reality.chosen.append(choice)
        else:  # nothing to restore yet, or a restoration is on its way already
            reality.choices.append(choice)

    async def _top(self, value: float) -> None:
        self.world.top_is(value)
        self.cooled = None if value > LEAST else (self.cooled or clock.time())

    async def _late_top(self, age: float) -> None:
        """What the tank had `age` seconds ago is told only now."""
        knowledge = self.world.knowledge
        if not await self.plugin.tell_late(age):
            return
        last = knowledge.readings[TOP][-1].value
        if last is not None and last > LEAST and knowledge.below_since(TOP, LEAST) < math.inf:
            self.situations.add("an older warm reading told after a cold one")

    async def _price(self, price: str) -> None:
        """A slot begins, with this price."""
        self.price = price
        self.planner._priced = self.planner._last_slot = None

    async def _pause(self) -> None:
        if self.pause is None:
            now = clock.now()
            paused = kinds.control_paused(now + timedelta(hours=9), principal=WHO, created=now)
            self.pausing = paused.id
            with contextlib.suppress(sqlite3.OperationalError, OSError):
                verdict = await self.intents.create(paused, granted=EVERYTHING)
                assert verdict.accepted, verdict.messages
            await self._pauses(paused.id)

    async def _resume(self) -> None:
        if self.pause is not None:
            with contextlib.suppress(sqlite3.OperationalError, OSError):
                await self.intents.end(self.pause, who=WHO, granted=EVERYTHING)
            await self._pauses(self.pause)

    async def _pauses(self, id: str) -> None:
        """Whether that pause is in force, as stored: what was said of it may have failed."""
        found = await Intents(self.db, cast(Any, None)).all()
        self.pause = id if any(i.id == id for i in found) else None

    def _needed_since(self) -> float:
        """Since when protection is known to need the block gone, now: by a pause stored, or by a
        tank read to be too cold, and not read to be warmer since."""
        self.protect.pop("minimum", None)
        if (cold := self.world.knowledge.below_since(TOP, LEAST)) < math.inf:
            self.protect["minimum"] = cold
        return min(self.protect.values(), default=math.inf)

    async def _withdraw(self, path: str) -> None:
        if self.world.settings.pop(path, None) is not None:
            register = REGISTER[f"dev:{path}"]
            if self._to_come(register):
                self.situations.add("withdrawn with a change to come")
            if self.world.reality.ours(register):
                self.situations.add("withdrawn while changed")
            await self.plugin.tell(Described(complete=False, removed=(path,)))

    async def _describe(self, path: str) -> None:
        await self._describes(path, moved=False)

    async def _move(self, path: str) -> None:
        await self._describes(path, moved=True)

    async def _describes(self, path: str, *, moved: bool) -> None:
        setting = self.world.original[path]
        if moved and setting.kind == "setting":
            verify = setting.verify.model_copy(update={"point": f"hp1/{R_CURVE}"})
            setting = setting.model_copy(update={"touches": (R_CURVE,), "verify": verify})
        if self.world.settings.get(path) != setting:
            self.world.settings[path] = setting
            await self.plugin.tell(Described(complete=False, settings=(setting,)))

    async def _other(self, register: str, value: int, seen: str) -> None:
        if any(o.value == value for o in self._to_come(register)):
            self.situations.add("someone else's same value with a change to come")
        self.world.lands(register, value, OTHER)
        for ref in REFS:
            if REGISTER[ref] == register:
                self.wanted.pop(ref, None)
        if seen == "told":
            message = ForeignWrite(t=clock.now(), unit="hp1", datapoint=register, value=value)
            if await self.plugin.tell(message):
                self.world.wire.foreign(message, clock.time())

    async def _report(self, ref: str, outcome: Any) -> None:
        """What the gateway's fail-safe timeout did: found someone else's value and left it,
        restored the setting, or was refused."""
        register, found = REGISTER[ref], None
        if outcome == "skipped":
            found = {R_OFFSET: -2, R_START: 42}[register]
            await self._other(register, found, "unseen")
            if self._to_come(register):
                self.situations.add("skipped with a change to come")
        elif outcome == "restored" and not self.world.puts_back(ref):
            return  # it finds nothing of this setting's to restore, and reports nothing
        now = clock.now()
        if outcome != "refused":
            self.wanted.pop(ref, None)
        report = FailsafeTriggered(
            t=now, setting=ref.partition(":")[2], outcome=outcome, found=found, triggered=now
        )
        await self._reports(ref, report)

    async def _reports(self, ref: str, report: FailsafeTriggered) -> bool:
        when = report.triggered.isoformat() if report.triggered else None
        this = (report.outcome, report.found, when)
        reports = self.reported.setdefault(ref, [])
        reports.append(this)
        told = await self.plugin.tell(report)
        if told:
            self.world.wire.failsafe(report, REGISTER[ref], clock.time())
        elif this in reports:
            reports.remove(this)
        return told

    async def _late_report(self, ref: str, after: float, how: str) -> None:
        """The gateway restored the setting now, and says so only `after` a while, whoever is there
        by then: with when it did (`timed`), or not (`untimed`), or that it may have written another
        value it was sent before as well (`either`)."""
        if not self.world.puts_back(ref):
            return
        self.wanted.pop(ref, None)
        triggered, value = clock.now(), self.world.reality.value(REGISTER[ref])

        async def later() -> None:
            await asyncio.sleep(after)
            while not await self._reports(
                ref,
                FailsafeTriggered(
                    t=clock.now(),
                    setting=ref.partition(":")[2],
                    outcome="restored",
                    triggered=None if how == "untimed" else triggered,
                    put=[CHOSEN.get(ref, 44), value] if how == "either" else None,
                ),
            ):
                await asyncio.sleep(1.0)

        task = asyncio.ensure_future(later())
        self.world.doing.add(task)
        task.add_done_callback(self.world.doing.discard)

    async def _unclear_skip(self, ref: str) -> None:
        """The gateway found someone else's value and left it, and doesn't say when."""
        register = REGISTER[ref]
        found = {R_OFFSET: -2, R_START: 42}[register]
        await self._other(register, found, "unseen")
        path = ref.partition(":")[2]
        await self._reports(
            ref, FailsafeTriggered(t=clock.now(), setting=path, outcome="skipped", found=found)
        )

    async def _under_way(self, ref: str, after: float) -> None:
        """The gateway has found the setting's value and is going to restore it. It does so `after`
        a while, whatever came in between, and says nothing of it before."""
        value, register = self.world.to_put_back(ref), REGISTER[ref]
        if value is None:
            return
        self.wanted.pop(ref, None)
        before = len([e for e in self.world.reality.log if e.register == register])

        async def later() -> None:
            await asyncio.sleep(after)
            if len([e for e in self.world.reality.log if e.register == register]) > before:
                self.situations.add("the gateway restores over something newer")
            self.world.puts_back(ref, value)
            now, path = clock.now(), ref.partition(":")[2]
            report = FailsafeTriggered(t=now, setting=path, outcome="restored", triggered=now)
            while not await self._reports(ref, report):
                await asyncio.sleep(1.0)

        task = asyncio.ensure_future(later())
        self.world.doing.add(task)
        task.add_done_callback(self.world.doing.discard)

    async def _storage(self, how: str) -> None:
        self.storage, self.faults = how, True

    async def _audit(self, how: str) -> None:
        self.audit, self.faults = how, True

    async def _planner(self, there: bool) -> None:
        if self.planning and not there:
            self.silent = clock.time()
        self.planning = there

    async def _keep(self, ref: str) -> None:
        self.ask(self._kept(ref))

    async def _kept(self, ref: str) -> str | None:
        """Someone keeps the change a setting was released for, as it is shown to them."""
        executor: Any = self.executor
        if hasattr(executor, "change"):
            shown = executor.change(ref)
        else:
            claim = executor.claims.get(ref)
            shown = claim.drift if claim is not None else None
        if shown is None:
            return None
        if self._to_come(REGISTER[ref]):
            self.situations.add("kept with a change to come")
        kept: str | None = await executor.accept_drift(ref, shown, who="anna")
        if kept is None and self.world.knowledge.unsettled(REGISTER[ref]):
            self.broke("I18", "a change kept while one of Thermaestro's isn't settled")
        return kept

    async def _forget(self) -> None:
        self.ask(self.executor.forget())

    # --- What must hold ---------------------------------------------------------------------

    def _to_come(self, register: str) -> list[Sent]:
        now = clock.time()
        return [o for o in self.world.knowledge.on(register) if o.may_come(now)]

    def _arrives(self, op: Sent, request: Message) -> None:
        """Judged as it comes in, before anything becomes of it."""
        _, calls, handed = self.handed.pop(id(request))
        self.made.append(_Made(op, calls, handed))
        now, reality, knowledge = clock.time(), self.world.reality, self.world.knowledge
        for register in op.registers:
            for other in self._to_come(register):
                if other is op:
                    continue
                if other.by != op.by or op.by == PERSON:
                    self.broke("I4", f"{_who(op.by)} sent while {_whose(other.by)} may still come")
                    if other.by == PERSON:
                        self.situations.add("written over what a person's write was to come to")
                else:
                    self.broke(
                        "I4", f"{_which(op)} sent while {_which(other)} of its own may still come"
                    )
            held = {o.by for o in knowledge.unsettled(register)}
            if reality.ours(register):
                last = next(e for e in reversed(reality.log) if e.register == register)
                held.add(last.by)
            if register != R_BOOST and held - {op.by, GATEWAY}:
                self.broke("I3", f"{_who(op.by)} sent to a register another setting must restore")
            if op.by != PERSON:
                self._arrives_from_a_setting(op, register, now, handed)
        self.comes_to("sent", f"{op.kind} {op.by}")

    def _arrives_from_a_setting(self, op: Sent, register: str, now: float, handed: float) -> None:
        ref = f"dev:{op.by}"
        mode, since = self.modes.get(ref, ("off", 0.0))
        before = self.decided.get(ref, [])
        if op.changes and before and before[-1][1] != op.value and now - before[-1][0] > 0.5:
            older = any(value == op.value for _, value in before)
            if older and not op.restores:
                self.broke("I4", "a decision sent after a later one had replaced it")
        if op.changes and ref == BLOCK and self.case.planner and handed > self._needed_since():
            # One handed over before may still land: it is found and undone. This is a new one.
            self.broke("I20", "blocked anew, with protection known to need it gone")
        restored = op.restores and op.value is not None
        if restored and op.value is not None:
            self.world.reality.goes_back_to(register, op.value)
        rightful = [e.value for e in self.world.reality.rightful(register)]
        if restored and op.value not in rightful:
            self.broke("I12", "the value restored is one Thermaestro set")
        elif op.changes and mode != "control" and now - max(since, self.asked_at.get(ref, 0)) > 0.5:
            self.broke("I13", f"changed though it is in {mode}")
        if op.changes and self.storage == "down":
            self.broke("I19", "changed with nothing stored of it")
        if op.changes and any(not o.changes and o.value is None for o in self._to_come(register)):
            self.situations.add("activated with a release to come")
        if restored and op.value in rightful:
            right = allowed(self.world.reality, self.world.knowledge, register)
            newest = self.world.reality.rightful(register)[-1]
            if op.value not in right and now - newest.t > STORED_S:
                self.broke(*self._obsolete(newest))
            elif op.value != newest.value:
                self.unseen("I6", "someone else's change undone by an older value", newest)

    @staticmethod
    def _obsolete(newest: Landed) -> Broken:
        if newest.by == PERSON:
            return "I5", "a person's change undone by an older value"
        return "I6", "someone else's change, shown to Thermaestro, undone by an older value"

    def _note_restart(self) -> None:
        for register in CONTESTED:
            for op in self._to_come(register):
                self.situations.add(
                    "restarted with a person's write to come"
                    if op.by == PERSON
                    else "restarted with a change to come"
                )
            refs = [ref for ref in REFS if REGISTER[ref] == register]
            if self.world.reality.ours(register) and all(self.mode(r) != "control" for r in refs):
                self.situations.add("restarted out of Active, still changed")

    def _must_restore(self, register: str) -> bool:
        """Whether it is to be as found now: nobody has it in Active, or what is in Active was
        asked to be restored and nothing decided since."""
        refs = [ref for ref in REFS if REGISTER[ref] == register]
        if register == R_CURVE:
            refs = [OFFSET, TWIN]
        silent = not self.planning and clock.time() - self.silent > WATCHDOG_S + 30
        active = [ref for ref in refs if self.mode(ref) == "control"]
        return all(ref in self.required or silent for ref in active)

    def _in_the_way(self, register: str) -> bool:
        world = self.world
        return (
            world.fated.how != "ok"
            or world.readable != "yes"
            or world.settings != world.original
            or self.storage != "ok"
            or any(o.may_come(clock.time()) for o in world.knowledge.on(register))
        )

    async def watch(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            if self.turn.locked():
                continue  # starting or stopping: there is nobody to ask
            for register in CONTESTED:
                self._watch(register)

    def _watch(self, register: str) -> None:
        world, executor = self.world, cast(Any, self.executor)
        ours, unsettled = world.reality.ours(register), world.knowledge.unsettled(register)
        self._note(register, ours, bool(unsettled))
        refs = [ref for ref in REFS if REGISTER[ref] == register]
        if register == R_CURVE:
            refs = [OFFSET, TWIN]
        if hasattr(executor, "standing"):
            found = all(executor.standing(ref) == "as_found" for ref in refs)
            self._lasts(
                "I8", "said to be as found, and is changed", register, found and ours, SOON_S
            )
            self._lasts(
                "I11",
                "said to be as found, with a change not known to be over",
                register,
                found and bool(unsettled),
                SOON_S,
            )
        must = self._must_restore(register)
        state = executor.readiness()
        self._watch_alarm(register, must and (ours or bool(unsettled)), state["unrestored"])
        self._lasts(
            "I9",
            "nothing said to be unrestored, long after it should have been",
            register,
            must and (ours or bool(unsettled)) and not state["unrestored"],
            OVERDUE_S,
        )
        self._lasts(
            "I7",
            "not restored, with nothing in the way",
            register,
            must and ours and not self._in_the_way(register),
            BOUND_S,
        )

        how = "left changed, and all Thermaestro was told rules that out"
        began = self.since.get(("I7", how, register), clock.time())
        self._lasts(
            "I7",
            how,
            register,
            must and ours and ruled_out(world.reality, world.knowledge, register, clock.time()),
            SOON_S,
            Landed(began, register, world.reality.value(register), OTHER),
        )
        if register == R_START and self.case.planner:
            self._watch_protection(ours and world.reality.value(R_START) == BLOCKED)

    def _watch_alarm(self, register: str, owed: bool, unrestored: int) -> None:
        """A restoration that goes as it should isn't said to have failed."""
        now = clock.time()
        if owed:
            if now - self.owed.setdefault(register, now) > ALARM_S:
                self.trouble = now
        else:
            self.owed.pop(register, None)
        if self.world.knowledge.unsettled(register) or self._in_the_way(register) or self.faults:
            self.trouble = now
        if unrestored and now - self.trouble > CALM_S:
            self.broke("I9", "said to be unrestored, with every restoration as it should be")

    def _watch_protection(self, blocked: bool) -> None:
        """Protection comes first: whatever was decided, asked or is on its way."""
        needed = self._needed_since() < math.inf and self.planning
        hindered = self._in_the_way(R_START) or self.faults
        self._lasts(
            "I20",
            "still blocked, though protection needs it gone and nothing is in the way",
            R_START,
            needed and blocked and not hindered,
            PROMPT_S,
        )
        if blocked and needed and hindered:
            self.situations.add("protection needs a release that is held up")
        if self.cooled is not None:
            self._lasts(
                "I20",
                "blocked with the tank below its minimum",
                R_START,
                blocked and "minimum" not in self.protect,
                PROTECTED_S,
                Landed(self.cooled, TOP, int(COOL), OTHER),
            )

    def _lasts(
        self,
        invariant: str,
        how: str,
        register: str,
        so: bool,
        most: float,
        unseen: Landed | None = None,
    ) -> None:
        key, now = (invariant, how, register), clock.time()
        if not so:
            self.since.pop(key, None)
        elif now - self.since.setdefault(key, now) > most:
            if unseen is None:
                self.broke(invariant, how)
            elif not any(u[:3] == (invariant, how, unseen) for u in self.unexplained):
                self.unseen(invariant, how, unseen)

    def _note(self, register: str, ours: bool, unsettled: bool) -> None:
        log = [e for e in self.world.reality.log if e.register == register]
        if ours and len(log) > 1 and log[-2].by == OTHER:
            self.situations.add("a change landed over someone else's")
        if ours and any(o.id > (log[-1].op or 0) and not o.changes for o in self._ours(register)):
            self.situations.add("a change landed after its restoration")
        released = bool(self.world.knowledge.changes.get(register))
        unread = unsettled and released and self.world.readable in ("no", "old")
        if unread and self._must_restore(register):
            key = ("situation", "unread", register)
            if clock.time() - self.since.setdefault(key, clock.time()) > OVERDUE_S:
                self.situations.add("unread long after a release with a change to come")

    def _ours(self, register: str) -> list[Sent]:
        return [o for o in self.world.knowledge.on(register) if is_setting(o.by)]

    # --- The end ------------------------------------------------------------------------------

    async def settle(self) -> None:
        """Everything works again. What the planner wants is so; then, all in Off, everything is as
        it should be and can be used again."""
        world = self.world
        await asyncio.gather(*self.kills, return_exceptions=True)
        async with self.turn:
            world.fated = Fated()
            world.read_as("yes")
            self.storage = self.audit = "ok"
            self.planning = True
            for path in world.original:
                await self._describes(path, moved=False)
            await self._top(WARM)
            await self._resume()
        await asyncio.sleep(75.0)
        self.plain = True
        for task in self.asking:
            task.cancel()
        await asyncio.gather(*self.asking, return_exceptions=True)
        if any(ref in self.required for ref in REFS):
            await asyncio.sleep(BOUND_S + 5)
        if self.case.seed % 2 == 0:
            await self._insist()
        for ref in REFS:
            await self.executor.set_mode(ref, "off", who="anna")
        self.required.clear()
        await asyncio.sleep(BOUND_S)
        self._as_it_should_be()
        state = self.executor.readiness()
        if state["unrestored"] or state.get("restoring") or state["in_flight"]:
            self.broke("I16", "never settled, with everything working")
        if state["tasks_down"]:
            self.broke("I17", "a part of the write path has ended")
        await self._usable()

    async def _insist(self) -> None:
        """The planner wants what it last decided, round after round, by what it is told."""
        for ref, (_, _, op, value) in list(self.wanted.items()):
            register = REGISTER[ref]
            if self.mode(ref) != "control" or op not in ("set", "activate") or ref == BOOST:
                continue
            outcome, holds = "", BLOCKED if op == "activate" else value
            for _ in range(4):
                claim = self.executor.claims.get(ref)
                if claim is not None and claim.drift is not None:
                    outcome = "refused"  # the planner leaves a released one alone
                    break
                if op == "activate":
                    await self.executor.confirm_blocks()
                    if not await self._needs_activating(ref):
                        await asyncio.sleep(65.0)
                        continue
                outcome = (await self._asks(ref, op, value)).outcome
                await asyncio.sleep(65.0)
            if outcome != "refused" and self.world.reality.value(register) != holds:
                self.broke("I10", f"{op} wanted all along, taken as so, and it isn't")

    async def _needs_activating(self, ref: str) -> bool:
        """As the planner's rules ask it."""
        planner: Any = SimpleNamespace(_values=self.values, _executor=self.executor)
        setting = self.executor.setting(ref)
        assert setting is not None
        control = await self.db.get(Control) or Control()
        state: Any = Planner._setting_state(planner, "dev", ref, setting, control)
        return not state.active or getattr(state, "maybe_gone", False)

    def _as_it_should_be(self) -> None:
        world = self.world
        for register in CONTESTED:
            now, right = (
                world.reality.value(register),
                allowed(world.reality, world.knowledge, register),
            )
            last = next((e for e in reversed(world.reality.log) if e.register == register), None)
            if now == right[0] or last is None or not is_setting(last.by):
                continue  # as it should be, or as someone else left it
            if now in right:
                newest = world.reality.rightful(register)[-1]
                self.unexplained.append(
                    ("I6", "left at a value older than someone else's change", newest, last.t)
                )
                continue
            if world.reality.ours(register) and now not in {
                e.value for e in world.reality.rightful(register)
            }:
                self.broke("I7", "left as Thermaestro changed it")
            else:
                self.broke(*self._obsolete(world.reality.rightful(register)[-1]))

    async def _usable(self) -> None:
        executor = self.executor
        for ref in (OFFSET, BLOCK):
            register = REGISTER[ref]
            kept = await self._kept(ref)
            if kept is not None:
                self.broke("I16", "someone else's change can't be kept, with everything working")
                continue
            done = await self._written(register, PERSONS[register][0])
            if done.outcome != "verified":
                self.broke("I16", "a person can't change it, with everything working")
                continue
            await executor.set_mode(ref, "control", who="anna")
            value = None if ref == BLOCK else OURS[ref][0]
            done = await self._acted(ref, "activate" if ref == BLOCK else "set", value)
            if done.outcome in ("refused", "dropped"):
                self.broke("I16", "the planner can't change it, with everything working")
            await executor.set_mode(ref, "off", who="anna")
        await asyncio.sleep(75.0)
        self._as_it_should_be()


def _shown(op: Sent, readings: list[Reading], *, otherwise: bool = False) -> bool:
    """Whether a reading taken since its plugin's last word on it shows it done; or `otherwise`,
    that it isn't."""
    since = op.ended if op.final is not None else op.word
    for r in readings:
        if r.observed < since:
            continue
        done = r.rules_out(BLOCKED) if op.value is None else r.shows(op.value)
        undone = r.shows(BLOCKED) if op.value is None else r.rules_out(op.value)
        if undone if otherwise else done:
            return True
    return False


def _who(by: str) -> str:
    return "a person's write" if by == PERSON else "a setting's request"


def _which(op: Sent) -> str:
    if op.renews:
        return "a setting's renewal"
    return "a setting's restoration" if op.restores else "a setting's change"


def _whose(by: str) -> str:
    return "a person's" if by == PERSON else "another setting's"


@contextlib.contextmanager
def _logged() -> Iterator[_Errors]:
    errors, log = _Errors(), logging.getLogger("thermaestro")
    handlers, propagate, level = log.handlers[:], log.propagate, log.level
    log.handlers, log.propagate = [errors], False
    log.setLevel(logging.ERROR)
    try:
        yield errors
    finally:
        log.handlers, log.propagate = handlers, propagate
        log.setLevel(level)


def run(case: Case) -> Outcome:
    virtual = VirtualClock(START)
    loop = _Loop(virtual, case.seed)
    loop.set_exception_handler(lambda *_: None)

    async def whole(folder: Path, errors: _Errors) -> Outcome:
        async with await Database.open(folder / "t.db") as db:
            db._connection.execute("PRAGMA synchronous = OFF")  # the disk isn't what is tested
            await db.put(Plugin(plugin="settingfake"), "dev")
            await db.put(Control(min_hold_s=0.0, guard=10_000))
            life = Life(db, folder, World(case.blind, case.guarded, tank=case.planner), case)
            loop.worked = life.look
            paired = cast(Any, core_host).pair

            def noted() -> tuple[Endpoint, Endpoint]:
                core, plugin = paired()
                return cast(Endpoint, _Core(core, life)), plugin

            setattr(core_host, "pair", noted)  # noqa: B010 - it isn't exported there
            try:
                await life.begin()
                await life.moved_in()
                while life.host.instances["dev"].state is not State.UP:
                    await asyncio.sleep(0.1)
                await asyncio.sleep(1.0)
                watching = asyncio.ensure_future(life.watch())
                life.armed = True
                for number, gap, what, *args in case.steps:
                    await asyncio.sleep(gap)
                    life.at, life.counted = number, {}
                    _STEP.set(str(number))
                    await life.step(what, *args)
                    _STEP.set("run")
                life.armed = False
                await life.settle()
                watching.cancel()
                await life.end(killed=True)
                for task in life.world.doing:
                    task.cancel()
                if errors.found and not life.faults:
                    life.broke("I17", f"an error nothing caused: {errors.found[0]}")
                life.explain()
                return Outcome(life.broken, life.blind_spots, life.situations, life.points)
            finally:
                setattr(core_host, "pair", paired)  # noqa: B010
                loop.worked = lambda: None  # it is closed next

    try:
        with (
            _logged() as errors,
            tempfile.TemporaryDirectory(dir=_fast()) as folder,
            clock.simulated(virtual),
        ):
            return loop.run_until_complete(asyncio.wait_for(whole(Path(folder), errors), 1e6))
    finally:
        with contextlib.suppress(Exception):
            loop.rounds = ROUNDS // 2
            left = asyncio.all_tasks(loop)
            for task in left:
                task.cancel()
            loop.run_until_complete(asyncio.gather(*left, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
        loop.close()


def _fast() -> str | None:
    """Memory, where the system has a folder in it: thousands of databases are made."""
    return "/dev/shm" if Path("/dev/shm").is_dir() else None  # noqa: S108


def judge(case: Case) -> Outcome:
    """`run`, with a run that never ends as something broken."""
    try:
        return run(case)
    except Endless:
        return Outcome([ENDLESS], [], set())


def shorten(case: Case, broken: Broken, *, unseen: bool = False) -> Case:
    """The least of a case that still breaks the same invariant in the same way."""
    return least(case, lambda o: broken in (o.blind_spots if unseen else o.broken))


def least(case: Case, holds: Callable[[Outcome], bool]) -> Case:
    """The least of a case of which it still holds: fewer steps, then shorter waits."""

    def still(steps: list[Step]) -> bool:
        return holds(judge(_with(case, steps)))

    steps = list(case.steps)
    size = max(1, len(steps) // 2)
    while size:
        i = 0
        while i < len(steps):
            fewer = steps[:i] + steps[i + size :]
            if still(fewer):
                steps = fewer
            else:
                i += size
        size = size // 2 if size > 1 else 0
    for i, step in enumerate(steps):
        for simpler in ((step[0], 0.5, *step[2:]), (step[0], 0.0, *step[2:])):
            tried = [*steps[:i], simpler, *steps[i + 1 :]]
            if step[1] > simpler[1] and still(tried):
                steps = tried
    return _with(case, steps)


def _with(case: Case, steps: list[Step]) -> Case:
    return replace(case, steps=tuple(steps))
