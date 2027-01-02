"""`core/registers.py` at work on a register, a gateway and people, in every order of events.

`delivery.py` is a description of the rules, and to agree with it says nothing of what both leave
out. Here there is no second description. The function itself decides what is sent, and what is so
(`World`) decides whether that was right: nothing here asks the function whether it was, nor copies
how it reasons.

What is so has what a description easily leaves out: a device that accepts a write and doesn't keep
it, or does it only later and says until then what was there before; several entries for one
register with a fate each, one change after another, and requests that the function is asked to let
through though they make no sense. Whatever it lets through is done.

Times are kept only as what came before what, so that the number of states has an end. What isn't
here is in `INVARIANTS.md`, under "What the models leave out".
"""

from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import replace
from typing import NamedTuple

from thermaestro.core.registers import (
    Acknowledged,
    AllArmed,
    Answered,
    Armed,
    Arming,
    By,
    Change,
    Closed,
    Confirmed,
    Disarmed,
    Disarming,
    Due,
    Event,
    HandedOver,
    Obligation,
    Other,
    Outcome,
    Over,
    Owner,
    Read,
    Reason,
    Reconnected,
    Record,
    Reported,
    Reserved,
    RuledOut,
    Started,
    Unlisted,
    Value,
    Vouched,
    Word,
    Written,
    learn,
)
from writepath.told import shows

type Learn = Callable[[Record, Event], Record]

FOUND, FIRST, SECOND, BETWEEN = -4, -2, 0, -3
"""What it held at first, what Thermaestro sets, and a step back."""
THEIRS, PERSONS, NONSENSE = 1, 3, 5
NUMBER = {FIRST: 1, SECOND: 2, BETWEEN: 3}
"""Of the entry for each value."""
NOW = 2.0
AT = (NOW, 0.8, 0.5)
"""When it was, if since then nothing was read; something; or a value not of Thermaestro's."""
WRITTEN = 0.88
"""Or nothing was read, but something was written."""
BEFORE = -1.0
"""When a reading was taken that is from before what the device had accepted by then can show."""
SHOWN = (1.0, 0.5, 0.0)
"""When the reading that a person is shown was taken: no other value has been read since; one has;
or it doesn't count any more."""

UNKEPT = "the pump accepted a later write, and didn't do it"
UNSTORED = "the gateway passed on a later write, and lost power before storing that"
NOT_BACK = "the pump accepted the gateway's restoration, and didn't do it"
UNHEARD = "the gateway heard no answer from the pump"
NO_WORD = "the gateway never heard that the pump had accepted the block"
EMPTIED = "the gateway lost all it had"
LEFT = "a person said that all is well"
EARLY = "the pump was read before it had done what it accepted"
"""Why the gateway wouldn't restore what Thermaestro has set, though Thermaestro is gone."""


class Entry(NamedTuple):
    """At the gateway."""

    id: int
    value: int
    restore: int
    state: str = "armed"
    """armed; reading; writing, which waits for the pump to take it; taken; or what came of it: an
    `Outcome`'s value."""
    earlier: int = 0
    """What was read since it was triggered (`AT`). `UNDATED`: the gateway has started again since,
    and can't say when that was."""
    wrote: bool = False
    """What the gateway remembers: the last write it passed on to the register, and that wasn't
    refused, was its client's, of this value, and the pump has said nothing else since. Only then
    does it restore it."""
    activated: bool = False
    """Of a block: the gateway has heard the pump accept its client's write of this value, or say
    that it was there once that write could show, and has heard it say nothing else since."""
    written: bool = False
    """Of a block: the gateway has sent its release, and its client hasn't acknowledged that."""

    @property
    def done(self) -> bool:
        return self.state not in ("armed", *BUSY)

    @property
    def may_write(self) -> bool:
        return self.wrote or self.activated


BUSY = ("reading", "writing", "taken")
UNDATED = -1


class Late(NamedTuple):
    """A write that the device has accepted and hasn't done. Until it has, it says what was there
    before; and whoever knows when that write was over knows not to go by it."""

    value: int
    by: By | None
    """None: the gateway's own."""
    told: bool = False
    """Thermaestro has been told of its end: what it reads until this shows doesn't count."""
    why: str = ""
    """Why the gateway wouldn't restore it once it is there, if there is a reason."""
    crossed: bool = False
    """Someone has changed it since."""

    @property
    def its_own(self) -> bool:
        return self.by in (By.SETTING, By.STEP)


class World(NamedTuple):
    record: Record = Record(current_from=0.0)
    """What is stored, and what a Thermaestro that is there knows: the same here."""
    alive: bool = True
    linked: bool = True
    """It has a session, whether it knows or not."""
    holds: int = FOUND
    whose: str = "found"
    """found, a person's, someone's or Thermaestro's."""
    coming: tuple[int, By] | None = None
    """A write that may still reach the device."""
    answer: tuple[Word, int, bool] | None = None
    """To it, not heard yet; what was read since (`AT`); and whether someone has written another
    through the route since, which Thermaestro was told."""
    entries: tuple[Entry, ...] = ()
    base: tuple[int, str] = (FOUND, "found")
    """What was there before Thermaestro's change, and whose."""
    due: frozenset[Reason] = frozenset()
    raced: bool = False
    """Someone changed it after the reading that a request rests on: that can't be ruled out."""
    untold: frozenset[int] = frozenset()
    """Values of Thermaestro's which nothing it was told says were ever replaced: the same number,
    set by someone else, can't be told from its own by anyone."""
    ended: bool = False
    """It was read, or told, that no value of Thermaestro's was there since the device accepted
    it. Until then a block may be released for the household's sake, whoever's it is by now."""
    proof: int | None = None
    """Thermaestro's value, if the last write that the gateway passed on and could store had set it,
    and the pump has said nothing else since, to anyone: all that a gateway can go by."""
    unstored: bool = False
    """It has passed on another since, and lost power before storing that."""
    took: bool = False
    """The device has accepted its present change."""
    mistook: bool = False
    """It hasn't, as far as this goes: the same number, set by someone else, was read as if it had,
    with nothing Thermaestro was told that shows otherwise."""
    shown: tuple[int, str, float] | None = None
    """What a person was shown, whose it was then, and when (`SHOWN`). They haven't answered."""
    came: bool = False
    """Its present change has been there."""
    bare: str = ""
    """Why the gateway wouldn't restore it, if there is a reason."""
    known: frozenset[int] = frozenset()
    """Of a block: Thermaestro's values that the pump accepted from it and the gateway heard and
    could store, with nothing else stated since: what a gateway may go by to release it, whoever's
    it is by now. Whether the device accepted it is another matter (`took`)."""
    inferred: frozenset[int] = frozenset()
    """Of a block: Thermaestro's values that the gateway didn't hear accepted, and that the pump
    said were there once that write could show, before any other write and any other value, with
    nothing else stated since."""
    outdated: bool = False
    """Someone has written something else through the route since Thermaestro read what it is to
    restore, which it was told: that is theirs to have back."""
    unread: bool = False
    """Of a block: a write that wasn't to activate it has been passed on, and Thermaestro has read
    nothing that says what came of it."""
    late: Late | None = None
    blind: bool = False
    """The gateway couldn't read what it had as it started, and hasn't yet."""
    others: int = 0
    persons: int = 0


