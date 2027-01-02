"""One register, one gateway and one Thermaestro after another, in every order of what can happen.

A model by itself, of rules nothing uses yet: which of them are needed for a request never to be
sent while another writer may still write, for nothing to be forgotten, and for nobody's value to be
written over. A datagram may be lost, come late, come twice, and come after its sender is gone.
Thermaestro may be killed, its storage may fail, and the gateway may lose power, or fail to store.

**What is so** (`Real`) and **what Thermaestro knows** (`Core`) are apart. A method of `Core` gets
only itself and what it was told, in words the gateway has. What the gateway does is as
`gateway/tests/test_late.py` and `test_power_loss.py` show it to be, corrected where a test there is
expected to fail.

There is no time here. What may happen may happen at any time, so no rule can rest on how long
something takes. Nor is there a number of runs or messages: only what may still be taken is kept, so
every state there is can be tried, however often Thermaestro and the gateway start again.
"""

from collections import deque
from collections.abc import Iterator
from typing import NamedTuple

FOUND, OURS = "found", "ours"
PERSONS, PERSONS_SAME = "a person's", "a person's, the same"
OTHERS, OTHERS_SAME = "someone else's", "someone else's, the same"
MISTAKEN = "someone else's, the same, set as Thermaestro was about to"
"""What the register holds. *The same*: the very value of Thermaestro's own, and theirs. Set in the
moment between its reading and its arming the entry, it can't be told from its own by anyone."""
DONE = ("restored", "skipped", "unclear")
LOOKS_OURS = (OURS, PERSONS_SAME, OTHERS_SAME, MISTAKEN)
A_PERSONS, SOMEONES = (PERSONS, PERSONS_SAME), (OTHERS, OTHERS_SAME)
WRITES = (FOUND, OURS, *A_PERSONS)
ARM, DISARM, ACK, CANCEL = "arm", "disarm", "acknowledge", "cancel"

RULES = {
    "answered": "a request is over by its own answer, or that to a cancel sent after it",
    "alone": "after a start, nothing is sent until the gateway says it has no other session",
    "counted": "nor until it says that every entry stored as armed is, or has reported it",
    "which": "are there fewer, and not said which, none of them is taken to be there",
    "counted alone": "the count is one taken once it has no other session",
    "read": "a restoration follows a reading taken once every earlier request is over",
    "at once": "a reading that shows it restored counts at once, not when the entry is gone too",
    "reported": "after what the gateway says it restored, the same value may be another's",
    "accepted": "after a write that was accepted, the same value may be another's",
    "kept": "accepted isn't kept: what was changed stays owed until something else is read there",
    "disarmed": "a person's write of the entry's own value follows its being disarmed",
    "left armed": "any other write of theirs leaves it armed until that is known to have come",
    "stored": "a change is stored before it is sent, and not made where it can't be",
    "asked again": "said while one may still arrive, that word is asked for again afterward",
    "ask stored": "that it is left to a person is stored too",
    "apart": "a person's word that all is well ends nothing while a request may still arrive",
    "durable": "a disarm or an acknowledgment is confirmed once a loss of power can't undo it",
}


class Row(NamedTuple):
    """What is stored."""

    owed: bool = False
    out: str | None = None
    """What a request that may still arrive writes."""
    armed: bool = False
    """An entry may be armed at the gateway: stored before it is, until it surely isn't."""
    back: bool = False
    """The pump has accepted another value since, or may have."""
    ask: bool = False
    """Left to a person."""


class Real(NamedTuple):
    holds: str = FOUND
    sessions: tuple[tuple[str, ...] | None, ...] = (None, None)
    """Of each address, what was sent in its session and would still be taken, the oldest first:
    once one is, those before it are refused. None: it has no session."""
    queued: tuple[int, str] | None = None
    entry: str = "none"
    """none, armed, reading, writing (it found the value it was to restore), restored (the pump
    accepted it), skipped (it found another value), or unclear (it heard no answer)."""
    kept: str = "none"
    """What is on the gateway's disk of it: none, armed, or what came of it."""
    other: bool = True
    """Another entry of Thermaestro's, for another register, is armed."""
    answers: frozenset[str] = frozenset()
    """To the request under way: its own, and that to a cancel after it. Heard at any time, or
    never."""
    others: int = 0


