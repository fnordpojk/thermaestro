"""The write path: the one way anything is changed on a device.

Every change goes through `Executor.act`. Thermaestro takes control of the setting (claims
it) first, with the value it was found at stored as its baseline; the request is checked,
sent and read back; and what became of it is recorded. In Shadow the same checks run and
the request is recorded, but nothing is sent, so what Shadow shows is what Active would
have done.

`restore` restores every controlled setting to its original value: on the way out, after
an input the decisions rest on goes stale, and when the planner stops answering. A change
Thermaestro didn't make releases the setting: it is reported, and never written over.

A heating offset is never moved more than `ROUND_STEPS` of its steps at once, a restore
included: one made while Thermaestro runs walks back, a step of that size each time the
shortest time between two changes has passed, until it is as found, or the planner decides
on it again, changing it or keeping it where it is: a step or a retry waiting for the
setting then isn't made. At a stop, one the planner manages is left where it is where the
fail-safe timeout in its route covers it, as a block is: a restart continues from it, and
should Thermaestro stay offline, the gateway restores it. Shadow does as Active would, and
takes the gateway to have restored what was left once Thermaestro has been away longer than
its timeout.

A change is stored as in flight before it is sent, so a process that stops before its fate
is known still knows the device may have taken it: the next start reads the device, and
restores it. A change whose fate stays unknown (the connection ended after it was sent, no
answer came in time, the plugin says it doesn't know, or it couldn't be read back) stays
in flight until a fresh reading says: the new value, it has it; the value from before, it
didn't arrive; anything else, someone else changed it, which releases the setting. Where
the setting can't be read, it is taken as the state from which restoring is still needed.
Nothing is decided on such a setting from a value read before: acting on it, restoring it
included (a heating offset's step back too), first reads the device anew, and waits while
it can't be. A reading that doesn't say when the device took it may be from before the
change, so it settles nothing, and never says someone else changed it.

What the device holds and what may still reach it are two things, and the claim keeps both.
A request that is over may still be carried out: its plugin, or the gateway behind it, may have
it when whoever asked is gone, the connection ends, no result is known or Thermaestro restarts.
It is outstanding (`Delivery`) until its plugin has said for certain that it was taken or
wasn't, or the time a plugin has for it is up (`act_timeout_s`, which plugins keep to). No
reading ends that, not even one of the value it set, which someone else may have set; nor does a
newer request, as a plugin may carry out two in any order. So a setting restored meanwhile is
restored at once and still owed: when nothing outstanding can come any more, the device is read
anew, and restored again if one came (`_look`, `_late_requests`). Until then a value none of the
requests set isn't taken for the last word of someone else's. Nor does releasing the setting for
someone else's change end one: come after that change, it is Thermaestro's to restore (`_came`).

Whatever writes the same register has its turn one after the other, by whatever name it is asked
for, until it is read back and what it means for the claims is stored (`_lock`).

A block nothing can read is in place for certain only once its activation was accepted, with no
release still able to come after it. Otherwise it is one to restore and one to activate again,
both, until a request the device accepts says which (`_presume`).

What is owed is told from what is stored, never from who asked: a setting changed in Active
that Control says is Off or in Shadow is restored by the write path itself (`_modes`), also when
the change of mode was cut short before its restore. A request reads the mode again just before
its change is marked in flight, so one under way as the mode changes either isn't sent, or is
there for the restore to find. In Active again, what only the change of mode asked for ends:
the steps back and the retries still to come. What anything else asked for goes on.

A controlled setting is restored only once it is as found: a setting read back so, a block
whose `held` point, read since its release, shows it gone, or, with no such point, released
as the device accepted. One that isn't (its plugin down, the device refusing or not keeping
it, an answer that didn't come) remains pending: in whatever mode it is now, and with the planner
stopped too, it is tried again, at once when its plugin comes back, until it is restored or
someone changes it, which releases it. Meanwhile it is an event, and it isn't decided on in
Shadow.

The device's identity (vendor, model, firmware, serial, as its plugin gives them) is stored
when Thermaestro takes control of a setting. Should the device be another when the setting
is restored, the setting is released rather than given a value found on a different device.

A block's release is the plugin's to know (what an emulated block restores), and a plugin
stores it across its own restarts. When a plugin describes an active block anew, what it
acts on has changed (the hot-water block follows the mode): it is released and activated
again. Its `held` point still reads the block where it was activated, so its release is
read there; until it is taken, the move is tried again before each round of the planner.

A controlled setting the vocabulary reserves for people (an alarm reset) is never used by
the planner, the core or an MQTT request.

`write` is a person's change of one of the device's built-in settings, outside the
controlled settings: never the planner's, nor one an Active controlled setting covers.
Whatever Thermaestro stored of a controlled setting over the same setting is dropped after
it, so Thermaestro takes control of it afresh, from the new value. The baseline of a
controlled setting of the `setting` kind can also be set by a person (`set_baseline`).
"""

import asyncio
import contextlib
import json
import logging
import math
import re
import secrets
from collections.abc import Callable, Collection, Coroutine, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, Literal, TypeGuard

from .. import clock as clocks
from ..cap import Closed, Message, vocabulary
from ..cap.client import CapError, Link
from ..cap.defaults import assume
from ..cap.messages import Described, FailsafeTriggered, ForeignWrite, Op
from ..cap.model import ControlledSetting, Envelope, Param, Value
from ..store import Control, Database, SettingMode, Transaction
from .audit import AuditLog
from .events import ALL_RESTORED, Events, Raise, mark
from .failures import failures
from .host import PluginHost, State
from .values import Key, Values

log = logging.getLogger(__name__)
_SAID: ContextVar[tuple[tuple[str, dict[str, Any]], ...]] = ContextVar("said", default=())
"""The parts of the reason for the change being made (`planner.model.said`), each a message
marked for translation and its values: set by `act` and `restore` for the request they run,
and stored with its row, so each reader is told why in their own language."""
RESTORING = mark("Restoring a setting")
WATCHDOG = mark("The watchdog restoring the settings")

DAY_S = 86_400.0
WATCHDOG_S = 300.0
"""A planner that hasn't sent a heartbeat for this long has stopped: what it set is restored."""
VERIFY_S = 30.0
"""How long a readback waits for the value to show, where the controlled setting names no delay."""
ACT_TIMEOUT_S = 60.0
"""The longest wait for the plugin's next word on a request. A Nibe gateway write waits
up to 30 s for its turn on the bus."""
KEEP_ACTS_DAYS = 400
HOLD_SLACK_S = 60.0
"""A change asked at the next slot may come a little short of the hold, by however long
the last write took on its way: the hold is one change per slot, not to the second."""
OFFSET_REACH = 3.0
"""How far from its restore value a heating offset may be left behind, in steps: a few
degrees of water. Further needs the fail-safe timeout in its route, armed to restore it,
when it is written."""
MAYBE_GONE = "maybe_gone"
"""In the parameters of an activation pending: what became of the block isn't known and nothing can
read it, so it is restored as one in place, and activated as one that isn't."""
BEYOND_REACH = (
    f"more than {OFFSET_REACH:g} steps from its restore value, with no fail-safe timeout in its"
    " route to restore it"
)
ROUND_STEPS = 3
"""The most of its steps a heating offset moves at once, either planner's change or a
restore made while Thermaestro runs: it walks where it is going over a few changes, a
quarter hour apart, never jumps there."""
FAILSAFE_S = 900.0
"""How long a gateway's fail-safe timeout waits before restoring what Thermaestro left, as
Thermaestro arms it: Shadow takes what it left as restored once Thermaestro has been away
longer."""
ALIVE_S = 30.0
"""How often the write path stores that it is running, so a start knows how long it was away."""
MODES_POLLS = 10
"""How many polls between two looks at whether each claim has the mode Control stores: a change
of mode sees to it by itself, so only one cut short waits for this."""
RETRY_S = 10.0
"""How long a controlled setting that couldn't be restored waits to be tried again; each try
that fails doubles it, up to the watchdog's period. Its plugin coming back tries it at once."""
RETRY_DOUBLINGS = 16
"""Doubled no more often than this: far past the watchdog's period, and finite."""
DESCRIBED_S = 120.0
"""How long a fail-safe timeout's report waits for its controlled setting's description: a
plugin that sends it as it starts describes its controlled settings once it has identified its
device, which may take this long."""

NOT_BACK = mark(
    "%(setting)s couldn't be restored to its original value (%(why)s): it is tried again"
)
TRIGGERED = {
    "restored": mark(
        "While Thermaestro was offline, the gateway restored %(setting)s to its original value"
    ),
    "skipped": mark(
        "While Thermaestro was offline, the gateway found %(setting)s changed by someone else,"
        " to %(found)s, and left it"
    ),
    "refused": mark(
        "While Thermaestro was offline, the gateway tried to restore %(setting)s,"
        " and the pump refused"
    ),
    "no_answer": mark(
        "While Thermaestro was offline, the gateway tried to restore %(setting)s, and got no answer"
    ),
}
"""What a fail-safe timeout in a controlled setting's route did, by its outcome."""
LAPSED = {
    False: mark(
        "%(setting)s isn't in place on the device, though Thermaestro had it activated:"
        " the planner decides again"
    ),
    True: mark(
        "%(setting)s is still in place on the device, though Thermaestro had it released:"
        " the planner decides again"
    ),
}
"""A block found otherwise than Thermaestro had it, by what its `held` point reads."""

Outcome = Literal[
    "verified",
    "not_retained",
    "unverifiable",
    "awaiting_effect",
    "timeout",
    "lost",
    "shadowed",
    "dropped",
    "device_refused",
    "refused",
    "unchanged",
    "replaced",
]

COUNTED: frozenset[str] = frozenset(
    {
        "verified",
        "not_retained",
        "unverifiable",
        "awaiting_effect",
        "timeout",
        "lost",
        "shadowed",
        "device_refused",
    }
)
"""Requests that reached the device, or in Shadow would have: what the budget and the
guard count. Shadow counts too, so it decides as Active would."""

TAKEN: frozenset[str] = frozenset(
    {"verified", "unverifiable", "awaiting_effect", "timeout", "lost"}
)
"""Outcomes after which the device may hold the new value, so a restore must undo it."""
GONE = "the plugin's connection ended before it could be read back"
LOST = "the plugin's connection ended before it said what became of it"
UNKNOWN = "the plugin doesn't know what became of it"
UNRESOLVED = "what became of its last change isn't known yet"
STRAY = "a change a person made of it may still come"
UNDESCRIBED = "its plugin doesn't describe it now"
NOT_RUNNING = "its plugin isn't running"
UNREAD = "it hasn't been read since Thermaestro started"
UNREADABLE = "it can't be read now, so what would be kept isn't known"
ELSEWHERE = "the gateway's fail-safe timeout restored a value that isn't its baseline"

AUTOMATIC = frozenset({"planner", "core", "mqtt"})
"""Principals that aren't a person acting: a controlled setting reserved for people is
refused to them."""

OUT_OF_ACTIVE = "the controlled setting was taken out of Active"
MODE_CHANGED = "its mode was changed meanwhile"

Standing = Literal["as_found", "changed", "restoring", "not_restored", "unknown"]
"""How a controlled setting in Active, or on its way out of it, stands on the device: as it was
found; changed, to be restored later; on its way back; not restored though it was tried or is
overdue; or not known, a change's result not read yet."""

OPS: dict[str, frozenset[str]] = {
    "setting": frozenset({"set"}),
    "block": frozenset({"activate", "release"}),
    "one_shot": frozenset({"start", "cancel"}),
    "feed": frozenset({"feed"}),
}

_CONDITION = re.compile(r"^\s*(\S+)\s*(==|!=)\s*(.+?)\s*$")


@dataclass(frozen=True, slots=True)
class Result:
    outcome: Outcome
    detail: str | None = None
    accepted: datetime | None = None
    """When the device accepted it, where its plugin said so."""


@dataclass
class Delivery:
    """A request sent that may still be carried out, whatever the device is read to hold."""

    op: Op
    params: dict[str, Any]
    landed: float = math.inf
    """From when it can't be any more; not known while it is being made. Not stored: what an
    earlier run left is given a plugin's whole time from the start of this one."""

    def changes(self, baseline: Value | None) -> bool:
        """Whether, carried out, it leaves the device otherwise than as found."""
        if self.op in ("set", "feed"):
            return not same(self.params.get("value"), baseline)
        return self.op == "activate"


@dataclass
class Claim:
    """A controlled setting Thermaestro has taken control of, and what it knows of its
    state."""

    setting: str
    """`<instance>:<path>`."""
    claimed: float
    baseline: Value | None
    """The setting's value when Thermaestro first took control of it; None for a block
    (released)."""
    mode: SettingMode
    active: bool = False
    """A block activated, or in Shadow, one that would be."""
    last: Value | None = None
    """What Thermaestro last set, or in Shadow would have; None when it is as found."""
    last_t: float | None = None
    drift: str | None = None
    """Why the setting was released: a change Thermaestro didn't make. It stays released
    until the household decides."""
    pending: dict[str, Any] | None = None
    """A change sent of which it isn't known whether the device has it now, its `op` and
    `params`: until a reading says."""
    unit: dict[str, str] | None = None
    """The identity of the device on which Thermaestro took control of it, where its
    plugin gives one."""
    incident: str = field(default_factory=lambda: secrets.token_hex(8))
    """Which change made elsewhere `drift` is, however alike two read. Not stored: after a
    restart it is another, so what was shown before is looked at again."""
    outstanding: list[Delivery] = field(default_factory=list)
    """Requests that may still be carried out. Apart from `pending` and from what the device
    is read to hold, neither of which ends one."""

    @property
    def unsettled(self) -> bool:
        """Whether what the device holds isn't known, or may still change by a request made."""
        return self.pending is not None or bool(self.outstanding)

    def let_go(self, why: str) -> None:
        """Released, for a change Thermaestro didn't make."""
        self.drift, self.incident = why, secrets.token_hex(8)

    @property
    def maybe_gone(self) -> bool:
        """Whether it is a block taken as in place that may not be, with nothing to read it by."""
        return self.pending is not None and MAYBE_GONE in self.pending["params"]

    @property
    def changed(self) -> bool:
        """Whether the device may differ from how it was found because of Thermaestro, or come
        to."""
        return (
            self.active
            or self.pending is not None
            or (self.last is not None and not same(self.last, self.baseline))
            or any(d.changes(self.baseline) for d in self.outstanding)
        )


@dataclass
class _Unrestored:
    """A controlled setting that couldn't be restored, and when it is tried again."""

    why: str
    tries: int = 0
    due: float = 0.0
    leaving: bool = False
    """Only because it was taken out of Active: over once it is in Active again."""


@dataclass
class _Walk:
    """A heating offset walking back to its restore value: why, in the reason's parts too, and
    when its next step is due."""

    why: str
    said: tuple[tuple[str, dict[str, Any]], ...]
    due: float
    leaving: bool = False
    """As `_Unrestored.leaving`."""


class _Turn:
    """One operation's turn at everything it writes: the locks of all of it, taken in the same
    order by everyone. What that is may change while waiting (a plugin describes a setting anew),
    so it is looked at again once taken."""

    def __init__(self, locks: dict[str, asyncio.Lock], keys: Callable[[], list[str]]) -> None:
        self._locks, self._keys = locks, keys
        self._held: list[asyncio.Lock] = []

    async def acquire(self) -> None:
        while True:
            keys = self._keys()
            try:
                for key in keys:
                    lock = self._locks.setdefault(key, asyncio.Lock())
                    await lock.acquire()
                    self._held.append(lock)
            except BaseException:
                self.release()
                raise
            if self._keys() == keys:
                return
            self.release()

    def release(self) -> None:
        while self._held:
            self._held.pop().release()

    async def __aenter__(self) -> None:
        await self.acquire()

    async def __aexit__(self, *_: object) -> None:
        self.release()