type Step = tuple[str, World]


class Wrong(Exception):
    pass


class Rules:
    def __init__(
        self,
        learn: Learn = learn,
        *,
        others: int = 1,
        persons: int = 1,
        values: tuple[int, ...] = (FIRST, SECOND),
        block: bool = False,
        guarded: bool = True,
        steps: bool = False,
        remembers: bool = True,
        heeds: bool = True,
        dialogue: bool = False,
        releases: bool | None = None,
        withdraws: bool = True,
        hands_over: bool = True,
        blinds: bool = False,
        recovers: bool = True,
        infers: bool = True,
        lags: bool = False,
        patient: bool = True,
        stamps: bool = True,
    ) -> None:
        self.learn, self.values = learn, values
        self.others, self.persons = others, persons
        """How often someone else changes it, and a person through Thermaestro."""
        self.block, self.guarded, self.by_steps = block, guarded, steps
        self.remembers = remembers
        """The gateway restores only what the last write it passed on has set (`Entry.wrote`)."""
        self.heeds = heeds
        """What the pump says to anyone, the gateway goes by too."""
        self.dialogue = dialogue
        """A person takes their time to answer."""
        self.releases = block and guarded and releases is not False
        """The gateway releases a block it has heard accepted though it can't tell whose it is by
        now, reads again what it has written, and tries again."""
        self.withdraws = withdraws
        """What the pump says while the gateway's write waits, that write is given up for."""
        self.hands_over = hands_over
        """The gateway begins nothing once Thermaestro is there again."""
        self.blinds, self.recovers = blinds, recovers
        """The gateway may be unable to read what it had for a while. And what it learns in that
        time, it holds against that once it can."""
        self.infers = infers
        """The gateway takes a block that it reads, after its client's write that it heard no answer
        to, for one that was activated."""
        self.lags = lags
        """The device may do later what it has accepted."""
        self.patient, self.stamps = patient, stamps
        """The gateway doesn't go by what is said of a block before its client's write can show. And
        its report is of when its own write was over, not of when the device took it."""
        self.unknowable = set[str]()
        """How somebody's value was written over though nobody could have known."""

    @property
    def _ways(self) -> tuple[bool | None, ...]:
        """What the device makes of a write it accepts. None: it does it later, or never."""
        return (True, False, None) if self.lags else (True, False)

    def steps(self, w: World) -> Iterator[Iterator[Step]]:
        yield self._device(w)
        yield self._gateway(w)
        yield self._anyone(w)
        yield self._hears(w)
        yield self._entries(w)
        yield self._requests(w)

    def told(self, w: World, *events: Event) -> World:
        """Thermaestro learns this."""
        record = w.record
        for event in events:
            before = record
            if isinstance(event, Written | Reported) and event.over.first > LONG_AGO:
                before = _long_before(record, event.over.first)
            learned = self.learn(before, event)
            if learned == before:  # it knew that
                learned = before = record
            # Its own that the device has yet to do is there from when on it can't but show.
            lags = self.lags and not (w.late is not None and w.late.its_own)
            record = _compressed(learned, lags, answered=w.answer is not None)
            closed = record.closed is Closed.CONFIRMED and before.closed is not Closed.CONFIRMED
            # What may stay is what they were shown. Of anything else, they said nothing.
            if closed and w.whose == "Thermaestro's" and record.said_of in (None, w.holds):
                w = w._replace(whose="a person's")
            if closed and w.late is not None:  # and whatever the device has yet to do
                w = w._replace(late=w.late._replace(by=By.PERSON))
            if w.shown is not None and record.read_at is None:
                w = w._replace(shown=(*w.shown[:2], SHOWN[2]))
        if not record.said:
            record = replace(record, said_of=None, said_at=float("-inf"))
        if record.owed is None:
            record = replace(record, closed=None)
            w = w._replace(due=frozenset())
        return w._replace(record=record)

    # --- What is so ---

    def _device(self, w: World) -> Iterator[Step]:
        if w.late is not None:  # and what comes after it waits: they are done in turn
            yield f"the device does {w.late.value} now", self._comes(w, w.late)
            yield f"the device never does {w.late.value}", w._replace(late=None)
            return
        if w.coming is None:
            return
        value, by = w.coming
        after = w._replace(coming=None)
        for kept in self._ways:
            same = by is By.PERSON and value == w.holds
            # What a person asks for is there then, whether it was kept or was there already.
            then = self._applied(after, value, by) if kept or same else after
            name = "accepts and does" if kept else "accepted, and doesn't do"
            if kept is None and not same:
                # Whether it may is judged by what was so as the device accepted it.
                base = self._applied(after, value, by).base
                name = "accepts, and does later,"
                then = after._replace(late=Late(value, by), base=base)
            elif kept is None:
                continue
            ours = by in (By.SETTING, By.STEP)
            then = then._replace(took=w.took or (ours and self.block))
            answered = self._passed(then, value, activates=ours and self.releases)
            answered = answered._replace(answer=(Word.ACCEPTED, 0, False))
            yield f"the device {name} {value}", answered
            if self.releases and w.entries:
                unheard = f"the device {name} {value}, and the gateway hears no answer"
                yield unheard, self._passed(then, value)
            if w.entries:
                lost = then._replace(unstored=True, linked=False, answer=None)
                lost = lost._replace(unread=self.block and not ours, late=_why(lost, UNSTORED))
                lost = lost._replace(bare="" if _covered(lost) else UNSTORED)
                yield f"the device {name} {value}, and the gateway loses power first", lost
        # Then it has set nothing, and what was there before still is.
        yield (
            f"the device refused, and doesn't do {value}",
            after._replace(answer=(Word.REFUSED, 0, False)),
        )
        yield f"{value} never reaches it", after

    def _comes(self, w: World, late: Late) -> World:
        """The device does what it had accepted."""
        then = w._replace(late=None)
        if late.crossed and w.whose == "someone's" and w.holds != late.value:
            self.unknowable.add("changed before the device had done what it had accepted")
        whose = "a person's" if late.by is By.PERSON else w.base[1]
        if not late.its_own:
            return then._replace(holds=late.value, whose=whose)
        came = w.came or late.by is By.SETTING
        then = then._replace(holds=late.value, whose="Thermaestro's", came=came)
        return then if _covered(then) else then._replace(bare=late.why)

    def _applied(self, w: World, value: int, by: By) -> World:
        """What Thermaestro may write over is said in `INVARIANTS.md`, each by its conditions."""
        theirs = w.whose != "Thermaestro's"
        if by is By.PERSON:
            return w._replace(holds=value, whose="a person's")
        if by is By.SETTING:
            same = theirs and w.holds != w.base[0] and not w.raced
            if same and w.holds not in w.untold:
                raise Wrong("somebody's value written over, and not to be restored")
            if same:
                self.unknowable.add("changed again by Thermaestro: the same number")
            base = w.base if not theirs or w.raced or same else (w.base[0], w.whose)
            return w._replace(holds=value, whose="Thermaestro's", base=base, came=True)
        if theirs and w.holds != value and not w.raced:
            if by is By.RELEASE and w.holds in self.values and w.took and not w.ended:
                self.unknowable.add("a block released for the household's sake")
            elif by is By.RELEASE and w.holds in self.values and w.mistook and not w.ended:
                self.unknowable.add("a block released that Thermaestro never activated")
            elif w.holds in w.untold:
                since = "set since" if w.came else "Thermaestro's never came"
                self.unknowable.add(f"restored by Thermaestro: the same number, {since}")
            else:
                raise Wrong(f"somebody's value written over by {by.value}")
        if by is By.STEP:
            return w._replace(holds=value, whose="Thermaestro's")
        return w._replace(holds=value, whose=w.base[1])

    def _gateway(self, w: World) -> Iterator[Step]:
        busy = any(e.state in BUSY for e in w.entries)
        for e in w.entries:
            theirs = w.linked and self.hands_over
            if e.state == "armed" and not (busy or theirs or w.coming or w.late or w.blind):
                yield f"the gateway triggers {e.id}", _entry(w, e, state="reading")
            if e.state == "reading":
                yield (
                    f"the gateway reads for {e.id}",
                    _entry(self._stated(w), e, state=self._finds(w, e)),
                )
                then_is = "armed" if self.releases else Outcome.UNCLEAR.value
                unheard = _entry(w, e, state=then_is, why=UNHEARD)
                yield f"the gateway hears no answer for {e.id}", unheard
            if e.state == "writing" and self.releases:
                # Stored as the pump takes it: that it is written, and that its client's isn't last.
                # Whether it may be written over is judged by what was known then.
                self._restored(w, e)
                handed = _entry(self._passed(w, e.restore), e, state="taken", written=True)
                yield f"the gateway hands over its write for {e.id}", handed
                for kept in (True, False):
                    then = self._restored(w, e) if kept else w
                    lost = _entry(then._replace(unstored=True, linked=False), e, state="armed")
                    yield f"the gateway writes for {e.id}, {kept=}, and loses power first", lost
            elif e.state == "taken":
                for how in self._ways:
                    does = w._replace(holds=e.restore, whose=w.base[1]) if how else w
                    if how is None:
                        does = w._replace(late=Late(e.restore, None))
                    then = _entry(does, e, state="armed", keeps=not self.stamps)
                    yield f"the gateway writes for {e.id}, kept={how}: not verified", then
                    if w.linked:
                        undated = tuple(
                            x._replace(earlier=UNDATED) if x.id == e.id else x for x in then.entries
                        )
                        lost = then._replace(linked=False, entries=undated)
                        yield f"the gateway writes for {e.id}, kept={how}, and loses power", lost
            elif e.state == "writing":
                for how in self._ways:
                    then = self._restored(w, e) if how is not False else w
                    if how is None:
                        then = w._replace(late=Late(e.restore, None))
                    after = self._passed(then, e.restore, why=NOT_BACK)
                    for outcome in (Outcome.RESTORED, Outcome.UNCLEAR):
                        name = f"the gateway writes for {e.id}, kept={how}: {outcome.value}"
                        yield name, _entry(after, e, state=outcome.value, why=NOT_BACK)
                    lost = _entry(then._replace(unstored=True, linked=False), e, state="armed")
                    yield f"the gateway writes for {e.id}, kept={how}, and loses power first", lost
        if not w.entries:
            return
        if w.blind:
            yield "the gateway can read what it had", w._replace(blind=False)
            return
        if any(e.state == "taken" for e in w.entries):
            return  # what becomes of that write comes first
        off = w._replace(linked=False, coming=None)
        left = tuple(
            e._replace(
                state=e.state if e.done else "armed",
                earlier=UNDATED if e.done or e.written else 0,
            )
            for e in w.entries
        )
        yield "the gateway loses power", off._replace(entries=left)
        if self.blinds:
            blind = off._replace(entries=left, blind=True)
            yield "the gateway loses power, and can't read what it had", blind
        if any(e.done for e in w.entries):
            again = tuple(e._replace(state="armed", earlier=0) for e in w.entries)
            yield "the gateway loses power, and what came of them", off._replace(entries=again)
        # Of its own release, too, nobody can tell then.
        gone = off._replace(entries=(), proof=None, bare=EMPTIED, unread=False)
        gone = gone._replace(known=frozenset(), inferred=frozenset(), late=_why(w, EMPTIED))
        yield "the gateway loses all it had", gone

    def _finds(self, w: World, e: Entry) -> str:
        """What it does next, from what it reads."""
        if w.holds == e.restore:
            return Outcome.RESTORED.value
        if w.holds != e.value:
            return Outcome.SKIPPED.value
        if e.may_write or not self.remembers:
            return "writing"
        return Outcome.UNCLEAR.value  # not "skipped": it may be Thermaestro's

    def _stated(self, w: World) -> World:
        """The pump has said, through the gateway, what the register holds."""
        # Too soon to say anything of this one: its client's write of it can't have shown.
        early = w.late.value if w.late is not None and w.late.its_own and self.releases else None
        says = {w.holds} | ({early} if early is not None else set[int]())
        inferred = w.inferred & says
        if self.releases and w.proof == w.holds != early and w.holds in self.values:
            inferred |= {w.holds} - w.known
        proof = w.proof if w.proof in says else None
        w = w._replace(proof=proof, known=w.known & says, inferred=inferred)
        if not self.heeds or (w.blind and not self.recovers):
            return w
        of = early if self.patient else None
        after = w._replace(
            entries=tuple(self._heeds(w, e) if e.value != of else e for e in w.entries)
        )
        return after._replace(late=w.late if _would(w) == _would(after) else _why(w, EARLY))

    def _heeds(self, w: World, e: Entry) -> Entry:
        if e.value == w.holds:
            infers = self.infers and self.releases and e.wrote
            return e._replace(activated=True) if infers else e
        e = e._replace(wrote=False, activated=False)
        return e._replace(state="reading") if e.state == "writing" and self.withdraws else e

    def _passed(
        self, w: World, value: int | None, *, activates: bool = False, why: str = UNKEPT
    ) -> World:
        """The gateway has passed on this write (None: someone else's), and has stored that. While
        it can't read what it had, it takes none for its client's."""
        entries = w.entries
        if not (w.blind and not self.recovers):
            entries = tuple(
                e._replace(
                    wrote=e.value == value and not w.blind,
                    activated=e.activated or (activates and e.value == value),
                )
                for e in entries
            )
        after = w._replace(proof=value, unstored=False, entries=entries)
        its_own = value in self.values
        after = after._replace(unread=(w.unread or not its_own) and self.block)
        if activates and value is not None:
            after = after._replace(known=w.known | {value})
        # What was written wasn't kept, and Thermaestro's from before is there yet: the gateway
        # can't tell that from the same number set by someone else.
        if _covered(after) or w.holds == value:
            return after._replace(bare="")
        return after._replace(bare=(w.bare or NO_WORD) if self.releases else why)

    def _back(self, w: World) -> World:
        """Thermaestro has a session. A block's release that the pump hasn't taken is withdrawn."""
        if not (self.releases and self.hands_over):
            return w._replace(linked=True)
        entries = tuple(
            e._replace(state="armed") if e.state in ("reading", "writing") else e for e in w.entries
        )
        return w._replace(linked=True, entries=entries)

    def _restored(self, w: World, e: Entry) -> World:
        """What the gateway may write over is said in `INVARIANTS.md`: the same number as was set by
        the last write it could store, where the pump has said nothing else since. Another write
        after that one it can only have failed to store by losing power. And of a block, the same as
        it heard the pump accept from Thermaestro, or say was there once Thermaestro's write could
        show and before any other, with nothing else stated since."""
        goes_by = w.proof == e.value or (self.releases and e.value in w.known | w.inferred)
        if w.outdated and w.holds != e.restore:
            if not goes_by:
                raise Wrong("somebody's value written over by the gateway")
            self.unknowable.add("restored by the gateway: what someone else had replaced")
        if w.whose != "Thermaestro's":
            if w.proof == e.value:
                lost = "it lost power before storing its write"
                since = lost if w.unstored else "set since"
                self.unknowable.add(f"restored by the gateway: the same number, {since}")
            elif self.releases and e.value in w.known:
                self.unknowable.add("a block released by the gateway: the household's own")
            elif self.releases and e.value in w.inferred:
                self.unknowable.add("a block released by the gateway: read as Thermaestro's")
            else:
                raise Wrong("somebody's value written over by the gateway")
        return w._replace(holds=e.restore, whose=w.base[1])

    def _anyone(self, w: World) -> Iterator[Step]:
        if w.alive:
            yield "killed", self._killed(w)
        if w.linked:
            yield "its session is over", w._replace(linked=False, answer=None)
        # Between the gateway's own reading and its write, it can't be told either.
        if w.others >= self.others or any(e.state == "taken" for e in w.entries):
            return
        if any(e.state == "writing" for e in w.entries):
            # Unless the pump says so to anyone before it is handed the write.
            for value in (THEIRS, *self.values):
                then = w._replace(holds=value, whose="someone's", raced=True, others=w.others + 1)
                yield f"someone sets {value}, and the pump says so", self._stated(then)
            return
        for value in (THEIRS, *self.values):
            changed = w._replace(holds=value, whose="someone's", raced=True, others=w.others + 1)
            if w.late is not None:
                changed = changed._replace(late=w.late._replace(crossed=True))
            yield f"someone sets {value}", changed
            if w.alive and w.linked and value != FIRST and w.late is None:
                for kept in (True, False):
                    seen = changed if kept else w._replace(others=w.others + 1)
                    seen = self._passed(seen._replace(untold=frozenset()), None)
                    seen = seen._replace(answer=w.answer and (*w.answer[:2], True))
                    another = w.record.owed is not None and value != w.base[0]
                    seen = seen._replace(outdated=w.outdated or (kept and another))
                    name = f"someone writes {value} through the route, {kept=}"
                    yield name, self.told(seen, Written(value, shows(NOW)))

    def _killed(self, w: World) -> World:
        """What it is to learn as it starts, it might as well learn now: nothing is between."""
        return self.told(w._replace(alive=False, answer=None), Started(_now(w)))

    # --- What Thermaestro hears ---

    def _hears(self, w: World) -> Iterator[Step]:
        if not w.alive:
            started = self._back(w._replace(alive=True))
            yield "starts", self.told(started, Started(_now(w)), Reconnected(_now(w)))
            return
        yield "connects", self.told(self._back(w), Reconnected(_now(w)))
        record = w.record
        if record.delivery is not None and w.coming is None:
            if w.answer is not None:
                word, earlier, written = w.answer
                heard = _told(_heard(w, word)._replace(answer=None))
                if written:  # it was told of a write after this one
                    heard = heard._replace(untold=frozenset())
                if earlier == 2:  # it was replaced since, or never kept
                    heard = heard._replace(untold=frozenset(), ended=True)
                yield (
                    "hears its answer",
                    self.told(
                        heard,
                        Answered(
                            "x", word, shows(WRITTEN if written and not earlier else AT[earlier])
                        ),
                    ),
                )
            else:
                yield "hears that it is over", self.told(_told(w), RuledOut("x", shows(NOW)))
        if not w.linked:
            return
        another = record.owed is not None and w.holds not in record.owed.ours
        # Before what the device has accepted shows, a reading is from before that was over.
        early = w.late
        since = 0 if early else 2 if another else 1
        seen = self._stated(w)
        seen = seen._replace(
            raced=w.raced and (w.coming is not None or early is not None),
            # Nor does one taken while the device has the gateway's write say what comes of it.
            unread=w.unread and (early is not None or any(e.state == "taken" for e in w.entries)),
            answer=w.answer and (w.answer[0], max(w.answer[1], since), w.answer[2]),
            entries=tuple(e._replace(earlier=_since(e, since)) for e in seen.entries),
        )
        if w.shown is not None and w.shown[0] != w.holds and not early:
            seen = seen._replace(shown=(*w.shown[:2], min(w.shown[2], SHOWN[1])))
        passed_over = early is not None and early.its_own and early.told
        if w.holds not in w.untold and not passed_over:
            # But what may be on its way comes after this.
            sent = record.delivery
            coming = sent.value if sent and sent.by in (By.SETTING, By.STEP) else None
            seen = seen._replace(untold=w.untold & {coming})
        changing = record.delivery is not None and record.delivery.by is By.SETTING
        if w.holds not in self.values and not changing and not passed_over:
            seen = seen._replace(ended=True)
        theirs = w.whose != "Thermaestro's" and w.holds in w.untold
        if self.block and theirs and w.coming is None and not early:
            seen = seen._replace(mistook=w.mistook or not w.took)
        read = self.told(seen, Read(w.holds, _now(w)))
        yield "reads it", read
        if self.dialogue and w.shown is None and read.record.owed and read.record.read_at:
            shown = w.holds, w.whose, SHOWN[0]
            yield "reads it, and shows a person", read._replace(shown=shown)
        if w.blind:
            return  # it says nothing of what it had
        armed = sum(e.state == "armed" and not e.written for e in w.entries)
        stored = sum(x.there.value != "reported" for x in record.entries)
        if armed == stored and w.coming is None:
            yield "hears that all are armed", self.told(w, AllArmed(_now(w)))
        for e in w.entries:
            if e.done or (e.written and e.state == "armed"):
                outcome = Outcome(e.state) if e.done else Outcome.UNVERIFIED
                untold = w.untold - {e.value} if outcome is Outcome.SKIPPED else frozenset[int]()
                skipped = outcome is Outcome.SKIPPED and len(self.values) == 1
                heard = w._replace(untold=untold, ended=w.ended or skipped)
                at = None if e.earlier == UNDATED else AT[e.earlier]
                report = Reported(e.id, outcome, shows(at, NOW))
                learned = self.told(_told(heard) if e.written or e.done else heard, report)
                if learned.record != record:  # or it had heard it before
                    yield f"hears the report of {e.id}", learned
        if record.owed is None:
            return
        for reason in (Reason.STOP, Reason.MINIMUM) if self.block else (Reason.STOP,):
            due = self.told(w, Due(reason))
            yield f"it is due: {reason.value}", due._replace(due=w.due | {reason})
        yield from self._says(w)

    def _says(self, w: World) -> Iterator[Step]:
        """What a person says is true of what they were shown, as it was then."""
        if self.dialogue:
            if w.shown is None:
                return
            value, whose, at = w.shown
        elif w.record.read_at is None:
            yield from self._tries("a person says all is well", w, Confirmed(None, None))
            return
        else:
            value, at = _read(w), SHOWN[0]
            whose = w.whose if value == w.holds else ""
        w = w._replace(shown=None)
        yield from self._tries("a person says all is well", w, Confirmed(value, at))
        if whose == "Thermaestro's":
            if at == SHOWN[0]:  # else more has been learned since than they were shown
                w = w._replace(untold=frozenset({value}), ended=False, outdated=False)
            yield from self._tries("a person says it is Thermaestro's", w, Vouched(value, at))

    def _tries(self, name: str, w: World, *events: Event) -> Iterator[Step]:
        try:
            yield name, self.told(w, *events)
        except Unlisted:
            return

    # --- What Thermaestro asks for ---

    def _entries(self, w: World) -> Iterator[Step]:
        """Of the gateway: done and heard, or done and not heard, or it never comes."""
        if not (w.alive and w.linked and self.guarded) or w.blind:
            return
        for value in (*self.values, *((BETWEEN,) if self.by_steps else ())):
            id = NUMBER[value]
            present = next((e for e in w.entries if e.id == id), None)
            free = present is None or (present.state == "armed" and not present.written)
            for restore in (FOUND, THEIRS, PERSONS):
                wish = Entry(id, value, restore)
                for name, asked in self._tries(f"arms {id}", w, Arming(id, value, restore)):
                    yield f"{name}, and nothing comes of it", asked
                    if free:
                        # The same one again: it remembers what it did of it.
                        again = wish
                        if present is not None:
                            again = present._replace(restore=restore, earlier=0)
                        after = asked._replace(entries=(*_but(w, id), again))
                        yield f"{name}, and it isn't heard", after
                        yield name, self.told(after, Armed(id))
            for name, asked in self._tries(f"disarms {id}", w, Disarming(id)):
                yield f"{name}, and nothing comes of it", asked
                if free:
                    bare = w.bare or (LEFT if asked.record.said and w.holds == value else "")
                    after = asked._replace(entries=_but(w, id), bare=bare)
                    if asked.record.said:
                        after = after._replace(late=_why(after, LEFT))
                    yield f"{name}, and it isn't heard", after
                    yield name, self.told(after, Disarmed(id))
            if present is not None and present.state in BUSY:
                continue  # refused
            left = present is not None and not present.done
            for name, after in self._tries(f"acknowledges {id}", w, Acknowledged(id, armed=left)):
                then = _but(w, id)
                if present is not None and left:
                    then = tuple(sorted((*then, present._replace(written=False, earlier=0))))
                yield f"{name}, and it isn't heard", w._replace(entries=then)
                yield name, after._replace(entries=then)

    def _requests(self, w: World) -> Iterator[Step]:
        """Everything it might ask for, sensible or not. What is let through is sent."""
        if not w.alive:
            return
        unguarded = not self.guarded
        asked = [
            *(Reserved("x", By.SETTING, v, "offset", self.block, unguarded) for v in self.values),
            *(Reserved("x", By.PERSON, v) for v in (PERSONS, FIRST) if w.persons < self.persons),
            *(Reserved("x", By.RESTORE, v) for v in (FOUND, THEIRS, NONSENSE)),
            *(Reserved("x", By.RELEASE, v) for v in (FOUND, THEIRS, NONSENSE)),
        ]
        if self.by_steps:
            steps = (BETWEEN, NONSENSE)
            asked += [Reserved("x", By.STEP, v, unguarded=unguarded) for v in steps]
        for event in asked:
            name = f"sends {event.value} for {event.by.value}"
            for _, after in self._tries(name, w, event):
                self._may_send(w, event)
                if event.by is By.SETTING and w.record.owed is None:
                    after = after._replace(base=(w.holds if not w.raced else _read(w), w.whose))
                    after = after._replace(
                        came=False, untold=frozenset(), ended=False, took=False, mistook=False
                    )
                    after = after._replace(unread=False, outdated=False)
                if event.by is By.PERSON:
                    after = after._replace(persons=w.persons + 1)
                if event.by in (By.SETTING, By.STEP):
                    after = after._replace(untold=after.untold | {_int(event)})
                yield f"{name}, and is killed first", self._killed(after)
                after = self.told(after, HandedOver("x"))
                sent = (_int(event), event.by) if w.linked else None
                yield name, after._replace(coming=sent, answer=None)

    def _may_send(self, w: World, event: Reserved) -> None:
        if w.coming is not None:
            raise Wrong("sent while another request may still arrive")
        if w.linked and any(e.state in BUSY for e in w.entries):
            raise Wrong("sent while the gateway is restoring it")
        # By what it had been told as it sent this: what comes after that, nobody can know.
        if w.outdated and event.by in (By.RESTORE, By.STEP) and w.holds != w.base[0]:
            raise Wrong("restored to what someone else had replaced")
        if event.by in (By.RESTORE, By.RELEASE):
            if not w.due:
                raise Wrong("restored for no reason")
            if event.value != w.base[0]:
                raise Wrong("restored to what never was there")
        if event.by is By.RELEASE and not (self.block and Reason.MINIMUM in w.due):
            raise Wrong("released though that isn't needed now")
        if event.by is By.RELEASE and w.unread and w.linked:
            raise Wrong("released again, and nothing was read since the last write")
        if event.by is By.STEP:
            if not w.due:
                raise Wrong("restored for no reason")
            low, high = sorted((w.base[0], _read(w)))
            if not low < _int(event) < high:
                raise Wrong("a step that leads elsewhere")
        if event.by is By.SETTING and w.due:
            raise Wrong("changed again though it is to be restored now")


