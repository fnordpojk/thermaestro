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

Whatever the order in which things are told, a reading that counts (`read_since`) has been judged by
all that is known now. So one learned before the word it follows is judged when that word comes, and
what may have changed the register since makes a new one necessary.

**A person's word is of the value they were shown.** Both what they say is well and what they say is
Thermaestro's: it is taken only if every reading since then has shown that value, and nothing else
may have changed it. What they say is well waits for the entries to be gone, and until then the same
is asked of it after each event (`_upheld`): whatever would have it refused now ends it, in whatever
order that is learned. What is read then is judged as if they had said nothing.

What whoever tells of an event sees to, as it can't be seen here:

- how old a reading is, and which session it came in, is checked again before a request is sent;
- how long the device may take to apply what it has accepted, which `shows_from` is told;
- an entry is stored here before it is armed, and is dropped here only once the gateway has said,
  after storing it, that it is gone. So the gateway never has one that isn't here.

**Two kinds of time**, in seconds, to the microsecond, as a gateway has them:

- **from when on a write shows** (`Shows`): an answer, a request ruled out, a report and someone
  else's write are told with that, and with nothing else. Not with when the device took or accepted
  it, nor with none where that isn't known: `shows_from` says what it is then. A reading taken at
  that very microsecond counts, as it does for the gateway;
- **a moment**: of a start, a new session, a count, or a reading. What was read at the very time of
  a start may have been read before it, so only what was read after it counts (`_just_after`).
"""

from dataclasses import dataclass, replace
from enum import Enum
from math import isfinite

type Value = bool | int | float | str


class Shows(float):
    """From when on a reading says what came of a write. Only `shows_from` makes one: it is never
    when a write was over, or told of, which are seconds too."""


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


@dataclass(frozen=True, slots=True)
class Held:
    """An entry of the gateway's. Its number means this one until it is dropped here."""

    id: int
    value: Value | None
    """What it takes for Thermaestro's. None: it was reported, and isn't known here."""
    restore: Value | None
    there: There = There.UNSURE