def split(ref: str) -> tuple[str, str]:
    instance, _, path = ref.partition(":")
    return instance, path


class Executor:
    def __init__(
        self,
        db: Database,
        host: PluginHost,
        values: Values,
        audit: AuditLog,
        *,
        clock: Callable[[], float] = clocks.time,
        verify_s: float = VERIFY_S,
        act_timeout_s: float = ACT_TIMEOUT_S,
        watchdog_s: float = WATCHDOG_S,
        poll_s: float = 1.0,
    ) -> None:
        self._db = db
        self._host = host
        self._values = values
        self._audit = audit
        self._clock = clock
        self._verify_s = verify_s
        self._act_timeout_s = act_timeout_s
        self._watchdog_s = watchdog_s
        self.events: Events | None = None
        """Where a restore the watchdog made is sent, once the core has its events."""
        self._poll_s = poll_s
        self.claims: dict[str, Claim] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._strays: dict[str, float] = {}
        """Per register, until when a person's write whose result isn't known may still come."""
        self._wrote: dict[str, float] = {}
        """Per register, from when a reading shows what a person's write left there."""
        self._generation: dict[str, int] = {}
        self._writing: set[str] = set()
        self._written: dict[str, float] = {}
        """When each setting's last write came back, whatever became of it: a reading taken
        since says what it left on the device."""
        self._began = self._clock()
        """Before any write of this run, a reading taken since says what the device has."""
        self._beat: float | None = None
        self.last_heartbeat: float | None = None
        """When the planner last sent its heartbeat."""
        self._managed: frozenset[str] = frozenset()
        self._managed_observed: float | None = None
        """When the planner last looked at what there is, as it said which blocks it manages."""
        """The blocks the planner said it manages, at its last heartbeat (`manages`)."""
        self._renewed: dict[str, float] = {}
        self._unrestored: dict[str, _Unrestored] = {}
        self._loops: dict[str, asyncio.Task[None]] = {}
        """The loops the write path runs while it does, by name."""
        self._look_due: dict[str, float] = {}
        """When a setting whose late requests couldn't be looked into is looked at again."""
        self._recovering: dict[str, object] = {}
        """Per controlled setting, the restore a fail-safe timeout may have made with another
        value, while it is still to be resolved and set back (`_after_restore`): a newer
        change sent ends it."""
        self._sent: dict[str, float] = {}
        """When each controlled setting's latest change was sent, in this run."""
        self._unmoved: set[str] = set()
        """Active blocks their plugin described anew whose move hasn't taken yet (`_move`)."""
        self._walking: dict[str, _Walk] = {}
        """Heating offsets walking back to their restore values, a step at a time (`_walk`)."""
        self._leaving: dict[str, float] = {}
        """Controlled settings changed in Active and taken out of it, not yet restored nor
        walking back or tried again, by since when."""
        self._reconciling: set[str] = set()
        """What an earlier run left changed, while it is found out how it stands
        (`_reconcile`)."""
        self._held_up: dict[str, float] = {}
        """Those of them that can't be looked at (not described, not read), by since when."""
        self._watched: set[str] = set()
        """What the watchdog restores, while it walks back: once all of it is as found, that
        is said."""
        self._alive_saved = 0.0
        self._born = self._clock()
        """What an earlier run left is looked at by readings since this."""
        self._tasks: set[asyncio.Task[None]] = set()
        self._listening = False
        self._started = False

    # --- Running ------------------------------------------------------------------------

    async def listen(self) -> None:
        """Hear what a fail-safe timeout did while Thermaestro was offline, before the
        plugins start: a plugin sends it as soon as it is up, once, and the gateway is
        notified it was taken in. The rest the plugins say is heard from `start`."""
        if self._listening:
            return
        self.claims = await self._db.run(_load_claims)
        for claim in self.claims.values():
            for delivery in claim.outstanding:
                delivery.landed = self._born + self._act_timeout_s
        self._host.listeners.append(self._on_event)
        self._listening = True

    async def start(self) -> None:
        await self.listen()
        self._started = True
        await self._db.run(lambda t: _prune(t, self._clock() - KEEP_ACTS_DAYS * DAY_S))
        self._values.listeners.append(self._on_value)
        self._host.on_up.append(self._on_up)
        await self._back_in_shadow()
        for ref, claim in self.claims.items():
            if claim.changed and claim.drift is None:
                self._look_again(ref)
        self._loops = {
            "watchdog": self._spawn(self._watch()),
            "leases": self._spawn(self._leases()),
            "retries": self._spawn(self._retry()),
            "walks": self._spawn(self._walk()),
            "modes": self._spawn(self._modes()),
            "late": self._spawn(self._late_requests()),
        }

    async def _back_in_shadow(self) -> None:
        """What Shadow had changed and an earlier run left so, as Active leaves what the
        gateway's fail-safe timeout covers: away longer than that timeout, it takes the gateway
        to have restored it, as Active's would have. Not knowing how long, it keeps it."""
        alive = await self._db.run(_load_alive)
        if alive is None or self._clock() - alive <= FAILSAFE_S:
            return
        for claim in self.claims.values():
            if claim.mode == "control" or claim.drift is not None or not claim.changed:
                continue
            claim.active, claim.last, claim.last_t = False, None, self._clock()
            await self._save(claim)

    async def stop(self) -> None:
        with contextlib.suppress(ValueError):
            self._values.listeners.remove(self._on_value)
        with contextlib.suppress(ValueError):
            self._host.listeners.remove(self._on_event)
        with contextlib.suppress(ValueError):
            self._host.on_up.remove(self._on_up)
        self._listening = self._started = False
        self._loops = {}
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def heartbeat(self) -> None:
        """The planner sends its heartbeat after each round. From the first, a planner not
        responding for `watchdog_s` has everything restored."""
        self._beat = self.last_heartbeat = self._clock()
        self._watched.clear()  # the planner is back: what it restored isn't the watchdog's

    def manages(self, refs: Collection[str], observed: float | None = None) -> None:
        """The blocks and heating offsets the planner manages, said with its heartbeat: one
        left changed under a fail-safe timeout, at a stop or after a restart, is left only for
        one of these, as the planner decides on it again. Another (a block offered only to be
        released, say) is restored as any controlled setting is. `seen` is when the planner
        last looked at what there is (now, if not given): what it said before a plugin came
        up says nothing of what it manages."""
        self._managed = frozenset(refs)
        self._managed_observed = self._clock() if observed is None else observed

    def readiness(self) -> dict[str, Any]:
        """How the write path stands: whether the planner sends its heartbeat (`not yet`,
        `running`, or `offline` for over the watchdog's period), how many controlled
        settings aren't restored though they were to be (it failed, is overdue, or its result
        isn't known), how many are on their way back, and how many have a change in flight, its
        result not known or still able to come."""
        if self.last_heartbeat is None:
            planner = "not yet"
        elif self._clock() - self.last_heartbeat > self._watchdog_s:
            planner = "offline"
        else:
            planner = "running"
        standing = [self.standing(ref) for ref in self._to_restore()]
        return {
            "planner": planner,
            "unrestored": sum(1 for s in standing if s != "restoring"),
            "restoring": sum(1 for s in standing if s == "restoring"),
            "in_flight": sum(1 for c in self.claims.values() if c.unsettled),
            "tasks_down": len(self.loops_down()),
        }

    def _to_restore(self) -> set[str]:
        """The controlled settings being restored on the device now, or waiting to be. What
        Shadow walks back changes nothing on the device."""
        found = set(self._unrestored)
        held_up = [ref for ref, since in self._held_up.items() if self._late(since)]
        for ref in (*self._walking, *self._leaving, *self._recovering, *held_up):
            claim = self.claims.get(ref)
            if claim is not None and _owing(claim):
                found.add(ref)
        return found

    def standing(self, ref: str) -> Standing:
        """How a controlled setting stands on the device (`Standing`), by what is known now."""
        claim = self.claims.get(ref)
        if claim is not None and _waits(claim):
            return "unknown"
        if claim is None or (not _owing(claim) and ref not in self._unrestored):
            return "as_found"
        if ref in self._recovering or (ref in self._unrestored and claim.unsettled):
            return "unknown"
        if ref in self._unrestored:
            return "not_restored"
        if ref in self._held_up and self._late(self._held_up[ref]):
            return "not_restored"
        walk = self._walking.get(ref)
        since = walk.due if walk is not None else self._leaving.get(ref)
        if since is None:
            return "unknown" if claim.unsettled else "changed"
        return "not_restored" if self._late(since) else "restoring"

    def _late(self, since: float) -> bool:
        """Whether a restore due at `since` is overdue: it has had as long as sending it and
        reading it back may take."""
        return self._clock() - since > self._act_timeout_s + self._verify_s

    def reads(self, ref: str) -> Value | None:
        """What the device was last read to have for a controlled setting: its value, or
        whether its block is in place; None where that isn't known."""
        setting = self.setting(ref)
        if setting is None:
            return None
        if setting.held is not None:
            held = self._values.latest.get(Key(split(ref)[0], setting.held))
            return held.value if held is not None and held.quality == "good" else None
        found = self._readback(ref, setting)
        return reading(found, setting.params.get("value")) if found is not None else None

    def loops_down(self) -> list[str]:
        """The loops of the write path that ended while it runs: the watchdog, the leases'
        renewal, the retries of what couldn't be restored, the walks of heating offsets back,
        the restores of what is out of Active, the looks at what came late."""
        return sorted(name for name, task in self._loops.items() if task.done())

    # --- Asking for a change ------------------------------------------------------------

    def setting(self, ref: str) -> ControlledSetting | None:
        instance, path = split(ref)
        found = self._host.instances.get(instance)
        if found is None or found.described is None:
            return None
        return next((lv for lv in found.described.settings if lv.path == path), None)

    async def act(
        self,
        ref: str,
        op: Op,
        params: dict[str, Value] | None = None,
        *,
        who: str,
        why: str | None = None,
        said: tuple[tuple[str, dict[str, Any]], ...] = (),
        protecting: bool = False,
    ) -> Result:
        """Change a controlled setting, `<instance>:<path>`, through every step of the write
        path. A newer request for the same setting replaces one still waiting. `why` is the
        reason in English; `said`, its parts, for each reader's language. `protecting`: asked
        for a protection minimum, which doesn't wait for the household's shortest time between
        two changes; the device's own still counts, and so does the runaway guard."""
        generation = self._generation[ref] = self._generation.get(ref, 0) + 1
        token = _SAID.set(said)
        try:
            async with self._lock(ref):
                if self._generation[ref] != generation:
                    return Result("replaced", "a newer request for this setting came")
                return await self._act(ref, op, dict(params or {}), who, why, protecting=protecting)
        finally:
            _SAID.reset(token)

    async def write(
        self, instance: str, point: str, value: float, *, who: str, why: str | None = None
    ) -> Result:
        """A person's change of one of the device's built-in settings (`point`, under
        `x.<plugin>`): sent, read back and recorded like a controlled setting's."""
        ref = f"{instance}:{point}"
        datapoint = point.rpartition("/")[2]
        if self._under(instance, datapoint)[0] is not None:
            # Refused at once, not after waiting for its turn: nothing is waited for before
            # `_write` finds the same.
            return await self._write(ref, instance, point, value, who, why)
        async with self._lock(ref, datapoint):
            return await self._write(ref, instance, point, value, who, why)

    def _under(self, instance: str, datapoint: str) -> tuple[str | None, dict[str, Claim]]:
        """The claims over a register a person writes, which start afresh after it; or why it may
        not be written."""
        under: dict[str, Claim] = {}
        for ref, claim in self.claims.items():
            setting, (on, path) = self.setting(ref), split(ref)
            if on != instance or setting is None or datapoint not in setting.touches:
                continue
            if _waits(claim) or not self._over(claim):
                return f"{path}: a change made earlier may still come", {}
            if claim.drift is not None:  # released: the household decides that apart
                continue
            if claim.mode == "control":
                return f"{path} is Active: change its restore value instead", {}
            under[ref] = claim
        return None, under

    async def _retire(self, under: dict[str, Claim]) -> None:
        """Drop what was stored over a register a person wrote, so Thermaestro takes control
        afresh from the new value: only the claims it was looked at with, as they were then."""
        gone = [
            ref
            for ref, claim in under.items()
            if self.claims.get(ref) is claim and claim.mode != "control" and claim.drift is None
        ]
        for ref in gone:
            del self.claims[ref]
        await self._db.run(lambda t: _drop_claims(t, gone))

    async def set_baseline(self, ref: str, value: Value, *, who: str) -> str | None:
        """Set the restore value of a controlled setting of the `setting` kind: a value a
        person chooses rather than the one it was found at. A fail-safe timeout in its route
        that would restore the old one is notified first; one that can't be leaves the
        baseline as it was. Why not, or None."""
        setting = self.setting(ref)
        if setting is None:
            return "no such controlled setting, or its plugin isn't running"
        if setting.kind != "setting":
            return "only a setting has a restore value"
        async with self._lock(ref):
            claim = self.claims.get(ref)
            if claim is not None and claim.drift is not None:
                return f"released after a change Thermaestro didn't make: {claim.drift}"
            refusal = self._fits(setting, {"value": value}, claim)
            if refusal is not None:
                return refusal
            if claim is not None and _owing(claim) and self.guarded(ref):
                untold = await self._rebase(ref, value)
                if untold is not None:
                    return f"the fail-safe timeout in its route couldn't be notified: {untold}"
            before = claim.baseline if claim is not None else None
            if claim is None:
                mode = (await self._control()).settings.get(ref, "off")
                claim = Claim(ref, self._clock(), value, mode)
                self.claims[ref] = claim
            claim.baseline = value
            if claim.last is not None and same(claim.last, value, setting.params.get("value")):
                claim.last = None
            await self._save(claim)
        await self._audit.record(
            who, "setting.baseline", details={"setting": ref, "from": before, "to": value}
        )
        return None

    def guarded(self, ref: str) -> bool:
        """Whether a fail-safe timeout in the controlled setting's route restores it should
        the core go offline: its unit's transport promises one."""
        instance, path = split(ref)
        found = self._host.instances.get(instance)
        if found is None or found.described is None:
            return False
        unit = path.split("/")[0]
        return any(
            n.path == unit and n.transport is not None and n.transport.failsafe == "supported"
            for n in found.described.nodes
        )

    def checkable(self, ref: str) -> bool:
        """Whether a reading over the controlled setting's route can say what became of a
        change: not over one that can't tell what became of a request (plain NibeGW), whose
        replies may be put to the wrong request, so a reading dated after a change may be
        from before it. There, nothing read settles, releases or ends anything Thermaestro
        changed or still has to restore: that waits for a route that can tell, or a person."""
        instance, path = split(ref)
        found = self._host.instances.get(instance)
        if found is None or found.described is None:
            return True  # nothing is read from it until it is described
        unit = path.split("/")[0]
        return not any(
            n.path == unit and n.transport is not None and n.transport.fate == "best_effort"
            for n in found.described.nodes
        )

    async def _rebase(self, ref: str, value: Value) -> str | None:
        """Send the controlled setting's plugin its baseline, for the fail-safe timeout in its
        route: why it couldn't be sent, or None."""
        instance, path = split(ref)
        found = self._host.instances.get(instance)
        link = found.link if found is not None and found.state is State.UP else None
        if link is None:
            return "its plugin isn't running"
        final = None
        try:
            async for fate in link.act(
                path, "baseline", {"value": value}, timeout=self._act_timeout_s
            ):
                final = fate
        except TimeoutError:
            return "the plugin didn't say what became of it"
        except (Closed, CapError) as e:
            return str(e)
        if final is None or final.stage != "device_accepted":
            return (final.detail if final is not None else None) or "it wasn't taken"
        return None

    async def budget(self, instance: str) -> tuple[int, int]:
        """Writes in the last day for an instance's controlled settings, and the soft budget: the
        planner aims to stay under it."""
        control = await self._control()
        since = self._clock() - DAY_S
        used = await self._db.run(lambda t: _count_instance(t, instance, since))
        return used, control.soft_budget

    async def set_mode(self, ref: str, mode: SettingMode, *, who: str) -> None:
        """Put a controlled setting Off, in Shadow or Active. Leaving Active restores it to
        its original value; one that can't be yet stays as it is, pending, until it is.

        The mode is changed on Control as stored then, so a change made to it meanwhile
        stays, and the claim then follows what is stored (`_follow_mode`). Whoever asks may be
        gone before that: the write path sees to it by itself (`_modes`). Nor does the restore
        wait on the audit log: should recording fail, the setting is restored, and then the
        failure raised."""

        def change(control: Control) -> Control:
            settings = {k: v for k, v in control.settings.items() if k != ref}
            if mode != "off":
                settings[ref] = mode
            return control.model_copy(update={"settings": settings})

        stored, _ = await self._db.update(Control, change, Control())
        before = stored.settings.get(ref, "off")
        failed: Exception | None = None
        try:
            await self._audit.record(
                who, "setting.mode", details={"setting": ref, "from": before, "to": mode}
            )
        except Exception as e:  # noqa: BLE001 - raised once the setting is restored
            failed = e
        try:
            await self._follow_mode(ref, f"{who} took the controlled setting out of Active")
        except Exception as e:  # noqa: BLE001 - raised below, the first of the two
            failed = failed or e
        if failed is not None:
            raise failed

    async def _follow_mode(
        self, ref: str, why: str, still: Callable[[str], bool] | None = None
    ) -> None:
        """Bring a controlled setting's claim to the mode Control stores: changed in Active and
        no longer there, it is restored first, and has its new mode once it is. The lock is
        waited for before looking at what is owed: a request under way has then either marked
        its change, or finds the new mode as it reads it again, and isn't sent. `still`: whether
        to restore it, once its turn comes."""
        async with self._lock(ref):
            claim = self.claims.get(ref)
            owed = claim is not None and _owing(claim) and await self._stored_mode(ref) != "control"
        failed: Exception | None = None
        if owed:
            self._leaving.setdefault(ref, self._clock())
            try:
                await self._restore(why, [ref], still, True, leaving=True)
            except Exception as e:  # noqa: BLE001 - raised once the claim has its mode
                failed = e
        async with self._lock(ref):
            mode = await self._stored_mode(ref)
            claim = self.claims.get(ref)
            if claim is not None and claim.mode != mode and not (_owing(claim) or _waits(claim)):
                claim.mode = mode
                claim.active, claim.last, claim.last_t = False, None, None
                await self._save(claim)
            if mode == "control":
                await self._active_again(ref)
            if claim is None or not _owing(claim) or mode == "control" or self._under_way(ref):
                self._leaving.pop(ref, None)
        if failed is not None:
            raise failed

    async def _active_again(self, ref: str) -> None:
        """Under its lock, a controlled setting in Active: what was still to come only because
        it had been taken out of it is over, and the planner decides on it as it is. One an
        earlier run left, and not touched since, is looked at as at a start in Active."""
        walk, unrestored = self._walking.get(ref), self._unrestored.get(ref)
        if walk is not None and walk.leaving:
            del self._walking[ref]
        elif unrestored is None or not unrestored.leaving:
            return
        if unrestored is not None and unrestored.leaving:
            await self._restored(ref)
        claim = self.claims.get(ref)
        if claim is not None and _owing(claim) and ref not in self._sent:
            self._look_again(ref)

    def _only_leaving(self, ref: str) -> bool:
        """Whether nothing but a change of mode has it walking back or tried again."""
        under_way = (self._walking.get(ref), self._unrestored.get(ref))
        return all(one is None or one.leaving for one in under_way)

    async def _stored_mode(self, ref: str) -> SettingMode:
        return (await self._control()).settings.get(ref, "off")

    def _owned(self, ref: str) -> bool:
        return ref in self._walking or ref in self._unrestored

    def _under_way(self, ref: str) -> bool:
        """Whether something of the write path's own already sees to restoring it: a walk back,
        a retry, a recovery, or the look after a restart."""
        return self._owned(ref) or ref in self._recovering or ref in self._reconciling

    async def _modes(self) -> None:
        """Each claim follows the mode Control stores, whoever changed it and whatever became of
        them: the change of mode may have been cut short once stored."""
        while True:
            await asyncio.sleep(MODES_POLLS * self._poll_s)
            if not self.claims:
                continue
            failed: Exception | None = None
            try:
                control = await self._control()
            except Exception as e:  # noqa: BLE001 - said below
                control, failed = None, e
            for ref, claim in list(self.claims.items()):
                if control is None:
                    break
                if claim.mode == control.settings.get(ref, "off"):
                    self._leaving.pop(ref, None)
                    walk, unrestored = self._walking.get(ref), self._unrestored.get(ref)
                    if (walk and walk.leaving) or (unrestored and unrestored.leaving):
                        try:
                            async with self._lock(ref):
                                if await self._stored_mode(ref) == "control":
                                    await self._active_again(ref)
                        except Exception as e:  # noqa: BLE001 - as below
                            failed = e
                elif ref in self._reconciling:
                    if _owing(claim):
                        self._leaving.setdefault(ref, self._born)  # on its way since the start
                elif not self._under_way(ref):
                    try:
                        # One the change of mode has tried by its turn is left to `_retry`.
                        await self._follow_mode(
                            ref, OUT_OF_ACTIVE, lambda ref: not self._under_way(ref)
                        )
                    except Exception as e:  # noqa: BLE001 - one never keeps the others waiting
                        failed = e
            if failed is not None:
                failures.failed("modes", RESTORING, failed, logger=log)
                await asyncio.sleep(min(RETRY_S, self._watchdog_s))
            else:
                failures.worked("modes")

    async def confirm_off(self, ref: str, features: Collection[str], *, who: str) -> None:
        """The household says these competing features of a controlled setting are switched
        off: changed on Control as stored then, so a change made to it meanwhile stays."""

        def change(control: Control) -> Control:
            confirmed = {**control.confirmed_off, ref: tuple(sorted(features))}
            return control.model_copy(update={"confirmed_off": confirmed})

        await self._db.update(Control, change, Control())
        await self._audit.record(
            who, "setting.confirm_off", details={"setting": ref, "features": sorted(features)}
        )

    def change(self, ref: str) -> str | None:
        """Which change made elsewhere a controlled setting is released for, with what the
        device was last read to have: what is shown, and named again to keep it
        (`accept_drift`). None where it isn't released."""
        claim = self.claims.get(ref)
        if claim is None or claim.drift is None:
            return None
        return f"{claim.incident}:{json.dumps(self.reads(ref))}"

    async def accept_drift(self, ref: str, change: str, *, who: str) -> str | None:
        """The household keeps a change Thermaestro didn't make, `change` as it was shown to
        them (`change`): the setting is released for good, and Thermaestro takes control of it
        again from how it is now. Only that change, and only while the device, read anew, still
        has what was shown: a setting not released, released for another change since, however
        alike, moved on, or that can't be read so stays as it is, with what is still to be
        restored. Nothing read before stands in for that reading. Why not, or None."""
        async with self._lock(ref):
            claim, setting = self.claims.get(ref), self.setting(ref)
            if claim is None or claim.drift is None:
                return "it isn't released: there is no change to keep"
            drift, incident = claim.drift, claim.incident
            shown, _, value = change.partition(":")
            try:
                expected = json.loads(value)
            except ValueError:
                shown = ""  # not one shown by `change`
            if shown != incident:
                return f"what was changed elsewhere is another change by now: {drift}"
            if _waits(claim) or not self._over(claim):
                return UNRESOLVED  # it may come over what would be kept, or have come
            if setting is None:
                return UNREADABLE
            readback = setting.verify.point if setting.verify.kind == "readback" else None
            point, param = setting.held or readback, setting.params.get("value")
            back = await self._read_point(ref, point, self._clock())
            if back is None:  # nor over a route that can't tell, or with nothing to read
                return UNREADABLE
            now = back.value if setting.held is not None else reading(back, param)
            if self.claims.get(ref) is not claim or claim.incident != incident:
                return "what was changed elsewhere is another change by now"
            if not same(expected, now, param):
                return f"it reads {now} by now, which isn't what was shown"
            await self._db.run(lambda t: _drop_claims(t, [ref]))
            del self.claims[ref]
        await self._audit.record(
            who, "setting.drift_accepted", details={"setting": ref, "drift": drift}
        )
        return None

    async def forget(self, refs: Collection[str] | None = None) -> None:
        """Drop what is stored of controlled settings that are as they were found, or were
        released, so the next request takes control of them afresh, with a new baseline: the
        pump test tool, between runs."""
        for ref in list(self.claims) if refs is None else list(refs):
            async with self._lock(ref):  # never under a request that has it
                claim = self.claims.get(ref)
                if claim is None or (claim.changed and claim.drift is None):
                    continue
                if _waits(claim) or not self._over(claim):
                    continue
                del self.claims[ref]
                await self._db.run(partial(_drop_claims, refs=[ref]))

    async def restore(
        self,
        why: str,
        refs: Collection[str] | None = None,
        *,
        still: Callable[[str], bool] | None = None,
        said: tuple[tuple[str, dict[str, Any]], ...] = (),
        walk: bool = True,
        leaving: bool = False,
    ) -> dict[str, Result]:
        """Restore controlled settings to their original values: release blocks, set
        settings to their baselines. Nothing a person changed meanwhile is written over. One
        that can't be restored remains pending, and is tried again until it is. With
        `still`, only a controlled setting for which it holds once its turn comes. `said`:
        the reason's parts, as for `act`. `walk`: a heating offset further from its restore
        value than one change moves it walks back (`ROUND_STEPS`); without, as at a stop,
        when no later step may come, it is restored in one. `leaving`: only because it was
        taken out of Active, so not once it is in Active again."""
        token = _SAID.set(said)
        try:
            return await self._restore(why, refs, still, walk, leaving=leaving)
        finally:
            _SAID.reset(token)

    async def _restore(
        self,
        why: str,
        refs: Collection[str] | None,
        still: Callable[[str], bool] | None,
        walk: bool,
        *,
        leaving: bool = False,
    ) -> dict[str, Result]:
        """`leaving`: only while it is still owed and Control says it isn't in Active, once its
        turn comes, and for each step or retry that follows. Where something else has it
        restored already, that goes on whatever the mode."""
        results: dict[str, Result] = {}
        control = await self._control()
        for ref, claim in list(self.claims.items()):
            if refs is not None and ref not in refs:
                continue
            if claim.drift is not None or not claim.changed:
                self._walking.pop(ref, None)
                continue
            if claim.mode != "control":
                # Shadow restores as Active would, but writes nothing; under the lock, as the
                # planner's decisions are, so one made meanwhile ends the walk for good.
                async with self._lock(ref):
                    if still is not None and not still(ref):
                        continue
                    step = self._walk_step(ref, claim) if walk else None
                    if step is not None and not self._due(ref, claim, control):
                        self._walk_later(ref, why, claim, control)
                        continue
                    if step is None:
                        claim.active, claim.last, claim.last_t = False, None, None
                    else:
                        self._took(claim, "set", {"value": step})
                    await self._save(claim)
                    if claim.changed:
                        self._walk_later(ref, why, claim, control)
                    else:
                        self._walking.pop(ref, None)
                continue
            step = None
            # The step and what follows from it, the next step or a retry, all under the lock:
            # a decision the planner makes in between ends them, and nothing after brings
            # them back.
            async with self._lock(ref):
                if still is not None and not still(ref):
                    continue
                if leaving and not _owing(claim):
                    continue
                if leaving and await self._stored_mode(ref) == "control":
                    await self._active_again(ref)
                    continue
                only = leaving and self._only_leaving(ref)
                other = self._other_device(claim)
                if other is not None:
                    await self._drifted(ref, other)
                    results[ref] = Result("refused", other)
                    await self._restored(ref)
                    continue
                setting = self.setting(ref)
                block = claim.active
                if claim.unsettled and setting is not None:
                    # What the device holds first: where it is now says how far the step back
                    # goes, and when it is due.
                    unresolved = await self._look(ref, claim, setting, restoring=True)
                    if setting.kind == "block" and unresolved in (None, UNRESOLVED):
                        # Released also where it isn't in place but may still come: a plugin
                        # that carries out one request after the other then undoes it.
                        block = claim.changed
                    elif unresolved is not None:
                        results[ref] = result = Result("refused", unresolved)
                    if ref not in results and not block and claim.last is None:
                        results[ref] = result = Result("unchanged")  # as found, for now
                if ref not in results:
                    if walk and not block:
                        step = self._walk_step(ref, claim)
                    if step is not None and not self._due(ref, claim, control):
                        self._walk_later(ref, why, claim, control, leaving=only)
                        continue  # its next step isn't due yet
                    try:
                        if block:
                            result = await self._act(
                                ref, "release", {}, "core", why, restoring=True
                            )
                        elif step is not None:
                            result = await self._act(
                                ref, "set", {"value": step}, "core", why, restoring=True
                            )
                        elif claim.baseline is not None:
                            result = await self._act(
                                ref, "set", {"value": claim.baseline}, "core", why, restoring=True
                            )
                        else:
                            continue
                    except Exception as e:  # noqa: BLE001 - logged and raised as an event
                        # One controlled setting failing never keeps the others from being
                        # restored.
                        failures.failed("restore", RESTORING, e, where=ref, logger=log, moment=True)
                        result = Result("dropped", f"restoring it failed: {e}")
                    back = step is None or same(step, claim.baseline)
                    if result.outcome == "unchanged" and back:  # already as found
                        claim.active, claim.last, claim.last_t = False, None, None
                        claim.pending = None
                        await self._save(claim)
                    results[ref] = result
                if claim.changed and claim.drift is None:
                    # As found, with a request still able to come: looked at once it isn't.
                    waiting = not claim.active and claim.last is None and claim.pending is None
                    lands = max((d.landed for d in claim.outstanding), default=0.0)
                    taken = result.outcome in TAKEN and claim.pending is None
                    if step is not None and taken and not waiting:
                        # A step taken: not a restore that failed, but one on its way.
                        await self._restored(ref)
                        self._walk_later(ref, why, claim, control, leaving=only)
                    else:
                        self._walking.pop(ref, None)
                        await self._retry_later(
                            ref,
                            why,
                            UNRESOLVED if waiting else result.detail or result.outcome,
                            leaving=only,
                            lands=lands,
                            waiting=waiting,
                        )
                else:
                    self._walking.pop(ref, None)
                    await self._restored(ref)
        if results:
            on_its_way = {ref for ref in results if ref in self._walking}
            outcome = (
                "ok"
                if self.all_restored(results)
                else "walking"
                if self.all_restored(set(results) - on_its_way)
                else "failed"
            )
            await self._audit.record(
                "core",
                "setting.restore",
                why=why,
                outcome=outcome,
                details={ref: r.outcome for ref, r in results.items()},
            )
        return results

    async def stopping(self, why: str) -> dict[str, Result]:
        """Restore controlled settings as Thermaestro stops, in one change each, as no later
        step may come; but leave as it is, where a fail-safe timeout in its route covers it
        and the planner manages it, a block active, or a heating offset changed: the gateway
        restores it should Thermaestro stay offline. A restart finds the block still active,
        so it doesn't let happen what the block keeps off, and the offset where it was, so
        the planner walks it on from there rather than from its restore value. In Shadow
        too, as Active would."""
        left: list[str] = []
        control = await self._control()

        def still(ref: str) -> bool:
            if self._leaves(ref, control):
                left.append(ref)
                return False
            return True

        results = await self.restore(why, still=still, walk=False)
        await self._alive(force=True)
        if left:
            await self._audit.record(
                "core", "setting.left", why=why, details={"settings": left, "to": "failsafe"}
            )
        return results

    def _leaves(self, ref: str, control: Control) -> bool:
        """Whether a stop leaves a controlled setting as it is (`stopping`): never one out of
        the mode it was changed in, which no planner decides on again."""
        claim = self.claims.get(ref)
        if claim is None or ref not in self._managed or not self.guarded(ref):
            return False
        if claim.mode != control.settings.get(ref, "off"):
            return False
        setting = self.setting(ref)
        offset = setting is not None and _offset(setting) and claim.changed
        return claim.active or offset

    def all_restored(self, refs: Collection[str]) -> bool:
        """Whether every one of these controlled settings is as found: none still changed by
        Thermaestro, none released instead."""
        for ref in refs:
            claim = self.claims.get(ref)
            if claim is not None and (claim.changed or claim.drift is not None):
                return False
        return True

    # --- The steps ----------------------------------------------------------------------

    async def _act(
        self,
        ref: str,
        op: Op,
        params: dict[str, Value],
        who: str,
        why: str | None,
        *,
        restoring: bool = False,
        moving: bool = False,
        protecting: bool = False,
    ) -> Result:
        """`moving`: the core moving a block the device described anew, which keeps what is
        in place rather than changing it, so it doesn't wait for the shortest time between
        two changes. `protecting`: as for `act`."""
        # When it was asked: the shortest time between two changes counts from here, in
        # Shadow and Active alike, not from however long the device took to answer.
        asked = self._clock()
        control = await self._control()
        mode: SettingMode = "control" if restoring else control.settings.get(ref, "off")
        setting = self.setting(ref)
        if mode == "off":
            return Result("refused", "this controlled setting is off")
        if setting is None:
            return await self._record(
                ref,
                op,
                params,
                who,
                why,
                mode,
                Result("dropped", "no such controlled setting, or its plugin isn't running"),
            )
        refusal = self._check(ref, setting, op, params, control, restoring, who)
        if refusal is None and mode == "control" and not restoring and setting.shadow_only:
            # Its route lets it be tried out in Shadow, and changes nothing.
            refusal = setting.shadow_only
        claim = self.claims.get(ref)
        if refusal is None and claim is None:
            claim, refusal = await self._claim(ref, setting, mode)
        if refusal is not None or claim is None:
            return await self._record(ref, op, params, who, why, mode, Result("refused", refusal))
        if self._beyond_reach(setting, op, params, claim) and not self.guarded(ref):
            # In Shadow too: it decides as Active would.
            unguarded = Result("refused", BEYOND_REACH)
            return await self._record(ref, op, params, who, why, mode, unguarded)
        if claim.mode != mode:
            if _owing(claim):  # what it was found at is still to be restored
                refused = Result("refused", "it isn't restored yet")
                return await self._record(ref, op, params, who, why, mode, refused)
            claim.mode = mode
            claim.active, claim.last, claim.last_t = False, None, None
        if claim.unsettled and mode == "control" and not restoring:  # a restore has looked
            # What the device holds first: a value read before the change in flight can't say.
            # A block is activated or released again whatever became of that one: what may still
            # come of it is kept, and looked at when it can't any more.
            unresolved = await self._look(ref, claim, setting)
            if unresolved is not None and (setting.kind != "block" or unresolved != UNRESOLVED):
                return await self._record(
                    ref, op, params, who, why, mode, Result("refused", unresolved)
                )
        coming = op == "release" and any(d.op == "activate" for d in claim.outstanding)
        # Nothing can read whether it is in place, and it may not be, or not stay so.
        going = claim.maybe_gone or any(d.op == "release" for d in claim.outstanding)
        again = op == "activate" and going and self._blind(ref, setting)
        if not (coming or again) and self._unchanged(claim, setting, op, params):
            if not restoring:
                # Wanted where it is: whatever was to restore it before is over, a walk back,
                # a restore to try again, or one after a fail-safe timeout's.
                self._walking.pop(ref, None)
                self._recovering.pop(ref, None)
                if ref in self._unrestored:
                    await self._restored(ref)
            return Result("unchanged")
        if not restoring:
            since = self._clock() - DAY_S
            written = await self._db.run(lambda t: _count(t, ref, since))
            # Back as found (a block released, a setting to its baseline) is never a runaway:
            # the changes away from it are what the guard counts.
            back = (op == "release" and claim.active) or (
                op == "set"
                and same(params.get("value"), claim.baseline, setting.params.get("value"))
            )
            refusal = self._limits(
                setting,
                claim,
                control,
                0 if back else written,
                back=back or moving,
                protecting=protecting,
            )
            if refusal is not None:
                return await self._record(
                    ref, op, params, who, why, mode, Result("refused", refusal)
                )
            # The mode again, with nothing waited for from here until the change is marked: one
            # changed meanwhile is seen here, or else finds the change, and restores it.
            if await self._stored_mode(ref) != mode:
                return await self._record(
                    ref, op, params, who, why, mode, Result("refused", MODE_CHANGED)
                )
            self._walking.pop(ref, None)  # decided on again: no longer walking back
        found = self._found(ref, setting)
        if mode == "control" and claim.unit is None:
            claim.unit = self._unit(ref)
        if mode == "shadow":
            self._took(claim, op, params, asked)
            await self._save(claim)
            return await self._record(
                ref, op, params, who, why, mode, Result("shadowed", "nothing was changed"), found
            )
        if not restoring:
            self._recovering.pop(ref, None)  # this change is newer than any recovery
        # Stored before it is sent: a process that stops before its fate is known still
        # knows the device may have taken it.
        unsure = claim.pending if claim.maybe_gone else None
        claim.pending = {"op": op, "params": params}
        delivery = Delivery(op, params)
        if setting.kind != "one_shot":
            claim.outstanding.append(delivery)  # beside any other: this one ends none of them
        self._sent[ref] = self._clock()
        try:
            await self._save(claim)
            result = await self._send(ref, setting, op, params)
        except BaseException:
            # Cut short: its plugin may have it still, and the device take it for as long as
            # the plugin's word is ever waited for.
            cut = self._written[ref] = self._clock()
            self._leave(claim, delivery, cut + self._act_timeout_s)
            claim.pending = unsure or claim.pending
            raise
        self._written[ref] = self._clock()
        unknown = result.outcome in ("lost", "timeout") or (
            result.outcome == "unverifiable" and result.detail == GONE
        )
        # Only the plugin's own word ends it, over a route that can tell: not that the device
        # reads as asked, which someone else may have done.
        said = result.accepted is not None or result.outcome == "device_refused"
        if (said and self.checkable(ref)) or result.outcome == "dropped":
            claim.outstanding = [d for d in claim.outstanding if d is not delivery]
        else:
            self._leave(claim, delivery, self._clock() + self._act_timeout_s)
        landing = setting.kind == "block" and op == "activate"
        if unknown and (landing or _readable(setting, op)):
            # A reading after now says what the device holds (`_on_value`), or the next start.
            if landing:
                self._assume(claim, op, params)
        else:
            claim.pending = None
            if unknown:
                self._assume(claim, op, params)
            elif result.outcome in TAKEN:
                self._took(claim, op, params, asked)
            else:
                claim.pending = unsure  # not done: as little known as before
        await self._save(claim)
        resolved = claim.pending is None and result.outcome in TAKEN
        if resolved and not restoring and ref in self._unrestored:
            await self._restored(ref)  # the planner has it again
        recorded = await self._record(ref, op, params, who, why, mode, result, found)
        if unknown and setting.held is not None and op in ("activate", "release"):
            # Taken as taken only until the device says: read now, not at the next round.
            await self._confirm(ref, setting, asked=op == "activate")
        return recorded

    async def _write(
        self, ref: str, instance: str, point: str, value: float, who: str, why: str | None
    ) -> Result:
        params: dict[str, Value] = {"value": value}

        async def done(result: Result, found: dict[str, dict[str, Any]] | None = None) -> Result:
            return await self._record(
                ref, "write", params, who, why, "control", result, found, action="device.write"
            )

        if who in AUTOMATIC:
            return await done(Result("refused", "only a person may write a device's settings"))
        found_instance = self._host.instances.get(instance)
        link = (
            found_instance.link
            if found_instance is not None and found_instance.state is State.UP
            else None
        )
        if link is None or found_instance is None:
            return await done(Result("dropped", "its plugin isn't running"))
        hello = found_instance.hello
        if hello is None or "write" not in hello.features:
            return await done(Result("refused", "its plugin doesn't take writes"))
        datapoint = point.rpartition("/")[2]
        refusal, under = self._under(instance, datapoint)
        if refusal is not None:
            return await done(Result("refused", refusal))
        control = await self._control()
        written = await self._db.run(lambda t: _count(t, ref, self._clock() - DAY_S))
        if written >= control.guard:
            return await done(
                Result("refused", f"stopped by the runaway guard: {control.guard} writes in a day")
            )
        observed = self._values.latest.get(Key(instance, point))
        found = (
            {point: {"value": observed.value, "unit": observed.unit}}
            if observed is not None and observed.quality == "good"
            else None
        )
        register = _register(instance, datapoint)
        earlier = self._strays.get(register, 0.0)
        self._strays[register] = math.inf
        self._writing.add(ref)
        final, result, refused = None, None, False
        try:
            try:
                async for fate in link.write(point, value, timeout=self._act_timeout_s):
                    final = fate
            except TimeoutError:
                return await done(Result("timeout", "the plugin didn't say what became of it"))
            except (Closed, CapError) as e:
                refused = isinstance(e, CapError)
                return await done(Result("dropped", f"the plugin's connection: {e}"))
            if final is None or final.stage == "dropped":
                refused = final is not None
                return await done(Result("dropped", final.detail if final else None), found)
            if final.stage == "device_refused":
                refused = True
                return await done(Result("device_refused", final.detail), found)
            result = await self._read_back(link, point, value, final.t)
        finally:
            self._writing.discard(ref)
            # As for a controlled setting's: only the plugin's word ends it, not what is read.
            said = refused or (final is not None and final.stage == "device_accepted")
            now = self._clock()
            self._strays[register] = earlier if said else now + self._act_timeout_s
            self._wrote[register] = max(now, self._strays[register])
            if not refused and (not said or result is None or result.outcome in TAKEN):
                await self._retire(under)
        return await done(result, found)

    async def _read_back(self, link: Link, point: str, value: float, accepted: datetime) -> Result:
        """Whether a written setting reads what was written: its value, or its raw count
        in the steps it reads in (a register shown as words or as on/off)."""
        deadline = clocks.monotonic() + self._verify_s
        observed: Value | None = None
        while True:
            try:
                answer = await link.read([point], after=accepted, timeout=self._verify_s)
            except (TimeoutError, CapError):
                answer = None
            except Closed:
                return Result("unverifiable", GONE)
            if answer is not None:
                for envelope in answer.values:
                    if envelope.quality != "good" or not _after(envelope, accepted):
                        continue
                    raw = envelope.raw
                    step = envelope.resolution or 1.0
                    counted = (
                        isinstance(raw, int | float)
                        and not isinstance(raw, bool)
                        and same(raw * step, value)
                    )
                    if same(envelope.value, value) or counted:
                        return Result("verified")
                    observed = envelope.value
            left = deadline - clocks.monotonic()
            if left <= 0:
                break
            await asyncio.sleep(min(self._poll_s, left))
        if observed is None:
            return Result("timeout", "no fresh value came back")
        return Result("not_retained", f"accepted, but it reads {observed}")

    def found(self, ref: str) -> dict[str, dict[str, Any]]:
        """What the device shows now at the points a controlled setting is checked by and rests
        on."""
        setting = self.setting(ref)
        return self._found(ref, setting) if setting is not None else {}

    def _found(self, ref: str, setting: ControlledSetting) -> dict[str, dict[str, Any]]:
        """What the device shows now where a change of the controlled setting can be
        compared: the point it is checked by, and the ones it writes, each with its unit."""
        instance, path = split(ref)
        node = path.rpartition("/")[0]
        points = [setting.verify.point] if setting.verify.point else []
        points += [f"{node}/{t}" if node else t for t in setting.touches]
        out: dict[str, dict[str, Any]] = {}
        for point in dict.fromkeys(points):
            observed = self._values.latest.get(Key(instance, point))
            if observed is not None and observed.quality == "good":
                out[point] = {"value": observed.value, "unit": observed.unit}
        return out

    def _check(
        self,
        ref: str,
        setting: ControlledSetting,
        op: Op,
        params: dict[str, Value],
        control: Control,
        restoring: bool,
        who: str,
    ) -> str | None:
        """Why the request may not go ahead, or None."""
        if setting.unavailable is not None:
            return setting.unavailable
        if op not in OPS[setting.kind]:
            return f"a controlled setting of the {setting.kind} kind doesn't take {op}"
        if who in AUTOMATIC and self._for_people(ref, setting):
            return "only a person may use this controlled setting"
        claim = self.claims.get(ref)
        if claim is not None and claim.drift is not None:
            return f"released after a change Thermaestro didn't make: {claim.drift}"
        if restoring:
            return None
        assumed = assume(setting)
        if not assumed.works:
            return "whether this setting works isn't known well enough to use it unattended"
        for feature in setting.competing_features:
            if feature.can_disable.trusted and feature.can_disable.value is False:
                return f"{feature.name} can't be switched off"
            if feature.name not in control.confirmed_off.get(ref, ()):
                return f"{feature.name} may be on: confirm it's switched off"
        instance, _ = split(ref)
        strays = [self._strays.get(_register(instance, t), 0.0) for t in setting.touches]
        if max(strays, default=0.0) > self._clock():
            return STRAY
        for other, held in self.claims.items():
            if other == ref or split(other)[0] != instance:
                continue
            if held.drift is not None and not _waits(held):
                continue
            other_setting = self.setting(other)
            if other_setting is not None and set(other_setting.touches) & set(setting.touches):
                return (
                    f"it changes the same as {split(other)[1]}, which Thermaestro already controls"
                )
        if setting.preconditions.value:
            if not setting.preconditions.trusted:
                return "its preconditions aren't known well enough"
            for condition in setting.preconditions.value:
                if not self._holds(instance, condition):
                    return f"{condition} doesn't hold"
        if op in ("set", "feed"):
            return self._fits(setting, params, claim)
        return None

    @staticmethod
    def _beyond_reach(
        setting: ControlledSetting, op: Op, params: dict[str, Value], claim: Claim | None
    ) -> bool:
        """Whether a heating offset's change is further from its restore value than may be
        left behind: made only with the fail-safe timeout in its route armed for it."""
        if op != "set" or not _offset(setting) or claim is None:
            return False
        value, baseline = params.get("value"), claim.baseline
        if isinstance(value, bool) or isinstance(baseline, bool):
            return False
        if not isinstance(value, int | float) or not isinstance(baseline, int | float):
            return False
        return abs(value - baseline) > OFFSET_REACH + 1e-9

    def _limits(
        self,
        setting: ControlledSetting,
        claim: Claim,
        control: Control,
        written: int,
        *,
        back: bool = False,
        protecting: bool = False,
    ) -> str | None:
        """The limits on how often a controlled setting changes, checked once a request would
        change something: the runaway guard (`written`: the setting's writes in the last
        day), and the shortest time between two changes, for a setting, a block and a one-shot
        setting alike. A change `back` to the original (a block released, a setting to its
        restore value) never waits: it is what safety asks for. A change `protecting` a
        minimum waits only for the device's own shortest interval, not the household's."""
        if written >= control.guard:
            return f"stopped by the runaway guard: {control.guard} writes in a day"
        if claim.last_t is None or back:
            return None
        held_apart = setting.kind in ("setting", "block", "one_shot") and not protecting
        hold = control.min_hold_s if held_apart else 0.0
        if setting.min_interval_s.trusted:
            hold = max(hold, setting.min_interval_s.value or 0.0)
        if claim.last_t + hold - HOLD_SLACK_S > self._clock():
            return f"changed less than {round(hold / 60)} min ago"
        return None

    def _fits(
        self, setting: ControlledSetting, params: dict[str, Value], claim: Claim | None
    ) -> str | None:
        """Whether the value is one the controlled setting takes: in its range, or, where
        the range isn't known, one already observed on this device."""
        for name, param in setting.params.items():
            if name not in params:
                return f"no {name} given"
            value = params[name]
            observed = [] if claim is None else [claim.baseline, claim.last]
            if param.type == "enum":
                if param.enum.trusted and param.enum.value is not None:
                    if str(value) not in param.enum.value:
                        return f"{value!r} isn't one of {', '.join(param.enum.value)}"
                elif not any(same(value, s) for s in observed):
                    return (
                        f"{value!r} hasn't been observed on this device,"
                        " and its values aren't known"
                    )
                continue
            if isinstance(value, bool) or not isinstance(value, int | float):
                return f"{name} is a number"
            limits = assume(setting).ranges.get(name)
            if limits is None:
                if not any(same(value, s) for s in observed):
                    return f"{value} hasn't been observed on this device, and its range isn't known"
                continue
            if limits.min is not None and value < limits.min:
                return f"{value:g} is below {limits.min:g}"
            if limits.max is not None and value > limits.max:
                return f"{value:g} is above {limits.max:g}"
            if (
                limits.step
                and abs(
                    round((value - (limits.min or 0)) / limits.step) * limits.step
                    - (value - (limits.min or 0))
                )
                > 1e-9
            ):
                return f"{value:g} isn't in steps of {limits.step:g}"
        unknown = set(params) - set(setting.params)
        if unknown:
            return f"{', '.join(sorted(unknown))} isn't a parameter of this controlled setting"
        return None

    async def _claim(
        self, ref: str, setting: ControlledSetting, mode: SettingMode
    ) -> tuple[Claim | None, str | None]:
        baseline: Value | None = None
        if setting.needs_baseline and setting.kind != "block":
            found = self._readback(ref, setting)
            wrote = max(
                (self._wrote.get(_register(split(ref)[0], t), 0.0) for t in setting.touches),
                default=0.0,
            )
            if wrote and not (found and found.t_observed and found.t_observed.timestamp() > wrote):
                found = await self._read_since(ref, setting, wrote)
                self._written[ref] = max(wrote, self._written.get(ref, 0.0))
            if found is None:
                return None, "no baseline: its value can't be read now"
            baseline = reading(found, setting.params.get("value"))
        claim = Claim(ref, self._clock(), baseline, mode)
        self.claims[ref] = claim
        await self._save(claim)
        await self._audit.record(
            "core", "setting.claim", details={"setting": ref, "baseline": baseline, "mode": mode}
        )
        return claim, None

    def _unchanged(
        self, claim: Claim, setting: ControlledSetting, op: Op, params: dict[str, Value]
    ) -> bool:
        if op == "activate":
            return claim.active
        if op == "release":
            return not claim.active
        if op != "set":
            return False
        # What Thermaestro set (in Shadow: would have) stands until something else changes
        # it, which releases the setting; until it sets anything, the device's own value.
        param = setting.params.get("value")
        target = params.get("value")
        if claim.last is not None:
            return same(claim.last, target, param)
        found = self._readback(claim.setting, setting)
        if found is None:
            return False
        if (claim.last_t is not None or claim.setting in self._written) and (
            found.t_observed is None or found.t_observed.timestamp() <= self._set_at(claim)
        ):
            # Read before Thermaestro last set it back to its baseline, or not known to be
            # read after: that stands.
            return same(claim.baseline, target, param)
        return same(reading(found, param), target, param)

    async def _send(
        self, ref: str, setting: ControlledSetting, op: Op, params: dict[str, Value]
    ) -> Result:
        instance, path = split(ref)
        found = self._host.instances.get(instance)
        link = found.link if found is not None and found.state is State.UP else None
        if link is None:
            return Result("dropped", "its plugin isn't running")
        # With a setting's change, what a fail-safe timeout in its route would restore; and,
        # for a value that can't be left behind, that it is armed, checked again now, as the
        # route may have lost it since the change was decided.
        claim = self.claims.get(ref)
        baseline = claim.baseline if op == "set" and claim is not None else None
        required = self._beyond_reach(setting, op, params, claim)
        if required and not self.guarded(ref):
            return Result("dropped", BEYOND_REACH)
        self._writing.add(ref)
        try:
            final = None
            try:
                async for fate in link.act(
                    path,
                    op,
                    params,
                    timeout=self._act_timeout_s,
                    baseline=baseline,
                    failsafe_required=required,
                ):
                    final = fate
            except TimeoutError:
                return Result("timeout", "the plugin didn't say what became of it")
            except Closed:
                # Sent, maybe taken: a connection ending says nothing of the device.
                return Result("lost", LOST)
            except CapError as e:
                return Result("dropped", f"the plugin refused it: {e}")
            if final is None or final.stage == "dropped":
                return Result("dropped", final.detail if final else None)
            if final.stage == "device_refused":
                return Result("device_refused", final.detail)
            if final.stage == "unknown" and not _readable(setting, op):
                # Neither taken nor refused, and nothing to read it by: not known, so a
                # release leaves the block active, to be restored.
                return Result("timeout", final.detail or UNKNOWN)
            result = await self._verify(link, instance, setting, op, params, final.t)
            if final.stage == "device_accepted":
                return replace(result, accepted=final.t)
            if result.outcome == "not_retained":
                # Nobody accepted it: what it reads may be from before it lands.
                return Result("timeout", final.detail or UNKNOWN)
            return result
        finally:
            self._writing.discard(ref)

    async def _verify(
        self,
        link: Link,
        instance: str,
        setting: ControlledSetting,
        op: Op,
        params: dict[str, Value],
        accepted: datetime,
    ) -> Result:
        check = setting.verify
        if not self.checkable(f"{instance}:{setting.path}"):
            # Its fate isn't known: still to be restored, as nothing read there can say.
            return Result("timeout", "its route can't say what became of a change")
        if setting.kind == "block" and setting.held is not None and op == "release":
            # Accepted isn't over: released only once a reading taken since says the block is
            # no longer in place. Out of Active nothing checks it later.
            found = await self._poll(link, setting.held, False, None, accepted, self._verify_s)
            if found.outcome == "not_retained":
                return Result("not_retained", "accepted, but the block is still in place")
            return found
        if check.kind == "none":
            return Result("unverifiable", "this controlled setting can't be checked")
        if check.kind == "effect":
            # The expectation is what activating does; a release only ends it.
            return Result("awaiting_effect", None if op == "release" else check.expectation)
        if op not in ("set", "feed") or check.point is None:
            return Result("unverifiable", "a readback can't show this")
        wait = assume(setting).effect_delay_s or self._verify_s
        target, param = params.get("value"), setting.params.get("value")
        return await self._poll(link, check.point, target, param, accepted, wait)

    async def _poll(
        self,
        link: Link,
        point: str,
        target: Value | None,
        param: Param | None,
        accepted: datetime,
        wait: float,
    ) -> Result:
        """Read `point` until a reading taken since `accepted` shows `target`, for `wait`
        seconds: verified; else what it read, not retained; nothing read since, a timeout."""
        deadline = clocks.monotonic() + wait
        observed: Value | None = None
        while True:
            try:
                answer = await link.read([point], after=accepted, timeout=max(1.0, wait))
            except (TimeoutError, CapError):
                answer = None
            except Closed:
                return Result("unverifiable", GONE)
            if answer is not None:
                for envelope in answer.values:
                    if envelope.quality != "good" or not _after(envelope, accepted):
                        continue
                    if same(reading(envelope, param), target, param):
                        return Result("verified")
                    observed = reading(envelope, param)
            left = deadline - clocks.monotonic()
            if left <= 0:
                break
            await asyncio.sleep(min(self._poll_s, left))
        if observed is None:
            return Result("timeout", "no fresh value came back")
        return Result("not_retained", f"accepted, but it reads {observed}")

    def _took(
        self, claim: Claim, op: Op, params: dict[str, Value], at: float | None = None
    ) -> None:
        """A change taken: its state, and when (`at`, when it was asked; else now)."""
        if op == "activate":
            claim.active = True
        elif op == "release":
            claim.active = False
        elif op in ("set", "feed"):
            value = params.get("value")
            claim.last = None if same(value, claim.baseline) else value
        claim.last_t = at if at is not None else self._clock()
        self._renewed[claim.setting] = claim.last_t

    def _assume(self, claim: Claim, op: Op, params: dict[str, Value]) -> None:
        """A change whose fate isn't known, on a controlled setting that can't be read: taken
        as the state from which restoring is still needed. A release leaves the block active;
        a setting set back to its baseline leaves it as it was."""
        if op == "release":
            return
        if op in ("set", "feed") and same(params.get("value"), claim.baseline):
            return
        self._took(claim, op, params)

    def _over(self, claim: Claim, at: float | None = None) -> bool:
        """Whether no request made for it can come any more, now or since `at`."""
        now = self._clock() if at is None else at
        return all(d.landed <= now for d in claim.outstanding)

    @staticmethod
    def _leave(claim: Claim, delivery: Delivery, landed: float) -> None:
        """A request that may still be carried out until `landed`, in place of an earlier one
        just like it that could until sooner."""
        delivery.landed = landed
        alike = (delivery.op, delivery.params)
        claim.outstanding = [
            d for d in claim.outstanding if d is delivery or (d.op, d.params) != alike
        ]

    def _observe(
        self,
        ref: str,
        claim: Claim,
        now: Value | None,
        param: Param | None,
        *,
        over: bool,
        restoring: bool = False,
    ) -> str | None:
        """What a reading taken since the last request says of a setting Thermaestro changed.
        None: what the device holds is known, and it is a value of Thermaestro's or the one
        from before. UNRESOLVED: not yet. Else why the setting was released: someone else
        changed it. Released at once, so nothing writes over that change before it is stored
        (`_record_drift`).

        Outstanding requests stay so unless it is `over`: only then can a value none of them
        set, nor was there before, be someone else's last word. `restoring`: the value from
        before is enough to restore from, whether or not the change in flight still comes."""
        pending = claim.pending
        before = claim.last if claim.last is not None else claim.baseline
        waits = pending is not None and not over and not restoring
        sent = _candidates(pending, param, now) if pending is not None else None
        others = [d.params.get("value") for d in claim.outstanding if d.op in ("set", "feed")]
        mine = sent if sent is not None else next((v for v in others if same(now, v, param)), None)
        if same(now, before, param):
            if waits:
                return UNRESOLVED
        elif mine is None and not over:
            return UNRESOLVED
        elif mine is None and (pending is not None or claim.last is not None):
            asked = pending["params"].get("value") if pending is not None else None
            claim.pending, claim.outstanding = None, []
            claim.let_go(
                f"it reads {now}, not {before} as set"
                if pending is None
                else f"it reads {now}, neither {asked} as sent nor {before}"
            )
            return claim.drift
        if mine is not None and (pending is not None or not same(now, before, param)):
            claim.last = None if same(mine, claim.baseline, param) else mine
            claim.last_t = self._clock()
            self._renewed[ref] = claim.last_t
        claim.pending = None
        if over:
            claim.outstanding = []
        return None

    def _presume(self, ref: str, claim: Claim, *, over: bool) -> None:
        """What nothing can read is taken as the state from which restoring is still needed:
        the change in flight as taken, and once no request can come any more, each that would
        have left it changed as having come. A block that may as well not be in place is that
        too (`Claim.maybe_gone`): an activation not accepted, or a release that may have come
        after it. Over a route that never says what was accepted, an activation sent whole is
        taken as taken, rather than sent again for good."""
        pending, claim.pending = claim.pending, None
        came = {d.op for d in claim.outstanding} if over else set()
        unsure = ("release" if claim.active else "activate") in came
        if pending is not None and pending["op"] == "activate":
            unsure = (
                unsure or MAYBE_GONE in pending["params"] or not claim.active or self.checkable(ref)
            )
        elif pending is not None:
            self._assume(claim, pending["op"], pending["params"])
        if over:
            for d in claim.outstanding:
                if d.op != "activate" and d.changes(claim.baseline):
                    self._took(claim, d.op, d.params)
            claim.outstanding = []
        if unsure:
            claim.active = True
            claim.pending = {"op": "activate", "params": {MAYBE_GONE: True}}

    def _blind(self, ref: str, setting: ControlledSetting) -> bool:
        """Whether it is a block nothing can read to be in place or not."""
        return setting.kind == "block" and (setting.held is None or not self.checkable(ref))

    def _read_by(self, ref: str, setting: ControlledSetting) -> str | None:
        """The point that says what the device holds; None where nothing can."""
        if setting.kind == "block":
            return None if self._blind(ref, setting) else setting.held
        return setting.verify.point if _readable(setting, "set") else None

    async def _came(self, ref: str, claim: Claim, setting: ControlledSetting) -> bool:
        """A setting released for someone else's change, with requests of Thermaestro's that
        might have come after it and can't any more: the device, read since, says. One of
        theirs, it stays released. One of Thermaestro's, the release is withdrawn, and it is
        restored as any other; so too where nothing can read it. Whether it is known. Under
        its lock."""
        late = [d for d in claim.outstanding if d.changes(claim.baseline)]
        point, param = self._read_by(ref, setting), setting.params.get("value")
        mine: Delivery | None = late[-1]
        if self._other_device(claim) is not None:
            mine = None  # nothing of Thermaestro's to restore on this one
        elif point is not None:
            since = max(self._written.get(ref, self._born), *(d.landed for d in claim.outstanding))
            back = await self._read_point(ref, point, since)
            if back is None or self.claims.get(ref) is not claim:
                return False
            if setting.kind == "block":
                if not isinstance(back.value, bool):
                    return False
                mine = mine if back.value else None
            else:
                now = reading(back, param)
                mine = next((d for d in late if same(now, d.params.get("value"), param)), None)
        claim.pending, claim.outstanding = None, []
        if mine is not None:
            log.warning("%s: a change made earlier came after %s", ref, claim.drift)
            claim.drift = None
            self._took(claim, mine.op, mine.params)
            if ref not in self._sent:
                self._look_again(ref)  # left by an earlier run: seen to as at a start
        await self._save(claim)
        return True

    async def _look(
        self, ref: str, claim: Claim, setting: ControlledSetting, *, restoring: bool = False
    ) -> str | None:
        """What the device holds, before acting on a setting with a request not settled: by
        reading it anew, since a value read before says nothing of it. As `_observe`, and
        UNRESOLVED too where it can't be read now (its plugin down, no fresh value). Under its
        lock. Once no request can come any more, only a reading since then settles it."""
        block, pending = setting.kind == "block", claim.pending
        over = self._over(claim)
        point = self._read_by(ref, setting)
        if point is None:
            self._presume(ref, claim, over=over)
            await self._save(claim)
            return None
        since = self._written.get(ref, self._born)
        if over:
            since = max([since, *(d.landed for d in claim.outstanding)])
        back = await self._read_point(ref, point, since)
        # Meanwhile a reading the device pushed may have settled it, or released it: that stands.
        if self.claims.get(ref) is not claim:
            return UNRESOLVED
        if claim.drift is not None:
            return claim.drift
        if claim.pending is not pending:
            return None
        if back is None:
            return UNRESOLVED
        if block:
            if not isinstance(back.value, bool):
                return UNRESOLVED
            if pending is not None and not over and not restoring:
                if back.value != (pending["op"] == "activate"):
                    return UNRESOLVED
            elif pending is None and back.value != claim.active:
                log.info("%s: a request made earlier came late: %s", ref, _state(back.value))
            if back.value and not claim.active:
                self._took(claim, "activate", {})
            claim.active, claim.pending = back.value, None
            if over:
                claim.outstanding = []
            await self._save(claim)
            return None
        param = setting.params.get("value")
        why = self._observe(ref, claim, reading(back, param), param, over=over, restoring=restoring)
        if why is None:
            await self._save(claim)
        elif claim.drift is not None:
            await self._record_drift(ref, claim)
        return why

    async def _late_requests(self) -> None:
        """Once nothing outstanding can come any more, the device is read anew: a request may
        have come after what was read, set or restored since. What a restore still sees to is
        left to it."""
        while True:
            await asyncio.sleep(self._poll_s)
            for ref, claim in list(self.claims.items()):
                if not claim.outstanding or not self._over(claim):
                    continue
                if ref in self._unrestored or ref in self._recovering or ref in self._reconciling:
                    continue
                if self._clock() < self._look_due.get(ref, 0.0):
                    continue
                self._look_due[ref] = self._clock() + RETRY_S
                try:
                    async with self._lock(ref):
                        if self.claims.get(ref) is not claim or not self._over(claim):
                            continue
                        setting = self.setting(ref)
                        if _waits(claim):
                            if setting is None or not await self._came(ref, claim, setting):
                                continue
                        elif not _owing(claim):  # none would leave it changed
                            claim.outstanding = []
                            await self._save(claim)
                        elif setting is None or (
                            await self._look(ref, claim, setting) == UNRESOLVED
                        ):
                            continue
                    self._look_due.pop(ref, None)
                except Exception as e:  # noqa: BLE001 - one never keeps the others waiting
                    failures.failed("restore", RESTORING, e, where=ref, logger=log, moment=True)

    async def _read_since(
        self, ref: str, setting: ControlledSetting, since: float
    ) -> Envelope | None:
        """A good reading of the controlled setting's point taken after `since`, asked of the
        device; None where there is none (its plugin down, no answer, only older readings)."""
        return await self._read_point(ref, setting.verify.point, since)

    async def _read_point(self, ref: str, point: str | None, since: float) -> Envelope | None:
        """A good reading of `point`, of the controlled setting's device, taken after `since`;
        none over a route whose readings can't say so (`checkable`)."""
        instance, _ = split(ref)
        found = self._host.instances.get(instance)
        link = found.link if found is not None and found.state is State.UP else None
        if link is None or point is None or not self.checkable(ref):
            return None
        after = _not_before(since)
        try:
            answer = await link.read([point], after=after, timeout=self._verify_s)
        except (TimeoutError, CapError, Closed):
            return None
        return next((e for e in answer.values if e.quality == "good" and _after(e, after)), None)

    async def confirm_blocks(self) -> None:
        """Before the planner decides: each block still to be moved, moved (`_move`); then
        each block in Active with a request not settled, looked at (`_look`), and each that
        names a `held` point, checked against the device (`_confirm`), so the planner decides
        from what the device has."""
        for ref in sorted(self._unmoved):
            await self._move(ref)
        for ref in list(self.claims):
            setting = self.setting(ref)
            if setting is None or setting.kind != "block":
                continue
            async with self._lock(ref):
                claim = self.claims.get(ref)
                if (
                    claim is not None
                    and claim.unsettled
                    and _owing(claim)
                    and (claim.pending is not None or self._over(claim))
                ):
                    await self._look(ref, claim, setting)
                if setting.held is not None:
                    await self._confirm(ref, setting)

    async def _confirm(
        self, ref: str, setting: ControlledSetting, asked: bool | None = None
    ) -> None:
        """A block as Thermaestro has it, checked against a reading of its `held` point taken
        since its last write came back, or, with none in this run, since the start: one the
        plugin took since serves, so a round adds no traffic. Where they disagree, the
        device's state is taken. Right after a write whose fate
        wasn't known (`asked`: what it asked for), a reading that agrees with the write only
        settles that; any other disagreement means the block didn't take, or was undone or
        left in place by something else, and is recorded and raised, so the planner decides
        again: it activates the block again, or releases it again. A reading that can't be
        had changes nothing: the next round reads it again."""
        claim = self.claims.get(ref)
        if (
            claim is None
            or claim.mode != "control"
            or claim.drift is not None
            or (claim.pending is not None and asked is None)
            or setting.kind != "block"
        ):
            return
        back = await self._read_point(ref, setting.held, self._written.get(ref, self._began))
        if back is None or not isinstance(back.value, bool):
            return
        held = back.value
        if held and claim.pending is not None:
            claim.pending = None  # in place; whether the request may still come is kept apart
            await self._save(claim)
        if held == claim.active:
            return
        believed = claim.active
        claim.active = held
        await self._save(claim)
        if held == asked:
            log.info("%s: the write whose fate wasn't known took", ref)
            return
        log.warning("%s: Thermaestro had it %s, the device %s", ref, _state(believed), _state(held))
        args = {"setting": ref}
        await self._audit.record(
            "core",
            "setting.lapsed",
            outcome=_state(held),
            details={**args, "believed": _state(believed)},
        )
        if self.events is not None:
            await self.events.moment(
                f"setting.lapsed:{ref}", Raise("setting.lapsed", ref, LAPSED[held], args)
            )

    async def _record(
        self,
        ref: str,
        op: Op | Literal["write"],
        params: dict[str, Value],
        who: str,
        why: str | None,
        mode: SettingMode,
        result: Result,
        found: dict[str, dict[str, Any]] | None = None,
        *,
        action: str = "setting.act",
    ) -> Result:
        row = (
            self._clock(),
            ref,
            op,
            json.dumps(params),
            who,
            why,
            mode,
            result.outcome,
            result.detail,
        )
        said = [[message, values] for message, values in _SAID.get()]

        def write(tx: Transaction) -> None:
            act = tx.execute(
                "INSERT INTO acts (t, setting, op, params, who, why, mode, outcome, detail)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                row,
            ).lastrowid
            if found is not None:
                tx.execute(
                    "INSERT INTO act_found (act, found) VALUES (?, ?)", (act, json.dumps(found))
                )
            if said:
                tx.execute(
                    "INSERT INTO act_said (act, said) VALUES (?, ?)", (act, json.dumps(said))
                )

        await self._db.run(write)
        if (
            result.outcome in COUNTED
            or result.outcome == "dropped"
            or "guard" in (result.detail or "")
        ):
            await self._audit.record(
                who,
                action,
                why=why,
                outcome=result.outcome,
                details={
                    "setting": ref,
                    "op": op,
                    "params": params,
                    "mode": mode,
                    "detail": result.detail,
                },
            )
        if result.outcome == "not_retained":
            log.warning("%s: %s was accepted but not kept (%s)", ref, op, result.detail)
        return result

    # --- What happens without being asked ---------------------------------------------

    def _on_value(self, instance: str, envelope: Envelope) -> None:
        """A setting Thermaestro changed now reads something else: someone else changed
        it. Only a reading that says when the device took it counts: one that doesn't may
        have been taken before the change, and come in late, so it says nothing of it; nor
        does one over a route that can't tell (`checkable`)."""
        if envelope.quality != "good" or envelope.t_observed is None:
            return
        for ref, claim in list(self.claims.items()):
            if (
                split(ref)[0] != instance
                or claim.mode != "control"
                or claim.drift is not None
                or ref in self._writing
                or not self.checkable(ref)
            ):
                continue
            setting = self.setting(ref)
            if setting is None or setting.verify.kind != "readback":
                continue
            if setting.verify.point != envelope.point:
                continue
            observed = envelope.t_observed.timestamp()
            param = setting.params.get("value")
            now = reading(envelope, param)
            if claim.unsettled:
                if observed <= self._written.get(ref, self._born):
                    continue
                before = (claim.last, claim.pending, len(claim.outstanding))
                over = self._over(claim, observed)
                self._observe(ref, claim, now, param, over=over)
                if claim.drift is not None:
                    self._spawn(self._record_drift(ref, claim))
                elif before != (claim.last, claim.pending, len(claim.outstanding)):
                    self._spawn(self._save(claim))
                    if ref in self._unrestored and claim.last is not None:
                        self._unrestored[ref].due = 0.0  # it came: restored now
                continue
            if claim.last is None:
                continue
            if claim.last_t is not None and observed <= self._set_at(claim):
                continue
            if not same(now, claim.last, param):
                self._spawn(self._drifted(ref, f"it reads {now}, not {claim.last} as set"))

    def _on_event(self, instance: str, message: Message) -> None:
        if isinstance(message, FailsafeTriggered):
            self._spawn(self._triggered(f"{instance}:{message.setting}", message))
            return
        if isinstance(message, Described):
            # Heard from `listen` on, so a block a plugin moved as it came up is moved too:
            # at once once started, else before the planner's first round (`confirm_blocks`).
            for described in message.settings:
                ref = f"{instance}:{described.path}"
                claim = self.claims.get(ref)
                if claim is not None and claim.active and claim.drift is None:
                    self._unmoved.add(ref)
                    if self._started:
                        self._spawn(self._move(ref))
            return
        if not self._started:
            return
        if not isinstance(message, ForeignWrite):
            return
        # Over a route that can't tell (`checkable`), a write it shows may be one from before
        # the change, or Thermaestro's own, come in late: it ends nothing, as no reading does.
        for ref, claim in self.claims.items():
            if (
                split(ref)[0] != instance
                or claim.mode != "control"
                or claim.drift is not None
                or not self.checkable(ref)
            ):
                continue
            setting = self.setting(ref)
            if setting is not None and claim.changed and message.datapoint in setting.touches:
                why = f"another client wrote {message.datapoint}"
                over = not claim.unsettled and ref not in self._writing
                self._spawn(self._drifted(ref, why) if over else self._overlapped(ref, why))

    async def _triggered(self, ref: str, message: FailsafeTriggered) -> None:
        """A fail-safe timeout in the controlled setting's route triggered while Thermaestro
        was offline. Restored, the setting is as found: a reading of its baseline isn't
        someone else's change, and one that came first and released the setting is taken
        back. Skipped, someone else's value stands, as Thermaestro's own reading would have
        found; what may still come over it stays Thermaestro's to restore (`_came`). Refused
        or not answered, the setting is still as Thermaestro set it. A change
        Thermaestro sent after the timeout triggered (or, where when isn't known, after the
        report came in) isn't the one the report is about: that stands.

        A restore that may have written a value of Thermaestro's own other than the
        baseline (in `put`: a baseline chosen anew and not taken, the gateway's answers lost
        or Thermaestro stopped meanwhile) is a change whose fate isn't known, until a
        reading says which (`_after_restore`). Which those values are is told from the
        baseline in the controlled setting's own terms, so a report that names them waits
        for the setting's description, which its plugin may not have given yet as it
        starts."""
        if message.outcome == "restored" and message.put is not None:
            await self._described(ref)
        async with self._lock(ref):
            claim = self.claims.get(ref)
            triggered = (message.triggered or message.t).timestamp()
            if claim is not None and self._changed_since(ref, claim) > triggered:
                log.info(
                    "%s: a fail-safe timeout report from before its latest change: ignored",
                    ref,
                )
                claim = None
            if claim is not None and message.outcome == "restored":
                setting = self.setting(ref)
                put = self._put_elsewhere(claim, setting, message.put)
                if (
                    claim.drift is not None
                    and setting is not None
                    and self._as_found(ref, setting, put)
                ):
                    log.info(
                        "%s: released on a reading the gateway's restore made: release withdrawn",
                        ref,
                    )
                    claim.drift = None
                if claim.drift is None:
                    claim.active = False
                    claim.last = None
                    claim.last_t = self._clock()
                    claim.pending = None
                    if put:
                        # Any of them may be what the device holds: a reading resolves which.
                        claim.pending = {"op": "set", "params": {"value": put[-1], "or": put}}
                        self._written[ref] = max(self._written.get(ref, 0.0), triggered)
                        token = self._recovering[ref] = object()
                        self._spawn(self._after_restore(ref, claim, token))
                    await self._save(claim)
            elif claim is not None and message.outcome == "skipped" and claim.drift is None:
                claim.let_go(f"while Thermaestro was offline, it was changed to {message.found}")
                await self._record_drift(ref, claim)
        args = {"setting": ref, "found": message.found}
        await self._audit.record(
            "core",
            "setting.failsafe",
            outcome=message.outcome,
            details={
                **args,
                "triggered": message.triggered.isoformat() if message.triggered else None,
            },
        )
        if self.events is not None:
            what = Raise("setting.failsafe", ref, TRIGGERED[message.outcome], args)
            await self.events.moment(f"setting.failsafe:{ref}", what)

    async def _described(self, ref: str) -> None:
        """Until the controlled setting is described, for at most `DESCRIBED_S`."""
        until = self._clock() + DESCRIBED_S
        while True:
            if self.setting(ref) is not None or self._clock() >= until:
                return
            await asyncio.sleep(self._poll_s)

    def _set_at(self, claim: Claim) -> float:
        """From when a reading shows what Thermaestro last set: not when it was asked
        (`last_t`, from which the hold counts), but once its write came back, in this run.
        A reading taken between the two may be from before the device took it."""
        return max(claim.last_t or 0.0, self._written.get(claim.setting, 0.0))

    def _changed_since(self, ref: str, claim: Claim) -> float:
        """When Thermaestro last changed the setting, as far as is known: a change sent in
        this run, or the latest one taken."""
        return max(self._sent.get(ref, 0.0), claim.last_t or 0.0)

    def _as_found(self, ref: str, setting: ControlledSetting, put: Sequence[Value] = ()) -> bool:
        """Whether the controlled setting's latest good reading is its baseline, or one of
        `put`, what a fail-safe timeout may have restored instead."""
        claim = self.claims.get(ref)
        back = self._readback(ref, setting)
        if claim is None or back is None or back.quality != "good":
            return False
        param = setting.params.get("value")
        now = reading(back, param)
        return any(same(now, v, param) for v in (claim.baseline, *put))

    @staticmethod
    def _put_elsewhere(
        claim: Claim, setting: ControlledSetting | None, put: Value | list[Value] | None
    ) -> list[Value]:
        """What a fail-safe timeout's restore may have written in place of a setting's
        baseline, where that is something else: every value it may have written that isn't
        the baseline, the latest last, since a reading may find any of them. Empty where all
        are. A controlled setting not described is compared as the values are, rather than
        releasing what may need restoring: a reading resolves it. A block has no baseline."""
        if put is None or claim.baseline is None or claim.mode != "control":
            return []
        if setting is not None and setting.kind == "block":
            return []
        param = setting.params.get("value") if setting is not None else None
        values = put if isinstance(put, list) else [put]
        others: list[Value] = []
        for v in values:
            if not same(v, claim.baseline, param):
                others = [o for o in others if not same(o, v, param)] + [v]
        return others

    async def _after_restore(self, ref: str, claim: Claim, token: object) -> None:
        """A fail-safe timeout's restore that may have left a value of Thermaestro's own
        other than the baseline: once a fresh reading says which, the baseline is restored
        where it is that value. A baseline read means nothing is left to do, and someone
        else's value is let be (`_look`). A newer change sent meanwhile ends it: that
        change stands, and is restored as any other."""

        def mine(ref: str) -> bool:
            return self._recovering.get(ref) is token

        try:
            while True:
                await asyncio.sleep(self._poll_s)
                async with self._lock(ref):
                    if not mine(ref) or self.claims.get(ref) is not claim:
                        return
                    if claim.drift is not None:
                        return
                    if claim.pending is not None:
                        setting = self.setting(ref)
                        if setting is None:
                            continue
                        why = await self._look(ref, claim, setting)
                        if why == UNRESOLVED:
                            continue
                        if why is not None:
                            return  # someone else's: released
                    if not claim.changed:
                        return
                await self.restore(ELSEWHERE, [ref], still=mine)
                return
        finally:
            if mine(ref):
                self._recovering.pop(ref, None)

    async def _overlapped(self, ref: str, why: str) -> None:
        """Another client's write, seen while a change of Thermaestro's own was under way:
        which came last is read once that request is over. Where it can't be read, the setting
        is released, as nothing is written over a change of someone else's. One with a request
        that may still come is left to the look once it can't (`_late_requests`)."""
        async with self._lock(ref):
            claim, setting = self.claims.get(ref), self.setting(ref)
            if claim is None or setting is None or not claim.changed or claim.drift is not None:
                return
            if not self._over(claim):
                return
            block, param = setting.kind == "block", setting.params.get("value")
            point = setting.held if block else setting.verify.point
            back = await self._read_point(ref, point, self._clock())
            if back is not None and claim.pending is None:
                before = claim.last if claim.last is not None else claim.baseline
                now, mine = (back.value, claim.active) if block else (reading(back, param), before)
                if same(now, mine, param):
                    return
            await self._drifted(ref, why)

    async def _drifted(self, ref: str, why: str) -> None:
        claim = self.claims.get(ref)
        if claim is None or claim.drift is not None:
            return
        claim.let_go(why)
        await self._record_drift(ref, claim)

    async def _record_drift(self, ref: str, claim: Claim) -> None:
        """Store, log and record a released controlled setting (`claim.drift` set)."""
        await self._save(claim)
        log.warning("%s was changed by something else (%s): released", ref, claim.drift)
        await self._audit.record("core", "setting.drift", why=claim.drift, details={"setting": ref})

    async def _move(self, ref: str) -> None:
        """An active block its plugin describes anew acts on something else now: release it
        and activate it again, in Shadow as in Active. Until its release is taken it is still
        to be moved (`_unmoved`), and tried again before the planner's next round: left in
        place where it was, it blocks nothing the device does now."""
        why = "what it blocks moved: released and activated again"
        async with self._lock(ref):
            claim = self.claims.get(ref)
            if ref not in self._unmoved:
                return  # moved meanwhile
            if claim is None or not claim.active or claim.drift is not None:
                self._unmoved.discard(ref)
                return
            released = await self._act(ref, "release", {}, "core", why)
            if released.outcome not in TAKEN | {"shadowed"}:
                log.warning("%s: moving it, the release was %s", ref, released.outcome)
                if released.outcome in ("dropped", "refused") or not self.claims[ref].active:
                    # Not to be done as asked, or read as gone after all: nothing to try
                    # again. A plugin that comes back describes it anew if it still moved.
                    self._unmoved.discard(ref)
                return
            self._unmoved.discard(ref)
            activated = await self._act(ref, "activate", {}, "core", why, moving=True)
            if activated.outcome not in TAKEN | {"shadowed"}:
                log.warning("%s: moving it, activating it again was %s", ref, activated.outcome)

    async def _reconcile(self, ref: str) -> None:
        """What an earlier run left changed, seen to until it is known who restores it: a try
        that fails is made again."""
        wait = self._poll_s
        try:
            while True:
                try:
                    await self._left_changed(ref)
                    if ref not in self._unrestored:
                        await self._restored(ref)  # nor is it said any more, by any run
                    return
                except Exception as e:  # noqa: BLE001 - logged and raised as an event
                    self._held_up.setdefault(ref, self._clock())
                    failures.failed("restore", RESTORING, e, where=ref, logger=log, moment=True)
                await asyncio.sleep(wait)
                wait = min(2 * wait, self._watchdog_s)
        finally:
            self._reconciling.discard(ref)
            self._held_up.pop(ref, None)

    def _look_again(self, ref: str) -> None:
        self._reconciling.add(ref)
        self._spawn(self._reconcile(ref))

    async def _hold_up(self, ref: str, why: str) -> None:
        """What an earlier run left changed can't be looked at now: waited for, and said to be
        unrestored once that is overdue."""
        since = self._held_up.setdefault(ref, self._clock())
        if since > -math.inf and self._late(since):
            self._held_up[ref] = -math.inf  # said once
            log.warning("%s was left changed, and can't be restored: %s", ref, why)
            await self._say_not_back(ref, why)

    async def _left_changed(self, ref: str) -> None:
        """A controlled setting left changed by an earlier run: once its plugin is up,
        restore it, unless someone changed it since. Only a reading taken in this run says
        so: a plugin may send one taken before, which says nothing of what the earlier run
        changed. A change that was in flight was taken if the device reads it; where it
        can't be read, it is taken as taken, so it is restored either way. Over a route that
        can't tell (`checkable`), one a reading could tell stays in flight, and is restored
        once a route that can reads which it is. The planner then
        sets what it wants again. A change sent in this run meanwhile is newer than what the
        earlier run left: it stands, and is restored as any other.

        A block a fail-safe timeout in its route covers is left to the planner once its
        heartbeat says it manages it, and restored if it doesn't within the watchdog's period
        of its plugin coming up, or sends its heartbeat without it, since the plugin, heard
        again, keeps the fail-safe timeout from triggering. Only a heartbeat from a look
        taken since its plugin came up says so: one before can't have observed the block's
        tank. So too a heating offset, which the planner walks on from where it was left. Not
        one that is out of the mode it was changed in by now: no planner decides on that,
        unless it is back in it before its restore began.

        One its plugin doesn't describe, or that isn't read, is waited for however long, and
        counted and raised as not restored once that is overdue (`_hold_up`).

        Shadow, which changed nothing on the device, does as Active would: what it would
        have left to the planner waits for it, the rest is as found again."""

        def unsent(ref: str) -> bool:
            claim = self.claims.get(ref)
            shadow = claim is not None and claim.mode != "control"
            return ref not in (self._renewed if shadow else self._sent)

        first: float | None = None
        read = False
        while True:
            await asyncio.sleep(self._poll_s)
            claim = self.claims.get(ref)
            if claim is None or claim.drift is not None or not claim.changed:
                return
            if not unsent(ref):
                return
            shadow = claim.mode != "control"
            setting = self.setting(ref)
            instance, _ = split(ref)
            found = self._host.instances.get(instance)
            if setting is None or found is None or found.link is None:
                up_now = found is not None and found.state is State.UP
                if not shadow:
                    await self._hold_up(ref, UNDESCRIBED if up_now else NOT_RUNNING)
                continue
            # When its plugin came up, as the host saw it, not when this first looked.
            first = self._clock() if first is None else first
            up = found.up_since if found.up_since is not None else first
            other = self._other_device(claim)
            if other is not None and not shadow:
                await self._drifted(ref, other)
                return
            if shadow:
                pass  # the device has what it had: nothing to read of what Shadow changed
            elif (
                setting.kind != "block"
                and setting.verify.kind == "readback"
                and self.checkable(ref)  # else as one that can't be read: restored either way
            ):
                if not read:
                    done = await self._since_restart(ref, claim, setting)
                    if done is None:
                        await self._hold_up(ref, UNREAD)
                        continue  # no reading taken in this run that says yet
                    if done:
                        return
                    read = True  # still as left: a change since releases it (`_on_value`)
            elif setting.kind == "block":
                pass  # its restore, or the planner's next round, sees to a change in flight
            elif claim.unsettled and not _readable(setting, "set"):
                async with self._lock(ref):
                    await self._look(ref, claim, setting)
            self._held_up.pop(ref, None)
            why = "Thermaestro restarted without restoring this"
            block = setting.kind == "block"
            decided = await self._stored_mode(ref) == claim.mode
            left = (block or _offset(setting)) and self.guarded(ref)
            if decided and left:
                # Left under the fail-safe timeout: the planner takes control of it once its
                # heartbeat says it manages it, and decides on it again; a block it doesn't
                # want, it releases.
                if ref in self._managed:
                    return
                if self._managed_observed is not None and self._managed_observed >= up:
                    why = (
                        "the planner doesn't manage a block left active"
                        if block
                        else "the planner doesn't manage a heating offset left changed"
                    )
                elif self._clock() - up < self._watchdog_s:
                    continue
                else:
                    why = (
                        "the planner didn't take control of a block left active"
                        if block
                        else "the planner didn't take control of a heating offset left changed"
                    )
            # One the planner would have had in Active is restored only for being out of it.
            await self.restore(why, [ref], still=unsent, leaving=left and not decided)
            if left and not decided and _owing(claim) and not self._owned(ref):
                continue  # in Active again as its turn came
            return

    async def _since_restart(
        self, ref: str, claim: Claim, setting: ControlledSetting
    ) -> bool | None:
        """What a reading taken in this run says of a controlled setting an earlier run left
        changed: True when it is as found, or someone else changed it (released); False when
        it is still to be restored; None while there is no such reading."""
        param = setting.params.get("value")
        async with self._lock(ref):
            if claim.unsettled:
                # Known to be Thermaestro's to restore as soon as the device is read, though a
                # request of the earlier run may still come.
                why = await self._look(ref, claim, setting, restoring=True)
                if self.claims.get(ref) is not claim or claim.drift is not None:
                    return True
                if why is not None:
                    return None
                if not claim.changed:
                    claim.last_t = None
                    await self._save(claim)
                return not claim.changed
            back = await self._read_since(ref, setting, self._born)
            if self.claims.get(ref) is not claim or claim.drift is not None:
                return True
            if not claim.changed:
                return True
            if back is None:
                return None
            now = reading(back, param)
            if same(now, claim.baseline, param):
                claim.last, claim.last_t = None, None
                await self._save(claim)
                return True
            if not same(now, claim.last, param):
                was = claim.last if claim.last is not None else claim.baseline
                claim.let_go(f"after a restart it reads {now}, not {was}")
                await self._record_drift(ref, claim)
                return True
            await self._save(claim)
            return False

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(min(30.0, self._watchdog_s / 4))
            with contextlib.suppress(Exception):  # only how long a start was away hangs on it
                await self._alive()
            beat = self._beat
            if beat is not None and self._clock() - beat > self._watchdog_s:
                log.error(
                    "the planner hasn't sent its heartbeat: restoring every controlled setting"
                )
                try:
                    # What can't be restored now remains pending, and is tried again (`_retry`);
                    # a heating offset walks back (`_walk`), and is said restored once it is.
                    results = await self.restore("the planner stopped answering")
                    self._watched = set(results) | set(self._walking)
                    await self._all_back(at_once=True)
                except Exception as e:  # noqa: BLE001 - logged and raised as an event
                    failures.failed("watchdog", WATCHDOG, e, logger=log)
                else:
                    if self._beat == beat:  # else the planner is back
                        self._beat = None
                    failures.worked("watchdog")

    async def _all_back(self, *, at_once: bool = False) -> None:
        """Said once everything the watchdog restored is as found, walked back included;
        `at_once`, as it restores, also when there was nothing to restore."""
        if not (self._watched or at_once) or not self.all_restored(self._watched):
            return
        self._watched = set()
        if self.events is not None:
            restored = Raise("restore.watchdog", "house", ALL_RESTORED)
            await self.events.moment("restore.watchdog", restored)

    async def _alive(self, *, force: bool = False) -> None:
        """Store that the write path is running, at most every `ALIVE_S`: a start then knows
        how long it was away (`_back_in_shadow`)."""
        now = self._clock()
        if force or now - self._alive_saved >= ALIVE_S:
            self._alive_saved = now
            await self._db.run(lambda t: _store_alive(t, now))

    async def _walk(self) -> None:
        """Heating offsets walking back to their restore values: the next step of each, once
        due, in whatever mode it is in now, and with the planner stopped too. A newer change
        ends the walk (`_act`)."""
        while True:
            await asyncio.sleep(self._poll_s)
            for ref, walk in list(self._walking.items()):
                claim = self.claims.get(ref)
                if claim is None or claim.drift is not None or not claim.changed:
                    self._walking.pop(ref, None)
                    continue
                found = self._host.instances.get(split(ref)[0])
                if found is None or found.state is not State.UP or self._clock() < walk.due:
                    continue
                try:
                    # Made only if it is still walking once its turn comes: a request of the
                    # planner's may have the setting meanwhile, and end the walk.
                    await self.restore(
                        walk.why,
                        [ref],
                        said=walk.said,
                        still=partial(self._still_walking, walk),
                        leaving=walk.leaving,
                    )
                except Exception as e:  # noqa: BLE001 - logged and raised as an event
                    failures.failed("restore", RESTORING, e, where=ref, logger=log, moment=True)
            if self._watched:
                await self._all_back()

    def _still_walking(self, walk: _Walk, ref: str) -> bool:
        return self._walking.get(ref) is walk

    def _still_unrestored(self, unrestored: _Unrestored, ref: str) -> bool:
        return self._unrestored.get(ref) is unrestored

    def _walk_step(self, ref: str, claim: Claim) -> Value | None:
        """Where a restore moves a heating offset now: its restore value, or as far toward it
        as one change moves it (`ROUND_STEPS`). None for any other controlled setting, and
        for one with no fail-safe timeout in its route, which is never further from its
        restore value than one change, and is restored at once."""
        setting = self.setting(ref)
        if setting is None or not _offset(setting) or claim.active or not self.guarded(ref):
            return None
        current, baseline = claim.last, claim.baseline
        if not _number(current) or not _number(baseline):
            return None
        param = setting.params.get("value")
        limits = param.range.value if param is not None else None
        most = ROUND_STEPS * ((limits.step if limits is not None else None) or 1.0)
        if abs(current - baseline) <= most + 1e-9:
            return baseline
        return current + most if baseline > current else current - most

    def _hold(self, ref: str, control: Control) -> float:
        """The shortest time between two changes of a controlled setting: the household's, or
        the device's own where longer."""
        hold = control.min_hold_s
        setting = self.setting(ref)
        if setting is not None and setting.min_interval_s.trusted:
            hold = max(hold, setting.min_interval_s.value or 0.0)
        return hold

    def _due(self, ref: str, claim: Claim, control: Control) -> bool:
        """Whether a heating offset's next step back may be made now: the shortest time
        between two changes has passed since its last."""
        if claim.last_t is None:
            return True
        return claim.last_t + self._hold(ref, control) - HOLD_SLACK_S <= self._clock()

    def _walk_later(
        self, ref: str, why: str, claim: Claim, control: Control, *, leaving: bool = False
    ) -> None:
        """Its next step back, once the shortest time between two changes has passed.
        `leaving`: only for being out of Active."""
        start = claim.last_t if claim.last_t is not None else self._clock()
        due = start + self._hold(ref, control) - HOLD_SLACK_S
        self._walking[ref] = _Walk(why, _SAID.get(), due, leaving)
        unrestored = self._unrestored.get(ref)
        if unrestored is not None:
            unrestored.leaving = unrestored.leaving and leaving
            unrestored.due = max(unrestored.due, due)  # not tried before it may be

    async def _retry(self) -> None:
        """The controlled settings that couldn't be restored, tried again until they are: in
        whatever mode they are now, and with the planner stopped too."""
        while True:
            await asyncio.sleep(self._poll_s)
            for ref, unrestored in list(self._unrestored.items()):
                claim = self.claims.get(ref)
                if claim is None or claim.drift is not None or not claim.changed:
                    await self._restored(ref)
                    continue
                found = self._host.instances.get(split(ref)[0])
                if found is None or found.state is not State.UP or self._clock() < unrestored.due:
                    continue
                try:
                    # Made only if it is still to be restored once its turn comes: the planner
                    # may have taken it again meanwhile.
                    await self.restore(
                        unrestored.why,
                        [ref],
                        still=partial(self._still_unrestored, unrestored),
                        leaving=unrestored.leaving,
                    )
                except Exception as e:  # noqa: BLE001 - logged and raised as an event
                    failures.failed("restore", RESTORING, e, where=ref, logger=log, moment=True)

    def _on_up(self, instance: str) -> None:
        """A plugin is back: what it still has to restore is tried at once."""
        for ref, unrestored in self._unrestored.items():
            if split(ref)[0] == instance:
                unrestored.due = 0.0

    async def _retry_later(
        self,
        ref: str,
        why: str,
        detail: str,
        *,
        leaving: bool = False,
        lands: float = 0.0,
        waiting: bool = False,
    ) -> None:
        """Tried again after a wait that doubles, or sooner when nothing outstanding can come
        any more (`lands`), and not before that where it is only `waiting` for it. `leaving`:
        only for being out of Active."""
        unrestored = self._unrestored.setdefault(ref, _Unrestored(why, leaving=leaving))
        unrestored.leaving = unrestored.leaving and leaving
        unrestored.tries += 1
        doublings = min(unrestored.tries - 1, RETRY_DOUBLINGS)
        wait = min(self._watchdog_s, RETRY_S * 2**doublings)
        now = self._clock()
        unrestored.due = now + wait
        if lands > now:
            unrestored.due = lands if waiting else min(lands, unrestored.due)
        log.warning(
            "%s couldn't be restored to its original value (%s): it is tried again", ref, detail
        )
        await self._say_not_back(ref, detail)

    async def _say_not_back(self, ref: str, detail: str) -> None:
        if self.events is not None:
            args = {"setting": ref, "why": detail}
            what = Raise("setting.not_back", ref, NOT_BACK, args)
            await self.events.raise_(f"setting.not_back:{ref}", what)

    async def _restored(self, ref: str) -> None:
        """A controlled setting pending restore is restored, taken again, or released."""
        self._unrestored.pop(ref, None)
        if self.events is not None:
            await self.events.clear(f"setting.not_back:{ref}")

    async def _leases(self) -> None:
        """Renew leased controlled settings while Thermaestro controls them. Only the core renews,
        so a lease never outlives it."""
        while True:
            await asyncio.sleep(self._poll_s)
            for ref, claim in list(self.claims.items()):
                if claim.mode != "control" or claim.drift is not None or not claim.changed:
                    continue
                if ref in self._unrestored:  # its lease running out restores it
                    continue
                setting = self.setting(ref)
                if setting is None:
                    continue
                persistence = assume(setting).persistence
                if persistence.kind != "leased" or persistence.period_s is None:
                    continue
                due = self._renewed.get(ref, claim.last_t or 0.0) + persistence.period_s / 2
                if self._clock() < due:
                    continue
                async with self._lock(ref):
                    # Again, now that its turn has come: restored or released meanwhile, there
                    # is nothing to renew.
                    if (
                        self.claims.get(ref) is not claim
                        or not _owing(claim)
                        or ref in self._unrestored
                    ):
                        continue
                    result = await self._send(ref, setting, "renew", {})
                self._renewed[ref] = self._clock()
                if result.outcome not in TAKEN:
                    log.warning("%s: renewing its lease: %s", ref, result.outcome)

    # --- Helpers ----------------------------------------------------------------------

    def _lock(self, ref: str, datapoint: str | None = None) -> _Turn:
        """The turn of an operation on a controlled setting, or on a register a person writes
        (`datapoint`): one at a time for the setting, and for every register it writes."""

        def keys() -> list[str]:
            setting = self.setting(ref) if datapoint is None else None
            touches = (datapoint,) if datapoint else setting.touches if setting else ()
            return sorted({ref, *(_register(split(ref)[0], t) for t in touches)})

        return _Turn(self._locks, keys)

    def _readback(self, ref: str, setting: ControlledSetting) -> Envelope | None:
        if setting.verify.kind != "readback" or setting.verify.point is None:
            return None
        instance, _ = split(ref)
        found = self._values.latest.get(Key(instance, setting.verify.point))
        return found if found is not None and found.quality == "good" else None

    def _unit(self, ref: str) -> dict[str, str] | None:
        """The identity of the device a controlled setting is on, as its plugin describes it:
        the nearest node above the setting that has one."""
        instance, path = split(ref)
        found = self._host.instances.get(instance)
        if found is None or found.described is None:
            return None
        nodes = {n.path: n for n in found.described.nodes}
        node = path.rpartition("/")[0]
        while node:
            identity = nodes[node].identity if node in nodes else None
            if identity is not None:
                fields = ("vendor", "model", "firmware", "serial")
                return {f: v for f in fields if (v := getattr(identity, f))}
            node = node.rpartition("/")[0]
        return None

    def _other_device(self, claim: Claim) -> str | None:
        """Why the device isn't the one on which Thermaestro took control of the setting, or
        None: a field known then and now that differs. One unknown either time isn't a
        difference."""
        now = self._unit(claim.setting)
        if claim.unit is None or now is None:
            return None
        changed = [
            f"{field} {claim.unit[field]} is now {now[field]}"
            for field in claim.unit
            if field in now and now[field] != claim.unit[field]
        ]
        if not changed:
            return None
        return "the device isn't the one Thermaestro took control of it on: " + ", ".join(changed)

    def unmet(self, ref: str) -> tuple[str, ...]:
        """A controlled setting's preconditions that the device shows don't hold: read, and
        another value. Not one unread, nor one the device hasn't described well enough."""
        setting = self.setting(ref)
        if setting is None or not setting.preconditions.value or not setting.preconditions.trusted:
            return ()
        instance, _ = split(ref)
        out = []
        for condition in setting.preconditions.value:
            match = _CONDITION.match(condition)
            found = self._values.latest.get(Key(instance, match.group(1))) if match else None
            read = found is not None and found.quality == "good"
            if read and not self._holds(instance, condition):
                out.append(condition)
        return tuple(out)

    def _holds(self, instance: str, condition: str) -> bool:
        """`<point> == <value>` or `!=`, on the point's latest good value."""
        match = _CONDITION.match(condition)
        if match is None:
            return False
        point, operator, literal = match.groups()
        found = self._values.latest.get(Key(instance, point))
        if found is None or found.quality != "good":
            return False
        try:
            expected = json.loads(literal)
        except ValueError:
            expected = literal.strip("'\"")
        # The point's value, or where it shows words ("Auto"), the device's own number.
        equal = same(found.value, expected) or (
            isinstance(found.value, str) and found.raw is not None and same(found.raw, expected)
        )
        return equal if operator == "==" else not equal

    def _for_people(self, ref: str, setting: ControlledSetting) -> bool:
        """Whether the vocabulary reserves this controlled setting for a person's explicit
        action."""
        instance, _ = split(ref)
        node, _, name = setting.path.rpartition("/")
        found = self._host.instances.get(instance)
        kinds = {n.path: n.kind for n in found.described.nodes} if found and found.described else {}
        standard = vocabulary.setting(kinds.get(node, "unit"), name)
        return standard is not None and standard.user_only

    async def _control(self) -> Control:
        return await self._db.get(Control) or Control()

    async def _save(self, claim: Claim) -> None:
        await self._db.run(lambda t: _store_claim(t, claim))

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task


