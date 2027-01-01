"""The fail-safe timeout: restore what an offline client changed (docs/gateway-protocol.md §15).

An authenticated client arms entries: a register, the value it wrote, and the write that
restores the register's earlier value. Each client is known by the id it gives in HELLO,
the same across its sessions, and has its own entries, its own timeout and its own
reports. Once no session of a client has said anything for its timeout, each of its armed
entries is triggered in turn: the gateway reads the register, and only where it still holds
what the client wrote does it send the write. Someone who changed it meanwhile is never
written over. Each entry triggers once; what came of it is stored until that client
acknowledges it.

That the register holds the entry's value doesn't say that the client wrote it: it may never
have got to send it, or have restored the register since, and someone chosen the same. So each
entry remembers whether the last write to its register that passed through the gateway was its
client's, of its value. Where it wasn't, the entry is reported as `NO_ANSWER`, with nothing
written: whose the value is, the client has to find out. The same where the pump has said since
that the register held another value: read by anyone, or pushed. That holds until the pump is
handed the write: one that waits is withdrawn.

**An entry that only releases a block** (`Entry.release`) is another matter: left there, a block
does harm. The gateway releases one that its client has activated, until the pump says that the
register held another value, though it can't tell whose it is by now. That it was activated, the
pump has said: by accepting its client's write, or, where that wasn't heard, by holding that value
once the write could show, with no other write or value in between. It takes no answer of the
pump's for it: it reads what came of it, and tries again, ever less often, until the register holds
something else. One attempt at a time, each in its turn, so that a register that never answers
keeps no other waiting for long.

**It is the client's again once a session of the client is heard.** From then on nothing is written:
what the pump hasn't taken is withdrawn. Where it has taken the write, that can't be stopped: until
it is over, the entry is counted neither as armed nor as reported, and can't be armed, disarmed or
acknowledged. If anything was written and not read as released, the entry has a report
(`UNVERIFIED`), and is the client's once it has acknowledged that; the entry is armed all the while,
and if the client is gone again the gateway goes on.

**What a write has done shows only a while after it was accepted** (`SHOWS_US`). What is read before
that tells neither that a block was activated nor that it has ended, and nothing is written on it if
someone else's write was that recent. And the report of a release is of when its write was over, not
of when the pump took it: what was read in between says nothing of it.

It is a client of the engine like any other: its reads and writes wait in the same
queues, and a write waits for the one in flight. It is sent only within `WITHIN_US` of the
reading it rests on, and only if no other write to the register has passed through the
gateway since: otherwise the register is read again.

There is no I/O here but the state file. An answer about an entry, and a granted timeout,
is given only once the file is known to have just what is held here: what is confirmed outlasts
a loss of power. A save that failed once the file was being replaced leaves it unknown which of
the two the disk has, and so does a file that can't be read: then nothing is confirmed.
"""

import contextlib
import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any

from thermaestro_gateway import nibe
from thermaestro_gateway import protocol as p
from thermaestro_gateway.engine import DEFAULT_ANSWER_TIMEOUT_US, Engine, Passed, Queued

log = logging.getLogger(__name__)

ENTRIES = 16
MAX_CLIENTS = 4
"""Clients holding entries or reports at once."""
SILENCE_S = (300, 900, 7200)  # minimum, default, maximum
SAVE_EVERY_US = 600_000_000
"""How often what nobody waits for is saved, at most."""
SAVE_AGAIN_US = 10_000_000
"""How soon after it couldn't be saved it is tried again, or read again after it couldn't be."""
SHOWS_US = 10_000_000
"""How long after the pump has answered a write, or that was given up on, it may still show what was
there before. Not measured yet: taken to be long."""
RELEASE_AGAIN_US = (SHOWS_US, 900_000_000)
"""How soon a block is looked at again: at first, and at most. Twice as long after each time."""
REPORT_KEPT_US = 30 * 24 * 3600 * 1_000_000
"""A report no session of its client acknowledges is dropped after this long."""
TRIGGER_US = 60_000_000
"""How long an entry is tried, reading again as often as that takes."""
WITHIN_US = 5_000_000
"""From when the pump is asked what the register holds until it is sent the write that rests
on its answer, at most. A change at the pump's own display in between can't be seen, so it is
kept short."""
FIRST_ID = 0x8000_0000
"""Its own request ids, apart from any client's (they never share an outbox)."""


_NOT_IN_TIME = (
    (p.Stage.DROPPED, p.DropReason.EXPIRED),
    (p.Stage.DROPPED, p.DropReason.CANCELED),
)
"""The fates of a write that never went out, as its reading had grown too old."""


class StateFileError(Exception):
    """The state file isn't in the form this gateway writes. It is refused, not loaded as
    holding nothing: what it holds may still be to restore or to report."""


class Activated(Enum):
    """Whether a block of its client's was there, and how that is known."""

    NO = "no"
    ACCEPTED = "accepted"
    """The pump accepted its client's write."""
    READ = "read"
    """Nobody heard what it answered. Once that write could show, it said the block was there."""


