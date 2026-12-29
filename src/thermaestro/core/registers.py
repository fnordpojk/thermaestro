"""What is known of a register that Thermaestro may write, and what follows from what is learned.

Not in use yet: nothing imports this.

`learn` is the one place where a record changes. It takes the record and an event, and gives the
new record. It reads no clock, stores nothing and sends nothing: an event says when it was so. What
isn't listed for a record is refused (`Unlisted`), never passed over.

Four things are apart in a record, and ending one never ends another:

- the **delivery**: a request that may still reach the device. Only a final word on it ends it, or
  the route's word that it can't arrive any more. Never time, nor what a person says;
- the **owner** of the value that is there;
- the **obligation**: what Thermaestro has changed, and has to restore some day;
- the **entry** that a gateway holds, to restore it if Thermaestro is gone: one for each value of
  Thermaestro's that may be there.

Whatever the order in which things are told, a reading that counts (`read_since`) has been judged by
all that is known now. So one learned before the word it follows is judged when that word comes, and
what may have changed the register since makes a new one necessary.

How old a reading is, and which session it came in, isn't known here: whoever sends a request checks
that too.
"""

from dataclasses import dataclass, replace
from enum import Enum

type Value = bool | int | float | str


class Unlisted(Exception):
    """That can't happen to such a record. The one who asked is wrong, and nothing is changed."""


class Owner(Enum):
    AS_FOUND = "as found"
    PERSON = "a person's"
    OTHER = "someone else's"
    THERMAESTRO = "Thermaestro's"
    UNCLEAR = "unclear"


class By(Enum):
    """Who a request is from."""

    SETTING = "a setting"
    PERSON = "a person"
    RESTORE = "a restoration"


class Word(Enum):
    """The final word on a request."""

    ACCEPTED = "accepted"
    REFUSED = "refused"
    NOT_SENT = "not sent"


class Entry(Enum):
    """The gateway's entry for the register."""

    NONE = "none"
    UNSURE = "may be armed"
    """Stored so before it is armed, and from each new session until the gateway has said that it
    has all it was given. It may have been triggered since."""
    THERE = "armed"
    REPORTED = "reported"
    """It has been triggered, and its report isn't acknowledged."""


class Outcome(Enum):
    """What the gateway says of an entry it triggered."""

    RESTORED = "restored"
    SKIPPED = "skipped"
    UNCLEAR = "no answer"


class Closed(Enum):
    """How the last obligation ended."""

    UNCHANGED = "nothing was changed"
    VERIFIED = "read as restored"
    BY_GATEWAY = "restored by the gateway"
    """By its word, until a reading shows it."""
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
    value: Value | None
    """None: the plugin puts back what it had found."""
    handed_over: bool = False


@dataclass(frozen=True, slots=True)
class Obligation:
    setting: str
    ours: frozenset[Value]
    """What Thermaestro may have set it to: more than one while it isn't known which came."""
    restore: Value | None
    was: Owner
    """Whose the value to restore is."""
    due: frozenset[str] = frozenset()
    """Why it is to be restored now."""
    accepted: bool = False
    """The device has accepted a restoration."""
    doubt: bool = False
    """It may have held another value since it was changed: Thermaestro's found there now may be
    someone else's."""
    vouched: bool = False
    """A person says that what is there is Thermaestro's."""


