"""What is known of a register that Thermaestro may write, and what follows from what is learned.

Not in use yet: nothing imports this.

`learn` is the one place where a record changes. It takes the record and an event, and gives the
new record. It reads no clock, stores nothing and sends nothing: an event says when it was so. What
isn't listed for a record is refused (`Unlisted`), never passed over.

Four things are apart in a record, and ending one never ends another:

- the **delivery**: a request that may still reach the device. Only a final word on it ends it, or
  the route's word that it can't arrive any more. Never time, nor what a person says;
- the **owner** of the value that was read last;
- the **obligation**: what Thermaestro has changed, and has to restore some day;
- the **entries** that a gateway holds, to restore it if Thermaestro is gone: one for each value of
  Thermaestro's that may be there. Each is known by its number, and what is said of one says nothing
  of another.

**Accepted isn't applied.** A device that accepts a write may not keep it. So whatever is accepted,
Thermaestro's, a person's or the gateway's, what was there before may still be there until a reading
says otherwise, and the obligation stands until then. Where Thermaestro's value is read again after
that, nobody can tell whose it is by now: a person is asked.

**What is learned is kept as evidence, and what follows from it is worked out anew each time**
(`_weighed`). So neither the order in which things are told, nor a time that is missing, adds to
what may be done. Six questions are kept apart, as each takes evidence of its own:

- *when can a write have been over?* Between two moments (`Over`), and any of them may be the one;
- *when must it show?* From the latest of those on, and the device's own time (`Over.shows`);
- *who came last?* Thermaestro did only if the earliest its own can have been over is later than the
  latest the other can (`Obligation.doubts`). That something is known to be over by a moment doesn't
  say that it was late;
- *has Thermaestro's change ended?* It may have, if another value was read once its own can have
  shown (`Obligation.may_have_ended`), however old that reading is by now and whatever was written
  since; and it has, for certain, if that was once it must have shown;
- *is what was there before still what to restore?* Not if anyone else has written something else
  since that was read, though Thermaestro came last for certain (`Obligation.outdated`);
- *what is there now?* What the latest reading says, if it was taken once all must have shown
  (`Record.current_from`). That is all this moment is for.

**A person's word is of the value they were shown.** Both what they say is well and what they say is
Thermaestro's: it is taken only if every reading since then has shown that value, and nothing else
may have changed it. What they say is well waits for the entries to be gone, and until then the same
is asked of it after each event (`_upheld`): whatever would have it refused now ends it, in whatever
order that is learned. What is read then is judged as if they had said nothing.

What whoever tells of an event sees to, as it can't be seen here:

- how old a reading is, and which session it came in, is checked again before a request is sent;
- how long the device may take to apply what it has accepted, which each `Over` says;
- an entry is stored here before it is armed, and is dropped here only once the gateway has said,
  after storing it, that it is gone. So the gateway never has one that isn't here.

**Two kinds of time**, in seconds, to the microsecond, as a gateway has them:

- **when a write was over** (`Over`): an answer, a request ruled out, a report and someone else's
  write are told with that, and with no bare number. Where it isn't known, `when_over` says between
  which moments it was. A reading taken at the very microsecond from which it shows counts, as it
  does for the gateway;
- **a moment**: of a start, a new session, a count, or a reading. What was read at the very time of
  a start may have been read before it, so only what was read after it counts (`_just_after`).
"""

from dataclasses import dataclass, replace
from enum import Enum
from math import isfinite

type Value = bool | int | float | str


ANSWERED_WITHIN = 5.0
"""How long, in seconds, the gateway waits for the device's answer to a write, or to a reading."""


@dataclass(frozen=True, slots=True)
class Over:
    """When a write was over, answered or given up on: at one of the moments from `first` to `last`,
    and nobody knows at which. Checked as it is made, so there is none that says something else."""

    first: float
    """Minus infinity: nothing is known of how early."""
    last: float
    applies_in: float
    """How long the device may take to do what it has accepted, at most."""

    def __post_init__(self) -> None:
        for name in ("first", "last", "applies_in"):
            object.__setattr__(self, name, _micro(getattr(self, name)))
        if not (isfinite(self.last) and isfinite(self.applies_in) and self.applies_in >= 0):
            raise ValueError(f"when was it over, and when does it show? {self}")
        if not self.first <= self.last:  # nor where it is no number
            raise ValueError(f"it can't have been over before it can have been over: {self}")

    @property
    def shows(self) -> float:
        """From when on a reading says what came of it, whenever it was over."""
        return _micro(self.last + self.applies_in)

    @property
    def may_show(self) -> float:
        """From when on one may say so. None from before this does."""
        return _micro(self.first + self.applies_in)

    def since(self, after: float) -> "Over":
        """It was over later than that, too."""
        return replace(self, first=max(self.first, min(_just_after(after), self.last)))


class Unlisted(Exception):
    """That can't happen to such a record. The one who asked is wrong, and nothing is changed."""


class Owner(Enum):
    AS_FOUND = "as found"
    PERSON = "a person's"
    OTHER = "someone else's"
    THERMAESTRO = "Thermaestro's"
    UNCLEAR = "unclear"


class By(Enum):
    """What a request is for."""

    SETTING = "a setting"
    PERSON = "a person"
    RESTORE = "a restoration"
    STEP = "a step of a restoration"
    """On the way from what is there to what is to be restored, for what may not change at once."""
    RELEASE = "a protective release"
    """Of a block that Thermaestro activated, needed now. It waits for no reading and no person."""


class Reason(Enum):
    """Why something is to be restored now."""

    OVER = "it isn't wanted any more"
    STOP = "Thermaestro stops"
    PAUSE = "a pause"
    MINIMUM = "the minimum temperature"


