"""One register, one gateway and one Thermaestro after another, in every order of what can happen.

A model by itself, of rules nothing uses yet: which of them are needed for a request never to be
sent while another writer may still write, for nothing to be forgotten, and for nobody's value to be
written over. A datagram may be lost, come late, come twice, and come after its sender is gone. How
the gateway takes one is as `gateway/tests/test_late.py` shows it to be.

There is no time here. What may happen may happen at any time, so no rule can rest on how long
something takes. The writing side does anything its rules allow, in any order: what holds here holds
whatever it decides.
"""

import random
from collections import deque
from collections.abc import Iterator
from typing import NamedTuple

FOUND, OURS, PERSONS, OTHERS, SAME = "found", "ours", "a person's", "someone else's", "same"
"""What the register holds. `SAME`: someone else's, and the very value of Thermaestro's own."""
THEIRS = (PERSONS, OTHERS, SAME)

RULES = {
    "answered": "a request is over by its own answer, or that to a cancel sent after it",
    "alone": "after a start, nothing is written until the gateway says it has no other session",
    "asked": "nor until the gateway's entry is known not to be restoring",
    "again": "after a silence, the entry is asked about again",
    "read": "a restoration follows a reading taken once every earlier request is over",
    "at once": "a reading that shows it restored counts at once, not when the entry is gone too",
    "reported": "what the gateway says it restored is restored: the same value later is another's",
    "accepted": "a write accepted ends what was there: the same value later is another's",
    "disarmed": "a person's write follows the entry being disarmed",
    "gone": "what is owed with its entry gone, or none, is a person's: it may be restored already",
    "stored": "a change is stored before it is sent, and not made where it can't be",
    "asked again": "said while one may still arrive, that word is asked for again afterward",
    "ask stored": "that it is left to a person is stored too",
    "apart": "a person's word that all is well doesn't end a request that may still arrive",
}


class Datagram(NamedTuple):
    session: int
    seq: int
    value: str | None
    """What it writes; None: it writes nothing, and is answered."""


class Session(NamedTuple):
    address: int
    id: int
    received: int
    """The highest number taken from it."""


class Row(NamedTuple):
    """What is stored."""

    owed: bool = False
    out: str | None = None
    """The value of a request that may still arrive."""
    armed: bool = False
    back: bool = False
    """The pump has accepted a restoration since."""
    ask: bool = False
    """Left to a person."""


class State(NamedTuple):
    # What is so.
    holds: str = FOUND
    net: frozenset[Datagram] = frozenset()
    """Sent: each may come at any time, and any number of times."""
    sessions: frozenset[Session] = frozenset()
    queued: Datagram | None = None
    entry: str = "none"
    """none, armed, reading, writing (it found the value it was to restore), or done."""
    silent: bool = False
    """The gateway hasn't heard of this client for the entry's time."""
    answers: frozenset[tuple[int, int]] = frozenset()
    """Of each message, that it was answered. Heard at any time, or never."""
    raced: bool = False
    """Someone changed the register since the reading a request rests on."""
    others: int = 0
    unresolved: bool = False
    """Since its change was sent, Thermaestro has had no word that the register held another value:
    the same one, set by someone else, can't be told from its own by anyone."""
    later: bool = False
    """Its change landed after the gateway had restored the register, or left it. Both are told with
    the time, on the gateway's own clock."""
    # Thermaestro's.
    alive: bool = False
    run: int = 0
    seq: int = 0
    row: Row = Row()
    storing: bool = True
    alone: bool = False
    idle: bool = False
    """The entry is known not to be restoring."""
    out: Datagram | None = None
    earlier: bool = False
    """`row.out` is of an earlier run."""
    owed: bool = False
    armed: bool = False
    read: str | None = None
    ask: bool = False
    sure: bool = False
    """What became of its last change is known."""
    back: bool = False
    trusted: bool = False
    """A person said that all is well, with nothing on its way: it is on their word."""


Step = tuple[str, State]


class Broken(Exception):
    pass


