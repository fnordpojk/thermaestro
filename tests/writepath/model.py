"""The reference model: what is so, and what Thermaestro can know of it.

`Reality` is the device's own account: every write that landed, and who made it. `Knowledge` is fed
only what crosses to Thermaestro, from the messages themselves (`world.Wire`), and is all that may
be asked when judging what it should have known. It never sees `Reality`, so a rule that uses it
can't expect Thermaestro to know more than it was told; a rule that uses `Reality` alone is about
the device, whatever anyone knew.

Neither knows anything of the write path's code, nor asks it anything.

They are kept apart, and the judge (`run`) sees both. That Thermaestro did all it could with what it
was told doesn't make the device right: where only `Reality` shows that something is wrong, that is
said too, as a blind spot.
"""

import math
from collections.abc import Collection
from dataclasses import dataclass, field

DELIVERY_S = 60.0
"""How long after its plugin's last word on it a request may still be carried out."""

ROUNDED_S = 1e-3
"""A message gives a time in whole microseconds: a little before what it is the time of."""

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
    choices: list[Landed] = field(default_factory=list)
    """Those chosen with nothing changed yet: one counts once something is restored to it."""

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

    def goes_back_to(self, register: str, value: int) -> None:
        """Something is restored to `value`: a choice, where a person made one since the last
        change by anyone else."""
        newest = self.rightful(register)[-1]
        for c in self.choices:
            if (c.register, c.value) == (register, value) and c.t >= newest.t:
                self.chosen.append(c)
        self.choices = [c for c in self.choices if c not in self.chosen]

    def had(self, register: str, value: int, start: float) -> bool:
        """Whether it has held `value` at any time since `start`."""
        log = [e for e in self.log if e.register == register]
        before = [e.value for e in log if e.t < start]
        held = [
            before[-1] if before else self.found[register],
            *(e.value for e in log if e.t >= start),
        ]
        return value in held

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
    """Whether carried out it leaves the device changed, for Thermaestro to restore, by what it was
    told until then."""
    kind: str = "set"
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
    value: int | None
    """None where it says only what it isn't."""
    isnt: int | None = None
    since: bool = False
    """Taken at some time from `observed` on: an answer with no time of its own, to a read that
    asked for one taken since then."""
    others: frozenset[int] = frozenset()
    """Of a write someone reports: what it may have written instead of `value`."""
    until: bool = False
    """Of a write someone reports, not saying when: at some time up to `observed`."""

    @property
    def either(self) -> set[int]:
        return self.values or set()

    @property
    def values(self) -> set[int] | None:
        """All it may have been. None: anything."""
        return None if self.value is None else {self.value, *self.others}

    def shows(self, value: int) -> bool:
        return self.values == {value}

    def rules_out(self, value: int) -> bool:
        return self.isnt == value if self.values is None else value not in self.values


