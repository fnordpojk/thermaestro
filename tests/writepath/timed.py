"""The gateway's own code and `core/registers.py` by the clock, to the microsecond.

`loop.py` keeps only what came before what, and `joint.py` steps well past every limit. Neither can
say what is so right at one, nor what something else does while a reading is out. Here a program
writes to the block, to the register beside it and to one far away; readings take a while; some
writes are told of with no time; and things happen right before, at and right after each limit.

What may be done is judged from what was so and when (`Facts`), all of it at once and whatever the
order it was learned in. That is `INVARIANTS.md` put as sums, and nothing of how the code goes about
it. **From when on a reading counts:** a write shows from `SHOWS_US` after it was over, that very
microsecond included.

The steps are plain enough to be given to the C++ gateway as they are (`lines`).
"""

import random
import shutil
import tempfile
import weakref
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

from test_failsafe import LASTING, OFFSET, RIG, THERMAESTRO, A, B, Client, S, arm, asking, make
from test_last_write import write
from test_power_loss import answered, takes
from test_power_loss import says as answers
from test_releasing import ARMED, BLOCK, BLOCKED, ELSE, FREE, block
from test_seen import reads
from thermaestro_gateway import nibe
from thermaestro_gateway import protocol as p
from thermaestro_gateway.engine import DEFAULT_ANSWER_TIMEOUT_US as GIVEN_UP_US
from thermaestro_gateway.failsafe import TRIGGER_US, WITHIN_US

from thermaestro.core import registers as r
from thermaestro.core.registers import By, Reason, Word, learn

SHOWS_US = 10 * S
"""Said here once more, and not taken from either: it is what they are to keep to."""
SILENCE_US = 300 * S
BESIDE, FAR = BLOCK + 1, OFFSET
EPOCH = 1_798_000_000
"""Thermaestro's clock as the gateway's starts: seconds have to be told apart to the microsecond."""
READ, WRITE = nibe.READ_TOKEN, nibe.WRITE_TOKEN
NEVER = -1


class Broken(AssertionError):
    pass


class Illegal(Exception):
    """This step can't be taken there, and nothing has been done."""


class Step(NamedTuple):
    at: int
    what: str
    """`writes`, `answers`, `gives up`, `asks`, `says`, `sets`, `gateway asks`, `gateway writes`,
    `learns` or `nothing`: only time passes."""
    who: str = ""
    register: int = 0
    value: int = 0
    shows: int = 0
    """Of an answer: when the pump does what it accepted. Of what it says: when it looked."""

    def __str__(self) -> str:
        more = " ".join(str(x) for x in self[2:] if x not in ("", 0))
        return f"{self.at / S:.6f} {self.what} {more}".strip()


@dataclass
class Wrote:
    who: str
    register: int
    value: int
    taken: int
    over: int | None = None
    word: Word | None = None
    """None: nobody heard."""

    @property
    def counts(self) -> bool:
        """It may have set something."""
        return self.word is not Word.REFUSED


class Said(NamedTuple):
    register: int
    value: int
    asked: int
    heard: int


@dataclass
class Facts:
    """All that has passed through the gateway."""

    block: bool
    wrote: list[Wrote] = field(default_factory=list)
    said: list[Said] = field(default_factory=list)

    @property
    def own(self) -> Wrote | None:
        return next((w for w in self.wrote if w.who == "own" and w.counts), None)

    def too_soon_after(self, asked: int) -> Wrote | None:
        """A write there or beside it that a reading asked for then may not show."""
        for w in self.wrote:
            near = abs(w.register - BLOCK) <= 1 and w.counts
            if near and (w.over is None or asked < w.over + SHOWS_US):
                return w
        return None

    def may_write(self, *, surely: bool = False) -> bool:
        """The gateway may restore it. `surely`: and has to, as nothing is unclear."""
        own = self.own
        if own is None or own.over is None:
            return False
        line = own.over + (SHOWS_US if self.block else 0)
        here = [s for s in self.said if s.register == BLOCK]
        if any(s.value != BLOCKED and s.asked >= line for s in here):
            return False
        since = [w for w in self.wrote if w.register == BLOCK and w.taken > own.taken]
        if not any(w.counts for w in since):
            return True
        if not self.block:
            return False
        if own.word is Word.ACCEPTED:
            return True
        between = [w for w in since if w.counts or surely]
        first = min((w.taken for w in between), default=None)
        return any(
            s.value == BLOCKED and s.asked >= line and (first is None or s.heard < first)
            for s in here
        )