class Told(NamedTuple):
    """What the gateway says as a client comes."""

    armed: int
    """How many, never which. One being restored isn't counted."""


class Core(NamedTuple):
    alive: bool = False
    address: int = 0
    alone: bool = False
    there: int = 0
    """Its entry: 0 not known, 1 not being restored, 2 armed, and kept so."""
    out: str | None = None
    earlier: str | None = None
    """What a request of an earlier session writes, that may still arrive."""
    owed: bool = False
    armed: bool = False
    back: bool = False
    ask: bool = False
    unsure: bool = False
    """As it was read last, its entry wasn't known to be there: whose the value is, a person is
    asked for as long as that is so."""
    read: str | None = None
    said: bool = False
    """A person says that all is well, with nothing on its way."""
    reported: bool = False
    """It has its entry's report, not acknowledged yet."""

    # Nothing here sees more than its arguments.

    @property
    def under_way(self) -> bool:
        return self.out is not None or self.earlier is not None

    @property
    def free(self) -> bool:
        """Nothing else can be writing."""
        clear = self.there > 0 or not self.armed
        return self.alone and clear and not self.under_way and not self.reported

    def comes(self, rules: "Rules", address: int, told: Told) -> "Core":
        alone = self.alone and address == self.address and not self.under_way
        enough = told.armed == 1 + self.armed or not rules.on("counted")
        enough = enough or (told.armed > 0 and not rules.on("which"))
        there = self.armed and enough and (alone or not rules.on("counted alone"))
        return self._replace(
            address=address,
            alone=alone,
            there=int(there),
            earlier=self.out or self.earlier,
            out=None,
            read=None,
            ask=self.ask or (self.said and self.owed),
            said=False,
            reported=False,
        )

    def is_over(self, rules: "Rules", value: str | None) -> "Core":
        """That request can't arrive any more. What came of it, a reading is to say."""
        # A person's, which may have come or not, over a change that may have come or not.
        unclear = value in A_PERSONS and self.owed and rules.on("accepted")
        owed = self.owed or value == OURS
        ask = self.ask or unclear
        back = self.back or unclear
        # What they said before that is of what they saw then: they are asked again.
        ask = ask or (self.said and owed)
        core = self._replace(out=None, earlier=None, owed=owed, read=None, ask=ask, back=back)
        return core._replace(said=False)

    def accepted(self, rules: "Rules") -> "Core":
        value, core = self.out, self.is_over(rules, self.out)
        if value == OURS or not rules.on("accepted"):
            return core
        if value == FOUND or (self.owed and rules.on("kept")):
            return core._replace(back=True, ask=self.ask or self.said, said=False)
        return core.closed()

    def reports(self, rules: "Rules", outcome: str) -> "Core":
        """It began once no session was left: everything sent before had come, or never will."""
        core = self._replace(reported=True)
        if not rules.on("reported"):
            return core
        ended = ("skipped",) if rules.on("kept") else ("skipped", "restored")
        owed = outcome not in ended and (self.owed or OURS in (self.out, self.earlier))
        core = core._replace(out=None, earlier=None, read=None, said=False)
        ask = owed and (self.ask or self.said or outcome == "unclear")
        return core._replace(owed=owed, ask=ask, unsure=owed and self.unsure, back=owed)

    def reads(self, rules: "Rules", value: str) -> "Core":
        core = self._replace(read=value)
        if self.said and value != self.read:  # not what they were shown: they are asked again
            core = core._replace(said=False, ask=self.ask or self.owed)
        if not self.owed:
            return core
        if value != OURS:  # restored, or theirs
            if self.there or not self.armed or rules.on("at once"):
                return core.closed()
            return core
        # Restored, so this is another's; or it may have been: whose, a person says.
        unsure = not (self.armed and self.there)
        return core._replace(ask=core.ask or self.back, unsure=unsure)

    def hears_a_person(self, rules: "Rules") -> "Core":
        """All is well, they say."""
        if self.under_way and rules.on("apart"):
            return self._replace(ask=self.ask or rules.on("asked again"))
        return self._replace(said=True)

    def closed(self) -> "Core":
        """Nothing is to be restored, and nobody is to be asked."""
        return self._replace(owed=False, ask=False, unsure=False, back=False, said=False)

    @property
    def may_disarm(self) -> bool:
        done_with = not self.owed and not self.under_way
        return self.alone and self.armed and not self.reported and (done_with or self.said)

    def may_restore(self, rules: "Rules") -> bool:
        known = self.read == OURS or not rules.on("read")
        wanted = self.owed and not self.ask and not self.unsure and not self.said
        return self.free and wanted and known and self.armed