@dataclass(frozen=True, slots=True)
class Record:
    owner: Owner = Owner.AS_FOUND
    delivery: Delivery | None = None
    owed: Obligation | None = None
    entry: Entry = Entry.NONE
    armed_for: frozenset[Value] = frozenset()
    """The values that it takes for Thermaestro's, each an entry of its own at the gateway. They may
    outlast the obligation."""
    value: Value | None = None
    """The latest reading, and when it was taken."""
    read_at: float | None = None
    settled_at: float = float("-inf")
    """From when nothing sent before could arrive: only a reading taken since says what came of
    it."""
    persons: Value | None = None
    """What a person's last request writes, until a reading shows whether it is there."""
    ask: bool = False
    """It is left to a person."""
    said: bool = False
    """A person says that all is well. It counts once the gateway can't restore it any more."""
    witnessed: bool = False
    """Changed in this run, with nothing missed since."""
    closed: Closed | None = None
    restored: Value | None = None
    """What the last obligation had to restore."""

    @property
    def read_since(self) -> bool:
        """Its latest reading tells what became of all that was sent."""
        return self.delivery is None and self.read_at is not None and self.read_at > self.settled_at

    @property
    def waits_for(self) -> Waits | None:
        """What a restoration waits for. None: it can be sent."""
        if self.delivery is not None:
            return Waits.DELIVERY
        if self.entry is Entry.REPORTED:
            return Waits.REPORT
        if self.ask or self.said:
            return Waits.PERSON
        if not self.read_since:
            return Waits.READING
        if self.entry is Entry.UNSURE:
            return Waits.ENTRY
        return None

    @property
    def phase(self) -> Phase | None:
        """Of its obligation. None: there is none."""
        if self.owed is None:
            return None
        if self.delivery is not None and self.delivery.by is By.RESTORE:
            return Phase.SENDING
        if not self.owed.due:
            return Phase.STANDING
        return Phase.DUE if self.waits_for is None else Phase.WAITING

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
            case Closed.BY_GATEWAY:
                return Known.ASSUMED
        return None


# --- What can be learned ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Reserved:
    """A request is stored, before it is handed over."""

    id: str
    by: By
    value: Value | None
    setting: str = ""
    """With a setting's: which."""


@dataclass(frozen=True, slots=True)
class HandedOver:
    id: str


@dataclass(frozen=True, slots=True)
class Answered:
    id: str
    word: Word
    at: float


@dataclass(frozen=True, slots=True)
class RuledOut:
    """The route's word: it can't arrive any more. Whether it did isn't known."""

    id: str
    at: float


@dataclass(frozen=True, slots=True)
class Started:
    """Thermaestro has started, and this is what was stored. What happened meanwhile, only a reading
    taken since tells."""

    at: float


@dataclass(frozen=True, slots=True)
class Reconnected:
    """The route has a new session."""


@dataclass(frozen=True, slots=True)
class Arming:
    """An entry is about to be armed, to restore the register from this value. Those for others
    stay."""

    value: Value


@dataclass(frozen=True, slots=True)
class Armed:
    """The gateway says so of the entry, and has stored it."""

    value: Value


@dataclass(frozen=True, slots=True)
class AllArmed:
    """The gateway has as many entries as are stored here, counted in a session that is its only
    one. Fewer isn't told of any one of them, so it is no event."""

    at: float


@dataclass(frozen=True, slots=True)
class Disarming:
    """It is about to be disarmed. Until the gateway has said so, it may be there or not."""

    value: Value | None = None
    """None: for every value."""


@dataclass(frozen=True, slots=True)
class Disarmed:
    """The gateway says so, and has stored it."""

    value: Value | None = None


@dataclass(frozen=True, slots=True)
class Reported:
    """The gateway triggered the entry, once no session was left: all sent before had come by then,
    or never will."""

    outcome: Outcome
    at: float | None
    """None: it doesn't know any more. It was before it was told."""
    told: float


@dataclass(frozen=True, slots=True)
class Acknowledged:
    """The gateway has dropped the report, and stored that."""


@dataclass(frozen=True, slots=True)
class Read:
    value: Value
    at: float
    """When it was taken, not when it came."""


@dataclass(frozen=True, slots=True)
class Written:
    """Someone else's write, as the route tells of it."""

    value: Value | None
    at: float | None
    """None: some time before it was told."""
    told: float


@dataclass(frozen=True, slots=True)
class Confirmed:
    """A person says that all is well as it is."""


@dataclass(frozen=True, slots=True)
class Vouched:
    """A person says that what is there is Thermaestro's, and is to be restored."""


@dataclass(frozen=True, slots=True)
class Due:
    reason: str


@dataclass(frozen=True, slots=True)
class NotDue:
    reason: str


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