PROTECTIVE = frozenset({Reason.PAUSE, Reason.MINIMUM})


class Word(Enum):
    """The final word on a request."""

    ACCEPTED = "accepted"
    REFUSED = "refused"
    NOT_SENT = "not sent"


class There(Enum):
    """What is known of an entry at the gateway."""

    UNSURE = "unsure"
    """The gateway may be restoring it, or have done so: so from each new session, until it has said
    how many it has, or has answered for this one."""
    QUIET = "quiet"
    """It isn't restoring it. Whether it has it stored isn't known: it was counted, or asked for."""
    ARMED = "armed"
    """It has said so in this session, and has stored it."""
    REPORTED = "reported"
    """It has been triggered, and its report isn't acknowledged."""


class Outcome(Enum):
    """What the gateway says of an entry it triggered."""

    RESTORED = "restored"
    """The device accepted it. Whether it kept it isn't known."""
    SKIPPED = "skipped"
    """The register held another value than the entry's."""
    UNCLEAR = "no answer"
    UNVERIFIED = "not verified"
    """Of a block: the gateway has sent its release, and hasn't read that it is released. It has the
    entry armed yet, and goes on once Thermaestro is gone again."""


class Closed(Enum):
    """How the last obligation ended."""

    UNCHANGED = "nothing was changed"
    VERIFIED = "read as restored"
    CONFIRMED = "confirmed by a person"
    THEIRS = "someone else's value stands"


class Known(Enum):
    """How well it is known that a register is restored."""

    VERIFIED = "verified"
    CONFIRMED = "confirmed by a person"
    ASSUMED = "assumed"
    UNKNOWN = "unknown"


class Phase(Enum):
    STANDING = "standing"
    DUE = "due"
    WAITING = "waiting"
    SENDING = "sending"


class Waits(Enum):
    DELIVERY = "until an earlier request can't arrive any more"
    ENTRY = "until the gateway says that it isn't restoring it"
    REPORT = "until the gateway's report is acknowledged"
    PERSON = "for a person"
    READING = "for a reading"


@dataclass(frozen=True, slots=True)
class Delivery:
    id: str
    by: By
    value: Value
    handed_over: bool = False
    after: float = float("-inf")
    """When the latest reading was taken that was known as it was decided on: it was over later."""


@dataclass(frozen=True, slots=True)
class Held:
    """An entry of the gateway's. Its number means this one until it is dropped here."""

    id: int
    value: Value | None
    """What it takes for Thermaestro's. None: it was reported, and isn't known here."""
    restore: Value | None
    there: There = There.UNSURE


@dataclass(frozen=True, slots=True)
class Change:
    """One of Thermaestro's own, to a value that is to be restored."""

    value: Value
    after: float
    """When the reading was taken that it rests on. It was over later than that, and what had to
    show by then has nothing to do with it."""
    over: Over | None = None
    """None: it may still arrive."""
    accepted: bool = False
    """By the device; or a person says that it is Thermaestro's."""
    said: bool = False
    """A person said so, of what was read `after`. So whatever may have come since counts."""
    gone: bool = False
    """For certain: what is there, if it has this value again, is someone else's."""


@dataclass(frozen=True, slots=True)
class Other:
    """Any other write there since: someone else's, a person's, a restoration, the gateway's."""

    value: Value | None
    """None: not known."""
    over: Over
    after: float
    """What was read by then was read before it."""
    doubts: bool = True
    """Thermaestro's value found there after it may be someone else's. Not after a restoration that
    was ruled out: nobody says that it was done."""