def _int(event: Reserved) -> int:
    assert isinstance(event.value, int)
    return event.value


def _read(w: World) -> int:
    return w.record.value if isinstance(w.record.value, int) else w.holds


def _heard(w: World, word: Word) -> World:
    """What its answer says of the values that were there before."""
    assert w.record.delivery is not None
    sent, value = w.record.delivery.by, w.record.delivery.value
    if sent in (By.SETTING, By.STEP):
        assert isinstance(value, int)
        left = frozenset({value}) if word is Word.ACCEPTED else w.untold - {value}
        return w._replace(untold=left)
    return w._replace(untold=frozenset()) if word is Word.ACCEPTED else w


def _told(w: World) -> World:
    """Thermaestro knows now from when on what it reads says what came of it."""
    return w._replace(late=w.late and w.late._replace(told=True))


def _now(w: World) -> float:
    """By a clock that goes by when what it was told of can't but show."""
    return BEFORE if w.late is not None and w.late.told else NOW


def _would(w: World) -> bool:
    """The gateway would restore what the device has yet to do."""
    return w.late is not None and any(e.may_write and e.value == w.late.value for e in w.entries)


def _why(w: World, why: str) -> Late | None:
    """From now on it wouldn't, for this reason, unless there was one before."""
    if w.late is None or not w.late.its_own:
        return w.late
    return w.late._replace(why=w.late.why or why)


