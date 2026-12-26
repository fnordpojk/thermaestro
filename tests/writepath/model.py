"""The reference model: what is so, and what Thermaestro can know of it.

`Reality` is the device's own account: every write that landed, and who made it. `Knowledge` is fed
only what crosses to Thermaestro, and is all that may be asked when judging what it should have
known. It never sees `Reality`, so a rule that uses it can't expect Thermaestro to know more than it
was told; a rule that uses `Reality` alone is about the device, whatever anyone knew.

Neither knows anything of the write path's code, nor asks it anything.

They are kept apart, and the judge (`run`) sees both. That Thermaestro did all it could with what it
was told doesn't make the device right: where only `Reality` shows that something is wrong, that is
said too, as a blind spot.
"""

import math
from dataclasses import dataclass, field

DELIVERY_S = 60.0
"""How long after its plugin's last word on it a request may still be carried out."""

PERSON, OTHER, GATEWAY = "person", "other", "gateway"
"""A person through Thermaestro; someone else, at the device or by another program; and the
gateway's own fail-safe timeout, restoring what a setting changed. Anyone else is a controlled
setting."""


def is_setting(by: str) -> bool:
    return by not in (PERSON, OTHER)


# --- What is so ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Landed:
    """A write that reached the device."""

    t: float
    register: str
    value: int
    by: str
    op: int | None = None
    restores: bool = False


@dataclass
class Reality:
    found: dict[str, int]
    log: list[Landed] = field(default_factory=list)
    chosen: list[Landed] = field(default_factory=list)
    """Restore values a person chose: nothing that landed, and what to go back to all the same."""

    def value(self, register: str) -> int:
        return next(
            (e.value for e in reversed(self.log) if e.register == register), self.found[register]
        )

    def rightful(self, register: str) -> list[Landed]:
        """What the register would have held had no controlled setting ever changed it, oldest
        first: as found, then each change by a person or someone else, and each restore value a
        person chose."""
        first = Landed(-math.inf, register, self.found[register], OTHER)
        theirs = [
            e for e in (*self.log, *self.chosen) if e.register == register and not is_setting(e.by)
        ]
        return [first, *sorted(theirs, key=lambda e: e.t)]

    def ours(self, register: str) -> bool:
        """Whether it is left as a controlled setting changed it: that wrote last, and what it wrote
        isn't what should be there. One restored to an older value someone else set isn't: that is
        its own fault, judged where it was sent and at the end."""
        last = next((e for e in reversed(self.log) if e.register == register), None)
        if last is None or not is_setting(last.by):
            return False
        right = [e.value for e in self.rightful(register)]
        return last.value not in right if last.restores else last.value != right[-1]


# --- What Thermaestro can know ------------------------------------------------------------


@dataclass
class Sent:
    """A request Thermaestro made, with what it was told of it since."""

    id: int
    by: str
    registers: tuple[str, ...]
    value: int | None
    """What it leaves in its registers if carried out; None where only the plugin knows (a block's
    release)."""
    t: float
    changes: bool = True
    """Whether carried out it leaves the device changed, for Thermaestro to restore."""
    restores: bool = False
    """Whether it was made to restore something, by what the request itself says."""
    renews: bool = False
    """Whether it only keeps what is in force: a lease's renewal."""
    word: float = 0.0
    """When its plugin last said anything of it."""
    final: str | None = None
    ended: float = math.inf

    @property
    def deadline(self) -> float:
        """From when it can't be carried out any more."""
        return self.ended if self.final is not None else max(self.t, self.word) + DELIVERY_S

    def may_come(self, now: float) -> bool:
        return self.final is None and now < self.deadline


@dataclass(frozen=True)
class Reading:
    observed: float
    told: float
    value: int