@dataclass(frozen=True, slots=True)
class Obligation:
    """What Thermaestro has changed. What is known of that is kept as it was learned (`changes`,
    `others`, `reads`), and the rest follows from it."""

    setting: str
    changes: tuple[Change, ...]
    """In the order in which they were made: more than one while it isn't known which is there."""
    restore: Value
    was: Owner
    """Whose the value to restore is."""
    found_at: float = float("-inf")
    """When it was read; or what a person was shown as they said that it is to be restored."""
    outdated: bool = False
    """Someone else has written something else since, or that reading needn't have shown it: theirs
    may be the one to restore, and nobody has read it. So a person is asked."""
    block: bool = False
    """It blocks something, and to restore it only releases that."""
    due: frozenset[Reason] = frozenset()
    """Why it is to be restored now."""
    others: tuple[Other, ...] = ()
    reads: tuple[tuple[Value, float], ...] = ()
    """What was read, and when. Of these two, only what may matter yet (`_pruned`)."""
    missed_at: float | None = None
    """Since when something may have happened that nobody here saw, and the gateway hasn't said
    otherwise."""
    accepted: bool = False
    """The device has accepted a restoration, the gateway's too."""
    vouched: bool = False
    """A person says that the only one left in `ours` is Thermaestro's, as they were shown it: so
    until something may have changed it."""

    @property
    def ours(self) -> frozenset[Value]:
        """What Thermaestro may have set it to. None: nothing of its own is there any more, and what
        is, a reading is to say."""
        return frozenset(change.value for change in self.changes if not change.gone)

    def of(self, value: Value) -> Change | None:
        return next((c for c in reversed(self.changes) if c.value == value and not c.gone), None)

    def since(self, change: Change) -> list[Other]:
        """The other writes that the reading it rests on needn't have shown."""
        return [other for other in self.others if other.over.shows > change.after]

    def doubts(self, change: Change) -> bool:
        """Its value found there may be someone else's: another write may have come after it. Or it
        isn't known that it came at all; or both would have left the same."""
        return any(_casts_doubt(other, change) for other in self.since(change))

    def lost(self, change: Change) -> bool:
        """A later one of Thermaestro's own was accepted. This one found there then was never
        replaced, or someone has set it since."""
        later = self.changes[self.changes.index(change) + 1 :]
        return any(c.accepted for c in later)

    def may_have_ended(self, change: Change) -> bool:
        """Another value was read when this one may have shown already."""
        return change.over is not None and any(
            value != change.value and at > change.after and at >= change.over.may_show
            for value, at in self.reads
        )

    def has_ended(self, change: Change) -> bool:
        """A value that is none of Thermaestro's was read once this one must have shown."""
        return change.over is not None and any(
            at > change.after
            and at >= change.over.shows
            and not any(c.value == value and at > c.after and not c.gone for c in self.changes)
            for value, at in self.reads
        )

    def activated(self, change: Change) -> bool:
        """The device has accepted it; or it was read once it must have shown, before anything else
        can have put it there that Thermaestro knows of."""
        if change.accepted or change.over is None:
            return change.accepted
        until = [other.after for other in self.since(change) if other.doubts]
        until += [self.missed_at] if self.missed_at is not None else []
        by = min(until, default=float("inf"))
        return any(
            value == change.value and change.after < at <= by and at >= change.over.shows
            for value, at in self.reads
        )

    @property
    def releasable(self) -> list[Change]:
        """Thermaestro's, activated, and nothing shows that it may have ended."""
        return [
            change
            for change in self.changes
            if not change.gone and self.activated(change) and not self.may_have_ended(change)
        ]

    def unseen(self, change: Change) -> list[Other]:
        """Those but for what came before it for certain, and must have shown by the time it was
        read to be there: of them nothing is left."""
        its = [at for value, at in self.reads if value == change.value and at > change.after]
        last = max(its, default=float("-inf"))
        return [
            other
            for other in self.since(change)
            if not other.doubts or _casts_doubt(other, change) or other.over.shows > last
        ]

    @property
    def replaced(self) -> bool:
        """Something else was sent there too, for each of those, before or after: whether one is
        there, a reading is to say."""
        return all(self.unseen(change) for change in self.releasable)

    @property
    def doubtful(self) -> bool:
        return any(self.doubts(change) for change in self.changes if not change.gone)


def _casts_doubt(other: Other, change: Change) -> bool:
    if not other.doubts:
        return False
    if change.said or not change.accepted or change.over is None:
        return True
    same = other.value is None or other.value == change.value
    return same or other.over.last >= change.over.first


@dataclass(frozen=True, slots=True)
class Record:
    owner: Owner = Owner.AS_FOUND
    delivery: Delivery | None = None
    owed: Obligation | None = None
    entries: tuple[Held, ...] = ()
    """They may outlast the obligation."""
    value: Value | None = None
    """The latest reading, and when it was taken."""
    read_at: float | None = None
    value_since: float | None = None
    """From when on every reading has shown that same value."""
    current_from: float = float("-inf")
    """From when on a reading says what is there now: all that was sent before must have shown by
    then. Of whose that is, or what was there before, it says nothing."""
    persons: Value | None = None
    """What a person's last request writes, until a reading shows whether it is there."""
    ask: bool = False
    """It is left to a person."""
    again: bool = False
    """Whatever is known: they have said something, and it couldn't be taken, or doesn't hold."""
    said: bool = False
    """A person says that all is well. It counts once the gateway can't restore it any more."""
    said_of: Value | None = None
    """The value they were shown. None: no reading counted then."""
    said_at: float = float("-inf")
    """When that reading was taken. With none, `current_from` as they said it."""
    witnessed: bool = False
    """Changed in this run, with nothing missed since."""
    closed: Closed | None = None

    @property
    def read_since(self) -> bool:
        """Its latest reading tells what became of all that was sent."""
        return (
            self.delivery is None and self.read_at is not None and self.read_at >= self.current_from
        )

    def any(self, *states: There) -> bool:
        return any(held.there in states for held in self.entries)

    @property
    def waits_for(self) -> Waits | None:
        """What a restoration waits for. None: it can be sent, once it is due."""
        if self.delivery is not None:
            return Waits.DELIVERY
        if self.any(There.REPORTED):
            return Waits.REPORT
        if self.ask or self.said:
            return Waits.PERSON
        if not self.read_since:
            return Waits.READING
        return Waits.ENTRY if self.any(There.UNSURE) else None

    @property
    def protective(self) -> bool:
        """Its release is needed now, and may be sent whoever's the block is by now: Thermaestro
        activated it, and nothing shows that it has ended."""
        owed = self.owed
        if owed is None or self.said or not (owed.block and owed.due & PROTECTIVE):
            return False
        return bool(owed.releasable)

    @property
    def release_waits_for(self) -> Waits | None:
        """The same of a protective release, where there is one (`protective`)."""
        if self.delivery is not None:
            return Waits.DELIVERY
        if self.any(There.REPORTED):
            return Waits.REPORT
        if self.any(There.UNSURE):
            return Waits.ENTRY
        # Something else was sent there since: that it is activated yet, a reading is to say.
        replaced = self.owed is not None and self.owed.replaced
        return Waits.READING if replaced and not self.read_since else None

    @property
    def phase(self) -> Phase | None:
        """Of its obligation. None: there is none."""
        if self.owed is None:
            return None
        if self.delivery is not None and self.delivery.by in RESTORING:
            return Phase.SENDING
        if not self.owed.due:
            return Phase.STANDING
        released = self.protective and self.release_waits_for is None
        return Phase.DUE if released or self.waits_for is None else Phase.WAITING

    @property
    def known(self) -> Known | None:
        """How well it is known to be restored. None: Thermaestro has changed nothing."""
        if self.owed is not None:
            assumed = self.owed.accepted and not self.ask and not self.read_since
            return Known.ASSUMED if assumed else Known.UNKNOWN
        match self.closed:
            case Closed.VERIFIED:
                return Known.VERIFIED
            case Closed.CONFIRMED:
                return Known.CONFIRMED
        return None


