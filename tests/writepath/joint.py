"""The same steps taken by the model (`loop.py`) and by what it is a model of: the gateway's own
code and `core/registers.py` together, each with a clock. After each step the two are to agree: on
what the gateway holds and goes by, and on all that Thermaestro knows and may do.

The model says what happens and what the device holds. Everything else is found out twice. It has no
times, so here each step is given the least convenient one: the device answers as late as it may,
and what is read before a write shows is read right before it does.

What isn't tried here, `CANT`, is what a step can't be made of without reaching into the gateway.
"""

import random
from dataclasses import replace
from typing import Any

from test_failsafe import RIG, THERMAESTRO, A, B, Client, S, asking, make
from test_last_write import write
from test_power_loss import answered, takes
from test_power_loss import says as answers
from test_releasing import BLOCK, RELEASE
from test_seen import reads
from thermaestro_gateway import nibe
from thermaestro_gateway import protocol as p
from thermaestro_gateway.engine import DEFAULT_ANSWER_TIMEOUT_US
from thermaestro_gateway.failsafe import SHOWS_US, Activated, FailsafeTimeout

from thermaestro.core import registers as r
from thermaestro.core.registers import By, Outcome, Record, Word, learn, when_over
from writepath.loop import FIRST, FOUND, Rules, World, follow
from writepath.timed import own_directory

BOUNDS: dict[str, Any] = {
    **{"others": 2, "persons": 1, "values": (FIRST,)},
    **{"block": True, "lags": True},
}
CANT = (
    "a person says",  # nothing of it reaches the gateway, but for a disarming
    "disarms",
    ", and the pump says so",  # the gateway's write has to follow its reading within a second
    "what came of them",  # power lost between two writes to the disk
)
ROUTE = "someone writes"
OUTCOMES = {
    p.TriggeredOutcome.RESTORED: Outcome.RESTORED,
    p.TriggeredOutcome.SKIPPED: Outcome.SKIPPED,
    p.TriggeredOutcome.NO_ANSWER: Outcome.UNCLEAR,
    p.TriggeredOutcome.UNVERIFIED: Outcome.UNVERIFIED,
}
ANSWERS_IN = 4 * S
"""As late as it does without being given up on."""
TTL_MS = 40_000
READ, WRITE = nibe.READ_TOKEN, nibe.WRITE_TOKEN


class Differ(AssertionError):
    pass