def learn(now: Record, event: Event) -> Record:
    """The record once this is known. Raises Unlisted, with the record as it was."""
    match event:
        case Reserved():
            return _reserved(now, event)
        case HandedOver(id):
            sent = _delivery(now, id)
            if sent is None or sent.handed_over:
                raise Unlisted(f"{id} isn't waiting to be handed over")
            return replace(now, delivery=replace(sent, handed_over=True))
        case Answered(id, word, at):
            return _caught_up(now, _answered(now, id, word, at))
        case RuledOut(id, at):
            sent = _delivery(now, id)
            return now if sent is None else _caught_up(now, _over(now, sent, at))
        case Started(at):
            # Stored and perhaps handed over: nobody knows, so it may still arrive.
            sent = now.delivery and replace(now.delivery, handed_over=True)
            settled = max(now.settled_at, at)
            return replace(_unsure(now), delivery=sent, witnessed=False, settled_at=settled)
        case Reconnected():
            return _unsure(now)
        case Arming() | Armed() | AllArmed() | Disarming() | Disarmed() | Acknowledged():
            return _entry(now, event)
        case Reported():
            return _reported(now, event)
        case Read(value, at):
            return _read(now, value, at)
        case Written():
            return _written(now, event)
        case Confirmed():
            if now.delivery is not None:  # it may still change what they saw: asked again then
                return replace(now, ask=True)
            if now.owed is None and not now.ask and now.owner is not Owner.UNCLEAR:
                raise Unlisted("there is nothing to confirm")
            said = replace(now, said=True)
            return _confirmed(said) if now.entry is Entry.NONE else said
        case Vouched():
            if now.owed is None or now.delivery is not None or not now.ask:
                raise Unlisted("it isn't a person's to say")
            owed = replace(now.owed, vouched=True, doubt=False)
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


def _unsure(now: Record) -> Record:
    entry = Entry.NONE if now.entry is Entry.NONE else Entry.UNSURE
    return replace(now, entry=entry, said=False)


def _closed(now: Record, how: Closed) -> Record:
    restored = now.owed.restore if now.owed is not None else None
    return replace(now, owed=None, ask=False, said=False, closed=how, restored=restored)


def _confirmed(now: Record) -> Record:
    """On their word: what is there is theirs. It is never taken for a reading."""
    return replace(_closed(now, Closed.CONFIRMED), owner=Owner.PERSON, persons=None)


# --- A request ----------------------------------------------------------------------------


def _reserved(now: Record, event: Reserved) -> Record:
    if now.delivery is not None:
        raise Unlisted("an earlier request may still arrive")
    if now.entry in (Entry.REPORTED, Entry.UNSURE):
        raise Unlisted("the gateway may be restoring it")
    armed = now.entry is Entry.THERE
    delivery, owed = Delivery(event.id, event.by, event.value), now.owed
    if event.by is By.RESTORE:
        if owed is None or now.waits_for is not None:
            raise Unlisted("it can't be restored now")
        return replace(now, delivery=delivery)
    if event.by is By.PERSON:
        # The gateway would take the entry's own value for Thermaestro's.
        if armed and event.value in now.armed_for:
            raise Unlisted("the entry is to be disarmed first")
        return replace(now, delivery=delivery)
    if now.waits_for is not None or now.owner is Owner.UNCLEAR:
        raise Unlisted("what is there, and whose, is to be known first")
    if event.value is None or event.value == now.value:
        raise Unlisted("it changes nothing")
    if armed and event.value not in now.armed_for:
        raise Unlisted("no entry is armed for that value")
    if owed is None:
        owed = Obligation(event.setting, frozenset({event.value}), now.value, now.owner)
    elif owed.setting != event.setting:
        raise Unlisted("another setting's value is to be restored first")
    else:
        owed = replace(owed, ours=owed.ours | {event.value}, accepted=False)
    changing = replace(now, delivery=delivery, owed=owed, witnessed=True)
    return replace(changing, closed=None, restored=None)