RESTORING = (By.RESTORE, By.STEP, By.RELEASE)


# --- What can be learned ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Reserved:
    """A request is stored, before it is handed over."""

    id: str
    by: By
    value: Value
    setting: str = ""
    """With a setting's: which."""
    block: bool = False
    """With a setting's: it blocks something."""
    unguarded: bool = False
    """The route has no gateway that restores by itself, so there is no entry to arm."""


@dataclass(frozen=True, slots=True)
class HandedOver:
    id: str


@dataclass(frozen=True, slots=True)
class Answered:
    id: str
    word: Word
    over: Over

    def __post_init__(self) -> None:
        _is_over(self.over)


@dataclass(frozen=True, slots=True)
class RuledOut:
    """The route's word: it can't arrive any more. Whether it did isn't known."""

    id: str
    over: Over

    def __post_init__(self) -> None:
        _is_over(self.over)


@dataclass(frozen=True, slots=True)
class Started:
    """Thermaestro has started, and this is what was stored. What happened meanwhile, only a reading
    taken since tells."""

    at: float


@dataclass(frozen=True, slots=True)
class Reconnected:
    """The route has a new session. Without one, the gateway may have restored it."""

    at: float


@dataclass(frozen=True, slots=True)
class Arming:
    """An entry is about to be armed, to restore the register from this value to that."""

    id: int
    value: Value
    restore: Value


@dataclass(frozen=True, slots=True)
class Armed:
    """The gateway says so of this entry, and has stored it."""

    id: int


@dataclass(frozen=True, slots=True)
class AllArmed:
    """The gateway has as many entries as are stored here, those reported apart, counted in a
    session that is its only one. Fewer isn't told of any one of them, so it is no event."""

    at: float


@dataclass(frozen=True, slots=True)
class Disarming:
    """It is about to be disarmed. Until the gateway has said so, it may be there or not."""

    id: int


@dataclass(frozen=True, slots=True)
class Disarmed:
    """The gateway says so of this entry, and has stored it."""

    id: int


@dataclass(frozen=True, slots=True)
class Reported:
    """The gateway triggered this entry, once no session was left: all sent before had come by then,
    or never will. It triggers the others too, one after another."""

    id: int
    outcome: Outcome
    over: Over
    """What it had written, if anything."""

    def __post_init__(self) -> None:
        _is_over(self.over)


@dataclass(frozen=True, slots=True)
class Acknowledged:
    """The gateway has dropped the report of this entry, and stored that."""

    id: int
    armed: bool = False
    """It says that it has the entry itself armed yet."""


@dataclass(frozen=True, slots=True)
class Read:
    value: Value
    at: float
    """When it was taken, not when it came."""


@dataclass(frozen=True, slots=True)
class Written:
    """Someone else's write, as the route tells of it. Whether the device kept it isn't known."""

    value: Value | None
    over: Over

    def __post_init__(self) -> None:
        _is_over(self.over)


@dataclass(frozen=True, slots=True)
class Confirmed:
    """A person says that all is well as it is."""

    value: Value | None
    """What they were shown to be there. None: that nothing was known of it."""
    at: float | None
    """When that reading was taken, not when they answered."""


@dataclass(frozen=True, slots=True)
class Vouched:
    """A person says that what is there is Thermaestro's, and is to be restored."""

    value: Value
    """What they were shown to be there."""
    at: float
    """When that reading was taken, not when they answered."""


@dataclass(frozen=True, slots=True)
class Due:
    reason: Reason


@dataclass(frozen=True, slots=True)
class NotDue:
    reason: Reason


type Event = (
    Reserved
    | HandedOver
    | Answered
    | RuledOut
    | Started
    | Reconnected
    | Arming
    | Armed
    | AllArmed
    | Disarming
    | Disarmed
    | Reported
    | Acknowledged
    | Read
    | Written
    | Confirmed
    | Vouched
    | Due
    | NotDue
)


def when_over(
    at: float | None, told: float, applies_in: float, *, since: float = float("-inf")
) -> Over:
    """Of a write that was over `at`. None: nobody knows when, only that the device had been handed
    it before this was `told`, by a gateway that has started again since, say. So it was over only a
    while after that, at most, and not before `since`, where that is known."""
    if at is not None:
        return Over(at, at, applies_in)
    return Over(since, told + ANSWERED_WITHIN, applies_in)


def _is_over(over: object) -> None:
    """A number isn't taken for it: that doesn't say how early it may have been."""
    if type(over) is not Over:
        raise TypeError(f"when a write was over is what `Over` says, not {over!r}")


def _micro(at: float) -> float:
    """To the microsecond: two sums of the same are equal then."""
    return round(at, 6)


def _just_after(at: float) -> float:
    return _micro(at + 1e-6)


def learn(now: Record, event: Event) -> Record:
    """The record once this is known. Raises Unlisted, with the record as it was."""
    then = _learned(now, event)
    if then.said and not _upheld(then):
        then = replace(then, said=False)
    if now.said and not then.said and then.owed is not None and then.owed.ours:
        return replace(then, ask=True, again=True)  # they said that it may stay
    return then