@dataclass(frozen=True, slots=True)
class Entry:
    number: int
    width: int
    register: int
    expected: int
    frame: bytes
    wrote: bool = field(default=False, compare=False)
    """The last write to its register that the gateway passed on, and that wasn't refused, was
    its client's, of this value."""
    wrote_before: bool = field(default=False, compare=False)
    """The same before the one under way, should that be refused."""
    under_way: int = field(default=0, compare=False)
    """Writes to its register that the pump may have taken, and hasn't answered."""
    over_us: int = field(default=0, compare=False)
    """When the last one that may have set something was over: what the pump looked at before that
    may be from before it."""
    release: bool = False
    """It blocks something, and to restore it only releases that."""
    activated: Activated = field(default=Activated.NO, compare=False)
    """Of a block: it was, and the pump has said of no other value that it was there since."""
    shows_us: int = field(default=0, compare=False)
    """Of a block: from when on its client's latest write of it can't but show. What the pump looked
    at before that tells nothing of it."""
    recent: bool = field(default=False, compare=False)
    """That wasn't yet, as far as is stored."""
    tries: int = field(default=0, compare=False)
    """How often it has been tried to release it since its client was heard."""
    next_us: int = field(default=0, compare=False)
    """Not before this, again."""

    @property
    def may_write(self) -> bool:
        """What is there, if it is this value, is to be restored."""
        return self.wrote or (self.release and self.activated is not Activated.NO)


@dataclass(slots=True)
class Said:
    """What the pump has said that a register held."""

    value: int = 0
    size: int = 0
    """The first value, and its bytes. 0: none."""
    differs: int = 0
    """The bits in which any other differed from that."""
    before: int = 0
    """The most bytes it said before any write to it."""

    def add(self, value: bytes, *, before: bool) -> None:
        held, size = int.from_bytes(value, "little"), min(self.size, len(value))
        self.differs |= (held ^ self.value) & _mask(size)
        if len(value) > self.size:
            self.value, self.size = held, len(value)
        if before:
            self.before = max(self.before, len(value))

    def another_than(self, entry: "Entry") -> bool:
        size = min(self.size, entry.width)
        return bool(((self.value ^ entry.expected) | self.differs) & _mask(size))


@dataclass(slots=True)
class Meanwhile:
    """What was learned of a register while it couldn't be read what entries there are."""

    early: Said = field(default_factory=Said)
    """So soon after the start that a write from right before it may not have shown."""
    said: Said = field(default_factory=Said)
    """After that."""
    passed: bool = False
    """A write to it has passed, and wasn't refused."""
    under_way: int = 0
    over_us: int = 0


@dataclass(frozen=True, slots=True)
class Outcome:
    entry: int
    outcome: p.TriggeredOutcome
    register: int
    read: int = 0
    triggered_us: int = 0
    stored_us: int = 0
    """When it was stored, on this boot's clock: a reboot counts its age from the boot."""


@dataclass(slots=True)
class Client:
    failsafe_us: int
    heard_us: int
    armed: dict[int, Entry] = field(default_factory=dict)
    triggered: dict[int, Outcome] = field(default_factory=dict)

    @property
    def holds(self) -> bool:
        return bool(self.armed or self.triggered)


Submit = Callable[[object, p.Request, int], None]

CLIENT_ID_BYTES = 16
"""The size of the CLIENT_ID option a client says who it is with."""
U16, U32 = 0xFFFF, 0xFFFF_FFFF
CLIENT_KEYS = frozenset({"id", "failsafe_s", "armed", "triggered"})
ENTRY_KEYS = frozenset(
    {
        *("number", "width", "register", "expected", "frame"),
        *("wrote", "release", "activated", "recent"),
    }
)
OUTCOME_KEYS = frozenset({"entry", "outcome", "register", "read"})


def _refused(path: Path, why: str) -> StateFileError:
    return StateFileError(
        f"the state file {path} isn't in this gateway's form: {why}."
        " Convert it, or remove it once nothing it holds is needed"
    )


def _keys(path: Path, what: str, found: object, expected: frozenset[str]) -> dict[str, Any]:
    """`found`, a dict with exactly these keys, or StateFileError naming what differs."""
    if not isinstance(found, dict):
        raise _refused(path, f"{what} isn't an object")
    if set(found) != expected:
        raise _refused(
            path,
            f"{what} has {', '.join(sorted(found)) or 'nothing'},"
            f" not {', '.join(sorted(expected))}",
        )
    return found


def _list(path: Path, what: str, found: object) -> list[Any]:
    if not isinstance(found, list):
        raise _refused(path, f"{what} isn't a list: {found!r}")
    return found


def _int(path: Path, what: str, found: object, low: int, high: int) -> int:
    """A whole number from `low` to `high`: what the gateway could have stored, and can send."""
    if not isinstance(found, int) or isinstance(found, bool):
        raise _refused(path, f"{what} isn't a whole number: {found!r}")
    if not low <= found <= high:
        raise _refused(path, f"{what} isn't from {low} to {high}: {found}")
    return found


def _bool(path: Path, what: str, found: object) -> bool:
    if not isinstance(found, bool):
        raise _refused(path, f"{what} isn't true or false: {found!r}")
    return found


def _activated(path: Path, what: str, found: object) -> Activated:
    try:
        return Activated(found)
    except ValueError:
        raise _refused(path, f"{what} isn't one of its values: {found!r}") from None


def _hex(path: Path, what: str, found: object) -> bytes:
    if isinstance(found, str):
        with contextlib.suppress(ValueError):
            return bytes.fromhex(found)
    raise _refused(path, f"{what} isn't bytes as hex: {found!r}")