class Rules:
    def __init__(self, *without: str, runs: int = 3, messages: int = 4, others: int = 1) -> None:
        assert set(without) <= set(RULES)
        self.without = set(without)
        self.runs, self.messages, self.others = runs, messages, others
        self.gateway_races = False
        """Someone changes it between the gateway's own reading and its write."""

    def on(self, rule: str) -> bool:
        return rule not in self.without

    # --- What anyone else does ---

    def world(self, s: State) -> Iterator[Step]:
        for d in s.net:
            if (taken := self._comes(s, d)) is not None:
                yield f"comes: {_text(d)}", taken
        if s.queued is not None:
            d = s.queued
            yield (
                f"the pump takes {_text(d)}",
                self._written(s, d.value or "", d)._replace(
                    queued=None, answers=s.answers | {(d.session, d.seq)}
                ),
            )
        for session in s.sessions:
            if not s.alive or session.id != s.run:
                yield f"session {session.id} runs out", self._ends(s, session)
        if not s.silent and s.entry != "none":
            idle = s.idle and not self.on("again")
            yield "a long silence", s._replace(silent=True, idle=idle)
        yield from self._restores(s)
        yield from self._others(s)
        if s.alive:
            yield (
                "killed",
                s._replace(alive=False, alone=False, idle=False, out=None, read=None),
            )
            yield (
                "storage fails" if s.storing else "storage works",
                self._keep(s._replace(storing=not s.storing)),
            )

    def _comes(self, s: State, d: Datagram) -> State | None:
        session = next((x for x in s.sessions if x.id == d.session), None)
        if session is None or d.seq <= session.received:
            return None  # refused
        sessions = s.sessions - {session} | {session._replace(received=d.seq)}
        s = s._replace(sessions=sessions, silent=False)
        if d.value is not None:
            return s._replace(queued=d) if s.queued is None else s
        queued = None if s.queued is not None and s.queued.session == d.session else s.queued
        return s._replace(queued=queued, answers=s.answers | {(d.session, d.seq)})

    def _ends(self, s: State, session: Session) -> State:
        queued = None if s.queued is not None and s.queued.session == session.id else s.queued
        return s._replace(sessions=s.sessions - {session}, queued=queued)

    def _restores(self, s: State) -> Iterator[Step]:
        """The gateway's fail-safe timeout."""
        if s.entry == "armed" and s.silent:
            yield "the gateway starts to restore", s._replace(entry="reading")
        if s.entry == "reading":
            found = s.holds in (OURS, SAME)
            yield "the gateway reads it", s._replace(entry="writing" if found else "done")
        if s.entry == "writing":
            yield "the gateway writes", self._written(s, FOUND, None)._replace(entry="done")

    def _others(self, s: State) -> Iterator[Step]:
        if s.others >= self.others or (s.entry == "writing" and not self.gateway_races):
            return
        changed = s._replace(others=s.others + 1, raced=True)
        yield "someone else changes it", changed._replace(holds=OTHERS)
        # With an entry, the gateway takes it for Thermaestro's, and nobody is there to tell it.
        if not s.unresolved and s.entry in ("none", "done"):
            yield "someone else sets the same value", changed._replace(holds=SAME)

    def _written(self, s: State, value: str, by: Datagram | None) -> State:
        if s.holds == PERSONS and value != PERSONS:
            raise Broken("a person's value written over")
        # Changed after the reading that a request rests on: that can't be ruled out.
        unseen = s.raced and by is not None
        if s.holds in (OTHERS, SAME) and value != PERSONS and not unseen:
            raise Broken("someone else's value written over")
        return s._replace(holds=value, later=value == OURS and s.entry == "done")

    # --- What Thermaestro may do ---

    def thermaestro(self, s: State) -> Iterator[Step]:
        if not s.alive:
            if s.run < self.runs:
                for address in (0, 1):
                    yield f"starts, from address {address}", self._starts(s, address)
            return
        mine = next((x for x in s.sessions if x.id == s.run), None)
        if mine is None:
            return
        if s.out is not None:
            if (s.run, s.out.seq) in s.answers:
                yield "hears its answer", self._answered(s, s.out.value)
            elif self.on("answered"):
                if any(run == s.run and seq > s.out.seq for run, seq in s.answers):
                    yield "hears the cancel answered", self._over(s, s.out.value)
            else:
                yield "gives it up in time", self._over(s, s.out.value)
            if s.seq < self.messages:
                yield "asks for it to be canceled", self._sends(s, None)
        if not s.alone and (len(s.sessions) == 1 or not self.on("alone")):
            alone = s._replace(alone=True)
            yield "hears it is alone", self._over(alone, s.row.out) if s.earlier else alone
        if not s.idle and (s.entry not in ("reading", "writing") or not self.on("asked")):
            yield "hears of the entry", self._entry(s)
        if s.alone and s.out is None and s.read is None and not s.earlier:
            yield "reads it", self._reads(s)
        if s.owed or s.ask:
            yield "a person says all is well", self._trusts(s)
        yield from self._writes(s)

    def _starts(self, s: State, address: int) -> State:
        for session in [x for x in s.sessions if x.address == address]:
            s = self._ends(s, session)
        run = s.run + 1
        unwitnessed = s.row.owed and not s.row.armed and self.on("gone")
        return s._replace(
            alive=True,
            run=run,
            seq=1,
            sessions=s.sessions | {Session(address, run, 1)},
            silent=False,
            alone=False,
            idle=False,
            out=None,
            earlier=s.row.out is not None,
            owed=s.row.owed,
            armed=s.row.armed,
            read=None,
            ask=s.row.ask or unwitnessed,
            sure=False,
            back=s.row.back,
        )

    def _entry(self, s: State) -> State:
        """Its answer to being asked: armed, or not there, or done and acknowledged. So it has heard
        from this client."""
        s = s._replace(silent=False)
        if s.entry in ("reading", "writing", "armed"):
            return self._disarms(s._replace(idle=True))
        if s.entry == "done" and self.on("reported"):
            # Its own request may have come before that or after it, and that isn't known.
            unclear = s.out is not None or s.earlier or (s.owed and not s.sure)
            owed = s.owed and (unclear or s.later)
            s = s._replace(owed=owed, ask=s.ask or unclear, unresolved=s.unresolved and owed)
        gone = s.entry == "none" and s.armed and self.on("gone")
        ask = s.ask or gone
        return self._keep(s._replace(idle=True, entry="none", armed=False, read=None, ask=ask))

    def _disarms(self, s: State) -> State:
        """What is owed no more isn't left to the gateway either, once that can be asked."""
        if s.idle and not s.owed and s.out is None and not s.earlier:
            s = s._replace(armed=False, entry="none")
        return self._keep(s)

    def _answered(self, s: State, value: str | None) -> State:
        """Accepted, with nothing on its way any more."""
        s = self._over(s, value)._replace(sure=value == OURS)
        if value != OURS and self.on("accepted"):
            s = s._replace(unresolved=False, back=value == FOUND, owed=s.owed and value == FOUND)
        return self._disarms(s)

    def _over(self, s: State, value: str | None) -> State:
        """That request can't arrive any more. What came of it, a reading is to say."""
        # A person's, which may have come or not, over a change that may have come or not.
        ask = s.ask or (value == PERSONS and s.owed and self.on("accepted"))
        s = s._replace(
            out=None,
            earlier=False,
            owed=s.owed or value == OURS,
            read=None,
            raced=False,
            sure=False,
            ask=ask,
        )
        return self._keep(s, out=None)

    def _reads(self, s: State) -> State:
        read = OURS if s.holds in (OURS, SAME) else FOUND if s.holds == FOUND else OTHERS
        s = s._replace(read=read, raced=False)
        s = s._replace(unresolved=s.unresolved and read == OURS)
        if s.owed and read != OURS and (s.idle or self.on("at once")):  # restored, or theirs
            s = self._disarms(s._replace(owed=False, ask=False, back=False))
        elif s.owed and s.back:  # restored, so this is another's: whose, a person says
            s = self._keep(s._replace(ask=True))
        return s

    def _trusts(self, s: State) -> State:
        """Right or not. It ends what is owed, and nothing that is on its way."""
        if not s.idle:
            return s
        coming = OURS in (s.out and s.out.value, s.earlier and s.row.out)
        # Said while something may still arrive, it is asked again once nothing can.
        ask = coming and self.on("asked again")
        s = s._replace(owed=False, ask=ask, armed=False, entry="none", back=False)
        s = s._replace(trusted=not coming)
        if not self.on("apart"):
            s = s._replace(out=None, earlier=False)
            return self._keep(s, out=None)
        return self._keep(s)

    def _writes(self, s: State) -> Iterator[Step]:
        free = s.alone and s.idle and s.out is None and not s.earlier and s.seq < self.messages
        if not free:
            return
        may_store = s.storing or not self.on("stored")
        if s.read == FOUND and not s.owed and may_store:
            # Set by someone else since that reading, it can't be told from this one by anyone.
            holds = OURS if s.holds == SAME else s.holds
            changed = s._replace(
                holds=holds,
                owed=True,
                armed=True,
                entry="armed",
                trusted=False,
                unresolved=True,
                back=False,
            )
            yield "changes it", self._sends(changed, OURS)
        known = s.read == OURS or not self.on("read")
        if s.owed and known and not s.ask:
            yield "restores it", self._sends(s, FOUND)
        if may_store:
            if self.on("disarmed"):
                s = s._replace(entry="none", armed=False)
            yield "a person writes", self._sends(s, PERSONS)

    def _sends(self, s: State, value: str | None) -> State:
        datagram = Datagram(s.run, s.seq + 1, value)
        if value is not None:
            if may_land(s):
                raise Broken("sent while another request may still arrive")
            if s.entry in ("reading", "writing"):
                raise Broken("sent while the gateway is restoring it")
            s = self._keep(s._replace(out=datagram), out=value)
        return s._replace(net=s.net | {datagram}, seq=datagram.seq)

    def _keep(self, s: State, **out: str | None) -> State:
        if not s.storing:
            return s
        now = out.get("out", s.row.out if s.earlier else s.out.value if s.out else None)
        return s._replace(row=Row(s.owed, now, s.armed, s.back, s.ask and self.on("ask stored")))