class State(NamedTuple):
    real: Real = Real()
    core: Core = Core()
    row: Row = Row()
    storing: bool = True
    # Neither knows these: they are to judge by.
    raced: bool = False
    """Someone changed the register since the reading a request rests on."""
    unresolved: bool = False
    """Since its change was sent, Thermaestro has had no word that the register held another value:
    the same one, set by someone else, can't be told from its own by anyone."""
    masked: bool = False
    """Someone else's same value was set with an entry armed: the gateway can't tell it from
    Thermaestro's. Thermaestro may be able to."""
    spoken: bool = False
    """A person has said that all is well while a request might still arrive, and it is stored."""
    lost: bool = False
    """Killed while nothing could be stored, with its entry still armed: a word it had that the
    register held another value may be gone, and then nobody has it. Once the entry is gone, that
    says it."""
    bare: bool = False
    """That no entry is armed isn't Thermaestro's doing: the gateway has restored it, or lost it, or
    a person said that all is well."""


Step = tuple[str, State]


class Broken(Exception):
    pass


class Rules:
    def __init__(self, *without: str, others: int = 1, waiting: int = 3) -> None:
        assert set(without) <= set(RULES)
        self.without, self.others, self.waiting = set(without), others, waiting
        self.gateway_races = False
        """Someone changes it between the gateway's own reading and its write."""
        self.excused = set[str]()
        """Whose value was written over all the same, as nobody could have known, and by whom."""

    def on(self, rule: str) -> bool:
        return rule not in self.without

    def steps(self, s: State) -> Iterator[Iterator[Step]]:
        """Apart, as each ends with the first of its steps that breaks something."""
        yield self._network(s)
        yield self._pump(s)
        yield self._gateway(s)
        yield self._anyone(s)
        yield self._thermaestro(s)
        yield self._requests(s)

    # --- What anyone else does ---

    def _network(self, s: State) -> Iterator[Step]:
        for address, sent in enumerate(s.real.sessions):
            for n, what in enumerate(sent or ()):
                taken = _session(s.real, address, (sent or ())[n + 1 :])
                yield f"comes: {what}", self._comes(s._replace(real=taken), address, what)
            if sent is not None:
                yield f"session {address} is over", s._replace(real=_ends(s.real, address))

    def _comes(self, s: State, address: int, what: str) -> State:
        real, mine = s.real, address == s.core.address and s.core.alive
        if what in WRITES:
            return s if real.queued else s._replace(real=real._replace(queued=(address, what)))
        if what == CANCEL:
            if real.queued is not None and real.queued[0] == address:
                real = real._replace(queued=None)
            answers = real.answers | {"cancel"} if mine else real.answers
            return s._replace(real=real._replace(answers=answers))
        return self._entry(s, what)

    def _entry(self, s: State, what: str) -> State:
        """The gateway does what it is asked with the entry, unless it is being restored."""
        real = s.real
        if what == ARM and real.entry in ("none", "armed"):
            return s._replace(real=real._replace(entry="armed", kept="armed"), bare=False)
        if real.entry in (("none", "armed") if what == DISARM else ("none", *DONE)):
            kept = "none" if self.on("durable") else real.kept
            return s._replace(real=real._replace(entry="none", kept=kept), lost=False)
        return s

    def _pump(self, s: State) -> Iterator[Step]:
        if s.real.queued is not None:
            address, value = s.real.queued
            real = s.real._replace(queued=None)
            if s.core.alive and address == s.core.address:
                real = real._replace(answers=real.answers | {"own"})
            yield f"the pump takes {value}", self._written(s._replace(real=real), value)
            yield f"the pump accepts {value}, and doesn't keep it", s._replace(real=real)

    def _gateway(self, s: State) -> Iterator[Step]:
        real = s.real
        if real.entry == "armed" and real.sessions == (None, None):
            yield "the gateway starts to restore", s._replace(real=real._replace(entry="reading"))
        if real.entry in ("reading", "writing"):
            given_up = s._replace(real=real._replace(entry="unclear"), bare=True)
            yield "the gateway hears no answer", given_up
        if real.entry == "reading":
            entry = "writing" if real.holds in LOOKS_OURS else "skipped"
            yield (
                "the gateway reads it",
                s._replace(real=real._replace(entry=entry), bare=s.bare or entry == "skipped"),
            )
        if real.entry == "writing":
            after = self._written(s, FOUND, by_gateway=True)._replace(bare=True)
            yield "the gateway writes", after._replace(real=after.real._replace(entry="restored"))
            yield (
                "the pump accepts what the gateway writes, and doesn't keep it",
                s._replace(real=real._replace(entry="restored"), bare=True),
            )
            yield (
                "the gateway writes, and hears no answer",
                after._replace(real=after.real._replace(entry="unclear")),
            )
        if real.entry in DONE and real.kept != real.entry:
            yield "the gateway stores it", s._replace(real=real._replace(kept=real.entry))
        off = real._replace(sessions=(None, None), queued=None, answers=frozenset())
        yield "the gateway loses power", s._replace(real=off._replace(entry=real.kept))
        yield (
            "the gateway loses power, and its file",
            s._replace(real=off._replace(entry="none", kept="none", other=False), bare=True),
        )
        if real.other:
            yield "the other entry is gone", s._replace(real=real._replace(other=False))

    def _anyone(self, s: State) -> Iterator[Step]:
        real = s.real
        if s.core.alive:
            entry = "armed" in (real.entry, real.kept)
            lost = s.lost or (not s.storing and s.row.owed and entry)
            killed = s._replace(core=Core(), real=real._replace(answers=frozenset()), lost=lost)
            killed = killed._replace(spoken=s.spoken and s.storing)
            yield "killed", killed
            storing = s._replace(storing=not s.storing)
            yield "storage fails" if s.storing else "storage works", self._kept(storing)
        if real.others >= self.others or (real.entry == "writing" and not self.gateway_races):
            return
        changed = s._replace(raced=True)
        real = real._replace(others=real.others + 1)
        theirs = changed._replace(real=real._replace(holds=OTHERS), masked=False)
        yield "someone else changes it", theirs
        if not s.unresolved:
            entry = "armed" in (real.entry, real.kept) or real.entry in ("reading", "writing")
            entry = entry or any(ARM in (sent or ()) for sent in real.sessions)
            same = changed._replace(real=real._replace(holds=OTHERS_SAME), masked=entry)
            yield "someone else sets the same value", same

    # --- What Thermaestro does ---

    def _thermaestro(self, s: State) -> Iterator[Step]:
        core, real = s.core, s.real
        if not core.alive or real.sessions[core.address] is None:
            for address in (0, 1):
                yield f"comes, from address {address}", self._connects(s, address)
            return
        if core.alone and core.armed and not core.there and not core.under_way:
            again = self._connects(s, core.address)
            if again.core.there:
                yield "comes again, to have them counted", again
        if core.out is not None:
            if "own" in real.answers:
                unresolved = s.unresolved and core.out in (OURS, PERSONS_SAME)
                heard = self._over(s, core.accepted(self))
                yield "hears its answer", heard._replace(unresolved=unresolved)
            if "cancel" in real.answers or not self.on("answered"):
                yield "hears that it is over", self._over(s, core.is_over(self, core.out))
        others = [
            a for a, sent in enumerate(real.sessions) if a != core.address and sent is not None
        ]
        if not core.alone and (not others or not self.on("alone")):
            alone = s._replace(core=core._replace(alone=True))
            if core.earlier is not None:
                alone = self._over(alone, alone.core.is_over(self, core.earlier))
            yield "hears that it is alone", alone
        if real.entry in DONE and not core.reported:
            unresolved = s.unresolved and real.entry == "unclear"
            heard = self._over(s, core.reports(self, real.entry))
            yield "hears the report", heard._replace(unresolved=unresolved)
        looks = OURS if real.holds in LOOKS_OURS else FOUND if real.holds == FOUND else OTHERS
        if core.alone and not core.under_way and (core.read != looks or s.raced):
            after = self._kept(s._replace(core=core.reads(self, looks), raced=False))
            unresolved, lost = s.unresolved and looks == OURS, s.lost and looks == OURS
            spoken = s.spoken and looks == OURS
            yield "reads it", after._replace(unresolved=unresolved, lost=lost, spoken=spoken)
        if (core.owed or core.ask) and not core.said:
            said = s._replace(core=core.hears_a_person(self), spoken=core.under_way)
            yield "a person says all is well", self._closes(said)

    def _closes(self, s: State) -> State:
        """Once the gateway can't restore it any more: what they say stands is then theirs."""
        if not s.core.said:
            return self._kept(s)
        s = s._replace(bare=True)
        if s.core.armed and self.on("durable"):
            return self._kept(s)
        holds = PERSONS_SAME if s.real.holds == OURS else s.real.holds
        s = s._replace(real=s.real._replace(holds=holds), unresolved=False)
        return self._kept(s._replace(core=s.core.closed()))

    def _requests(self, s: State) -> Iterator[Step]:
        core = s.core
        sent = s.real.sessions[core.address] if core.alive else None
        if sent is None or len(sent) >= self.waiting:
            return
        if core.out is not None and CANCEL not in sent:
            yield "asks for it to be canceled", _sent(s, CANCEL)
        if core.reported and core.alone and s.storing:
            yield from self._asks(s, ACK)
        if core.may_disarm:
            yield from self._asks(s, DISARM)
        if core.may_restore(self):
            if s.spoken:
                raise Broken("restored, though a person said that all was well")
            yield "restores it", self._sends(s, FOUND)
        if not core.free:
            return
        may_store = s.storing or not self.on("stored")
        change = core.read == FOUND and not core.owed and not core.ask and may_store
        if change and core.there < 2:
            holds = MISTAKEN if s.real.holds == OTHERS_SAME else s.real.holds
            armed = s._replace(real=s.real._replace(holds=holds), core=core._replace(armed=True))
            yield from self._asks(self._kept(armed), ARM)
        if change and core.there == 2:
            # Set by someone else since that reading, it can't be told from this one by anyone.
            holds = OURS if s.real.holds in (OTHERS_SAME, MISTAKEN) else s.real.holds
            changed = s._replace(
                real=s.real._replace(holds=holds),
                core=core._replace(owed=True, there=1, back=False),
                unresolved=True,
                spoken=False,
                lost=False,
            )
            yield "changes it", self._sends(changed, OURS)
        if may_store:
            if not self.on("left armed") and core.armed:
                yield from self._asks(s, DISARM)
            else:
                yield "a person writes", self._sends(s, PERSONS)
            if not core.owed and not (core.armed and self.on("disarmed")):
                yield "a person writes the same value", self._sends(s, PERSONS_SAME)

    def _asks(self, s: State, what: str) -> Iterator[Step]:
        """The gateway, to do something with the entry: done and heard; not stored, and said so; or
        nothing is heard, and it may still come."""
        unheard = s._replace(core=s.core._replace(there=min(s.core.there, 1)))
        yield f"asks to {what}: nothing is heard", _sent(unheard, what)
        after = self._entry(s, what)
        if s.real.entry not in (("none", "armed") if what != ACK else ("none", *DONE)):
            return  # refused: it is being restored, or has a report
        sessions = _session(s.real, s.core.address, ()).sessions
        # Only the first of these is a word to go by. The disk may have either after the others.
        for kept in {s.real.kept, after.real.kept} if self.on("durable") or what == ARM else ():
            refused = s.real._replace(kept=kept, sessions=sessions)
            there = max(s.core.there, int(what != ACK))
            yield (
                f"asks to {what}: it can't be stored ({kept})",
                s._replace(real=refused, core=s.core._replace(there=min(there, 1))),
            )
        real = after.real._replace(sessions=sessions, other=True)
        core = s.core._replace(there=2 if what == ARM else 0, armed=what == ARM)
        if what == ACK:
            core = core._replace(reported=False)
        done = after._replace(real=real, core=core)
        yield f"asks to {what}: done", self._closes(done) if core.said else self._kept(done)

    def _connects(self, s: State, address: int) -> State:
        real = _session(_ends(s.real, address), address, ())
        core = s.core
        if not core.alive:
            row = s.row
            core = Core(True, owed=row.owed, armed=row.armed, back=row.back, ask=row.ask)
            core = core._replace(earlier=row.out)
        told = Told((real.entry == "armed") + real.other)
        core = core.comes(self, address, told)
        return s._replace(real=real._replace(answers=frozenset()), core=core)

    def _over(self, s: State, core: Core) -> State:
        """What it had asked for the request is of no use to the next."""
        sessions = tuple(
            tuple(x for x in sent if x != CANCEL) if a == core.address and sent else sent
            for a, sent in enumerate(s.real.sessions)
        )
        real = s.real._replace(answers=frozenset(), sessions=sessions)
        return self._kept(s._replace(real=real, core=core, raced=False))

    def _sends(self, s: State, value: str) -> State:
        if may_land(s.real):
            raise Broken("sent while another request may still arrive")
        if s.real.entry in ("reading", "writing"):
            raise Broken("sent while the gateway is restoring it")
        return _sent(self._kept(s._replace(core=s.core._replace(out=value))), value)

    def _written(self, s: State, value: str, *, by_gateway: bool = False) -> State:
        holds = s.real.holds
        if holds in A_PERSONS and value not in A_PERSONS:
            raise Broken("a person's value written over")
        # Changed after the reading that a request rests on: that can't be ruled out.
        unseen = s.raced and not by_gateway
        if holds == OTHERS_SAME:
            unseen = s.masked if by_gateway else s.raced or s.lost
        if holds in SOMEONES and value not in A_PERSONS:
            if not unseen:
                raise Broken("someone else's value written over")
            who = "the gateway" if by_gateway else "Thermaestro"
            same = "the same number" if holds == OTHERS_SAME else "changed since it was read"
            self.excused.add(f"{who}: {same}")
        return s._replace(real=s.real._replace(holds=value), masked=False)

    def _kept(self, s: State) -> State:
        """Stored, if anything can be."""
        core = s.core
        if not s.storing or not core.alive:
            return s
        ask = core.ask and self.on("ask stored")
        return s._replace(row=Row(core.owed, core.out or core.earlier, core.armed, core.back, ask))