def _learned(now: Record, event: Event) -> Record:
    match event:
        case Reserved():
            return _reserved(now, event)
        case HandedOver(id):
            sent = _delivery(now, id)
            if sent is None or sent.handed_over:
                raise Unlisted(f"{id} isn't waiting to be handed over")
            return replace(now, delivery=replace(sent, handed_over=True))
        case Answered(id, word, over):
            return _caught_up(now, _answered(now, id, word, over))
        case RuledOut(id, over):
            sent = _delivery(now, id)
            return now if sent is None else _caught_up(now, _ruled_out(now, sent, over))
        case Started(at):
            # Stored and perhaps handed over: nobody knows, so it may still arrive.
            sent = now.delivery and replace(now.delivery, handed_over=True)
            return replace(_missed(now, at, unseen=True), delivery=sent, witnessed=False)
        case Reconnected(at):
            return _missed(now, at)
        case Arming() | Armed() | AllArmed() | Disarming() | Disarmed() | Acknowledged():
            return _entry(now, event)
        case Reported():
            return _reported(now, event)
        case Read(value, at):
            return _read(now, value, _micro(at))
        case Written():
            return _written(now, event)
        case Confirmed(value, at):
            at = at if at is None else _micro(at)
            if now.delivery is not None:  # it may still change what they saw: asked again then
                return replace(now, ask=True, again=True)
            if now.owed is None and not now.ask and now.owner is not Owner.UNCLEAR:
                raise Unlisted("there is nothing to confirm")
            if (value is not None or now.read_since) and not _shown(now, value, at):
                raise Unlisted("that isn't what is known to be there")
            shown_at = now.current_from if value is None or at is None else at
            return _settled(replace(now, said=True, said_of=value, said_at=shown_at))
        case Vouched(value, at):
            at = _micro(at)
            if now.owed is None or now.delivery is not None or not now.ask:
                raise Unlisted("it isn't a person's to say")
            if not _shown(now, value, at):
                raise Unlisted("that isn't what is known to be there")
            if value not in now.owed.ours:
                raise Unlisted("Thermaestro never set it to that")
            # Of that value, and of no other that Thermaestro has set it to.
            change = Change(value, at, Over(at, at, 0), accepted=True, said=True)
            owed = replace(now.owed, changes=(change,), vouched=True, accepted=False)
            owed = replace(owed, found_at=at, outdated=False)
            owed = _pruned(replace(owed, missed_at=None))
            return replace(now, owed=owed, owner=Owner.THERMAESTRO, ask=False, again=False)
        case Due(reason):
            if now.owed is None:
                raise Unlisted("nothing is to be restored")
            return replace(now, owed=replace(now.owed, due=now.owed.due | {reason}))
        case NotDue(reason):
            if now.owed is None:
                return now
            return replace(now, owed=replace(now.owed, due=now.owed.due - {reason}))


def _delivery(now: Record, id: str) -> Delivery | None:
    """The one under way, if this is it. An earlier one is over, whatever is said of it later."""
    return now.delivery if now.delivery is not None and now.delivery.id == id else None


def _shown(now: Record, value: Value | None, at: float | None) -> bool:
    """A person who was shown this reading was shown what is known to be there now: it counts yet,
    and no other value has been read since."""
    if not now.read_since or value != now.value or at is None or now.value_since is None:
        return False
    known = now.read_at is not None and at <= now.read_at
    return known and at >= max(now.current_from, now.value_since)


def _upheld(now: Record) -> bool:
    """What a person said is well would be taken yet, from what they were shown then."""
    if now.said_of is None:
        return not now.read_since and now.current_from <= now.said_at
    if now.value != now.said_of or now.value_since is None:
        return False
    return max(now.current_from, now.value_since) <= now.said_at


def _missed(now: Record, at: float, *, unseen: bool = False) -> Record:
    """Something may have happened that nobody here has seen, nor a person who said something
    before."""
    entries = tuple(replace(held, there=There.UNSURE) for held in now.entries)
    owed = now.owed
    if owed is not None:
        first = at if owed.missed_at is None else min(owed.missed_at, at)
        owed = replace(owed, vouched=False)
        owed = replace(owed, missed_at=first if entries or unseen else owed.missed_at)
    current_from = max(now.current_from, _just_after(at))
    return replace(now, owed=owed, entries=entries, said=False, current_from=current_from)


def _closed(now: Record, how: Closed) -> Record:
    return replace(now, owed=None, ask=False, again=False, said=False, closed=how)


def _settled(now: Record) -> Record:
    """On a person's word, once no entry is left: what is there is theirs. It is never taken for a
    reading."""
    if not now.said or now.entries:
        return now
    return replace(_closed(now, Closed.CONFIRMED), owner=Owner.PERSON, persons=None)


# --- A request ----------------------------------------------------------------------------


def _reserved(now: Record, event: Reserved) -> Record:
    if now.delivery is not None:
        raise Unlisted("an earlier request may still arrive")
    if now.any(There.UNSURE, There.REPORTED):
        raise Unlisted("the gateway may be restoring it")
    if event.by is By.PERSON:
        # The gateway would take the entry's own value for Thermaestro's.
        if any(held.value == event.value for held in now.entries):
            raise Unlisted("the entry is to be disarmed first")
    elif event.by in (By.SETTING, By.STEP):
        now = _changing(now, event)
    else:
        _may_restore(now, event)
    after = float("-inf") if now.read_at is None else now.read_at
    return replace(now, delivery=Delivery(event.id, event.by, event.value, after=after))