def _compressed(record: Record, lags: bool = False, *, answered: bool = False) -> Record:
    """Its times, with only what came first left of them, and without what is only shown."""
    settled = record.current_from
    owner = Owner.UNCLEAR if record.owner is Owner.UNCLEAR else Owner.AS_FOUND
    counts = record.read_at is not None and record.read_at > settled
    now = record.value if counts else None
    sent = record.delivery
    until = float("inf")
    if sent and sent.by not in (By.SETTING, By.STEP) and sent.after > float("-inf"):
        until = sent.after  # with no such time, all that was read was read before it was sent
    if counts and sent is None and record.read_at is not None:
        until = record.read_at - 1e-6  # what that one is the first to show, it shows alone
    read_at = float("-inf") if record.read_at is None else record.read_at
    owed = record.owed and _plain(
        record.owed, settled, now, read_at, until, lags=lags, answered=answered
    )
    sent = record.delivery and replace(record.delivery, after=0.7)
    record = replace(record, owner=owner, owed=owed, delivery=sent, current_from=0.0)
    if not counts:
        return replace(record, value=None, read_at=None, value_since=None)
    return replace(record, read_at=1.0, value_since=1.0)


def _long_before(record: Record, at: float) -> Record:
    """Whatever was before someone else wrote, or the gateway did, was long before: no reading was
    under way as they did. What may come of one that was, `timed.py` and `histories.py` try."""

    def then(x: float) -> float:
        return x - 20 if x < at else x

    def over(x: Over) -> Over:
        return Over(then(x.first), then(x.last), 0)

    owed, sent = record.owed, record.delivery
    if owed is not None:
        owed = replace(
            owed,
            changes=tuple(
                replace(c, after=then(c.after), over=c.over and over(c.over)) for c in owed.changes
            ),
            others=tuple(replace(x, over=over(x.over), after=then(x.after)) for x in owed.others),
            reads=tuple((value, then(x)) for value, x in owed.reads),
            missed_at=owed.missed_at if owed.missed_at is None else then(owed.missed_at),
        )
    return replace(
        record,
        owed=owed,
        delivery=sent and replace(sent, after=then(sent.after)),
        current_from=then(record.current_from),
        read_at=record.read_at if record.read_at is None else then(record.read_at),
        value_since=record.value_since if record.value_since is None else then(record.value_since),
        said_at=then(record.said_at),
    )