@dataclass
class Told:
    """All that Thermaestro has learned."""

    own: Wrote | None = None
    own_between: tuple[int, int] = (0, 0)
    """The earliest and the latest that it can have been over, by what was told."""
    said: list[Said] = field(default_factory=list)
    wrote: list[tuple[Wrote, int, bool]] = field(default_factory=list)
    """Each with the latest it can have been over, and whether its time was told."""

    def may_restore(self) -> bool:
        """Whenever its own was over, of the moments that it can have been."""
        return all(self._may_restore(at) for at in self._moments())

    def may_release(self) -> bool:
        """What allows it at most."""
        return all(self._may_release(at) for at in self._moments())

    def _moments(self) -> set[int]:
        """Each that makes a difference."""
        first, last = self.own_between
        limits = [first, last, *(s.asked - SHOWS_US for s in self.said)]
        limits += [over for _, over, _ in self.wrote]
        return {x + d for x in limits for d in (-1, 0, 1) if first <= x + d <= last}

    def _there(self, own_over: int) -> tuple[int, Said] | None:
        """From when on its own shows, and the latest reading: if none contradicts that it is there
        yet."""
        if self.own is None or self.own.over is None or not self.own.counts or not self.said:
            return None
        shows = own_over + SHOWS_US
        if any(s.value != BLOCKED and s.asked >= shows for s in self.said):
            return None
        return shows, max(self.said, key=lambda s: s.asked)

    def _may_restore(self, own_over: int) -> bool:
        there = self._there(own_over)
        if there is None or self.own is None:
            return False
        shows, last = there
        settled = max([shows, *(over + SHOWS_US for _, over, _ in self.wrote)])
        if last.value != BLOCKED or last.asked < settled:
            return False
        if not self.wrote:
            return True
        # Its own has to have come after each, for certain, and they may have set only what is to
        # be restored: else that isn't it any more.
        known = self.own.word is Word.ACCEPTED
        return known and all(over < own_over and w.value == FREE for w, over, _ in self.wrote)

    def _may_release(self, own_over: int) -> bool:
        if self.own is None or self.own.over is None or not self.own.counts:
            return False
        shows = own_over + SHOWS_US
        if any(s.value != BLOCKED and s.asked >= shows for s in self.said):
            return False
        there = self._there(own_over)
        read = there is not None and there[1].value == BLOCKED
        last = there[1].asked if there is not None else NEVER
        if self.own.word is not Word.ACCEPTED and not (read and last >= shows):
            return False
        return all(
            over < own_over or (read and last >= over + SHOWS_US) for _, over, _ in self.wrote
        )

    def has_to_release(self) -> bool:
        accepted = self.own is not None and self.own.word is Word.ACCEPTED
        return accepted and not self.wrote and self.may_release()


def own_directory(run: object) -> Path:
    """Gone with the run: there are many, and the disk has room for so many names only."""
    path = tempfile.mkdtemp(prefix="writepath-")
    weakref.finalize(run, shutil.rmtree, path, ignore_errors=True)
    return Path(path)


def seconds(at: int) -> float:
    return EPOCH + at / S


def heard_of(w: Wrote, told: int, *, timed: bool) -> r.Event:
    """Someone else's write, as whoever tells Thermaestro of it puts it."""
    assert w.over is not None
    over = seconds(w.over) if timed else None
    return r.Written(w.value, r.when_over(over, seconds(told), SHOWS_US / S))