class Joint:
    def __init__(self, **bounds: Any) -> None:
        self.rules = Rules(**{**BOUNDS, **bounds})
        self.w = World()
        self.names: list[str] = []
        self.state = own_directory(self) / "state.json"
        self.now = S  # by Thermaestro's clock, and the gateway's is another since it has started
        self.boot = 0
        self.control = make(self.state)
        self.record = learn(Record(), r.Started(0))
        self.port = 0
        self.client = self._session(THERMAESTRO)
        self.shows = 0  # from when on nothing accepted is yet to show
        self.at = self.over = when_over(0, 0, 0)
        self.word = Word.ACCEPTED

    # --- The pump, and the gateway's clock ---

    @property
    def clock(self) -> int:
        return self.now - self.boot

    @property
    def failsafe(self) -> FailsafeTimeout:
        assert self.control.failsafe is not None
        return self.control.failsafe

    def _session(self, who: bytes) -> Client:
        """From another port each time, so that what the last one had sent may still come."""
        self.port = (self.port + 1) % 2
        address = (A[0], 40010 + self.port) if who == THERMAESTRO else B
        lasting = p.Option.u16(p.Tag.LEASE_S, 600)
        return Client(self.control, address, self.clock, asking(300), lasting, client=who)

    def _waits(self, token: int) -> bool:
        return self.control.engine.depths().get((nibe.MODBUS40, token), 0) > 0

    def _reads(self, holds: int) -> None:
        assert self._waits(READ), "nothing is to be read"
        takes(self.control, READ, self.clock)
        self.now += 1000
        payload = BLOCK.to_bytes(2, "little") + (holds & 0xFFFF_FFFF).to_bytes(4, "little")
        answers(self.control, nibe.READ_ANSWER, payload, self.clock)

    def _takes(self) -> None:
        assert self._waits(WRITE), "nothing is to be written"
        takes(self.control, WRITE, self.clock)

    def _over(self, answer: bytes | None, *, shown: bool = True) -> None:
        """The pump answers what it took, or never does."""
        if answer is None:
            self.now += DEFAULT_ANSWER_TIMEOUT_US
            self.control.tick(self.clock)
        else:
            self.now += ANSWERS_IN
            answers(self.control, nibe.WRITE_ANSWER, answer, self.clock)
        self._is_over(shown=shown)

    def _is_over(self, *, shown: bool) -> None:
        self.over = when_over(self.now / S, self.now / S, SHOWS_US / S)
        self._shows_by(self.now + SHOWS_US)
        if not shown:
            self.now += SHOWS_US - 2 * S

    def _starts_again(self, before: bytes | None = None, *, empty: bool = False) -> None:
        """The gateway, with what its disk has: or had `before`, as it hadn't stored any more."""
        if before:
            self.state.write_bytes(before)
        if empty or before == b"":
            self.state.unlink(missing_ok=True)
        self.boot = self.now
        self.control = make(self.state)
        first = DEFAULT_ANSWER_TIMEOUT_US + SHOWS_US
        self._shows_by(self.now + first)

    def _shows_by(self, at: int) -> None:
        """Whoever goes by the latest of what they know goes by this. Where the device has something
        yet to do, it does it before that: no time passes until then."""
        self.shows = max(self.shows, at)
        if self.then.late is None:
            self.now = max(self.now, self.shows + S)

    def _stored(self) -> bytes:
        return self.state.read_bytes() if self.state.exists() else b""

    # --- One step ---

    def learns(self, *events: r.Event) -> None:
        for event in events:
            self.record = learn(self.record, event)

    def step(self, name: str) -> None:
        assert name in names(self), f"{name!r} can't be next"
        self.names.append(name)
        self.then = follow(self.rules, name, start=self.w)
        self.now += 1000
        there = self.failsafe.clients.get(THERMAESTRO)
        if there is not None and self.clock - there.heard_us < there.failsafe_us:
            self.control.tick(self.clock)  # as it does all the time
        self._does(name)
        self.w = self.then
        self._agree()

    def _does(self, name: str) -> None:
        w, now = self.w, self.now / S
        if name.startswith("the gateway"):
            self._gateway(name)
        elif name.startswith(("the device does", "the device never does")):
            self.now = self.shows + S
        elif name.startswith(("the device", f"{FIRST} never", f"{FOUND} never", "3 never")):
            self._device(name)
        elif name.startswith("someone writes"):
            self.now += 2 * DEFAULT_ANSWER_TIMEOUT_US  # or it may have been on its way already
            self._session(RIG).send(write(1, BLOCK), self.clock)
            self._takes()
            self._over(b"\x01")
            self.learns(r.Written(1, self.over))
        elif name.startswith("someone sets"):
            pass
        elif name in ("killed", "its session is over"):
            if name == "killed":
                self.learns(r.Started(now))
        elif name in ("starts", "connects"):
            if name == "starts":
                self.learns(r.Started(now))
            self.learns(r.Reconnected(now))
            self.client = self._session(THERMAESTRO)
        elif name == "hears its answer":
            self.learns(r.Answered("x", self.word, self.at))
        elif name == "hears that it is over":
            # When it was over, nobody has said: before now.
            self.at = when_over(now, now, SHOWS_US / S)
            self.learns(r.RuledOut("x", self.at))
            self._shows_by(round(self.at.shows * S))
        elif name == "hears that all are armed":
            self.learns(r.AllArmed(now))
        elif name.startswith("hears the report"):
            (said,) = self.failsafe.reports(THERMAESTRO, self.clock)
            over = (said.triggered_us + self.boot) / S if said.triggered_us else None
            at = when_over(over, now, SHOWS_US / S)
            self.learns(r.Reported(1, OUTCOMES[p.TriggeredOutcome(said.outcome)], at))
            self._shows_by(round(at.shows * S))
        elif name == "reads it":
            reads(self.client, self.clock, BLOCK)
            taken = self.now / S
            self._reads(w.holds)
            self.learns(r.Read(w.holds, taken))
        elif name.startswith("it is due"):
            self.learns(r.Due(next(x for x in r.Reason if x.value == name.split(": ")[1])))
        elif name.startswith("sends"):
            self._sends(name)
        elif name.startswith(("arms", "acknowledges")):
            self._asks(name)
        else:
            raise NotImplementedError(name)

    def _sends(self, name: str) -> None:
        value = int(name.split()[1])
        by = next(x for x in By if name.split(" for ")[1].split(",")[0] == x.value)
        setting = ("offset", True) if by is By.SETTING else ("", False)
        self.learns(r.Reserved("x", by, value, *setting))
        self.at = when_over(self.now / S, self.now / S, 0)
        if name.endswith("killed first"):
            self.learns(r.Started(self.now / S))
            return
        self.learns(r.HandedOver("x"))
        if self.then.coming is not None:
            request = p.Request(
                id=70,
                address=nibe.MODBUS40,
                token=WRITE,
                flags=p.RequestFlag.EXPECT_ANSWER,
                ttl_ms=TTL_MS,
                frame=nibe.write_request(BLOCK, value & 0xFFFF),
            )
            self.client.send(request, self.clock)
            assert self._waits(WRITE)

    def _asks(self, name: str) -> None:
        """Of the gateway: and what it answers is learned, unless that isn't heard."""
        if name.startswith("arms"):
            restore = next(e.restore for e in self.then.record.entries)
            assert isinstance(restore, int)
            self.learns(r.Arming(1, FIRST, restore))
            if name.endswith("comes of it"):
                return
            frame = nibe.write_request(BLOCK, restore & 0xFFFF)
            msg: p.Message = p.Arm(
                id=80,
                entry=1,
                width=2,
                register=BLOCK,
                expected=FIRST & 0xFFFF,
                frame=frame,
                options=(RELEASE,),
            )
            said: r.Event = r.Armed(1)
        else:
            msg = p.AckTriggered(id=90, entry=1)
            said = r.Acknowledged(1)
        result, detail = answered(self.client, msg, self.clock)
        if result == p.ArmResult.REFUSED:
            raise Differ(f"refused: {p.ArmRefusal(detail).name}")
        if name.endswith("isn't heard"):
            return
        if isinstance(said, r.Acknowledged):
            said = r.Acknowledged(1, armed=result == p.ArmResult.ARMED)
        self.learns(said)

    def _device(self, name: str) -> None:
        if "never reaches it" in name:
            self.now += (TTL_MS + 1000) * 1000
            self.control.tick(self.clock)
            assert not self._waits(WRITE)
            self.at = when_over(self.now / S, self.now / S, 0)  # it never had it
            return
        before = self._stored()
        self._takes()
        shown = self.then.late is None
        self.word = Word.REFUSED if "refused" in name else Word.ACCEPTED
        if name.endswith("loses power first"):
            self._is_over(shown=shown)
            self._starts_again(before)
        elif name.endswith("hears no answer"):
            self._over(None, shown=shown)
        else:
            self._over(b"\x00" if self.word is Word.REFUSED else b"\x01", shown=shown)
        self.at = self.over

    def _gateway(self, name: str) -> None:
        if "triggers" in name:
            for _ in range(2000):  # until its client has been silent long enough
                self.control.tick(self.clock)
                if self._waits(READ):
                    return
                self.now += S
            raise Differ("it triggers nothing")
        if "reads for" in name:
            self._reads(self.w.holds)
            if self.then.entries[0].done:  # no write to come, so what it says is of now
                self._is_over(shown=True)
        elif "hears no answer for" in name:
            takes(self.control, READ, self.clock)
            self.now += DEFAULT_ANSWER_TIMEOUT_US
            self.control.tick(self.clock)
        elif "hands over" in name:
            self._takes()
        elif "writes for" in name:
            shown = self.then.late is None
            if name.endswith("loses power first"):
                before = self._stored()
                self._takes()
                self._is_over(shown=shown)
                self._starts_again(before)
                return
            self._over(b"\x01", shown=shown)
            if name.endswith("loses power"):
                self._starts_again()
        elif name == "the gateway loses all it had":
            self._starts_again(empty=True)
        elif name == "the gateway loses power":
            self._starts_again()
        else:
            raise NotImplementedError(name)

    # --- What the two make of it ---

    def _agree(self) -> None:
        for what, model, real in (
            ("the gateway's entry", self._entry_modeled(), self._entry()),
            *(
                (f"Thermaestro's {n}", a, b)
                for (n, a), (_, b) in zip(
                    known(self.w.record).items(), known(self.record).items(), strict=True
                )
            ),
        ):
            if model != real:
                raise Differ(f"{what}: by the model {model}, in fact {real}, after {self.names}")

    def _entry_modeled(self) -> object:
        if not self.w.entries:
            return None
        (e,) = self.w.entries
        state = "done" if e.done else e.state
        if e.done:
            return state, OUTCOMES_BACK[Outcome(e.state)]
        busy = state in ("reading", "writing", "taken")
        return state, e.wrote, e.activated, e.written and not busy

    def _entry(self) -> object:
        """What the gateway has of it, and what it is at."""
        found = self.failsafe
        clients = [known for who, known in found.clients.items() if who == THERMAESTRO]
        reports = found.reports(THERMAESTRO, self.clock)
        if found._current is not None:
            entry = found._current[1]
            assert found._pending is not None
            token = READ if found._pending[1] == "read" else WRITE
            waits = {READ: "reading", WRITE: "writing"} if self._waits(token) else {WRITE: "taken"}
            state = waits[token]
        elif clients and 1 in clients[0].armed:
            state, entry = "armed", clients[0].armed[1]
        elif reports:
            return "done", p.TriggeredOutcome(reports[0].outcome)
        else:
            return None
        return state, entry.wrote, entry.activated is not Activated.NO, bool(reports)