def _answered(now: Record, id: str, word: Word, at: float) -> Record:
    sent = _delivery(now, id)
    if sent is None:
        return now
    if not sent.handed_over and word is not Word.NOT_SENT:
        raise Unlisted(f"{id} hasn't been handed over")
    over = replace(now, delivery=None, settled_at=max(now.settled_at, at))
    owed = now.owed
    if word is not Word.ACCEPTED:
        if sent.by is not By.SETTING or owed is None or sent.value is None:
            return over
        # Another value was read right before, so this one isn't there from an earlier request.
        before = owed.ours - {sent.value}
        if not before:
            return _closed(over, Closed.UNCHANGED)
        return replace(over, owed=replace(owed, ours=before))
    if sent.by is By.PERSON:
        unread = now.closed is Closed.BY_GATEWAY
        theirs = replace(over, ask=False, closed=Closed.THEIRS if unread else now.closed)
        if owed is not None:
            theirs = _closed(over, Closed.THEIRS)
        return replace(theirs, owner=Owner.PERSON, persons=sent.value, said=False)
    if owed is None:
        raise Unlisted("nothing was to be restored")
    if sent.by is By.RESTORE:
        # From here on, Thermaestro's value there again is someone else's, or wasn't replaced.
        return replace(over, owed=replace(owed, accepted=True, doubt=True, vouched=False))
    ours = frozenset(v for v in owed.ours if v == sent.value)
    # Any doubt is of a write told of meanwhile: which of the two came last isn't known.
    owner = Owner.UNCLEAR if owed.doubt else Owner.THERMAESTRO
    return replace(over, owed=replace(owed, ours=ours), owner=owner)


def _over(now: Record, sent: Delivery, at: float) -> Record:
    """What came of it, only a reading taken from now on says."""
    settled = max(now.settled_at, at)
    over = replace(now, delivery=None, settled_at=settled, owner=Owner.UNCLEAR)
    if sent.by is By.PERSON:
        # It came or not, over a change that is there or not.
        return replace(over, persons=sent.value, ask=now.ask or now.owed is not None)
    return over


# --- The gateway's entry ------------------------------------------------------------------


type _OfEntry = Arming | Armed | AllArmed | Disarming | Disarmed | Acknowledged


def _entry(now: Record, event: _OfEntry) -> Record:
    reported = now.entry is Entry.REPORTED
    match event:
        case Arming():
            if reported:
                raise Unlisted("its report is to be acknowledged first")
            armed_for = now.armed_for | {event.value}
            return replace(now, entry=Entry.UNSURE, armed_for=armed_for)
        case AllArmed(at):
            if now.entry is not Entry.UNSURE:
                return now
            # Until that session was the only one, what an earlier one had sent could still come.
            return _there(replace(now, settled_at=max(now.settled_at, at)))
        case Armed():
            # That it is there now doesn't say that it was: so not for what is to be restored.
            missed = now.owed is not None and not (now.witnessed or now.owed.vouched)
            if now.entry is Entry.UNSURE and missed:
                raise Unlisted("it isn't to be armed again until it is known to have been there")
            if reported or now.entry is Entry.NONE:
                raise Unlisted("it wasn't asked for")
            return _there(replace(now, armed_for=now.armed_for | {event.value}))
        case Acknowledged():
            if not reported:
                raise Unlisted("there was no report")
            gone = replace(now, entry=Entry.NONE, armed_for=frozenset())
            return _confirmed(gone) if now.said else gone
        case Disarming(value) | Disarmed(value):
            # Not one for a value that may be there, unless a person has said that it may stay.
            needed = now.owed is not None and (value is None or value in now.owed.ours)
            if reported:
                raise Unlisted("its report is to be acknowledged first")
            if now.delivery is not None:
                raise Unlisted("a request may still arrive")
            if needed and not now.said:
                raise Unlisted("the gateway is to restore it yet")
            if isinstance(event, Disarming):
                return now if now.entry is Entry.NONE else replace(now, entry=Entry.UNSURE)
            left = frozenset[Value]() if value is None else now.armed_for - {value}
            if left:  # the gateway has answered: it isn't restoring any
                return replace(now, armed_for=left, entry=_known_again(now))
            gone = replace(now, entry=Entry.NONE, armed_for=left)
            return _confirmed(gone) if now.said else gone


def _there(now: Record) -> Record:
    """All that were given to the gateway are there: enough only if they cover what may be."""
    covered = now.owed is None or now.owed.ours <= now.armed_for
    return replace(now, entry=Entry.THERE if covered else Entry.UNSURE)


def _known_again(now: Record) -> Entry:
    """In this run nothing was missed. After a start, that all are there is to be told first."""
    return Entry.THERE if now.witnessed or now.owed is None else now.entry