def _session(real: Real, address: int, sent: tuple[str, ...] | None) -> Real:
    sessions = tuple(sent if a == address else x for a, x in enumerate(real.sessions))
    return real._replace(sessions=sessions)


def _ends(real: Real, address: int) -> Real:
    queued = None if real.queued is not None and real.queued[0] == address else real.queued
    return _session(real, address, None)._replace(queued=queued)


def _sent(s: State, what: str) -> State:
    before = s.real.sessions[s.core.address] or ()
    return s._replace(real=_session(s.real, s.core.address, (*before, what)))


def may_land(real: Real, *values: str) -> bool:
    """Whether a write sent before can still reach the pump, whenever that is."""
    coming = {x for sent in real.sessions for x in sent or ()} | {(real.queued or (0, ""))[1]}
    return bool(coming & set(values or WRITES))


def wrong(s: State) -> str | None:
    """Each of what is kept is to be right by itself, whatever the others say, and also while no
    Thermaestro is there."""
    real, core, row = s.real, s.core, s.row
    if real.holds == OURS or may_land(real, OURS):
        if not row.owed or (core.alive and not core.owed and OURS not in (core.out, core.earlier)):
            return "what is to be restored is forgotten"
        if not s.bare and "none" in (real.entry, real.kept):
            return "the gateway wouldn't restore it"
    for value in (OURS, *A_PERSONS):
        if may_land(real, value) and row.out != value:
            return "a request that may still arrive is forgotten"
    if may_land(real) and core.alive and core.alone and not core.under_way:
        return "a request that may still arrive is taken to be over"
    return None