def _may_restore(now: Record, event: Reserved) -> None:
    owed = now.owed
    if owed is None or not owed.due:
        raise Unlisted("nothing is to be restored now")
    if event.value != owed.restore:
        raise Unlisted("that isn't what is to be restored")
    if event.by is By.RELEASE and not now.protective:
        raise Unlisted("it isn't a release that is needed now")
    waits = now.release_waits_for if event.by is By.RELEASE else now.waits_for
    if waits is not None:
        raise Unlisted(f"it waits {waits.value}")


def _changing(now: Record, event: Reserved) -> Record:
    """To another value of Thermaestro's, which has to be restored then."""
    owed, value = now.owed, event.value
    if (
        now.waits_for is not None
        or now.owner is Owner.UNCLEAR
        or now.value is None
        or now.read_at is None
    ):
        raise Unlisted("what is there, and whose, is to be known first")
    if value == now.value:
        raise Unlisted("it changes nothing")
    if event.by is By.STEP:
        if owed is None or not owed.due:
            raise Unlisted("nothing is to be restored now")
        if not _between(now.value, value, owed.restore):
            raise Unlisted("it isn't on the way to what is to be restored")
    elif owed is not None:
        if owed.due:
            raise Unlisted("it is to be restored now")
        if (owed.setting, owed.block) != (event.setting, event.block):
            raise Unlisted("another setting's value is to be restored first")
        if value == owed.restore:
            raise Unlisted("that is a restoration")
    change = Change(value, now.read_at)
    if owed is None:
        owed = Obligation(
            event.setting, (change,), now.value, now.owner, now.read_at, block=event.block
        )
    else:
        # What a person vouched for is what was there before this.
        owed = replace(owed, changes=(*owed.changes, change), accepted=False, vouched=False)
    if event.unguarded and not now.entries:
        pass
    elif not any(held.value == value and held.there is There.ARMED for held in now.entries):
        raise Unlisted("no entry is armed for that value")
    if any(held.restore != owed.restore for held in now.entries):
        raise Unlisted("an entry would restore another value")
    return replace(now, owed=owed, witnessed=True, closed=None)


def _between(there: Value, step: Value, restore: Value) -> bool:
    numbers = [
        float(x)
        for x in (there, step, restore)
        if isinstance(x, int | float) and not isinstance(x, bool)
    ]
    return len(numbers) == 3 and (
        numbers == sorted(set(numbers)) or numbers[::-1] == sorted(set(numbers))
    )


def _answered(now: Record, id: str, word: Word, over: Over) -> Record:
    sent = _delivery(now, id)
    if sent is None:
        return now
    if not sent.handed_over and word is not Word.NOT_SENT:
        raise Unlisted(f"{id} hasn't been handed over")
    then = _done(now, over)
    owed, accepted = now.owed, word is Word.ACCEPTED
    if sent.by is By.PERSON:
        if not accepted:
            return then
        # Theirs once it is read. Until then, what was there may be there yet.
        then = replace(then, persons=sent.value, said=False)
        return then if owed is None else replace(then, owed=_also(owed, _by(sent, over)))
    if owed is None:
        raise Unlisted("nothing was to be restored")
    if sent.by in (By.RESTORE, By.RELEASE):
        if not accepted:
            return then
        return replace(then, owed=replace(_also(owed, _by(sent, over)), accepted=True))
    if accepted:
        owed = _own_over(owed, over, accepted=True)
        return replace(then, owed=owed, owner=Owner.UNCLEAR if owed.doubtful else now.owner)
    # Another value was read right before, so this one isn't there from an earlier request.
    before = tuple(change for change in owed.changes if change.over is not None)
    if not before:
        return _closed(then, Closed.UNCHANGED)
    return replace(then, owed=replace(owed, changes=before))


def _done(now: Record, over: Over) -> Record:
    return replace(now, delivery=None, current_from=max(now.current_from, over.shows))


def _by(sent: Delivery, over: Over, *, doubts: bool = True) -> Other:
    return Other(sent.value, over.since(sent.after), sent.after, doubts)


def _also(owed: Obligation, other: Other) -> Obligation:
    return replace(owed, others=(*owed.others, other))


def _own_over(owed: Obligation, over: Over, *, accepted: bool = False) -> Obligation:
    """Of the one that was under way."""
    return replace(
        owed,
        changes=tuple(
            replace(change, over=over.since(change.after), accepted=accepted)
            if change.over is None
            else change
            for change in owed.changes
        ),
    )


def _ruled_out(now: Record, sent: Delivery, over: Over) -> Record:
    """What came of it, only a reading taken from now on says."""
    then, owed = _done(now, over), now.owed
    if sent.by is not By.PERSON:
        if owed is not None and sent.by in (By.RESTORE, By.RELEASE):
            owed = _also(owed, _by(sent, over, doubts=False))
        elif owed is not None:
            owed = _own_over(owed, over)
        return replace(then, owed=owed, owner=Owner.UNCLEAR)
    if owed is None:
        return replace(then, persons=sent.value)
    # It came or not, over a change that is there or not. The same number says nothing then.
    if sent.value not in owed.ours:
        then = replace(then, persons=sent.value)
    owed = _also(owed, _by(sent, over))
    return replace(then, owed=owed, owner=Owner.UNCLEAR, ask=bool(owed.ours))


# --- The gateway's entries ----------------------------------------------------------------


type _OfEntry = Arming | Armed | AllArmed | Disarming | Disarmed | Acknowledged