def _reported(now: Record, event: Reported) -> Record:
    outcome, at = event.outcome, event.at
    done = replace(now, entry=Entry.REPORTED, said=False)
    if now.entry is Entry.NONE:  # of what is over
        return done
    # With no time, whether the latest reading was taken before isn't known either.
    settled = max(now.settled_at, event.told if at is None else at)
    done = replace(done, delivery=None, settled_at=settled)
    if now.owed is None:
        return done
    if outcome is Outcome.UNCLEAR:
        owed = replace(now.owed, vouched=False)
        return replace(done, owed=owed, owner=Owner.UNCLEAR, ask=True)
    restored = outcome is Outcome.RESTORED
    done = _closed(done, Closed.BY_GATEWAY if restored else Closed.THEIRS)
    done = replace(done, owner=now.owed.was if restored else Owner.OTHER)
    if at is None or now.read_at is None or now.read_at <= at:
        return done
    # A reading taken after it came first, and it says what is there.
    if now.value != now.owed.restore:
        return replace(done, owner=Owner.OTHER)
    return replace(done, closed=Closed.VERIFIED) if restored else done


# --- What is there ------------------------------------------------------------------------


def _read(now: Record, value: Value, at: float) -> Record:
    if now.read_at is not None and at <= now.read_at:
        return now  # an older one says nothing of now
    seen = replace(now, value=value, read_at=at)
    return _judged(now, seen, value) if seen.read_since else seen


def _caught_up(now: Record, then: Record) -> Record:
    """A reading taken after that word may have come before it, and wasn't judged then."""
    if now.read_since or not then.read_since or then.value is None:
        return then
    return _judged(then, then, then.value)


def _judged(now: Record, seen: Record, value: Value) -> Record:
    owed = now.owed
    if owed is None:
        return _read_free(now, seen, value)
    if value not in owed.ours:
        if value == owed.restore:
            return replace(_closed(seen, Closed.VERIFIED), owner=owed.was, persons=None)
        owner = Owner.PERSON if value == now.persons else Owner.OTHER
        return replace(_closed(seen, Closed.THEIRS), owner=owner, persons=None)
    if owed.vouched:
        return seen
    missed = now.entry is Entry.UNSURE or (now.entry is Entry.NONE and not now.witnessed)
    if now.ask or owed.doubt or missed:
        return replace(seen, ask=True, owner=Owner.UNCLEAR)
    owed = replace(owed, ours=frozenset({value}))
    return replace(seen, owed=owed, owner=Owner.THERMAESTRO)


def _read_free(now: Record, seen: Record, value: Value) -> Record:
    """With nothing of Thermaestro's there."""
    if now.closed is Closed.BY_GATEWAY:
        if value == now.restored:
            return replace(seen, closed=Closed.VERIFIED)
        return replace(seen, closed=Closed.THEIRS, owner=Owner.OTHER)
    if now.persons is not None:
        if value == now.persons:
            return replace(seen, owner=Owner.PERSON, persons=None)
        return replace(seen, owner=Owner.OTHER, persons=None)
    changed = now.value is not None and value != now.value and now.read_since
    unclear = now.owner is Owner.UNCLEAR  # and not Thermaestro's, as nothing is owed
    return replace(seen, owner=Owner.OTHER) if changed or unclear else seen


def _written(now: Record, event: Written) -> Record:
    at = event.at
    if now.delivery is None and at is not None and at >= now.settled_at:
        theirs = _closed(now, Closed.THEIRS) if now.owed is not None else now
        return replace(theirs, owner=Owner.OTHER, settled_at=at)
    # Before or after Thermaestro's own, that isn't known. A reading tells, unless both would have
    # left the same.
    same = now.owed is not None and (event.value is None or event.value in now.owed.ours)
    if now.read_since and at is not None and not same:
        return now  # something else has been read since
    owed = now.owed and replace(now.owed, doubt=now.owed.doubt or same, vouched=False)
    unclear = replace(now, owed=owed, owner=Owner.UNCLEAR)
    if at is None:
        return replace(unclear, settled_at=max(now.settled_at, event.told))
    if now.read_since and now.value is not None:
        return _judged(unclear, unclear, now.value)
    return unclear