async def left_changed(db: Database) -> list[str]:
    """The controlled settings an earlier run left changed, which a start restores."""
    claims = await db.run(_load_claims)
    return sorted(ref for ref, claim in claims.items() if _owing(claim) or _waits(claim))


def same(a: Value | None, b: Value | None, param: Param | None = None) -> bool:
    """Whether a value read back is the one set: an enum by its name or the device's
    number, a number within half its step."""
    if a is None or b is None:
        return a is b
    if param is not None and param.enum.value is not None:
        names = {str(v): k for k, v in param.enum.value.items()}
        a, b = names.get(str(a), a), names.get(str(b), b)
    if isinstance(a, bool) or isinstance(b, bool):
        return a == b
    if isinstance(a, int | float) and isinstance(b, int | float):
        step = None
        if param is not None and param.range.value is not None:
            step = param.range.value.step
        return abs(a - b) <= (step / 2 if step else 1e-6)
    return str(a) == str(b)


def reading(envelope: Envelope, param: Param | None) -> Value | None:
    """A value read back, in the controlled setting's terms. A point may show a setting in
    its own words ("Normal"), so for an enum the device's number is taken, and named as the
    controlled setting names it; a number the setting doesn't name stays a number."""
    raw = envelope.raw
    if param is None or param.enum.value is None or raw is None or isinstance(raw, str):
        return envelope.value
    names = {str(v): k for k, v in param.enum.value.items()}
    return names.get(str(raw), raw)