def _entry(now: Record, event: _OfEntry) -> Record:
    match event:
        case Arming():
            return _arming(now, event)
        case AllArmed(at):
            if not now.any(There.UNSURE):
                return now
            unsure = [held for held in now.entries if held.there is There.UNSURE]
            for held in unsure:
                now = _with(now, replace(held, there=There.QUIET))
            # Until that session was the only one, what an earlier one had sent could still come.
            owed = now.owed and replace(now.owed, missed_at=None)
            current_from = max(now.current_from, _just_after(at))
            return _weighed(replace(now, owed=owed, current_from=current_from))
        case Armed(id):
            held = _held(now, id)
            if held.there is There.UNSURE:
                _may_arm_again(now, held.value)
            return _with(now, replace(held, there=There.ARMED))
        case Acknowledged(id, armed):
            held = _held(now, id, reported=True)
            if held.there is not There.REPORTED:
                raise Unlisted("there was no report")
            if armed:
                return _with(now, replace(held, there=There.ARMED))
            return _settled(_without(now, id))
        case Disarming(id) | Disarmed(id):
            held = _held(now, id)
            if now.delivery is not None:
                raise Unlisted("a request may still arrive")
            # Not one for a value that may be there, unless a person has said that it may stay.
            if now.owed is not None and held.value in now.owed.ours and not now.said:
                raise Unlisted("the gateway is to restore it yet")
            if isinstance(event, Disarmed):  # its answer: it isn't restoring this one
                return _settled(_without(now, id))
            return now if held.there is There.UNSURE else _with(now, _quiet(held))


def _arming(now: Record, event: Arming) -> Record:
    if now.delivery is not None:
        raise Unlisted("a request may still arrive")
    if now.any(There.REPORTED):
        raise Unlisted("its report is to be acknowledged first")
    if now.said:
        raise Unlisted("a person says that all is well")
    if now.any(There.UNSURE):
        _may_arm_again(now, event.value)
    if now.owed is None and not (now.read_since and event.restore == now.value):
        raise Unlisted("what it would restore is to be read first")
    held = next((held for held in now.entries if held.id == event.id), None)
    if held is not None:
        if (held.value, held.restore) != (event.value, event.restore):
            raise Unlisted("that number is another entry's yet")
        return now if held.there is There.UNSURE else _with(now, _quiet(held))
    if now.any(There.UNSURE):
        raise Unlisted("what became of the others is to be known first")
    if any(held.value == event.value for held in now.entries):
        raise Unlisted("there is an entry for that value")
    if now.owed is not None and event.restore != now.owed.restore:
        raise Unlisted("that isn't what is to be restored")
    if event.value == event.restore:
        raise Unlisted("it would restore nothing")
    return _with(now, Held(event.id, event.value, event.restore, There.QUIET))


def _may_arm_again(now: Record, value: Value | None) -> None:
    """That one is there now doesn't say that it was: armed anew, it would restore what someone else
    has set since. So not for what is to be restored, unless a person says that it is Thermaestro's,
    this very value, or it is to be released whoever's it is."""
    if now.owed is None or now.protective:
        return
    if not (now.owed.vouched and not now.owed.doubtful and value in now.owed.ours):
        raise Unlisted("it isn't to be armed again until it is known to have been there")


def _quiet(held: Held) -> Held:
    return replace(held, there=There.QUIET)


def _held(now: Record, id: int, *, reported: bool = False) -> Held:
    for held in now.entries:
        if held.id == id:
            if held.there is There.REPORTED and not reported:
                raise Unlisted("its report is to be acknowledged first")
            return held
    raise Unlisted(f"there is no entry {id}")


def _without(now: Record, id: int) -> Record:
    return replace(now, entries=tuple(held for held in now.entries if held.id != id))


def _with(now: Record, held: Held) -> Record:
    entries = (*_without(now, held.id).entries, held)
    return replace(now, entries=tuple(sorted(entries, key=lambda held: held.id)))


def _reported(now: Record, event: Reported) -> Record:
    """Of this entry alone. The others were triggered too: what came of them isn't known."""
    held = next((held for held in now.entries if held.id == event.id), None)
    if held is not None and held.there is There.REPORTED:
        return now
    others = [replace(x, there=There.UNSURE) for x in now.entries if x.there is not There.REPORTED]
    done = replace(now, said=False, current_from=max(now.current_from, event.over.shows))
    for other in others:
        done = _with(done, other)
    if held is None:  # which can't be, unless what was stored here is gone
        done = _with(done, Held(event.id, None, None, There.REPORTED))
    else:
        done = replace(_with(done, replace(held, there=There.REPORTED)), delivery=None)
    owed = now.owed
    if owed is None:
        return done
    if done.delivery is None:  # its own, sent before, was over by then
        owed = _own_over(owed, replace(event.over, first=float("-inf")))
    if held is not None and event.outcome is Outcome.SKIPPED:
        # Its value wasn't there. Another of Thermaestro's may have been: if this one was accepted
        # after that, it wasn't kept, or someone has set the other since (`lost`).
        skipped = tuple(replace(c, gone=c.gone or c.value == held.value) for c in owed.changes)
        owed = replace(owed, changes=skipped)
        return _weighed(replace(done, owed=owed, ask=now.ask and bool(owed.ours)))
    first = event.over.first - 2 * ANSWERED_WITHIN
    owed = _also(owed, Other(owed.restore, event.over, first))
    if held is not None and event.outcome is Outcome.RESTORED:
        return _weighed(replace(done, owed=replace(owed, accepted=True)))
    return _weighed(replace(done, owed=owed, owner=Owner.UNCLEAR, ask=bool(owed.ours)))


# --- What is there ------------------------------------------------------------------------