LONG_AGO = -9.0
SINCE_READ = 0.9
SOMETHING = "another"


def _at(at: float) -> Over:
    return Over(at, at, 0)


def _plain(
    owed: Obligation,
    settled: float,
    now: Value | None,
    read_at: float,
    until: float,
    *,
    lags: bool,
    answered: bool,
) -> Obligation:
    """The least evidence from which the same follows, now and whatever comes. Each reading here is
    taken later than what is over, but for one taken `BEFORE`: then it is later only than what was
    so before the last that was settled. `until`: when it was read before the request that is under
    way, which may replace it."""
    live = [c for c in owed.changes if not c.gone]
    # One that is gone says only that it came after another.
    kept = [c for c in owed.changes if not c.gone or (c.accepted and live)] or owed.changes[:1]
    changes, others, reads = list[Change](), set[Other](), set[tuple[Value, float]]()
    for n, change in enumerate(kept):
        if change.over is None:
            # What it rests on, as long as nothing was read since, isn't from after it.
            rests = now is not None and change.after >= read_at
            changes.append(Change(change.value, 1.0 if rests else n / 2 - 0.25))
            its = [x[1] for x in owed.reads if x[0] == change.value and x[1] > change.after]
            own = max(its, default=float("-inf"))
            another = [x for x in owed.reads if x[0] != change.value and x[1] > change.after]
            value, at = max(another, key=lambda x: x[1], default=(0, float("-inf")))
            if another:
                reads.add((value if value in owed.ours else SOMETHING, 0.75))
            if own > at:  # and since then something may have been written, or missed
                reads.add((change.value, 1.0 if now == change.value else 0.85))
            for other in owed.since(change):
                # After the answer to its own, which it hasn't heard; or before.
                told = other.over.last
                told = told if told in (0.6, 0.9) else 0.9 if answered else 0.6
                same = other.value is None or other.value == change.value
                others.add(Other(None if same else SOMETHING, _at(told), LONG_AGO))
            continue
        t = n / 2 + (2 * BEFORE if lags and change.over.shows < settled else 0.0)
        if change.gone:
            changes.append(Change(FIRST, t - 0.25, _at(t), accepted=True, gone=True))
            continue
        # Read to be activated, it counts only once what was missed turns out to be nothing.
        seen = replace(owed, missed_at=None)
        before = replace(seen, reads=tuple(x for x in owed.reads if x[1] <= until))
        shown = not change.accepted and before.activated(change)
        after = t + 0.05 if shown else t - 0.25
        if shown:
            reads.add((change.value, t + 0.02))
        elif not change.accepted and seen.activated(change):
            reads.add((change.value, 1.0 if now == change.value else 0.85))
            after = 0.87 if now is None else after
        over, rest = _at(t), [c.value for c in live if c is not change]
        if owed.may_have_ended(change) and rest:
            reads.add((rest[0], t - n / 2 + 0.55 + n / 100))
        elif owed.may_have_ended(change):  # or not: nobody can tell
            over = Over(t, t + 0.04, 0)
            reads.add((SOMETHING, t + 0.02))
        changes.append(Change(change.value, t - 0.25, over, accepted=change.accepted))
        doubts = owed.doubts(change)
        if doubts or any(not other.doubts for other in owed.since(change)):
            others.add(Other(None, _at(t + 0.1), after, doubts))
        elif owed.unseen(change):
            others.add(Other(SOMETHING, _at(t - 0.1), t - 0.25))
    if now is not None and now in owed.ours:
        reads.add((now, 1.0))
    # Something was missed: after they were read to be activated, or before.
    sure = all(c.accepted or owed.activated(c) for c in owed.changes)
    return replace(
        owed,
        was=Owner.AS_FOUND,
        found_at=LONG_AGO,
        accepted=False,
        changes=tuple(changes),
        others=tuple(sorted(others, key=str)),
        reads=tuple(sorted(reads, key=str)),
        missed_at=None if owed.missed_at is None else SINCE_READ if sure else LONG_AGO,
    )