def _after(envelope: Envelope, accepted: datetime) -> bool:
    """Whether a value answering a read since `accepted` is since it: by when the device
    took it, or where the plugin doesn't say, by the plugin's word, as it answered a read
    since (a value pushed is never taken on that word: `_on_value`)."""
    return envelope.t_observed is None or envelope.t_observed >= accepted


def _not_before(t: float) -> datetime:
    """`t` as a datetime no earlier than it: one rounded to the microsecond may fall short."""
    at = datetime.fromtimestamp(t, UTC)
    return at if at.timestamp() >= t else at + timedelta(microseconds=1)


def _candidates(pending: dict[str, Any], param: Param | None, now: Value | None) -> Value | None:
    """Which value a change in flight may have left the device with is the one read: its
    own, or any a fail-safe timeout's restore may have written (`or`). None where it is none."""
    params = pending["params"]
    for value in params.get("or") or [params.get("value")]:
        if same(now, value, param):
            return value  # type: ignore[no-any-return]
    return None


def _state(active: bool) -> str:
    return "activated" if active else "released"


def _readable(setting: ControlledSetting, op: Op) -> bool:
    """Whether a fresh reading can tell what became of this change."""
    return (
        setting.kind != "block"
        and setting.verify.kind == "readback"
        and setting.verify.point is not None
        and op in ("set", "feed")
    )