@dataclass
class Knowledge:
    blind: frozenset[str] = frozenset()
    """Registers a block writes with nothing to say whether it is in place. They can be read, but
    Thermaestro isn't told what the block writes there: a reading shows a person's own write, and
    nothing of the block."""
    sent: list[Sent] = field(default_factory=list)
    readings: dict[str, list[Reading]] = field(default_factory=dict)
    changes: dict[str, list[Reading]] = field(default_factory=dict)
    """Changes made by someone else it was told of as such."""
    put_back: dict[str, list[Reading]] = field(default_factory=dict)
    """What the gateway's fail-safe timeout said it restored."""
    theirs: dict[str, list[tuple[float, int]]] = field(default_factory=dict)
    """Every value it was ever shown to be someone else's, or a person chose, and from when. Kept
    also when it is killed: it may have been stored."""
    undated: dict[str, list[tuple[float, int]]] = field(default_factory=dict)
    """Those it was told of without when: until which moment it may have been."""

    # --- What it is told ---

    def request(self, op: Sent) -> None:
        if op.kind == "set" and op.value is not None:
            op.changes = any(self._changes(r, op) for r in op.registers)
        op.word = op.t
        self.sent.append(op)

    def said(self, id: int, stage: str, now: float) -> None:
        op = next(o for o in self.sent if o.id == id)
        if op.final is not None:
            return
        op.word = now
        if stage in ("device_accepted", "device_refused", "dropped"):
            op.final, op.ended = stage, now

    def read(
        self,
        register: str,
        value: int | None,
        observed: float,
        now: float,
        *,
        isnt: int | None = None,
        since: bool = False,
    ) -> None:
        reading = Reading(observed, now, value, isnt, since)
        self.readings.setdefault(register, []).append(reading)
        if (
            value is not None
            and register not in self.blind
            and not self.explained(register, reading)
        ):
            self.theirs.setdefault(register, []).append((observed, value))

    def told_change(
        self,
        register: str,
        value: int,
        now: float,
        observed: float | None = None,
        *,
        until: bool = False,
    ) -> None:
        """`observed`: when it was made, where that isn't when it was told. `until`: nothing says
        when, so it may have been replaced since, also by what was read before this was told."""
        if until:
            self.changes.setdefault(register, []).append(Reading(now, now, value, until=True))
            self.undated.setdefault(register, []).append((now, value))
            return
        at = now if observed is None else observed
        self.changes.setdefault(register, []).append(Reading(at, now, value))
        self.theirs.setdefault(register, []).append((at, value))

    def told_choice(self, register: str, value: int, now: float) -> None:
        """A person chose what it is to go back to."""
        self.theirs.setdefault(register, []).append((now, value))

    def told_put_back(
        self,
        register: str,
        values: Collection[int] | None,
        now: float,
        triggered: float | None = None,
        isnt: int | None = None,
    ) -> None:
        """The gateway restored it when its timeout `triggered`, which may be long before this was
        told; where it doesn't say, at some time until now. `values`: each it may have written."""
        at, until = (now, True) if triggered is None else (triggered, False)
        first = min(values) if values else None
        put = Reading(at, now, first, isnt, others=frozenset(values or ()), until=until)
        self.put_back.setdefault(register, []).append(put)
        # A reading of it, come in before this was told, was taken for someone else's change.
        read = {r.observed for r in self.readings.get(register, []) if _from(put, r)}
        self.theirs[register] = [
            (t, v) for t, v in self.theirs.get(register, []) if t not in read or v not in put.either
        ]

    def killed(self, now: float, lost_s: float) -> None:
        """What it was told in the last moments may not have been stored."""
        for told in (self.readings, self.changes, self.put_back):
            for register, entries in told.items():
                told[register] = [e for e in entries if e.told < now - lost_s]

    # --- What follows from it ---

    def on(self, register: str) -> list[Sent]:
        return [o for o in self.sent if register in o.registers]

    def seen(self, register: str) -> list[Reading]:
        """The readings that say something of what a controlled setting did there."""
        return [] if register in self.blind else self.readings.get(register, [])

    def _changes(self, register: str, op: Sent) -> bool:
        """Whether a value set differs from the one to restore: the last known to be a person's or
        someone else's. A restoration to an older one of those is no change of Thermaestro's own,
        whatever else is wrong with it."""
        known = [
            *self.theirs.get(register, []),
            *(
                (o.ended, o.value)
                for o in self.on(register)
                if o.by == PERSON and o.final == "device_accepted" and o.value is not None
            ),
        ]
        if op.restores:
            return op.value not in {value for _, value in known}
        if not known:
            return True
        at, last = max(known, key=lambda k: k[0])
        later = {value for until, value in self.undated.get(register, []) if until > at}
        return {last, *later} != {op.value}

    def settled(self, op: Sent, register: str) -> bool:
        """Whether what became of a request is known: its plugin's final word; or a reading taken
        since it could last land, or another request sent since and accepted. Never the time being
        up, by itself."""
        if op.final is not None:
            return True
        if any(r.observed >= op.deadline for r in self.seen(register)):
            return True
        return any(
            o.final == "device_accepted" and o.t >= op.deadline
            for o in self.on(register)
            if o is not op
        )

    def below_since(self, register: str, least: float) -> float:
        """Since when it is known to be at or below `least`: from when the first reading told that
        shows it was told, of those that no warmer one is certain to be later than. What counts is
        when each was taken, never when it came; taken at the same time, the cold one stands."""
        read = [r for r in self.readings.get(register, []) if r.value is not None]
        warm = [r.observed for r in read if r.value is not None and r.value > least]
        newest = max(warm, default=-math.inf)
        cold = [r for r in read if r.value is not None and r.value <= least]
        standing = [r.told for r in cold if (r.told if r.since else r.observed) >= newest]
        return min(standing, default=math.inf)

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
        return self._state(register, before)[0]

    def _state(self, register: str, before: float) -> tuple[set[int] | None, int | None]:
        """What it may have; and where that is anything, what it is known not to be."""
        writes = [
            c
            for told in (self.changes, self.put_back)
            for c in told.get(register, [])
            if c.told <= before
        ]
        undated = [w for w in writes if w.until]
        writes = [w for w in writes if not w.until]
        shown = [*(r for r in self.seen(register) if r.told <= before), *writes]
        last = max(shown, key=lambda r: (r.observed, r.told), default=None)
        found: set[int] | None = None
        isnt, since, bound = None, -math.inf, False
        if last is not None:
            found = last.values
            isnt, since, bound = last.isnt, last.observed, last.since
        for op in self.on(register):
            if op.t > before or op.renews or op.final != "device_accepted":
                continue
            if op.ended > since or (op.ended == since and not bound):
                # It has this one, in place of what was read before.
                found, isnt = ({op.value} if op.value is not None else None), None
                since, bound = op.ended, False
                for w in writes:
                    if op.t <= w.observed <= op.ended:  # either may have come last
                        found = found | w.values if found and w.values is not None else None
        for w in undated:
            if w.observed > since:  # before or after what was last seen, nothing says
                found = found | w.values if found is not None and w.values is not None else None
                without = w.isnt == isnt or (w.values is not None and isnt not in w.values)
                isnt = isnt if without else None
        for op in self.on(register):
            if op.t <= before and not op.renews and op.final is None and op.deadline > since:
                if op.value is None:
                    return None, None
                isnt = None if op.value == isnt else isnt
                found = found | {op.value} if found is not None else None
        return found, isnt

    def rules_out(self, register: str, value: int, now: float) -> bool:
        found, isnt = self._state(register, now)
        return value == isnt if found is None else value not in found

    def established(self, change: Landed) -> bool:
        """Whether someone else's change was shown to Thermaestro as one: told of, or read with a
        value no request of its own can explain. The same value as one of its own shows nothing, nor
        does being told without when: another may have been set since."""
        register, value = change.register, change.value
        told = self.changes.get(register, [])
        if any(
            c.value == value and not c.until and c.observed >= change.t - ROUNDED_S for c in told
        ):
            return True
        return any(
            r.shows(value) and r.observed >= change.t and not self.explained(register, r)
            for r in self.seen(register)
        )

    def explained(self, register: str, r: Reading) -> bool:
        """Whether a request of its own can have left what was read, or the gateway restoring what
        one did."""
        return any(_from(put, r) for put in self.put_back.get(register, [])) or any(
            o.t <= r.observed
            and o.value == r.value
            and o.final not in ("device_refused", "dropped")
            for o in self.on(register)
            if is_setting(o.by)
        )