class Timed:
    def __init__(self, *, block_: bool = True) -> None:
        self.facts, self.told = Facts(block_), Told()
        self.steps: list[Step] = []
        self.states: list[str] = []
        """What the gateway had after each, as the C++ one is to have it."""
        self.control = make(own_directory(self) / "failsafe.json")
        self.client = Client(self.control, A, 0, asking(300), LASTING)
        self.rig = Client(self.control, B, 0, LASTING, client=RIG)
        msg = block() if block_ else arm(0, BLOCK, BLOCKED, FREE)
        assert answered(self.client, msg, S) == ARMED
        self.now = self.heard = self.rig_heard = S
        self.holds = {BLOCK: [(0, FREE)], BESIDE: [(0, 7)], FAR: [(0, 7)]}
        """What it says each holds, from when on."""
        self.out: Wrote | None = None
        """A write that the pump has taken, and not answered."""
        self.asked: dict[int, tuple[str, int]] = {}
        """Readings it has taken, and not answered: for whom, and when."""
        self.news: dict[str, Wrote | Said] = {}
        """What Thermaestro hasn't heard yet."""
        self.trying_since: int | None = None
        """When the gateway was first told the time with Thermaestro gone."""
        self.its_reading = 0
        """When the gateway's latest was asked for."""
        self.over = False
        self.record = r.Record()
        for event in (
            r.Read(FREE, seconds(0)),
            r.Arming(0, BLOCKED, FREE),
            r.Armed(0),
            r.Reserved("a", By.SETTING, BLOCKED, "x", block=block_),
            r.HandedOver("a"),
        ):
            self.record = learn(self.record, event)

    # --- What is so ---

    def there(self, register: int, at: int) -> int:
        return [value for since, value in self.holds[register] if since <= at][-1]

    def _holds(self, register: int, value: int, since: int) -> None:
        kept = [x for x in self.holds[register] if x[0] <= since]
        later = [x for x in self.holds[register] if x[0] > since]
        self.holds[register] = [*kept, (since, value), *later]

    def waits(self, token: int) -> bool:
        return self.control.engine.depths().get((nibe.MODBUS40, token), 0) > 0

    @property
    def _asked_for(self) -> bool:
        return any(w.who == "own" for w in self.facts.wrote)

    @property
    def gone(self) -> int:
        """When the gateway begins, as Thermaestro isn't heard any more."""
        return self.heard + SILENCE_US

    # --- One step ---

    def take(self, step: Step) -> None:
        last = self.now if step.what != "learns" else self.now - 1
        if step.at <= last or self.over:
            raise Illegal
        passes = step.what not in ("gives up", "learns")
        if passes and self.out is not None and step.at >= self.out.taken + GIVEN_UP_US:
            raise Illegal
        if any(step.at >= at + GIVEN_UP_US for _, at in self.asked.values()):
            raise Illegal
        if step.what != "learns":
            self.control.tick(step.at)
            if step.at >= self.rig_heard + SILENCE_US // 2:  # it stays connected
                self.rig.send(p.Keepalive(), step.at)
                self.rig_heard = step.at
            if self.trying_since is None and step.at >= self.gone:
                self.trying_since = step.at
        does: dict[str, Callable[[Step], None]] = {
            "writes": self._writes,
            "answers": self._answers,
            "gives up": self._gives_up,
            "asks": self._asks,
            "says": self._says,
            "sets": self._sets,
            "gateway asks": self._gateway_asks,
            "gateway writes": self._gateway_writes,
            "learns": self._learns,
            "nothing": lambda _: None,
        }
        try:
            does[step.what](step)
        except Illegal:
            if step.what == "learns":
                raise
            step = Step(step.at, "nothing")  # the gateway has been told the time
        self.now = step.at
        self.steps.append(step)
        self.states.append(self.state())
        self._left()

    def _who(self, step: Step) -> Client:
        if step.who != "own":
            return self.rig
        if step.at >= self.gone:
            raise Illegal
        self.heard = step.at
        return self.client

    def _writes(self, step: Step) -> None:
        if self.out is not None or self.waits(WRITE):
            raise Illegal
        if step.who == "own" and (self._asked_for or step.register != BLOCK):
            raise Illegal
        self._who(step).send(write(step.value, step.register), step.at)
        takes(self.control, WRITE, step.at)
        self.out = Wrote(step.who, step.register, step.value, step.at)
        self.facts.wrote.append(self.out)

    def _ends(self, at: int, word: Word | None) -> Wrote:
        out, self.out = self.out, None
        if out is None:
            raise Illegal
        out.over, out.word = at, word
        if out.who == "own":
            self.news["answer"] = out
        elif out.register == BLOCK and out.counts:
            self.news[f"write {out.taken}"] = out
        return out

    def _answers(self, step: Step) -> None:
        does = bool(step.value) and step.shows != NEVER
        if does and not step.at <= step.shows <= step.at + SHOWS_US:
            raise Illegal
        out = self._ends(step.at, Word.ACCEPTED if step.value else Word.REFUSED)
        answers(self.control, nibe.WRITE_ANSWER, bytes([step.value]), step.at)
        if does:
            self._holds(out.register, out.value, step.shows)

    def _gives_up(self, step: Step) -> None:
        if self.out is None or step.at < self.out.taken + GIVEN_UP_US:
            raise Illegal
        out = self._ends(step.at, None)
        if step.shows != NEVER:
            self._holds(out.register, out.value, step.at)

    def _asks(self, step: Step) -> None:
        if step.register in self.asked or self.waits(READ):
            raise Illegal
        reads(self._who(step), step.at, step.register)
        takes(self.control, READ, step.at)
        self.asked[step.register] = step.who, step.at

    def _says(self, step: Step) -> None:
        if step.register not in self.asked:
            raise Illegal
        who, asked = self.asked[step.register]
        if not asked <= step.shows <= step.at:
            raise Illegal
        del self.asked[step.register]
        value = self.there(step.register, step.shows)
        payload = step.register.to_bytes(2, "little") + value.to_bytes(4, "little")
        said = Said(step.register, value, asked, step.at)
        self.facts.said.append(said)
        answers(self.control, nibe.READ_ANSWER, payload, step.at)
        if who == "own" and step.register == BLOCK:
            self.news[f"reading {asked}"] = said

    def _sets(self, step: Step) -> None:
        """At its own display: nobody is told."""
        self._holds(BLOCK, step.value, step.at)

    def _gateway_asks(self, step: Step) -> None:
        if not self.waits(READ) or BLOCK in self.asked:
            raise Illegal
        takes(self.control, READ, step.at)
        self.its_reading = step.at
        self.asked[BLOCK] = "gateway", step.at

    def _gateway_writes(self, step: Step) -> None:
        if not self.waits(WRITE) or self.out is not None:
            raise Illegal
        takes(self.control, WRITE, step.at)
        self.over = True
        if (w := self.facts.too_soon_after(self.its_reading)) is not None:
            raise Broken(f"the gateway writes on a reading that may not show {w}")
        if step.at > self.its_reading + WITHIN_US:
            raise Broken("the gateway writes on a reading that is too old")
        if not self.facts.may_write():
            raise Broken("the gateway restores what isn't known to be Thermaestro's")

    def _left(self) -> None:
        """Whether the gateway left it though it was to restore it."""
        assert self.control.failsafe is not None
        known = self.control.failsafe.clients.get(THERMAESTRO)
        reports = list(known.triggered.values()) if known is not None else []
        if not reports or self.over:
            return
        self.over = True
        tried = self.now - (self.trying_since or self.now)
        unclear = reports[0].outcome == p.TriggeredOutcome.NO_ANSWER
        if unclear and tried < TRIGGER_US - S and self.facts.may_write(surely=True):
            raise Broken(f"the gateway leaves what is Thermaestro's, after {tried / S:.6f} s")

    # --- What Thermaestro makes of it ---

    def _learns(self, step: Step) -> None:
        """`value`: 1 where the time of a write is told too."""
        if step.who not in self.news:
            raise Illegal
        found = self.news.pop(step.who)
        if isinstance(found, Said):
            self.told.said.append(found)
            event: r.Event = r.Read(found.value, seconds(found.asked))
        elif found.who == "own":
            assert found.over is not None
            self.told.own = found
            over, latest = seconds(found.over) if step.value else None, step.at + GIVEN_UP_US
            # Without its time: later than the reading it rests on, and that is all.
            self.told.own_between = (found.over, found.over) if step.value else (1, latest)
            at = r.when_over(over, seconds(step.at), SHOWS_US / S)
            event = r.RuledOut("a", at) if found.word is None else r.Answered("a", found.word, at)
        else:
            assert found.over is not None
            timed = bool(step.value)
            latest = found.over if timed else step.at + GIVEN_UP_US
            self.told.wrote.append((found, latest, timed))
            event = heard_of(found, step.at, timed=timed)
        self.record = learn(self.record, event)
        self._judged()

    def _allowed(self, reason: Reason, by: By) -> bool:
        try:
            learn(learn(self.record, r.Due(reason)), r.Reserved("z", by, FREE))
        except r.Unlisted:
            return False
        return True

    def _judged(self) -> None:
        restores = self._allowed(Reason.STOP, By.RESTORE)
        if restores and not self.told.may_restore():
            raise Broken("Thermaestro restores what isn't known to be its own")
        if not restores and self.told.may_restore():
            raise Broken("Thermaestro leaves what is its own")
        if not self.facts.block:
            return
        releases = self._allowed(Reason.MINIMUM, By.RELEASE)
        if releases and not self.told.may_release():
            raise Broken("Thermaestro releases a block that may have ended")
        if not releases and self.told.has_to_release():
            raise Broken("Thermaestro doesn't release its own block")

    # --- For the C++ gateway ---

    def state(self) -> str:
        """What waits for the pump, and what is known of the entry."""
        assert self.control.failsafe is not None
        known = self.control.failsafe.clients.get(THERMAESTRO)
        entry = known.armed.get(0) if known is not None else None  # none while it is at it
        reports = list(known.triggered.values()) if known is not None else []
        entry_is = f"{entry.wrote:d} {entry.activated.value}" if entry is not None else "- -"
        outcome = int(reports[0].outcome) if reports else "-"
        return f"{self.waits(READ):d} {self.waits(WRITE):d} {entry_is} {outcome}"