def _owing(claim: Claim) -> bool:
    """Whether a controlled setting is still to be restored from Active."""
    return claim.mode == "control" and claim.changed and claim.drift is None


def _waits(claim: Claim) -> bool:
    """Whether a setting released for someone else's change has a request of Thermaestro's that
    may have come over that change, or may yet, and hasn't been looked at since it can't."""
    late = any(d.changes(claim.baseline) for d in claim.outstanding)
    return claim.mode == "control" and claim.drift is not None and late


def _register(instance: str, datapoint: str) -> str:
    """A device's register as what writes it takes its turn by: no setting's name."""
    return f"{instance}#{datapoint}"


def _offset(setting: ControlledSetting) -> bool:
    """Whether a controlled setting is a climate system's heating offset: one that moves the
    heat by a few steps, never far at once."""
    return setting.kind == "setting" and setting.path.rpartition("/")[2] == "heating.offset"


def _number(value: Value | None) -> TypeGuard[int | float]:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _load_alive(t: Transaction) -> float | None:
    row = t.execute("SELECT at FROM core_alive WHERE id = 1").fetchone()
    return None if row is None else float(row[0])


def _store_alive(t: Transaction, at: float) -> None:
    t.execute(
        "INSERT INTO core_alive (id, at) VALUES (1, ?) ON CONFLICT (id) DO UPDATE SET at = ?",
        (at, at),
    )