@dataclass(frozen=True, slots=True)
class Obligation:
    setting: str
    ours: frozenset[Value]
    """What Thermaestro may have set it to: more than one while it isn't known which is there. None:
    nothing of its own is there any more, and what is, a reading is to say."""
    restore: Value
    was: Owner
    """Whose the value to restore is."""
    block: bool = False
    """It blocks something, and to restore it only releases that."""
    due: frozenset[Reason] = frozenset()
    """Why it is to be restored now."""
    activated: bool = False
    """The device has accepted Thermaestro's change, or it has been read."""
    since: float = float("inf")
    """From when one of `ours` was there, if it came: another value read after that says that none
    is any more, whatever is read later. Not known while a change is under way."""
    another_at: float = float("-inf")
    """When another value was read last, while a change was under way."""
    expected: Value | None = None
    """What was accepted last of Thermaestro's own, until a reading shows whether it is there."""
    accepted: bool = False
    """The device has accepted a restoration, the gateway's too."""
    replaced: bool = False
    """Another value was sent there since, by anyone, and no reading says yet whether it came."""
    doubt: bool = False
    """It may have held another value since it was changed: Thermaestro's found there now may be
    someone else's."""
    vouched: bool = False
    """A person says that the only one left in `ours` is Thermaestro's, as they were shown it: so
    until something may have changed it."""
    own_at: float = float("-inf")
    """From when on the last change of Thermaestro's that was accepted shows; or right after a
    person's reading of it was taken. Not one that was only ruled out: whether it was done isn't
    known."""
    written_at: float | None = None
    """From when on the last write by someone else shows that was told of since the first change."""

    @property
    def doubtful(self) -> bool:
        """Thermaestro's value found there now may be someone else's: also where someone wrote
        another, and it isn't known that Thermaestro's own came after that. Whichever of the two was
        learned first."""
        return self.doubt or (self.written_at is not None and self.written_at >= self.own_at)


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
    settled_at: float = float("-inf")
    """From when on a reading says what came of all that was sent before: one taken then, or
    later."""
    persons: Value | None = None
    """What a person's last request writes, until a reading shows whether it is there."""
    ask: bool = False
    """It is left to a person."""
    said: bool = False
    """A person says that all is well. It counts once the gateway can't restore it any more."""
    said_of: Value | None = None
    """The value they were shown. None: no reading counted then."""
    said_at: float = float("-inf")
    """When that reading was taken. With none, `settled_at` as they said it."""
    witnessed: bool = False
    """Changed in this run, with nothing missed since."""
    closed: Closed | None = None

    @property
    def read_since(self) -> bool:
        """Its latest reading tells what became of all that was sent."""
        return (
            self.delivery is None and self.read_at is not None and self.read_at >= self.settled_at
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
        return owed.activated and bool(owed.ours)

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
    shows: Shows

    def __post_init__(self) -> None:
        _is_shows(self.shows)


@dataclass(frozen=True, slots=True)
class RuledOut:
    """The route's word: it can't arrive any more. Whether it did isn't known."""

    id: str
    shows: Shows

    def __post_init__(self) -> None:
        _is_shows(self.shows)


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
    shows: Shows
    """What it had written, if anything."""

    def __post_init__(self) -> None:
        _is_shows(self.shows)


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
    shows: Shows

    def __post_init__(self) -> None:
        _is_shows(self.shows)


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


ANSWERED_WITHIN = 5.0
"""How long, in seconds, the gateway waits for the device's answer to a write."""


def shows_from(over: float | None, told: float, applies_in: float) -> Shows:
    """From when on a reading says what came of a write that was `over` then: answered, or given up
    on. None: nobody knows when, only that the device had been handed it before this was `told`, by
    a gateway that has started again since, say. So it may be over only a while after that."""
    shows = _micro((told + ANSWERED_WITHIN if over is None else over) + applies_in)
    if not isfinite(shows) or applies_in < 0:
        raise ValueError(f"from when on does it show? over {over}, told {told}, {applies_in=}")
    return Shows(shows)


def _is_shows(shows: object) -> None:
    """A time of another kind would have a reading count that says nothing of that write, or have it
    taken for older than Thermaestro's own."""
    if type(shows) is not Shows:
        raise TypeError(f"from when on a write shows is what `shows_from` says, not {shows!r}")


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
        return replace(then, ask=True)  # they said that it may stay: they are asked again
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
        case Answered(id, word, shows):
            return _caught_up(now, _answered(now, id, word, shows))
        case RuledOut(id, shows):
            sent = _delivery(now, id)
            return now if sent is None else _caught_up(now, _over(now, sent, shows))
        case Started(at):
            # Stored and perhaps handed over: nobody knows, so it may still arrive.
            sent = now.delivery and replace(now.delivery, handed_over=True)
            return replace(_missed(now, at), delivery=sent, witnessed=False)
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
                return replace(now, ask=True)
            if now.owed is None and not now.ask and now.owner is not Owner.UNCLEAR:
                raise Unlisted("there is nothing to confirm")
            if (value is not None or now.read_since) and not _shown(now, value, at):
                raise Unlisted("that isn't what is known to be there")
            shown_at = now.settled_at if value is None or at is None else at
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
            owed = replace(now.owed, ours=frozenset({value}), vouched=True, activated=True)
            owed = replace(owed, doubt=False, expected=None, accepted=False)
            owed = replace(owed, since=_just_after(at), own_at=_just_after(at))
            return replace(now, owed=owed, owner=Owner.THERMAESTRO, ask=False)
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
    return known and at >= max(now.settled_at, now.value_since)


def _upheld(now: Record) -> bool:
    """What a person said is well would be taken yet, from what they were shown then."""
    if now.said_of is None:
        return not now.read_since and now.settled_at <= now.said_at
    if now.value != now.said_of or now.value_since is None:
        return False
    return max(now.settled_at, now.value_since) <= now.said_at


def _missed(now: Record, at: float) -> Record:
    """Something may have happened that nobody here has seen, nor a person who said something
    before."""
    entries = tuple(replace(held, there=There.UNSURE) for held in now.entries)
    owed = now.owed and replace(now.owed, vouched=False)
    settled_at = max(now.settled_at, _just_after(at))
    return replace(now, owed=owed, entries=entries, said=False, settled_at=settled_at)


def _closed(now: Record, how: Closed) -> Record:
    return replace(now, owed=None, ask=False, said=False, closed=how)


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
    return replace(now, delivery=Delivery(event.id, event.by, event.value))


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
    if now.waits_for is not None or now.owner is Owner.UNCLEAR or now.value is None:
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
    if owed is None:
        ours = frozenset({value})
        owed = Obligation(event.setting, ours, now.value, now.owner, block=event.block)
    else:
        # What a person vouched for is what was there before this.
        owed = replace(owed, ours=owed.ours | {value}, accepted=False, vouched=False)
        owed = replace(owed, since=float("inf"), another_at=float("-inf"))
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


def _answered(now: Record, id: str, word: Word, at: Shows) -> Record:
    sent = _delivery(now, id)
    if sent is None:
        return now
    if not sent.handed_over and word is not Word.NOT_SENT:
        raise Unlisted(f"{id} hasn't been handed over")
    over = replace(now, delivery=None, settled_at=max(now.settled_at, at))
    owed = now.owed
    if sent.by is By.PERSON:
        if word is not Word.ACCEPTED:
            return over
        # Theirs once it is read. Until then, what was there may be there yet.
        over = replace(over, persons=sent.value, said=False)
        if owed is None:
            return over
        return replace(over, owed=replace(owed, doubt=True, replaced=True, vouched=False))
    if owed is None:
        raise Unlisted("nothing was to be restored")
    if sent.by in (By.RESTORE, By.RELEASE):
        if word is not Word.ACCEPTED:
            return over
        return replace(over, owed=_back(owed))
    if word is Word.ACCEPTED:
        # Any doubt is of a write told of meanwhile: which of the two came last isn't known.
        owed = replace(owed, own_at=at)
        owner = Owner.UNCLEAR if owed.doubtful else now.owner
        owed = replace(owed, expected=sent.value, activated=True, vouched=False)
        owed = _there_since(owed, at)
        return replace(over, owed=owed, owner=owner)
    # Another value was read right before, so this one isn't there from an earlier request.
    before = owed.ours - {sent.value}
    if not before and not owed.activated:
        return _closed(over, Closed.UNCHANGED)
    return replace(over, owed=_there_since(replace(owed, ours=before), at))


def _back(owed: Obligation) -> Obligation:
    """A restoration was accepted. Thermaestro's value read after that is someone else's, or was
    never replaced."""
    return replace(owed, accepted=True, replaced=True, doubt=True, vouched=False)


def _over(now: Record, sent: Delivery, at: Shows) -> Record:
    """What came of it, only a reading taken from now on says."""
    over = replace(now, delivery=None, settled_at=max(now.settled_at, at))
    if sent.by is not By.PERSON:
        replaced = sent.by in (By.RESTORE, By.RELEASE)
        owed = now.owed and replace(now.owed, replaced=now.owed.replaced or replaced)
        if owed is not None and not replaced:
            owed = _there_since(owed, at)
        return replace(over, owed=owed, owner=Owner.UNCLEAR)
    if now.owed is None:
        return replace(over, persons=sent.value)
    # It came or not, over a change that is there or not. The same number says nothing then.
    if sent.value not in now.owed.ours:
        over = replace(over, persons=sent.value)
    owed = replace(now.owed, doubt=True, replaced=True, vouched=False)
    return replace(over, owed=owed, owner=Owner.UNCLEAR, ask=bool(owed.ours))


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
            return replace(now, settled_at=max(now.settled_at, _just_after(at)))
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
    if not (now.owed.vouched and value in now.owed.ours):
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
    done = replace(now, said=False, settled_at=max(now.settled_at, event.shows))
    for other in others:
        done = _with(done, other)
    if held is None:  # which can't be, unless what was stored here is gone
        done = _with(done, Held(event.id, None, None, There.REPORTED))
    else:
        done = replace(_with(done, replace(held, there=There.REPORTED)), delivery=None)
    owed = now.owed
    if owed is None:
        return done
    if done.delivery is None and owed.since == float("inf"):
        owed = _there_since(owed, event.shows)
    if held is not None and event.outcome is Outcome.SKIPPED:
        # Its value wasn't there. Another of Thermaestro's may have been: if this one was accepted
        # after that, it wasn't kept, or someone has set the other since (`expected`).
        ours = owed.ours - {x for x in (held.value,) if x is not None}
        owed = replace(owed, ours=ours)
        done = replace(done, owed=owed, ask=now.ask and bool(ours))
    elif held is not None and event.outcome is Outcome.RESTORED:
        done = replace(done, owed=_back(owed))
    else:
        owed = replace(owed, doubt=True, replaced=True, vouched=False)
        done = replace(done, owed=owed, owner=Owner.UNCLEAR, ask=bool(owed.ours))
    return _judged(done, done.value) if done.read_since and done.value is not None else done


# --- What is there ------------------------------------------------------------------------


def _read(now: Record, value: Value, at: float) -> Record:
    if now.owed is not None and value not in now.owed.ours:
        now = _replaced(now, now.owed, at)
    if now.read_at is not None and at <= now.read_at:  # an older one says nothing of now
        if value != now.value and now.value_since is not None and at > now.value_since:
            # That it was the same again by then, only these two readings are known to say.
            shown = now.said and at < now.said_at
            now = replace(now, value_since=now.said_at if shown else now.read_at)
        return _judged(now, now.value) if now.read_since and now.value is not None else now
    same = value == now.value and now.value_since is not None
    seen = replace(now, value=value, read_at=at, value_since=now.value_since if same else at)
    if now.owed is None and seen.read_since:
        return _read_free(now, seen, value)
    return _judged(seen, value) if seen.read_since else seen


def _replaced(now: Record, owed: Obligation, at: float) -> Record:
    """Another value was there then. Thermaestro's own, found there later, is someone else's, or
    came after that."""
    sent = now.delivery
    if sent is not None and sent.by in (By.SETTING, By.STEP):
        if at < now.settled_at:
            return now
        another_at = max(owed.another_at, at)
        owed = replace(owed, ours=frozenset({sent.value}), another_at=another_at)
        return replace(now, owed=replace(owed, vouched=False))
    if at < owed.since:
        return now
    return replace(now, owed=_gone(owed), ask=False)


def _there_since(owed: Obligation, at: float) -> Obligation:
    """If it came, it had by then."""
    return replace(_gone(owed) if owed.another_at >= at else owed, since=at)


def _gone(owed: Obligation) -> Obligation:
    """Nothing of Thermaestro's is there any more. What is, the next reading that counts says."""
    return replace(owed, ours=frozenset(), expected=None, vouched=False)


def _caught_up(now: Record, then: Record) -> Record:
    """A reading taken after that word may have come before it, and wasn't judged then."""
    if now.read_since or not then.read_since or then.value is None:
        return then
    return _judged(then, then.value)


def _judged(seen: Record, value: Value) -> Record:
    owed = seen.owed
    if owed is None:
        return _read_free(seen, seen, value)
    judged = replace(seen, persons=None)
    if value == seen.persons:  # accepted, or no value of Thermaestro's
        return replace(_closed(judged, Closed.THEIRS), owner=Owner.PERSON)
    if value == owed.restore:
        return replace(_closed(judged, Closed.VERIFIED), owner=owed.was)
    if value not in owed.ours:
        return replace(_closed(judged, Closed.THEIRS), owner=Owner.OTHER)
    if owed.vouched:
        return judged
    owed = replace(owed, replaced=False, accepted=False)
    covered = seen.witnessed or any(held.value == value for held in seen.entries)
    missed = seen.any(There.UNSURE) or not covered
    lost = owed.expected is not None and value != owed.expected
    if seen.ask or owed.doubtful or missed or lost:
        return replace(judged, owed=owed, ask=True, owner=Owner.UNCLEAR)
    owed = replace(owed, ours=frozenset({value}), expected=None, activated=True)
    return replace(judged, owed=owed, owner=Owner.THERMAESTRO)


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
    owed, at = now.owed, event.shows
    same = owed is not None and (event.value is None or event.value in owed.ours)
    # Before or after Thermaestro's own, that isn't known then.
    during = now.delivery is not None or at < now.settled_at
    before = owed is None or at < owed.own_at
    if during and now.read_since and not same and before:
        return now  # something else has been read since, or Thermaestro's own came after it
    then = replace(now, settled_at=max(now.settled_at, at))
    if owed is None:
        return then
    # A reading tells, unless both would have left the same; or unless it is Thermaestro's again
    # though theirs may have come last (`doubtful`).
    written_at = at if owed.written_at is None else max(owed.written_at, at)
    owed = replace(owed, doubt=owed.doubt or same, written_at=written_at)
    owed = replace(owed, replaced=True, vouched=False)
    then = replace(then, owed=owed, owner=Owner.UNCLEAR)
    return _judged(then, then.value) if then.read_since and then.value is not None else then