def _from(put: Reading, r: Reading) -> bool:
    """Whether a reading may show what the gateway restored."""
    return r.value in put.either and (put.until or r.observed >= put.observed)


# --- Both ---------------------------------------------------------------------------------

UNOBTAINABLE = "nothing could have shown it"
AMBIGUOUS = "it was read, and fits a request of Thermaestro's as well"
AVAILABLE = "a reading would have shown it, and none was asked for"
GIVEN_UP = "a reading was asked for, and given up on before the answer"
DELAYED = "it was shown only afterward"
UNTIMED = "it was told of, but not when it was"
MISREAD = "it was shown in time, and not taken in"
"""Why something wrong on the device went unseen. Only the first is beyond Thermaestro."""


def why_unseen(
    change: Landed, at: float, knowledge: Knowledge, could_be_read: bool, asked: bool = False
) -> str:
    """Why `change` wasn't acted on by `at`. `could_be_read`: whether an answer to a read would have
    shown it at some time between; `asked`: whether it asked for one. To be asked once everything
    late has come too."""
    register, value = change.register, change.value
    changes = knowledge.changes.get(register, [])
    told = [c for c in changes if c.observed >= change.t - ROUNDED_S]
    if any(c.value == value and c.told <= at and not c.until for c in told):
        return MISREAD
    seen = [r for r in knowledge.seen(register) if r.shows(value) and r.observed >= change.t]
    in_time = [r for r in seen if r.told <= at]
    if any(not knowledge.explained(register, r) for r in in_time):
        return MISREAD
    if in_time:
        return AMBIGUOUS
    if any(c.value == value and c.told <= at for c in told):
        return UNTIMED
    if could_be_read:
        return GIVEN_UP if asked else AVAILABLE
    return DELAYED if seen or told else UNOBTAINABLE


def ruled_out(reality: Reality, knowledge: Knowledge, register: str, now: float) -> bool:
    """Whether all Thermaestro was told rules out what the device holds."""
    return knowledge.rules_out(register, reality.value(register), now)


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