def _load_claims(t: Transaction) -> dict[str, Claim]:
    claims = {}
    for (
        setting,
        claimed,
        baseline,
        mode,
        active,
        last,
        last_t,
        drift,
        op,
        params,
        unit,
    ) in t.execute(
        "SELECT claims.setting, claimed, baseline, mode, active, last, last_t, drift, op, params,"
        " claim_unit.identity FROM claims"
        " LEFT JOIN claim_inflight ON claim_inflight.setting = claims.setting"
        " LEFT JOIN claim_unit ON claim_unit.setting = claims.setting"
    ):
        claims[setting] = Claim(
            setting,
            claimed,
            None if baseline is None else json.loads(baseline),
            mode,
            bool(active),
            None if last is None else json.loads(last),
            last_t,
            drift,
            None if op is None else {"op": op, "params": json.loads(params)},
            None if unit is None else json.loads(unit),
        )
    for setting, op, params in t.execute(
        "SELECT setting, op, params FROM claim_outstanding ORDER BY id"
    ):
        if setting in claims:
            claims[setting].outstanding.append(Delivery(op, json.loads(params)))
    return claims


def _store_claim(t: Transaction, claim: Claim) -> None:
    t.execute(
        "INSERT INTO claims (setting, claimed, baseline, mode, active, last, last_t, drift)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (setting) DO UPDATE SET"
        " baseline = excluded.baseline, mode = excluded.mode, active = excluded.active,"
        " last = excluded.last, last_t = excluded.last_t, drift = excluded.drift",
        (
            claim.setting,
            claim.claimed,
            None if claim.baseline is None else json.dumps(claim.baseline),
            claim.mode,
            int(claim.active),
            None if claim.last is None else json.dumps(claim.last),
            claim.last_t,
            claim.drift,
        ),
    )
    if claim.pending is None:
        t.execute("DELETE FROM claim_inflight WHERE setting = ?", (claim.setting,))
    else:
        t.execute(
            "INSERT INTO claim_inflight (setting, op, params) VALUES (?, ?, ?)"
            " ON CONFLICT (setting) DO UPDATE SET op = excluded.op, params = excluded.params",
            (claim.setting, claim.pending["op"], json.dumps(claim.pending["params"])),
        )
    t.execute("DELETE FROM claim_outstanding WHERE setting = ?", (claim.setting,))
    t.executemany(
        "INSERT INTO claim_outstanding (setting, op, params) VALUES (?, ?, ?)",
        [(claim.setting, d.op, json.dumps(d.params)) for d in claim.outstanding],
    )
    if claim.unit is None:
        t.execute("DELETE FROM claim_unit WHERE setting = ?", (claim.setting,))
    else:
        t.execute(
            "INSERT INTO claim_unit (setting, identity) VALUES (?, ?)"
            " ON CONFLICT (setting) DO UPDATE SET identity = excluded.identity",
            (claim.setting, json.dumps(claim.unit, sort_keys=True)),
        )


def _drop_claims(t: Transaction, refs: Collection[str]) -> None:
    for table in ("claims", "claim_inflight", "claim_outstanding", "claim_unit"):
        t.executemany(f"DELETE FROM {table} WHERE setting = ?", [(r,) for r in refs])  # noqa: S608


_COUNTED_JSON = json.dumps(sorted(COUNTED))


def _count(t: Transaction, setting: str, since: float) -> int:
    row = t.execute(
        "SELECT COUNT(*) FROM acts WHERE setting = ? AND t >= ?"
        " AND outcome IN (SELECT value FROM json_each(?))",
        (setting, since, _COUNTED_JSON),
    ).fetchone()
    return int(row[0])


def _count_instance(t: Transaction, instance: str, since: float) -> int:
    prefix = f"{instance}:"
    row = t.execute(
        "SELECT COUNT(*) FROM acts WHERE substr(setting, 1, ?) = ? AND t >= ?"
        " AND outcome IN (SELECT value FROM json_each(?))",
        (len(prefix), prefix, since, _COUNTED_JSON),
    ).fetchone()
    return int(row[0])


def _prune(t: Transaction, before: float) -> None:
    t.execute("DELETE FROM acts WHERE t < ?", (before,))