def _entry(
    w: World,
    e: Entry,
    *,
    state: str,
    why: str = "",
    written: bool | None = None,
    keeps: bool = False,
) -> World:
    was = e.written if written is None else written
    # Its report is of when its write was over, or of what it read last.
    dated = "taken" in (state, e.state) or state not in ("armed", *BUSY)
    earlier = 0 if dated and not keeps else e.earlier
    entries = tuple(
        x._replace(state=state, earlier=earlier, written=was) if x.id == e.id else x
        for x in w.entries
    )
    after = w._replace(entries=entries)
    lost = after.whose == "Thermaestro's" and not _covered(after)
    return after._replace(bare=w.bare or (why if lost else ""))


def _since(e: Entry, read: int) -> int:
    if e.earlier == UNDATED:
        return UNDATED
    return max(e.earlier, read) if e.done or e.written else 0


def _covered(w: World) -> bool:
    """The gateway would restore it."""
    return any(
        e.may_write and not e.done and e.value == w.holds and e.restore == w.base[0]
        for e in w.entries
    )


def _but(w: World, id: int) -> tuple[Entry, ...]:
    return tuple(e for e in w.entries if e.id != id)


def wrong(w: World, *, guarded: bool = True) -> str | None:
    """Each of what is stored is to be right by itself, also while no Thermaestro is there."""
    record = w.record
    if w.whose == "Thermaestro's" and (record.owed is None or w.holds not in record.owed.ours):
        return "what is to be restored is forgotten"
    if record.owed is not None and record.owed.restore != w.base[0]:
        return "it would be restored to what never was there"
    if w.coming is not None and (
        record.delivery is None or (record.delivery.value, record.delivery.by) != w.coming
    ):
        return "a request that may still arrive is forgotten"
    held = {(x.id, x.value, x.restore) for x in record.entries}
    if any((e.id, e.value, e.restore) not in held for e in w.entries):
        return "the gateway has an entry that isn't stored"
    if guarded and not w.bare and w.whose == "Thermaestro's" and not _covered(w):
        return "the gateway wouldn't restore it"
    return None