class FailsafeTimeout:
    def __init__(self, engine: Engine, now_us: int, *, state: Path | None = None) -> None:
        """Raises StateFileError for a state file that isn't in this gateway's form."""
        self._engine = engine
        self._submit: Submit = engine.submit
        engine.on_write = self._passed
        engine.on_value = self._seen
        self.clients: dict[bytes, Client] = {}
        self._queue: list[tuple[bytes, Entry]] = []
        self._current: tuple[bytes, Entry] | None = None
        self._pending: tuple[int, str] | None = None
        """The request in flight for the current entry: its id, and "read" or "write"."""
        self._until_us = 0
        """When the current entry is given up on."""
        self._asked_us = 0
        """When the pump was asked for the current entry's latest reading."""
        self._disturbed = False
        """Another write to its register has passed through since it was asked for."""
        self._others = dict[int, int]()
        """When the last write of someone else's to each register was over, if not long ago."""
        self._just_triggered: list[tuple[bytes, Outcome]] = []
        self._next_id = FIRST_ID
        self._state = state
        self._dirty = False
        """The file may differ from what is held here."""
        self._failed = False
        """The latest save did."""
        self._saved_us = self._read_us = now_us
        self._started_us = now_us
        self._disk: str | None = None
        """What the file is known to have, through a loss of power too. None: that isn't known."""
        self._unread = False
        """There is a file, and it couldn't be read. It isn't written over: it is tried again."""
        self._meanwhile = dict[int, Meanwhile]()
        """What was learned since then, by register: the entries are to be told of it."""
        if state is not None:
            self._load(state, now_us)

    @property
    def _all_shows_us(self) -> int:
        """From when on also what the pump had taken right before the start can't but show."""
        return self._started_us + DEFAULT_ANSWER_TIMEOUT_US + SHOWS_US

    @property
    def established(self) -> bool:
        """The file is known to have just what is held here."""
        return self._state is None or (not self._unread and self._disk == self._body())

    # --- the client ----------------------------------------------------------------------

    def grant(
        self, client: bytes, asked_s: int, asked_entries: int, now_us: int
    ) -> tuple[int, int] | None:
        """The timeout and entries granted to a session of `client`; None when the gateway
        already holds entries for as many other clients as it can. Another timeout is granted
        only once it is stored, and else the one before. None too where neither is known to be
        what the file has (`established`)."""
        low, _, high = SILENCE_S
        seconds = min(max(asked_s, low), high)
        known = self.clients.get(client)
        if known is None:
            if self._holding(client) >= MAX_CLIENTS:
                log.warning("fail-safe timeout: entries are held for %d other clients", MAX_CLIENTS)
                return None
            else:
                known = self.clients[client] = Client(seconds * 1_000_000, now_us)
        before, known.failsafe_us = known.failsafe_us, seconds * 1_000_000
        if not self.established and not self.save(now_us):
            known.failsafe_us = before
            if not self.established:
                return None
            seconds = before // 1_000_000
        return seconds, min(max(asked_entries, 0), ENTRIES)

    def counts(self, client: bytes) -> tuple[int, int]:
        """What the gateway holds for `client`: entries armed, and reports not acknowledged. One
        that has both is counted as reported, and one being triggered as neither."""
        known = self.clients.get(client)
        if known is None:
            return 0, 0
        return len(known.armed.keys() - known.triggered.keys()), len(self._told(client, known))

    def _told(self, client: bytes, known: Client) -> list[Outcome]:
        """The reports it is to know of: not of an entry being triggered, whose outcome is open."""
        current = self._current
        busy = current[1].number if current is not None and current[0] == client else None
        return [o for n, o in sorted(known.triggered.items()) if n != busy]

    def heard(self, client: bytes, now_us: int) -> None:
        """A session of `client` spoke: its timeout starts again, and its entries are its own to
        restore. No more of them is triggered, nor one again. One being triggered now is finished,
        unless it is a block, and the pump hasn't taken its release."""
        known = self.clients.get(client)
        if known is None:
            return
        known.heard_us = now_us
        self._hand_over(client, known, now_us)
        left = [e for c, e in self._queue if c == client]
        if left:
            log.info("fail-safe timeout: the client is back, %d entries left armed", len(left))
            self._queue = [(c, e) for c, e in self._queue if c != client]
        for number, entry in known.armed.items():
            if entry.tries:
                known.armed[number] = replace(entry, tries=0, next_us=0)

    def _hand_over(self, client: bytes, known: Client, now_us: int) -> None:
        if self._current is None or self._pending is None:
            return
        whose, entry = self._current
        if whose != client or not entry.release:
            return
        request, step = self._pending
        withdrawn = self._engine.cancel(self, request, now_us)
        if step == "write" and not withdrawn:
            return  # the pump has it
        self._current = self._pending = None
        known.armed[entry.number] = replace(entry, tries=0, next_us=0)

    def arm(self, client: bytes, msg: p.Arm, entries: int, failsafe_s: int, now_us: int) -> p.Armed:
        """`entries` and `failsafe_s` as granted to the session."""
        refusal = self._refusal(msg, entries) or self._triggered(client, msg.entry)
        known = self.clients.get(client)
        if refusal is None and not self._occupies(client) and self._holding(client) >= MAX_CLIENTS:
            refusal = p.ArmRefusal.NO_ROOM
        if refusal is not None:
            return p.Armed(entry=msg.entry, result=p.ArmResult.REFUSED, detail=refusal, id=msg.id)
        if known is None:  # it held nothing, and was forgotten while its session lasted
            known = self.clients[client] = Client(failsafe_s * 1_000_000, now_us)
        before = known.armed.get(msg.entry)
        asked = p.find(msg.options, p.Tag.RELEASE)
        release = asked is not None and bool(asked.as_int())
        entry = Entry(msg.entry, msg.width, msg.register, msg.expected, msg.frame, release=release)
        if before is not None and replace(before, frame=msg.frame, release=release) == entry:
            # The same value again, in a new session or to restore another: who wrote it stands.
            entry = replace(before, frame=msg.frame, release=release)
        known.armed[msg.entry] = entry
        # Saved before it is confirmed: a client sent "armed" may stop, and a reboot of the
        # gateway after that must still trigger it.
        if not self.save(now_us):
            if before is None:
                del known.armed[msg.entry]
            else:
                known.armed[msg.entry] = before
            return _not_stored(msg.entry, msg.id)
        return p.Armed(entry=msg.entry, result=p.ArmResult.ARMED, id=msg.id)

    def disarm(self, client: bytes, entry: int, msg_id: int, now_us: int) -> p.Armed:
        """Also of one it doesn't hold: the file may."""
        refusal = self._triggered(client, entry)
        if refusal is not None:
            return p.Armed(entry=entry, result=p.ArmResult.REFUSED, detail=refusal, id=msg_id)
        known = self.clients.get(client)
        before = known.armed.pop(entry, None) if known is not None else None
        if not self.established and not self.save(now_us):
            if known is not None and before is not None:
                known.armed[entry] = before
            return _not_stored(entry, msg_id)
        return p.Armed(entry=entry, result=p.ArmResult.DISARMED, id=msg_id)

    def _triggered(self, client: bytes, entry: int) -> p.ArmRefusal | None:
        """An entry being triggered, or whose outcome isn't acknowledged, keeps its number: a
        report for it is then always for what the client armed last."""
        known = self.clients.get(client)
        if known is not None and entry in known.triggered:
            return p.ArmRefusal.TRIGGERED
        return p.ArmRefusal.TRIGGERED if self._being_triggered(client, entry) else None

    def _being_triggered(self, client: bytes, entry: int) -> bool:
        current = self._current
        return current is not None and current[0] == client and current[1].number == entry

    def ack_triggered(self, client: bytes, entry: int, msg_id: int, now_us: int) -> p.Armed:
        """The answer says whether the entry is armed: a block that wasn't read as released, or one
        whose report was lost with the power before it was stored."""
        if self._being_triggered(client, entry):
            refusal = p.ArmRefusal.TRIGGERED
            return p.Armed(entry=entry, result=p.ArmResult.REFUSED, detail=refusal, id=msg_id)
        known = self.clients.get(client)
        before = known.triggered.pop(entry, None) if known is not None else None
        if not self.established and not self.save(now_us):
            if known is not None and before is not None:
                known.triggered[entry] = before
            return _not_stored(entry, msg_id)
        armed = known is not None and entry in known.armed
        result = p.ArmResult.ARMED if armed else p.ArmResult.DISARMED
        return p.Armed(entry=entry, result=result, id=msg_id)

    def stop(self, now_us: int) -> None:
        """The gateway is stopping: an entry being triggered is armed again, and what is
        armed is stored, so a restart triggers it."""
        if self._current is not None:
            client, entry = self._current
            known = self.clients.get(client)
            if known is not None:
                known.armed.setdefault(entry.number, entry)
        self._current = None
        self._pending = None
        self._queue = []
        self.save(now_us)

    def reports(self, client: bytes, now_us: int) -> list[p.Triggered]:
        known = self.clients.get(client)
        if known is None:
            return []
        return [_report(o, now_us) for o in self._told(client, known)]

    def just_triggered(self, now_us: int) -> list[tuple[bytes, p.Triggered]]:
        """The entries that triggered since this was last asked, each with its client: sent
        to that client's sessions at once, as one may be back while an entry was under way."""
        done, self._just_triggered = self._just_triggered, []
        return [(client, _report(o, now_us)) for client, o in done]

    def _occupies(self, client: bytes) -> bool:
        """Whether the gateway holds something for `client`: an entry armed, a report, or
        the entry being triggered, which is neither until its outcome is stored, but is saved
        as armed meanwhile."""
        known = self.clients.get(client)
        if known is not None and known.holds:
            return True
        return self._current is not None and self._current[0] == client

    def _holding(self, client: bytes) -> int:
        """How many other clients the gateway holds something for."""
        return sum(1 for c in self.clients if c != client and self._occupies(c))

    @staticmethod
    def _refusal(msg: p.Arm, entries: int) -> p.ArmRefusal | None:
        if not 0 <= msg.entry < entries:
            return p.ArmRefusal.NO_SUCH_ENTRY
        if msg.width not in (1, 2, 4):
            return p.ArmRefusal.BAD_WIDTH
        try:
            nibe.validate_reply(msg.frame)
        except nibe.FrameError:
            return p.ArmRefusal.INVALID_FRAME
        if msg.frame[1] != nibe.WRITE_TOKEN or msg.frame[2] != 6:
            return p.ArmRefusal.INVALID_FRAME
        if int.from_bytes(msg.frame[3:5], "little") != msg.register:
            return p.ArmRefusal.REGISTER_MISMATCH
        return None

    # --- triggering ----------------------------------------------------------------------

    def tick(self, now_us: int) -> None:
        for client in sorted(self.clients):
            known = self.clients[client]
            if now_us - known.heard_us < known.failsafe_us:
                continue
            waiting = {e.number for c, e in self._queue if c == client}
            due = [
                e
                for n, e in sorted(known.armed.items())
                if n not in waiting and now_us >= e.next_us
            ]
            if any(not e.tries for e in due):
                log.warning(
                    "fail-safe timeout: a client offline for %d s, restoring %d",
                    known.failsafe_us // 10**6,
                    len(due),
                )
            # Behind those that wait: each has one attempt, and then it is another's turn.
            self._queue += [(client, e) for e in due]
        if self._current is None:
            self._next(now_us)
        self._now_shows(now_us)
        self._forget(now_us)
        every = SAVE_AGAIN_US if self._failed else SAVE_EVERY_US
        if self._unread:
            if now_us - self._read_us >= SAVE_AGAIN_US:
                self._load_again(now_us)
        elif self._dirty and now_us - self._saved_us >= every:
            self.save(now_us)

    def _now_shows(self, now_us: int) -> None:
        """Stored too, so that what is read right after a restart counts."""

        def now(_: bytes, entry: Entry) -> Entry:
            over = entry.recent and not entry.under_way and now_us >= entry.shows_us
            return replace(entry, recent=False) if over else entry

        self._now_known(now, now_us)

    def _forget(self, now_us: int) -> None:
        """Drop the reports nobody acknowledged in time, then the clients holding nothing
        whose sessions have timed out."""
        for client, known in self.clients.items():
            for entry, o in list(known.triggered.items()):
                if entry in known.armed or self._being_triggered(client, entry):
                    continue  # that it was written is news as long as it isn't released
                if now_us - o.stored_us >= REPORT_KEPT_US:
                    log.warning(
                        "fail-safe timeout: entry %d's report was never acknowledged", entry
                    )
                    del known.triggered[entry]
                    self._dirty = True
        busy = {c for c, _ in self._queue}
        if self._current is not None:
            busy.add(self._current[0])
        for client in [
            c
            for c, known in self.clients.items()
            if not known.holds and c not in busy and now_us - known.heard_us >= known.failsafe_us
        ]:
            del self.clients[client]

    def on_message(self, message: p.Fate | p.Answer, now_us: int) -> None:
        """A fate or an answer for one of its own requests."""
        if self._pending is None or message.id != self._pending[0] or self._current is None:
            return
        entry, step = self._current[1], self._pending[1]
        if isinstance(message, p.Fate):
            if message.stage == p.Stage.SENT and step == "read":
                self._asked_us = message.stage_time_us
            elif step == "write" and (message.stage, message.detail) in _NOT_IN_TIME:
                self._read(now_us)
            elif message.stage in (p.Stage.DROPPED, p.Stage.PUMP_NAK):
                self._unanswered(entry, now_us)
            return
        if message.status != p.AnswerStatus.OK:
            self._unanswered(entry, now_us)
            return
        try:
            payload = nibe.parse_telegram(message.frame).payload
        except nibe.FrameError:
            self._unanswered(entry, now_us)
            return
        if step == "read":
            value = _value(payload, entry.width)
            if value is None or int.from_bytes(payload[:2], "little") != entry.register:
                self._unanswered(entry, now_us)
            elif value == _restores(entry):
                # Already restored: a triggering before a restart wrote it, or someone did.
                self._done(
                    Outcome(entry.number, p.TriggeredOutcome.RESTORED, entry.register, value),
                    now_us,
                )
            elif value != entry.expected & _mask(entry.width):
                # Someone changed it while the client was offline: theirs stands.
                self._done(
                    Outcome(entry.number, p.TriggeredOutcome.SKIPPED, entry.register, value), now_us
                )
            elif self._disturbed or self._may_not_show(entry.register):
                self._read(now_us)
            elif not entry.may_write:
                log.warning(
                    "fail-safe timeout: %d holds the value of entry %d, which its client wasn't"
                    " the last to write",
                    entry.register,
                    entry.number,
                )
                self._done(
                    Outcome(entry.number, p.TriggeredOutcome.NO_ANSWER, entry.register), now_us
                )
            elif (left_us := self._asked_us + WITHIN_US - now_us) < 1000:
                self._read(now_us)
            else:
                self._request(nibe.WRITE_TOKEN, entry.frame, "write", left_us, now_us)
        elif entry.release:
            self._again(now_us)  # what came of it, reading it is to say
        else:
            taken = bool(payload) and payload[0] == 1
            outcome = p.TriggeredOutcome.RESTORED if taken else p.TriggeredOutcome.REFUSED
            self._done(Outcome(entry.number, outcome, entry.register, entry.expected), now_us)

    def _next(self, now_us: int) -> None:
        while self._queue:
            client, entry = self._queue.pop(0)
            known = self.clients.get(client)
            if known is None or known.armed.get(entry.number) != entry:
                continue  # disarmed or armed anew since the triggering began: the client knows best
            self._current = (client, known.armed.pop(entry.number))
            self._dirty = True
            self._until_us = now_us + TRIGGER_US
            self._read(now_us)
            return

    def _read(self, now_us: int) -> None:
        """What the current entry's register holds, as often as its write can't follow in time.
        In the end it is given up on: nothing has been written then."""
        if self._current is None:
            return
        entry, left_us = self._current[1], self._until_us - now_us
        if left_us < 1000:  # a time to live of 0 would be none at all
            self._unanswered(entry, now_us)
            return
        self._disturbed = False
        self._asked_us = now_us
        self._request(nibe.READ_TOKEN, nibe.read_request(entry.register), "read", left_us, now_us)

    def _passed(self, write: Queued, passed: Passed, now_us: int) -> None:
        """A write has passed through the gateway, or been answered. If it is another's, to what
        is being restored, the reading may be from before it: read again. A write carries two
        registers' worth, so its neighbors count too."""
        news = write.client is self and self._now_written(now_us, over=passed is not Passed.TAKEN)
        self._remember(write, passed, now_us, news=news)
        if write.client is self:
            return
        if passed in (Passed.ACCEPTED, Passed.OVER):
            # What a reading that was asked for before this may not show is needed until it is read.
            asked_us = now_us if self._current is None else min(self._asked_us, now_us)
            lately = {r: at for r, at in self._others.items() if asked_us < at + SHOWS_US}
            self._others = {**lately, write.register: now_us}
        if self._current is None or self._pending is None:
            return
        if abs(write.register - self._current[1].register) > 1:
            return
        self._disturbed = True
        self._withdraw()

    def _may_not_show(self, register: int) -> bool:
        """The current entry's reading may be from before what someone else has written shows."""
        beside = (register - 1, register, register + 1)
        return any(self._asked_us < self._others.get(r, -SHOWS_US) + SHOWS_US for r in beside)

    def _withdraw(self) -> None:
        """The write of the entry being triggered, if it waits yet: its fate has it read again."""
        if self._pending is not None and self._pending[1] == "write":
            self._engine.cancel(self, self._pending[0], 0)

    def _now_written(self, now_us: int, *, over: bool) -> bool:
        """The pump may have taken the release of a block. Until it is read to have come of it, its
        client is to know that, whatever becomes of the gateway; and, once that write is `over`,
        when it was: nothing read before that tells what came of it. False: nothing new to store."""
        if self._current is None or not self._current[1].release:
            return False
        client, entry = self._current
        known = self.clients.get(client)
        if known is None:
            return False
        told = entry.number in known.triggered
        outcome = p.TriggeredOutcome.UNVERIFIED
        known.triggered[entry.number] = Outcome(
            entry.number, outcome, entry.register, entry.expected, now_us, now_us
        )
        return not (told or over)

    def _remember(self, write: Queued, passed: Passed, now_us: int, *, news: bool) -> None:
        """Whether each entry for its register has its client's write as the last, and whether that
        was accepted. Stored at once: a gateway that lost power before that would know what was so
        before."""
        whose = getattr(write.client, "client", None)
        if self._unread:
            since = self._meanwhile.setdefault(write.register, Meanwhile())
            if passed is Passed.TAKEN:
                since.under_way += 1
            else:
                since.under_way = max(0, since.under_way - 1)
                if passed is not Passed.REFUSED:
                    since.passed, since.over_us = True, now_us

        def now(client: bytes, entry: Entry) -> Entry:
            if entry.register != write.register:
                return entry
            match passed:
                case Passed.TAKEN:
                    its = (
                        whose == client and (write.value ^ entry.expected) & _mask(entry.width) == 0
                    )
                    recent = entry.recent or (entry.release and its)
                    entry = replace(entry, under_way=entry.under_way + 1, recent=recent)
                    return replace(entry, wrote=its, wrote_before=entry.wrote)
                case Passed.REFUSED:  # it has set nothing: what was so before is so yet
                    under_way = max(0, entry.under_way - 1)
                    return replace(entry, wrote=entry.wrote_before, under_way=under_way)
                case _ if entry.release and entry.wrote:
                    # No other is under way, so it is its client's.
                    accepted = passed is Passed.ACCEPTED
                    activated = Activated.ACCEPTED if accepted else entry.activated
                    entry = replace(entry, activated=activated, shows_us=now_us + SHOWS_US)
            under_way = max(0, entry.under_way - 1)
            return replace(entry, wrote_before=False, under_way=under_way, over_us=now_us)

        self._now_known(now, now_us, news=news)

    def _seen(self, register: int, value: bytes, from_us: int, now_us: int) -> None:
        """The pump says that the register holds this, and that it did so at some time since
        `from_us`. If that isn't what a client wrote there before, its value is there no more,
        whatever is found there later. If it is, and a block, it has been activated. Stored before
        anyone is told of the reading."""
        if self._unread and from_us >= self._started_us:
            since = self._meanwhile.setdefault(register, Meanwhile())
            said = since.early if from_us < self._all_shows_us else since.said
            said.add(value, before=not since.passed and not since.under_way)

        def now(_: bytes, entry: Entry) -> Entry:
            size = min(entry.width, len(value))
            if entry.register != register or size == 0:
                return entry
            shows = not entry.release or from_us >= entry.shows_us
            if (int.from_bytes(value[:size], "little") ^ entry.expected) & _mask(size) == 0:
                its = entry.wrote and not entry.under_way and from_us >= entry.over_us
                return _read_there(entry) if its and shows and size == entry.width else entry
            if not shows:
                return entry
            entry = replace(entry, activated=Activated.NO)
            if from_us < entry.over_us:
                return entry
            if entry.under_way:  # what is under way may come after it
                return replace(entry, wrote_before=False)
            return replace(entry, wrote=False, wrote_before=False)

        self._now_known(now, now_us)

    def _now_known(
        self, now: Callable[[bytes, Entry], Entry], now_us: int, *, news: bool = False
    ) -> None:
        """Each entry as it is by what was learned. Stored at once if that is another. And if the
        one being triggered isn't to be written by that, no write of it that waits yet is sent."""
        for client, known in self.clients.items():
            for number, entry in known.armed.items():
                known.armed[number] = now(client, entry)
                news |= _differ(known.armed[number], entry)
        if self._current is not None:
            client, entry = self._current
            self._current = client, now(client, entry)
            news |= _differ(self._current[1], entry)
            if not self._current[1].may_write:
                self._withdraw()
        if news:
            self.save(now_us)

    def _request(self, token: int, frame: bytes, step: str, ttl_us: int, now_us: int) -> None:
        self._next_id += 1
        self._pending = (self._next_id, step)
        request = p.Request(
            address=nibe.MODBUS40,
            token=token,
            flags=p.RequestFlag.EXPECT_ANSWER,
            ttl_ms=ttl_us // 1000,
            frame=frame,
            id=self._next_id,
        )
        self._submit(self, request, now_us)

    def _unanswered(self, entry: Entry, now_us: int) -> None:
        if entry.release:
            self._again(now_us)
        else:
            self._done(Outcome(entry.number, p.TriggeredOutcome.NO_ANSWER, entry.register), now_us)

    def _again(self, now_us: int) -> None:
        """This attempt to release a block is over, and what came of it isn't known. It is armed as
        before; the next is due in a while, if its client isn't heard until then."""
        if self._current is None:
            return
        client, entry = self._current
        first, most = RELEASE_AGAIN_US
        wait = min(first << min(entry.tries, 16), most)
        known = self.clients.get(client)
        if known is not None:
            known.armed[entry.number] = replace(entry, tries=entry.tries + 1, next_us=now_us + wait)
            report = known.triggered.get(entry.number)
            if report is not None:
                self._just_triggered.append((client, report))
        self._current = None
        self._pending = None
        self._next(now_us)

    def _done(self, outcome: Outcome, now_us: int) -> None:
        if self._current is None:
            return
        client = self._current[0]
        log.warning(
            "fail-safe timeout: entry %d (%d): %s",
            outcome.entry,
            outcome.register,
            outcome.outcome.name,
        )
        stored = Outcome(
            outcome.entry, outcome.outcome, outcome.register, outcome.read, now_us, now_us
        )
        known = self.clients.get(client)
        if known is not None:
            known.triggered[outcome.entry] = stored
        self._just_triggered.append((client, stored))
        self._current = None
        self._pending = None
        self._dirty = True
        self.save(now_us)  # a triggering is stored at once: a reboot must not trigger it again
        self._next(now_us)

    # --- the state file ------------------------------------------------------------------

    def save(self, now_us: int) -> bool:
        """Write what is held to the state file, and through to the disk. False if it
        couldn't be; with no state file, nothing is stored, and that is no failure."""
        self._saved_us = now_us
        self._dirty = self._failed = False
        if self._state is None:
            return True
        if self._unread:  # what is there may still be to restore
            self._dirty = self._failed = True
            return False
        body = self._body()
        tmp = self._state.with_suffix(".tmp")
        try:
            with tmp.open("w") as f:
                f.write(body)
                f.flush()
                os.fsync(f.fileno())
            self._disk = None  # from here on it may have either, until the directory is there too
            os.replace(tmp, self._state)
            directory = os.open(self._state.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError as e:
            log.error(
                "fail-safe timeout: the state file %s couldn't be written: %s", self._state, e
            )
            self._dirty = self._failed = True
            return False
        self._disk = body
        return True

    def _body(self) -> str:
        """What is held, as the file has it."""
        body = {
            "clients": [
                {
                    "id": client.hex(),
                    "failsafe_s": known.failsafe_us // 1_000_000,
                    "armed": [
                        {
                            "number": e.number,
                            "width": e.width,
                            "register": e.register,
                            "expected": e.expected,
                            "frame": e.frame.hex(),
                            "wrote": e.wrote,
                            "release": e.release,
                            "activated": e.activated.value,
                            "recent": e.recent,
                        }
                        for e in self._stored(client, known)
                    ],
                    "triggered": [
                        {
                            "entry": o.entry,
                            "outcome": int(o.outcome),
                            "register": o.register,
                            "read": o.read,
                        }
                        for o in known.triggered.values()
                    ],
                }
                for client, known in self.clients.items()
                if self._occupies(client)
            ],
        }
        return json.dumps(body)

    def _stored(self, client: bytes, known: Client) -> list[Entry]:
        """Its armed entries, and the one being triggered: that is still to be restored
        until its outcome is stored, so a restart triggers it again, and its read then shows
        whether this triggering already did."""
        armed = dict(known.armed)
        if self._current is not None and self._current[0] == client:
            armed.setdefault(self._current[1].number, self._current[1])
        return list(armed.values())

    def _load_again(self, now_us: int) -> None:
        """What is there now is what was held as the gateway started. What has been learned since is
        told to each entry before it is gone by."""
        if self._state is None:
            return
        self._read_us, self._unread = now_us, False
        try:
            self._load(self._state, now_us)
        except StateFileError as e:
            log.error("fail-safe timeout: %s", e)
            self._unread = True
        if self._unread:
            return
        news = False
        for known in self.clients.values():
            for number, entry in known.armed.items():
                known.armed[number] = self._caught_up(entry)
                news |= _differ(known.armed[number], entry)
        self._meanwhile.clear()
        if news:
            self.save(now_us)

    def _caught_up(self, entry: Entry) -> Entry:
        since = self._meanwhile.get(entry.register)
        if since is None:
            return entry
        counts = [since.said] if entry.recent else [since.early, since.said]
        another = any(said.another_than(entry) for said in counts)
        if entry.wrote and not another and any(said.before >= entry.width for said in counts):
            entry = _read_there(entry)
        wrote = entry.wrote and not another and not since.passed
        return replace(
            entry,
            wrote=wrote and not since.under_way,
            wrote_before=wrote and bool(since.under_way),
            under_way=since.under_way,
            over_us=max(since.over_us, self._started_us),
            activated=Activated.NO if another else entry.activated,
        )

    def _load(self, path: Path, now_us: int) -> None:
        """What the state file holds. One that can't be read now is tried again, and until then
        nothing is confirmed. What isn't JSON at all is lost: it is logged, the gateway starts
        holding nothing, and nothing is confirmed before that is stored. JSON in another form
        (another revision's, keys renamed since, a field of the wrong kind) raises StateFileError:
        nothing in it is dropped in silence, and nothing is taken from it in part. So is
        a value this gateway couldn't have stored: one out of the protocol's range, or an
        entry an ARM couldn't have armed."""
        try:
            body = json.loads(path.read_text())
        except FileNotFoundError:
            self._disk = self._body()  # nothing
            return
        except ValueError as e:
            log.error("fail-safe timeout: the state file %s is no JSON, so lost: %s", path, e)
            return
        except OSError as e:
            log.error("fail-safe timeout: the state file %s couldn't be read: %s", path, e)
            self._unread = True
            return
        found = _keys(path, "the file", body, frozenset({"clients"}))["clients"]
        loaded: dict[bytes, Client] = {}
        low, _, high = SILENCE_S
        last = ENTRIES - 1
        for c in (_keys(path, "a client", f, CLIENT_KEYS) for f in _list(path, "clients", found)):
            client = _hex(path, "a client's id", c["id"])
            if len(client) != CLIENT_ID_BYTES:
                raise _refused(path, f"client {c['id']} isn't {CLIENT_ID_BYTES} bytes")
            if client in loaded:
                raise _refused(path, f"client {c['id']} is in it twice")
            failsafe_s = _int(path, "a client's failsafe_s", c["failsafe_s"], low, high)
            known = Client(failsafe_s * 1_000_000, now_us)
            for item in _list(path, "a client's armed", c["armed"]):
                raw = _keys(path, "an armed entry", item, ENTRY_KEYS)
                recent = _bool(path, "an armed entry's recent", raw["recent"])
                entry = Entry(
                    _int(path, "an armed entry's number", raw["number"], 0, last),
                    _int(path, "an armed entry's width", raw["width"], 1, 4),
                    _int(path, "an armed entry's register", raw["register"], 0, U16),
                    _int(path, "an armed entry's expected", raw["expected"], 0, U32),
                    _hex(path, "an armed entry's frame", raw["frame"]),
                    _bool(path, "an armed entry's wrote", raw["wrote"]),
                    over_us=self._started_us,
                    release=_bool(path, "an armed entry's release", raw["release"]),
                    activated=_activated(path, "an armed entry's activated", raw["activated"]),
                    shows_us=self._all_shows_us if recent else self._started_us,
                    recent=recent,
                )
                arm = p.Arm(
                    entry=entry.number,
                    width=entry.width,
                    register=entry.register,
                    expected=entry.expected,
                    frame=entry.frame,
                )
                refusal = self._refusal(arm, ENTRIES)
                if refusal is not None:
                    raise _refused(
                        path, f"an ARM of entry {entry.number} would be refused: {refusal.name}"
                    )
                if entry.number in known.armed:
                    raise _refused(path, f"entry {entry.number} is armed twice for a client")
                known.armed[entry.number] = entry
            for item in _list(path, "a client's triggered", c["triggered"]):
                o = _keys(path, "a report", item, OUTCOME_KEYS)
                code = _int(path, "a report's outcome", o["outcome"], 0, U32)
                try:
                    outcome = p.TriggeredOutcome(code)
                except ValueError:
                    raise _refused(path, f"a report's outcome isn't one: {code}") from None
                number = _int(path, "a report's entry", o["entry"], 0, last)
                if number in known.triggered:
                    raise _refused(path, f"entry {number} is reported twice for a client")
                known.triggered[number] = Outcome(
                    number,
                    outcome,
                    _int(path, "a report's register", o["register"], 0, U16),
                    _int(path, "a report's read", o["read"], 0, U32),
                    0,
                    now_us,
                )
            if known.holds:
                loaded[client] = known
        # More clients than it takes on are all kept: the limit is on taking on another, and
        # each of these holds what is still to be restored or reported.
        self.clients = loaded
        self._disk = self._body()
        log.info(
            "fail-safe timeout: %d entries armed for %d clients from %s",
            sum(len(k.armed) for k in self.clients.values()),
            len(self.clients),
            path,
        )


def _not_stored(entry: int, msg_id: int) -> p.Armed:
    return p.Armed(
        entry=entry, result=p.ArmResult.REFUSED, detail=p.ArmRefusal.NOT_STORED, id=msg_id
    )


def _report(o: Outcome, now_us: int) -> p.Triggered:
    return p.Triggered(
        entry=o.entry,
        outcome=o.outcome,
        register=o.register,
        read=o.read,
        triggered_us=o.triggered_us,
        gw_time_us=now_us,
    )


def _differ(one: Entry, other: Entry) -> bool:
    """In what is stored of what is known."""
    known, before = ((e.wrote, e.activated, e.recent) for e in (one, other))
    return known != before


def _read_there(entry: Entry) -> Entry:
    """Its client's own, once nothing else can have shown. A block was activated then, if nobody
    heard that before."""
    if not entry.release or entry.activated is not Activated.NO:
        return entry
    log.info(
        "fail-safe timeout: %d holds the block of entry %d, whose acceptance was never heard",
        entry.register,
        entry.number,
    )
    return replace(entry, activated=Activated.READ)


def _mask(width: int) -> int:
    return (1 << (8 * width)) - 1


def _restores(entry: Entry) -> int:
    """The value the entry's write restores, at its width: the write's four value bytes."""
    return int.from_bytes(entry.frame[5:9], "little") & _mask(entry.width)


def _value(payload: bytes, width: int) -> int | None:
    """The register's value in a 0x6A answer: two 16-bit words after the register, the
    first the low half."""
    if len(payload) < 2 + width:
        return None
    return int.from_bytes(payload[2 : 2 + width], "little")