def _text(d: Datagram) -> str:
    return f"{d.session}.{d.seq} {d.value or 'a cancel'}"


def may_land(s: State, value: str | None = None) -> bool:
    """Whether a write sent before can still reach the pump, whenever that is."""
    coming = [d for d in s.net if any(x.id == d.session and d.seq > x.received for x in s.sessions)]
    if s.queued is not None:
        coming.append(s.queued)
    return any(d.value is not None and value in (None, d.value) for d in coming)


def forgotten(s: State) -> bool:
    """Whether Thermaestro's value is there, or may come, and what is stored says nothing of it."""
    there = s.holds == OURS and not s.trusted
    return (there or may_land(s, OURS)) and not s.row.owed and s.row.out != OURS


class Found(NamedTuple):
    states: list[State]
    """The nearest first."""
    broken: dict[str, list[str]]
    """Each way something broke, with the fewest steps to it."""


def explore(rules: Rules, most: int = 3_000_000, *, all_of_it: bool = True) -> Found:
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
        for part in (rules.world(s), rules.thermaestro(s)):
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
                if forgotten(after):
                    broken.setdefault("forgotten", way(after))
                    continue
                waiting.append(after)
        if len(came) > most:
            raise AssertionError(f"more than {most} states")
    return Found(list(came), broken)