@dataclass
class Knowledge:
    blind: frozenset[str] = frozenset()
    """Registers whose state nothing told to Thermaestro can say."""
    sent: list[Sent] = field(default_factory=list)
    readings: dict[str, list[Reading]] = field(default_factory=dict)
    changes: dict[str, list[Reading]] = field(default_factory=dict)
    """Changes made by someone else it was told of as such."""

    # --- What it is told ---

    def request(self, op: Sent) -> None:
        op.word = op.t
        self.sent.append(op)

    def said(self, id: int, stage: str, now: float) -> None:
        op = next(o for o in self.sent if o.id == id)
        if op.final is not None:
            return
        op.word = now
        if stage in ("device_accepted", "device_refused", "dropped"):
            op.final, op.ended = stage, now

    def read(self, register: str, value: int, observed: float, now: float) -> None:
        if register not in self.blind:
            self.readings.setdefault(register, []).append(Reading(observed, now, value))

    def told_change(self, register: str, value: int, now: float) -> None:
        self.changes.setdefault(register, []).append(Reading(now, now, value))

    def killed(self, now: float, lost_s: float) -> None:
        """What it was told in the last moments may not have been stored."""
        for told in (self.readings, self.changes):
            for register, entries in told.items():
                told[register] = [e for e in entries if e.told < now - lost_s]

    # --- What follows from it ---

    def on(self, register: str) -> list[Sent]:
        return [o for o in self.sent if register in o.registers]

    def settled(self, op: Sent, register: str) -> bool:
        """Whether what became of a request is known: its plugin's final word; or a reading taken
        since it could last land, or another request sent since and accepted. Never the time being
        up, by itself."""
        if op.final is not None:
            return True
        if any(r.observed >= op.deadline for r in self.readings.get(register, [])):
            return True
        return any(
            o.final == "device_accepted" and o.t >= op.deadline
            for o in self.on(register)
            if o is not op
        )

    def unsettled(self, register: str) -> list[Sent]:
        """Requests of controlled settings that may have left it changed, or still may."""
        return [
            o
            for o in self.on(register)
            if is_setting(o.by) and o.changes and not self.settled(o, register)
        ]

    def possible(self, register: str, before: float) -> set[int] | None:
        """Every value the register may have, by what was told until `before`. None: anything. A
        change nobody told of, made since the last reading, can't be ruled out by anyone, and isn't
        counted."""
        readings = [r for r in self.readings.get(register, []) if r.told <= before]
        last = max(readings, key=lambda r: r.observed, default=None)
        since = last.observed if last is not None else -math.inf
        found: set[int] | None = {last.value} if last is not None else None
        for op in self.on(register):
            if op.t > before or op.renews or op.final in ("device_refused", "dropped"):
                continue
            if op.final == "device_accepted" and op.ended >= since:
                # It has this one, in place of what was read before.
                found = {op.value} if op.value is not None else None
                since = op.ended
        for op in self.on(register):
            if op.t <= before and not op.renews and op.final is None and op.deadline > since:
                if op.value is None or found is None:
                    return None
                found = found | {op.value}
        return found

    def established(self, change: Landed) -> bool:
        """Whether someone else's change was shown to Thermaestro as one: told of, or read with a
        value no request of its own can explain. The same value as one of its own shows nothing."""
        register, value = change.register, change.value
        if any(c.value == value and c.told >= change.t for c in self.changes.get(register, [])):
            return True
        for r in self.readings.get(register, []):
            if r.value != value or r.observed < change.t:
                continue
            if not self.explained(register, r):
                return True
        return False

    def explained(self, register: str, r: Reading) -> bool:
        """Whether a request of its own can have left what was read."""
        return any(
            o.t <= r.observed
            and o.value == r.value
            and o.final not in ("device_refused", "dropped")
            for o in self.on(register)
            if is_setting(o.by)
        )


# --- Both ---------------------------------------------------------------------------------

UNOBTAINABLE = "nothing could have shown it"
AMBIGUOUS = "it was read, and fits a request of Thermaestro's as well"
AVAILABLE = "a reading would have shown it, and none was asked for"
GIVEN_UP = "a reading was asked for, and given up on before the answer"
DELAYED = "it was shown only afterward"
MISREAD = "it was shown in time, and not taken in"
"""Why something wrong on the device went unseen. Only the first is beyond Thermaestro."""


def why_unseen(
    change: Landed, at: float, knowledge: Knowledge, could_be_read: bool, asked: bool = False
) -> str:
    """Why `change` wasn't acted on by `at`. `could_be_read`: whether an answer to a read would have
    shown it at some time between; `asked`: whether it asked for one. To be asked once everything
    late has come too."""
    register, value = change.register, change.value
    told = [c for c in knowledge.changes.get(register, []) if c.told >= change.t]
    if any(c.value == value and c.told <= at for c in told):
        return MISREAD
    seen = [
        r
        for r in knowledge.readings.get(register, [])
        if r.value == value and r.observed >= change.t
    ]
    in_time = [r for r in seen if r.told <= at]
    if any(not knowledge.explained(register, r) for r in in_time):
        return MISREAD
    if in_time:
        return AMBIGUOUS
    if could_be_read:
        return GIVEN_UP if asked else AVAILABLE
    return DELAYED if seen or told else UNOBTAINABLE


def ruled_out(reality: Reality, knowledge: Knowledge, register: str, now: float) -> bool:
    """Whether all Thermaestro was told rules out what the device holds."""
    possible = knowledge.possible(register, now)
    return possible is not None and reality.value(register) not in possible


def allowed(reality: Reality, knowledge: Knowledge, register: str) -> list[int]:
    """What Thermaestro can be blamed for not leaving in the register, the right one first: the
    latest value set by a person, or by someone else as far as that was shown. Where it wasn't, also
    the one before it. Only the first is right: with another, the device is wrong all the same."""
    out: list[int] = []
    for change in reversed(reality.rightful(register)):
        out.append(change.value)
        if change.by == PERSON or change.t == -math.inf or knowledge.established(change):
            break
    return out