def _read(now: Record, value: Value, at: float) -> Record:
    if now.owed is not None:
        now = replace(now, owed=replace(now.owed, reads=(*now.owed.reads, (value, at))))
    if now.read_at is not None and at <= now.read_at:  # an older one says nothing of now
        if value != now.value and now.value_since is not None and at > now.value_since:
            # That it was the same again by then, only these two readings are known to say.
            shown = now.said and at < now.said_at
            now = replace(now, value_since=now.said_at if shown else now.read_at)
        return _weighed(now)
    same = value == now.value and now.value_since is not None
    seen = replace(now, value=value, read_at=at, value_since=now.value_since if same else at)
    if now.owed is None and seen.read_since:
        return _read_free(now, seen, value)
    return _weighed(seen)


def _caught_up(now: Record, then: Record) -> Record:
    """A reading taken after that word may have come before it, and wasn't judged then."""
    if then.owed is not None:
        return _weighed(then)
    if now.read_since or not then.read_since or then.value is None:
        return then
    return _read_free(then, then, then.value)


def _weighed(now: Record) -> Record:
    """What follows from all the evidence there is, whatever of it was learned last."""
    owed = now.owed
    if owed is None:
        return now
    changes = tuple(replace(c, gone=c.gone or owed.has_ended(c)) for c in owed.changes)
    now = replace(now, owed=_pruned(replace(owed, changes=changes)))
    if all(change.gone for change in changes):  # what is there, the next that counts says
        now = replace(now, ask=False, again=False)
    if not now.read_since or now.value is None or now.owed is None:
        return now
    return _judged(now, now.owed, now.value)


def _judged(seen: Record, owed: Obligation, value: Value) -> Record:
    """By what is there now."""
    judged = replace(seen, persons=None)
    if value == seen.persons:  # accepted, or no value of Thermaestro's
        return replace(_closed(judged, Closed.THEIRS), owner=Owner.PERSON)
    if value == owed.restore:
        return replace(_closed(judged, Closed.VERIFIED), owner=owed.was)
    change = owed.of(value)
    if change is None:
        return replace(_closed(judged, Closed.THEIRS), owner=Owner.OTHER)
    if owed.vouched and not owed.doubts(change):
        return judged
    covered = seen.witnessed or any(held.value == value for held in seen.entries)
    # That an entry has been armed since doesn't say that it was there all along.
    missed = seen.any(There.UNSURE) or owed.missed_at is not None or not covered
    unclear = owed.doubts(change) or owed.lost(change) or owed.may_have_ended(change)
    unclear = unclear or owed.outdated
    owed = replace(owed, accepted=False)
    if seen.again or missed or unclear:
        return replace(judged, owed=owed, ask=True, owner=Owner.UNCLEAR)
    owed = _pruned(replace(owed, changes=(change,)))
    return replace(judged, owed=owed, owner=Owner.THERMAESTRO, ask=False)


AT_MOST = 32
"""Readings of one value that are kept while it isn't known when that change was over. Without the
oldest, a block may not count as activated that was; never the other way around."""


def _pruned(owed: Obligation) -> Obligation:
    """Without the evidence that can't matter any more, whatever is learned yet. Of each kind, what
    decides is the latest or the earliest there is."""
    others, reads = set[Other](), set[tuple[Value, float]]()
    own = {change.value for change in owed.changes if not change.gone}
    for change in owed.changes:
        since = owed.unseen(change)
        doubting = [x for x in since if _casts_doubt(x, change)]
        same = [x for x in doubting if x.value is None or x.value == change.value]
        for some in (since, doubting, same):
            if some:
                others.add(max(some, key=lambda x: (x.over.shows, x.over.last, *_order(x))))
                others.add(max(some, key=lambda x: (x.over.last, x.over.shows, *_order(x))))
        if doubting:
            others.add(min(doubting, key=lambda x: (x.after, *_order(x))))
        its = sorted(at for value, at in owed.reads if value == change.value and at > change.after)
        reads |= {(change.value, at) for at in its[-1:]}
        if change.over is None:
            reads |= {(change.value, at) for at in its[-AT_MOST:]}
        elif not change.accepted:
            shown = [at for at in its if at >= change.over.shows]
            reads |= {(change.value, at) for at in shown[:1]}
    first = min((change.after for change in owed.changes), default=float("inf"))
    another = [x for x in owed.reads if x[0] not in own and x[1] > first]
    reads |= {max(another, key=lambda x: (x[1], str(x[0])))} if another else set()
    return replace(
        owed,
        others=tuple(sorted(others, key=_order)),
        reads=tuple(sorted(reads, key=lambda x: (x[1], str(x[0])))),
    )


def _order(x: Other) -> tuple[float, float, float, bool, str]:
    return x.over.last, x.over.first, x.after, x.doubts, str(x.value)


def _read_free(now: Record, seen: Record, value: Value) -> Record:
    """With nothing of Thermaestro's there."""
    seen = replace(seen, persons=None)
    if value == now.persons:
        return replace(seen, owner=Owner.PERSON)
    changed = now.value is not None and value != now.value
    if changed or now.owner is Owner.UNCLEAR:
        return replace(seen, owner=Owner.OTHER)
    return seen


def _written(now: Record, event: Written) -> Record:
    then = replace(now, current_from=max(now.current_from, event.over.shows))
    if now.owed is None:
        return then
    # It was under way for a while before it was over, and so may a reading be.
    other = Other(event.value, event.over, event.over.first - 2 * ANSWERED_WITHIN)
    owed = _also(now.owed, other)
    another = event.value != owed.restore and event.over.shows > owed.found_at
    owed = replace(owed, outdated=owed.outdated or another)
    return _weighed(replace(then, owed=owed, owner=Owner.UNCLEAR))