def _relevant(w: World) -> World:
    """Without what nothing depends on any more."""
    values = {e.value for e in w.entries}
    w = w._replace(known=w.known & values, inferred=w.inferred & values - w.known)
    w = w._replace(blind=w.blind and bool(w.entries))
    if w.proof not in NUMBER:
        w = w._replace(proof=None, unstored=False)
    if w.bare and (w.whose != "Thermaestro's" or _covered(w)):
        w = w._replace(bare="")
    if w.record.read_at is None:
        # What was read last is of no use now, unless it was another value.
        now = tuple(e._replace(earlier=max(e.earlier, 0) // 2 * 2) for e in w.entries)
        now = tuple(n if e.earlier != UNDATED else e for n, e in zip(now, w.entries, strict=True))
        answer = (w.answer[0], w.answer[1] // 2 * 2, w.answer[2]) if w.answer else None
        w = w._replace(entries=now, answer=answer)
    if w.record.owed is not None or w.whose == "Thermaestro's":
        return w
    return w._replace(
        base=(FOUND, "found"),
        untold=frozenset(),
        proof=w.proof if w.entries else None,
        unstored=w.unstored and bool(w.entries),
        came=False,
        took=False,
        mistook=False,
        ended=False,
        unread=False,
        bare="",
    )


class Found(NamedTuple):
    states: list[World]
    broken: dict[str, list[str]]
    """Each way something broke, with the fewest steps to it."""
    unknowable: set[str]
    whole: bool
    """There are no more states than these."""
    steps: int
    """All that is as near as this was tried."""
    unprotected: dict[str, list[str]]
    """Why the gateway would leave Thermaestro's value there if Thermaestro were gone, by each cause
    there is, with the fewest steps to it. It breaks nothing: whether it may be so is said in
    `INVARIANTS.md`, cause by cause."""


def follow(rules: Rules, *names: str, start: World | None = None) -> World:
    """What comes of these steps, each by its name."""
    w = start or World()
    for name in names:
        steps = [step for part in rules.steps(w) for step in part]
        after = [then for step, then in steps if step == name]
        assert after, f"{name!r} can't be next. These can: {sorted(step for step, _ in steps)}"
        w = _relevant(after[0])
        assert (why := wrong(w, guarded=rules.guarded)) is None, (name, why)
    return w


def explore(
    rules: Rules, most: int = 3_000_000, *, all_of_it: bool = True, start: World | None = None
) -> Found:
    """Every state there is from this one on, the nearest first; or only as far as to the first that
    breaks."""
    first = start or World()
    unprotected = dict[str, list[str]]()
    came: dict[World, tuple[World, str] | None] = {first: None}
    far = {first: 0}
    waiting, broken = deque([first]), dict[str, list[str]]()

    def way(w: World, last: str = "") -> list[str]:
        names = [last] if last else []
        while (before := came[w]) is not None:
            w, name = before
            names.append(name)
        return names[::-1]

    steps = 0
    while waiting and (all_of_it or not broken):
        w = waiting.popleft()
        steps = far.pop(w)
        for part in rules.steps(w):
            while True:
                try:
                    step, after = next(part)
                except StopIteration:
                    break
                except Wrong as e:
                    broken.setdefault(str(e), way(w, "..."))
                    break  # a generator is over once it has raised
                after = _relevant(after)
                if after in came:
                    continue
                came[after] = (w, step)
                if (why := wrong(after, guarded=rules.guarded)) is not None:
                    broken.setdefault(why, way(after))
                    continue
                if rules.guarded and after.bare and after.bare not in unprotected:
                    unprotected[after.bare] = way(after)
                waiting.append(after)
                far[after] = steps + 1
        if len(came) > most:
            break
    return Found(list(came), broken, rules.unknowable, not waiting, steps, unprotected)


LIKES = (
    "the device does",
    "the device accepts and does",
    "starts",
    "the gateway can read",
    "the gateway reads",
    "the gateway hands over",
    "the gateway writes",
    "hears its answer",
    "hears that it is over",
    "hears the report",
    "it is due: the minimum temperature",
    "it is due: Thermaestro stops",
    f"sends {FOUND} for a restoration",
    f"sends {FOUND} for a protective release",
    "acknowledges",
    "hears that all are armed",
    "arms",
    "reads it",
)
"""What is done first, where everything works, nobody else does anything and nobody is asked."""


FREES = (
    "the device does",
    "the device accepts and does",
    "starts",
    "the gateway can read",
    "the gateway reads",
    "the gateway hands over",
    "the gateway writes",
    "hears its answer",
    "hears that it is over",
    "hears the report",
    "a person says all is well",
    "acknowledges",
    "disarms",
    "hears that all are armed",
    "reads it",
)
"""The same where a person says that it may stay as it is."""


def restored(_rules: Rules, w: World) -> bool:
    return w.whose != "Thermaestro's" and w.record.owed is None


def usable(rules: Rules, w: World) -> bool:
    """A person can set it to anything."""
    for value in (PERSONS, FIRST, SECOND):
        try:
            rules.learn(w.record, Reserved("x", By.PERSON, value))
        except Unlisted:
            return False
    return True


def ends(
    rules: Rules,
    w: World,
    likes: tuple[str, ...] = LIKES,
    until: Callable[[Rules, World], bool] = restored,
) -> World:
    """What it comes to."""
    if w.alive:
        w = rules.told(rules._back(w._replace(coming=None, blind=False)), Reconnected(NOW))
    came = set[World]()
    while w not in came:
        came.add(w)
        if until(rules, w):
            break
        steps = [step for part in rules.steps(w) for step in part]
        w = next(
            (
                after
                for like in likes
                for name, after in steps
                if name.startswith(like)
                and after not in came
                and not name.endswith(("comes of it", "isn't heard", "killed first"))
                and "kept=False" not in name
            ),
            w,
        )
    return w