def wander(rules: Rules, seed: int, walks: int, longest: int = 120) -> dict[str, list[str]]:
    """Each way something broke, by chance and far further than `explore` can go. Without "at once",
    "reported" or "accepted" it hardly finds any: that it finds none proves little by itself."""
    rng, broken = random.Random(seed), dict[str, list[str]]()
    rare = {"killed": 0.15, "storage": 0.15, "session": 0.15, "a long": 0.15, "someone": 0.4}
    for _ in range(walks):
        s, way = State(), list[str]()
        for _ in range(longest):
            steps = list[Step]()
            for part in (rules.world(s), rules.thermaestro(s)):
                try:
                    steps.extend(part)
                except Broken as e:
                    broken.setdefault(str(e), list(way))
            if not steps:
                break
            often = [
                next((n for k, n in rare.items() if step.startswith(k)), 1.0) for step, _ in steps
            ]
            step, s = rng.choices(steps, often)[0]
            way.append(step)
            if forgotten(s):
                broken.setdefault("forgotten", way)
                break
        else:
            if (why := settles(s)) is not None:
                broken.setdefault(why, way)
    return broken


def settles(s: State) -> str | None:
    """From here on everything works, and Thermaestro only restores: what is still wrong once that
    has come to an end, if anything."""
    rules = Rules(runs=99, messages=99, others=0)
    likes = (
        "storage works",
        "the gateway",
        "the pump",
        "comes",
        "session",
        "starts, from address 1",
        "hears",
        "reads it",
        "restores it",
        "asks for it",
    )
    for _ in range(60):
        try:
            steps = [*rules.world(s), *rules.thermaestro(s)]
        except Broken as e:
            return str(e)
        found = [
            (n, after)
            for n, like in enumerate(likes)
            for k, after in steps
            if k[: len(like)] == like
        ]
        found = [(n, after) for n, after in found if after != s]
        if not found:
            break
        s = min(found, key=lambda f: f[0])[1]
    if s.out is not None or s.earlier or may_land(s):
        return "a request never over"
    if s.holds == OURS and not s.trusted and not s.ask:
        return "left as Thermaestro changed it"
    return None