def lines(timed: Timed) -> list[str]:
    """The run as another gateway can be given it: when, what, by whom, the register, the value; and
    what is so there after it."""
    out = [f"case {'block' if timed.facts.block else 'plain'}"]
    for step, state in zip(timed.steps, timed.states, strict=True):
        if step.what == "learns":
            continue
        value = step.value
        if step.what == "says":
            value = timed.there(step.register, step.shows)
        # Of a change at its display it knows nothing: but it is told the time.
        what = "nothing" if step.what == "sets" else step.what.replace(" ", "_")
        out.append(f"{step.at} {what} {step.who or '-'} {step.register} {value} : {state}")
    return out


# --- Any of them ----------------------------------------------------------------------------


def _times(t: Timed, picks: random.Random) -> int:
    """Right at a limit, or beside it; or some time later."""
    limits = [w.over + SHOWS_US for w in t.facts.wrote if w.over is not None]
    limits += [x for since in t.holds.values() for x, _ in since]
    limits += [t.gone]
    near = [x + d for x in limits for d in (-1, 0, 1) if t.now < x + d < t.now + 12 * S]
    if near and picks.random() < 0.6:
        return picks.choice(near)
    return t.now + picks.choice((1, S // 2, S, 2 * S, 4 * S))


def _any(t: Timed, picks: random.Random) -> Step:
    at = _times(t, picks)
    if t.news and picks.random() < 0.5:
        return Step(t.now, "learns", picks.choice(sorted(t.news)), value=picks.randrange(2))
    if not t._asked_for and t.out is None:
        return Step(at, "writes", "own", BLOCK, BLOCKED)
    if BLOCK in t.asked and t.asked[BLOCK][0] == "gateway" and picks.random() < 0.3:
        # While its reading is out, something else is written somewhere.
        if t.out is not None:
            return Step(at, "answers", value=1, shows=NEVER)
        return Step(at, "writes", "rig", picks.choice((BESIDE, FAR, FAR)), 1)
    kinds = ["asks", "asks", "sets", "writes", "writes", "pause"]
    if t.out is not None:
        kinds += ["answers"] * 4 + ["gives up"]
    kinds += ["says"] * 4 * bool(t.asked)
    kinds += ["gateway asks"] * 6 * t.waits(READ) + ["gateway writes"] * 8 * t.waits(WRITE)
    match picks.choice(kinds):
        case "writes":
            register = picks.choice((BLOCK, BLOCK, BESIDE, FAR))
            return Step(at, "writes", "rig", register, picks.choice((ELSE, BLOCKED, FREE)))
        case "answers":
            shows = picks.choice((NEVER, at, at + S, at + SHOWS_US - 1, at + SHOWS_US))
            word = int(picks.random() < 0.85)
            return Step(at, "answers", value=word, shows=shows if word else 0)
        case "gives up":
            assert t.out is not None
            at = t.out.taken + GIVEN_UP_US
            return Step(at, "gives up", shows=picks.choice((NEVER, 0)))
        case "asks":
            return Step(at, "asks", picks.choice(("own", "rig")), BLOCK)
        case "says" if t.asked:
            register = picks.choice(sorted(t.asked))
            looked = picks.choice((t.asked[register][1], at))
            return Step(at, "says", "", register, shows=looked)
        case "sets":
            return Step(at, "sets", value=picks.choice((ELSE, BLOCKED)))
        case "pause" if t.out is None and not t.asked and t.now < t.gone - 20 * S:
            return Step(t.gone - picks.choice((1, S, 5 * S, 9 * S)), "nothing")
        case "gateway asks" | "gateway writes" as what:
            return Step(at, what)
    raise Illegal


def run(steps: list[Step], *, block_: bool) -> Timed:
    timed = Timed(block_=block_)
    for step in steps:
        timed.take(step)
    return timed


def tried(seed: int, most: int = 40, *, hurry: bool = False) -> tuple[Timed, str | None]:
    """Some steps, and how they broke something. `hurry`: Thermaestro is always gone soon."""
    picks = random.Random(seed)
    timed = Timed(block_=picks.random() < 0.6)
    first: list[Step] = []
    if hurry or picks.random() < 0.5:  # Thermaestro is gone soon, and the gateway's part begins
        over, gone = 2 * S, S + 1 + SILENCE_US
        shows = picks.choice((NEVER, over, over + SHOWS_US))
        first = [
            Step(S + 1, "writes", "own", BLOCK, BLOCKED),
            Step(over, "answers", value=1, shows=shows),
            Step(gone - picks.choice((1, S, 5 * S, 9 * S)), "nothing"),
        ]
    for _ in range(4 * most):
        if len(timed.steps) >= most or timed.over:
            break
        try:
            step = first.pop(0) if first else _any(timed, picks)
            timed.take(step)
        except Illegal:
            continue
        except Broken as e:
            return _ended(timed, step), str(e)
    return timed, None


def _ended(timed: Timed, step: Step) -> Timed:
    """With the step that broke something, if it came no further than that."""
    if not timed.steps or timed.steps[-1] is not step:
        timed.steps.append(step)
    return timed


def breaks(steps: list[Step], *, block_: bool) -> tuple[str, list[Step]]:
    """What those break, and the ones that were taken until then."""
    timed = Timed(block_=block_)
    for step in steps:
        try:
            timed.take(step)
        except Broken as e:
            return str(e), _ended(timed, step).steps
        except Illegal:
            break
    return "", timed.steps


def fewest(steps: list[Step], why: str, *, block_: bool) -> list[Step]:
    """Of those, the ones it takes to break the same."""
    kind = why[:45]
    shorter = True
    while shorter:
        shorter = False
        # Two at a time as well: what is asked has to be answered.
        pairs = [(n, m) for n in range(len(steps)) for m in range(n, min(n + 8, len(steps)))]
        for n, m in reversed(pairs):
            less = [x for i, x in enumerate(steps) if i not in (n, m)]
            what, taken = breaks(less, block_=block_)
            if what[:45] == kind:
                steps, shorter = taken, True
                break
    return steps