OUTCOMES_BACK = {mine: its for its, mine in OUTCOMES.items()}


def known(record: Record) -> dict[str, object]:
    """All of it that anything is decided by."""
    owed = record.owed
    return {
        "reading since": record.read_since,
        "value": record.value if record.read_since else None,
        "wait": record.waits_for,
        "wait to release": record.release_waits_for,
        "right to release": record.protective,
        "question": record.ask,
        "delivery": record.delivery and replace(record.delivery, after=0),
        "entries": record.entries,
        "values to restore": owed and owed.ours,
        "value to restore it to": owed and owed.restore,
        "knowledge of the activation": owed and [c.value for c in owed.releasable],
        "doubt": owed and (owed.doubtful, owed.outdated, owed.due),
    }


def can(name: str) -> bool:
    return not any(x in name for x in CANT)


def names(joint: Joint) -> list[str]:
    """Those that can be next, each once."""
    steps = [name for part in joint.rules.steps(joint.w) for name, _ in part]
    sent = joint.w.coming is not None  # the gateway hands over what waits in turn
    # And withdraws it, once that port of its client's is in another session.
    waits = joint._waits(WRITE) or joint.w.late is not None
    # A write of its own it gives up on within seconds, waiting or taken: no time passes until then.
    at_it = any(e.state in ("reading", "writing", "taken") for e in joint.w.entries)
    return [
        x
        for x in dict.fromkeys(steps)
        if can(x)
        and not (sent and x.startswith(ROUTE))
        and (waits or not x.startswith("the device"))
        and not (at_it and x == "hears that it is over")
    ]


def taken(*steps: str, **bounds: Any) -> Joint:
    joint = Joint(**bounds)
    for name in steps:
        joint.step(name)
    return joint


def tried(seed: int, start: tuple[str, ...], length: int) -> tuple[list[str], str] | None:
    """Steps at random from there on. Where the two differ, the fewest of them that show it."""
    picks = random.Random(seed)
    joint = Joint()
    try:
        for name in start:
            joint.step(name)
        for _ in range(length):
            joint.step(picks.choice(names(joint)))
    except Differ as e:
        return fewest(joint.names, str(e))
    return None


def _differs(steps: list[str]) -> str | None:
    try:
        taken(*steps)
    except Differ as e:
        return str(e)
    except AssertionError:  # one of these can't be there without what was left out
        return None
    return None


def fewest(steps: list[str], why: str) -> tuple[list[str], str]:
    shorter = True
    while shorter:
        shorter = False
        for n in reversed(range(len(steps))):
            less = steps[:n] + steps[n + 1 :]
            if (found := _differs(less)) is not None:
                steps, why, shorter = less, found, True
    return steps, why