class Found(NamedTuple):
    states: list[State]
    """The nearest first."""
    broken: dict[str, list[str]]
    """Each way something broke, with the fewest steps to it."""


def explore(rules: Rules, most: int = 12_000_000, *, all_of_it: bool = True) -> Found:
    """Every state there is, the nearest first; or only as far as to the first that breaks."""
    first = State()
    came: dict[State, tuple[State, str] | None] = {first: None}
    waiting, broken = deque([first]), dict[str, list[str]]()

    def way(s: State) -> list[str]:
        steps = []
        while (before := came[s]) is not None:
            s, step = before
            steps.append(step)
        return steps[::-1]

    while waiting and (all_of_it or not broken):
        s = waiting.popleft()
        for part in rules.steps(s):
            while True:
                try:
                    step, after = next(part)
                except StopIteration:
                    break
                except Broken as e:
                    broken.setdefault(str(e), way(s))
                    break  # a generator is over once it has raised
                if after in came:
                    continue
                came[after] = (s, step)
                if (why := wrong(after)) is not None:
                    broken.setdefault(why, way(after))
                    continue
                waiting.append(after)
        if len(came) > most:
            raise AssertionError(f"more than {most} states")
    return Found(list(came), broken)


def follow(rules: Rules, *steps: str) -> State:
    """The state these lead to, each named by how it begins."""
    s = State()
    for step in steps:
        found = [after for part in rules.steps(s) for name, after in part if name.startswith(step)]
        assert found, (step, [name for part in rules.steps(s) for name, _ in part])
        s = found[0]
    return s


def settles(s: State) -> str | None:
    """From here on everything works, and Thermaestro only restores: what is still wrong once that
    has come to an end, if anything."""
    rules = Rules(others=0, waiting=99)
    likes = (
        "storage works",
        "the gateway starts",
        "the gateway reads",
        "the gateway writes",
        "the gateway stores",
        "the pump takes",
        "comes",
        "hears",
        "reads it",
        "session",
        "asks to acknowledge: done",
        "asks to disarm: done",
        "restores it",
        "asks for it",
    )
    for _ in range(80):
        try:
            steps = [step for part in rules.steps(s) for step in part]
        except Broken as e:
            return str(e)
        mine = f"session {s.core.address}" if s.core.alive else "session"
        found = [
            (n, after)
            for n, like in enumerate(likes)
            for name, after in steps
            if name.startswith(like) and not (s.core.alive and name.startswith(mine)) and after != s
        ]
        if not found:
            break
        s = min(found, key=lambda f: f[0])[1]
    if s.core.under_way or may_land(s.real):
        return "a request never over"
    if s.real.holds == OURS and not (s.core.ask or s.core.unsure):
        return "left as Thermaestro changed it"
    return None
