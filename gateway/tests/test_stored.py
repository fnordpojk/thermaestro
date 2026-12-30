"""Whatever goes wrong as the gateway stores or loads what it holds, what it has confirmed is what a
loss of power leaves (docs/gateway-protocol.md §15). Where it can't tell what its disk has, it
confirms nothing."""

import dataclasses
import itertools
import os
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from test_failsafe import (
    FOUND,
    LASTING,
    OFFSET,
    RIG,
    SET,
    THERMAESTRO,
    A,
    B,
    Client,
    Pump,
    S,
    arm,
    asking,
    make,
)
from test_power_loss import answered, takes, told, writes
from test_seen import reads, says
from thermaestro_gateway import nibe
from thermaestro_gateway import protocol as p
from thermaestro_gateway.control import Control
from thermaestro_gateway.failsafe import SAVE_AGAIN_US

NOT_STORED = (p.ArmResult.REFUSED, p.ArmRefusal.NOT_STORED)


@pytest.fixture
def state(tmp_path: Path) -> Path:
    return tmp_path / "failsafe.json"


def granted(client: Client) -> int | None:
    """The timeout its WELCOME says, if it says one."""
    option = p.find(client.welcome.options, p.Tag.FAILSAFE)
    return None if option is None else int(option.unpack()[0])


def promises(client: Client) -> bool:
    features = p.find(client.welcome.options, p.Tag.FEATURES)
    assert features is not None
    return p.Feature.CONFIRMED_IS_STORED in p.Feature(features.as_int())


def runs(control: Control) -> tuple[int, set[int], set[int]] | None:
    """What a gateway goes by for the client: its timeout, and its entries and reports."""
    assert control.failsafe is not None
    known = control.failsafe.clients.get(THERMAESTRO)
    if known is None or not known.holds:
        return None
    return known.failsafe_us // S, set(known.armed), set(known.triggered)


# --- Failing at each step of a save -------------------------------------------------------


def _raises(*_: object, **__: object) -> Any:
    raise OSError("input/output error")


def _open_fails(m: pytest.MonkeyPatch) -> None:
    real = Path.open

    def opens(self: Path, *args: Any, **kwargs: Any) -> Any:
        return _raises() if self.suffix == ".tmp" else real(self, *args, **kwargs)

    m.setattr(Path, "open", opens)


def _write_fails(m: pytest.MonkeyPatch) -> None:
    """The disk is full once a part of it is written."""
    real = Path.open

    class Full:
        def __init__(self, f: Any) -> None:
            self.f = f

        def __enter__(self) -> "Full":
            return self

        def __exit__(self, *_: object) -> None:
            self.f.close()

        def write(self, text: str) -> None:
            self.f.write(text[: len(text) // 2])
            _raises()

    def opens(self: Path, *args: Any, **kwargs: Any) -> Any:
        f = real(self, *args, **kwargs)
        return Full(f) if self.suffix == ".tmp" else f

    m.setattr(Path, "open", opens)


def _fsync_fails(nth: int) -> Callable[[pytest.MonkeyPatch], None]:
    """The file's, or the directory's after it, in each save."""

    def fails(m: pytest.MonkeyPatch) -> None:
        real, calls = os.fsync, itertools.cycle(range(1, nth + 1))
        m.setattr(os, "fsync", lambda fd: _raises() if next(calls) == nth else real(fd))

    return fails


def _replace_fails(m: pytest.MonkeyPatch) -> None:
    m.setattr(os, "replace", _raises)


def _replaced_and_fails(m: pytest.MonkeyPatch) -> None:
    real = os.replace

    def replaces(a: Any, b: Any) -> None:
        real(a, b)
        _raises()

    m.setattr(os, "replace", replaces)


def _directory_fails(m: pytest.MonkeyPatch) -> None:
    m.setattr(os, "open", _raises)


STEPS: dict[str, Callable[[pytest.MonkeyPatch], None]] = {
    "opening it": _open_fails,
    "writing it": _write_fails,
    "getting it to the disk": _fsync_fails(1),
    "replacing the one before": _replace_fails,
    "right after replacing it": _replaced_and_fails,
    "opening the directory": _directory_fails,
    "getting the directory to the disk": _fsync_fails(2),
}


UNKNOWN = {
    "replacing the one before",
    "right after replacing it",
    "opening the directory",
    "getting the directory to the disk",
}
"""From here on the disk may have either. Before, it is known to have what it had."""


@pytest.fixture(params=STEPS)
def step(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture
def fails(step: str) -> Callable[[pytest.MonkeyPatch], None]:
    return STEPS[step]


def after_a_loss_of_power(state: Path, before: str, tmp_path: Path) -> Iterator[Control]:
    """What the disk may have where a save failed: what is there now, or what was before it."""
    for name, text in (("now", state.read_text()), ("before", before)):
        copy = tmp_path / f"{name}.json"
        copy.write_text(text)
        yield make(copy)


@pytest.mark.parametrize(("first", "then"), [(7200, 300), (300, 7200)])
def test_a_timeout_that_may_not_be_stored_isnt_confirmed(
    state: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    fails: Callable[[pytest.MonkeyPatch], None],
    first: int,
    then: int,
) -> None:
    """Not the one asked for; nor the one before, unless the disk is known to have that yet."""
    control = make(state)
    Client(control, A, 0, asking(first)).changes(arm(), 1 * S)
    before = state.read_text()
    with monkeypatch.context() as during:
        fails(during)
        said = Client(control, A, 2 * S, asking(then))
    for restarted in after_a_loss_of_power(state, before, tmp_path):
        goes_by = runs(restarted)
        assert goes_by is not None
        assert granted(said) in (None, goes_by[0])
    assert granted(said) == (None if step in UNKNOWN else first)
    assert promises(said) == (step not in UNKNOWN)
    # Asking for the one before doesn't make it so either, until it is stored.
    with monkeypatch.context() as during:
        fails(during)
        again = granted(Client(control, A, 3 * S, asking(first)))
        assert again == (None if step in UNKNOWN else first)
    assert granted(Client(control, A, 4 * S, asking(first))) == first
    assert runs(make(state)) == (first, {0}, set())


ASKS: dict[str, Callable[[], p.Message]] = {
    "arm": lambda: arm(1, OFFSET + 1),
    "arm anew": lambda: arm(0, expected=3),
    "disarm": lambda: p.Disarm(id=20, entry=0),
    "disarm none": lambda: p.Disarm(id=20, entry=5),
}


@pytest.mark.parametrize("what", ASKS)
def test_nor_is_an_entry(
    state: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    fails: Callable[[pytest.MonkeyPatch], None],
    what: str,
) -> None:
    control = make(state)
    client = Client(control, A, 0, asking(), LASTING)
    client.changes(arm(), 1 * S)
    before = state.read_text()
    with monkeypatch.context() as during:
        fails(during)
        said = answered(client, ASKS[what](), 2 * S)
        if what != "disarm none":  # nothing was to be stored for that
            assert said == NOT_STORED
        other = Client(control, B, 3 * S, asking())
        # How many it has isn't said either, unless the disk is known to have as many.
        unknown = what != "disarm none" and step in UNKNOWN
        assert granted(other) == (None if unknown else 900)
    for restarted in after_a_loss_of_power(state, before, tmp_path):
        goes_by = runs(restarted)
        if not unknown:
            assert goes_by == (900, {0}, set())
            assert told(other)[:2] == (1, 0)


def test_nor_what_no_longer_waits(
    state: Path,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    fails: Callable[[pytest.MonkeyPatch], None],
) -> None:
    """Of an entry that may be on the disk yet, that it is gone isn't said until that is stored."""
    client = Client(make(state), A, 0, asking(), LASTING)
    with monkeypatch.context() as during:
        fails(during)
        assert answered(client, arm(), 1 * S) == NOT_STORED
        gone = NOT_STORED if step in UNKNOWN else (p.ArmResult.DISARMED, 0)
        assert answered(client, p.Disarm(id=20, entry=0), 2 * S) == gone
        assert answered(client, p.AckTriggered(id=21, entry=0), 2 * S) == gone
    assert answered(client, p.Disarm(id=20, entry=0), 3 * S)[0] == p.ArmResult.DISARMED
    assert runs(make(state)) is None


def test_a_client_with_no_timeout_confirmed_still_keeps_its_entries_from_triggering(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is there, and says so: what it has set isn't to be restored under it."""
    control = make(state)
    Client(control, A, 0, asking(300)).changes(arm(), 1 * S)
    pump = Pump(control, {OFFSET: SET})
    _replaced_and_fails(monkeypatch)
    client = Client(control, A, 2 * S, asking(7200))
    assert granted(client) is None
    for t in range(3, 1000, 10):
        client.send(p.Keepalive(id=t), t * S)
        pump.run(t * S, t * S)
    assert pump.writes == []


def test_once_it_is_stored_the_client_is_to_ask_again(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    control = make(state)
    Client(control, A, 0, asking(300)).changes(arm(), 1 * S)
    with monkeypatch.context() as during:
        _replaced_and_fails(during)
        client = Client(control, A, 2 * S, asking(7200))
        control.tick(3 * S)
        assert not isinstance(client.send(p.Keepalive(id=2), 4 * S), p.Error)
    control.tick(2 * S + SAVE_AGAIN_US)
    (error,) = client.send(p.Keepalive(id=3), 20 * S)
    assert isinstance(error, p.Error)
    assert granted(Client(control, A, 21 * S, asking(7200))) == 7200


# --- What can't be read isn't empty -------------------------------------------------------


def unreadable(m: pytest.MonkeyPatch) -> None:
    real = Path.read_text

    def reads(self: Path, *args: Any, **kwargs: Any) -> str:
        return str(_raises() if self.suffix == ".json" else real(self, *args, **kwargs))

    m.setattr(Path, "read_text", reads)


def test_a_disarm_isnt_confirmed_where_what_is_stored_couldnt_be_read(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    Client(make(state), A, 0, asking()).changes(arm(), 1 * S)
    before = state.read_text()
    with monkeypatch.context() as during:
        unreadable(during)
        control = make(state)
        client = Client(control, A, 0, asking())
        assert granted(client) is None
        assert not promises(client)
        for ask in (p.Disarm(id=20, entry=0), p.AckTriggered(id=21, entry=0), arm()):
            assert answered(client, ask, 1 * S)[0] == p.ArmResult.REFUSED
        control.shutdown(2 * S)
    assert state.read_text() == before  # nor is it written over


def test_it_is_read_again_until_it_can_be(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """And then all that was held is, and restored in its time."""
    first = make(state)
    Client(first, A, 0, asking(300)).changes(arm(), 1 * S)
    with monkeypatch.context() as during:
        unreadable(during)
        control = make(state)
        early = Client(control, A, 0, asking(300))
        control.tick(5 * S)
    assert runs(control) is None
    control.tick(SAVE_AGAIN_US)
    assert runs(control) == (300, {0}, set())
    (error,) = early.send(p.Keepalive(id=2), 11 * S)
    assert isinstance(error, p.Error)
    assert told(Client(control, A, 12 * S, asking(300)))[0] == 1
    pump = Pump(control, {OFFSET: SET})
    pump.run(312 * S, 320 * S)
    assert pump.writes == [(OFFSET, FOUND)]


def test_what_isnt_readable_at_all_is_lost_and_nothing_is_confirmed_before_it_is_written_over(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state.write_text("{not json")
    with monkeypatch.context() as during:
        during.setattr(os, "fsync", _raises)
        assert granted(Client(make(state), A, 0, asking())) is None
    assert told(Client(make(state), A, 0, asking())) == (0, 0, [])
    assert told(Client(make(state), A, 0, asking())) == (0, 0, [])
    assert state.read_text() != "{not json"


# --- What was learned until it could be read ----------------------------------------------


def unread(state: Path, m: pytest.MonkeyPatch, *, wrote: bool = True) -> tuple[Control, Pump]:
    """A gateway that started again, and can't read that it has an entry."""
    client = Client(make(state), A, 0, asking(300))
    client.changes(arm(), 1 * S) if wrote else client.send(arm(), 1 * S)
    unreadable(m)
    control = make(state)
    return control, Pump(control, {OFFSET: SET})


def readable_again(control: Control, pump: Pump) -> tuple[list[tuple[int, int]], int]:
    """What it writes once it can read it, and has waited its time; and what is there then."""
    pump.writes.clear()
    pump.run(30 * S, 400 * S)
    assert control.failsafe is not None
    assert control.failsafe.established
    return pump.writes, pump.registers[OFFSET]


def test_what_it_would_restore_is_restored_where_nothing_was_learned_meanwhile(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as during:
        control, pump = unread(state, during)
        says(pump, SET, 5 * S)
        reads(Client(control, B, 6 * S, client=RIG), 6 * S)
        pump.cycle(6 * S)
        says(pump, 7, 7 * S, OFFSET + 1)
    assert readable_again(control, pump) == ([(OFFSET, FOUND)], FOUND)


@pytest.mark.parametrize("width", [1, 2])
@pytest.mark.parametrize("route", ["pushed", "read"])
@pytest.mark.parametrize("values", [(3,), (SET, 3), (3, SET), (SET, 3, SET, SET)])
def test_another_value_said_meanwhile_isnt_forgotten(
    state: Path,
    monkeypatch: pytest.MonkeyPatch,
    values: tuple[int, ...],
    route: str,
    width: int,
) -> None:
    """Nothing is lost there but the time in which it couldn't be read: the gateway runs on."""
    with monkeypatch.context() as during:
        client = Client(make(state), A, 0, asking(300))
        client.changes(dataclasses.replace(arm(), width=width), 1 * S)
        unreadable(during)
        control = make(state)
        pump = Pump(control, {})
        other = Client(control, B, 4 * S, client=RIG)
        for n, value in enumerate(values):
            pump.registers[OFFSET] = value
            if route == "pushed":
                says(pump, value, (5 + n) * S)
            else:
                reads(other, (5 + n) * S)
                pump.cycle((5 + n) * S)
        pump.registers[OFFSET] = SET
    assert readable_again(control, pump) == ([], SET)


@pytest.mark.parametrize("plain", [False, True])
@pytest.mark.parametrize("value", [SET, 3])
def test_nor_is_a_write_that_passed_meanwhile(
    state: Path, monkeypatch: pytest.MonkeyPatch, value: int, plain: bool
) -> None:
    with monkeypatch.context() as during:
        control, pump = unread(state, during)
        if plain:
            frame = nibe.write_request(OFFSET, value)
            control.engine.submit_plain(nibe.MODBUS40, nibe.WRITE_TOKEN, frame, 5 * S)
        else:
            writes(Client(control, B, 5 * S, client=RIG), value, 5 * S)
        pump.cycle(5 * S)
        pump.registers[OFFSET] = SET
    assert readable_again(control, pump) == ([], SET)


def test_but_one_the_pump_refused_has_set_nothing(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as during:
        control, pump = unread(state, during)
        pump.refuses = True
        writes(Client(control, B, 5 * S, client=RIG), 3, 5 * S)
        pump.cycle(5 * S)
        pump.refuses = False
    assert readable_again(control, pump) == ([(OFFSET, FOUND)], FOUND)


@pytest.mark.parametrize("answer", [b"\x01", b"\x00", None])
def test_nor_is_one_still_unanswered_as_it_can_be_read(
    state: Path, monkeypatch: pytest.MonkeyPatch, answer: bytes | None
) -> None:
    with monkeypatch.context() as during:
        control, pump = unread(state, during)
        control.tick(9 * S)
        writes(Client(control, B, 9 * S, client=RIG), SET, 9 * S)
        takes(control, nibe.WRITE_TOKEN, 9 * S)
    control.tick(12 * S)
    assert runs(control) == (300, {0}, set())
    if answer is not None:
        pump.says(nibe.WRITE_ANSWER, answer, 13 * S)
    refused = answer == b"\x00"
    then = ([(OFFSET, FOUND)], FOUND) if refused else ([], SET)
    assert readable_again(control, pump) == then


def test_what_was_learned_meanwhile_is_stored_as_it_can_be_read(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as during:
        control, pump = unread(state, during)
        says(pump, 3, 5 * S)
    control.tick(12 * S)
    again = make(state)
    assert readable_again(again, Pump(again, {OFFSET: SET})) == ([], SET)


def test_what_the_pump_may_have_looked_at_before_the_gateway_started_says_nothing(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It may have lost power with the change just taken."""
    with monkeypatch.context() as during:
        control, pump = unread(state, during)
        says(pump, FOUND, 1 * S)
    assert readable_again(control, pump) == ([(OFFSET, FOUND)], FOUND)


@pytest.mark.parametrize("every", [1, 7, 9])
@pytest.mark.parametrize("asks", ["for a session", "to disarm", "to acknowledge"])
def test_no_request_puts_off_reading_it_again(
    state: Path, monkeypatch: pytest.MonkeyPatch, asks: str, every: int
) -> None:
    with monkeypatch.context() as during:
        control, _ = unread(state, during)
        for now in range(0, 60, every):
            _asks(control, asks, now * S)
    began = 60
    for now in range(began, 180, every):
        _asks(control, asks, now * S)
        if runs(control) is not None:
            break
    assert runs(control) == (300, {0}, set())
    assert now - began <= SAVE_AGAIN_US // S + every


def _asks(control: Control, what: str, now: int) -> None:
    assert control.failsafe is not None
    if what == "for a session":
        Client(control, A, now, asking(300))
    elif what == "to disarm":
        control.failsafe.disarm(RIG, 0, 1, now)
    else:
        control.failsafe.ack_triggered(RIG, 0, 1, now)
    control.tick(now + 1)


# --- In every order -----------------------------------------------------------------------


KEPT, REPLACED = "nothing of it is stored", "it may be stored"
FOLDER = Path("/dev/shm") if Path("/dev/shm").is_dir() else None  # noqa: S108  # saves are quick


class Told:
    """What the client was told for certain, and what the disk may have after a loss of power."""

    def __init__(self, folder: Path) -> None:
        self.state = folder / "state.json"
        self.disks: set[str | None] = {None}
        self.timeout: int | None = None
        self.armed: dict[int, bool] = {}
        self.reported: dict[int, bool] = {}

    def forget(self) -> None:
        self.timeout, self.armed, self.reported = None, {}, {}

    def check(self, way: tuple[str, ...], folder: Path) -> None:
        for disk in self.disks:
            goes_by = self.runs(disk, folder)
            for entry, there in self.armed.items():
                assert (goes_by is not None and entry in goes_by[1]) == there, way
            for entry, there in self.reported.items():
                assert (goes_by is not None and entry in goes_by[2]) == there, way
            if goes_by is not None and self.timeout is not None:
                assert goes_by[0] == self.timeout, way

    @staticmethod
    def runs(disk: str | None, folder: Path) -> tuple[int, set[int], set[int]] | None:
        if disk is None:
            return None
        copy = folder / "copy.json"
        copy.write_text(disk)
        return runs(make(copy))


def _does(what: str, client: Client, now: int, told_: Told) -> None:
    """One request, and what its answer says for certain."""
    entry = int(what[-1])
    if what.startswith("arm"):
        result, _ = answered(client, arm(entry, OFFSET + entry), now)
        told_.armed.pop(entry, None)
        if result == p.ArmResult.ARMED:
            told_.armed[entry] = True
    elif what.startswith("disarm"):
        result, _ = answered(client, p.Disarm(id=20, entry=entry), now)
        told_.armed.pop(entry, None)
        if result == p.ArmResult.DISARMED:
            told_.armed[entry] = False
    else:
        result, _ = answered(client, p.AckTriggered(id=21, entry=entry), now)
        if result == p.ArmResult.DISARMED:
            told_.reported[entry] = False


ASKED = ("arms 0", "arms 1", "disarms 0", "acknowledges 0", "asks for 300", "asks for 7200")
WAYS = (
    *((what, how) for what in ASKED for how in ("", KEPT, REPLACED)),
    ("is restored", ""),
    ("is restored", REPLACED),
    ("ten seconds pass", ""),
    ("ten seconds pass", REPLACED),
    ("loses power", ""),
    ("loses power", "and can't read it"),
)


def _goes(way: tuple[tuple[str, str], ...], folder: Path, m: pytest.MonkeyPatch) -> None:
    told_ = Told(folder)
    told_.state.unlink(missing_ok=True)
    control, now = make(told_.state), 0
    client = Client(control, A, now, asking(300), LASTING)
    done: list[str] = []
    for what, how in (("arms 0", ""), *way):
        done.append(f"{what} {how}")
        now += S
        with m.context() as during:
            if how == KEPT:
                _replace_fails(during)
            elif how == REPLACED:
                _replaced_and_fails(during)
            if what == "loses power":
                # Whichever it has: the oldest differs most from what is held.
                disk = sorted(told_.disks, key=lambda d: d == _now_there(told_.state))[0]
                if disk is None:
                    told_.state.unlink(missing_ok=True)
                else:
                    told_.state.write_text(disk)
                if how:
                    unreadable(during)
                told_.disks, now = {disk}, 0
                control = make(told_.state)
                client = Client(control, A, now, asking(300), LASTING)
                _welcomed(client, told_)
            elif what.startswith("asks for"):
                client = Client(control, A, now, asking(int(what[9:])), LASTING)
                _welcomed(client, told_)
            elif what == "ten seconds pass":
                now += SAVE_AGAIN_US
                control.tick(now)
                client = Client(control, A, now, asking(300), LASTING)  # it may have to ask again
                _welcomed(client, told_)
            elif what == "is restored":
                now += 7300 * S
                Pump(control, {}).run(now, now + 3 * S)
                told_.forget()  # its entries go by themselves then, and it is told so later
                now += 4 * S
                client = Client(control, A, now, asking(300), LASTING)
                _welcomed(client, told_)
            else:
                _does(what, client, now, told_)
        there = _now_there(told_.state)
        failed = control.failsafe is not None and not control.failsafe.established
        told_.disks = {*told_.disks, there} if failed else {there}
        told_.check(tuple(done), folder)


def _now_there(state: Path) -> str | None:
    return state.read_text() if state.exists() else None


def _welcomed(client: Client, told_: Told) -> None:
    told_.timeout = granted(client)


def test_in_no_order_is_what_was_confirmed_undone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every two things in a row, each as it goes well or fails, after an entry was armed."""
    with tempfile.TemporaryDirectory(dir=FOLDER) as name:
        for way in itertools.product(WAYS, repeat=2):
            _goes(way, Path(name), monkeypatch)


@pytest.mark.nightly
def test_nor_in_any_longer_order(monkeypatch: pytest.MonkeyPatch) -> None:
    with tempfile.TemporaryDirectory(dir=FOLDER) as name:
        for way in itertools.product(WAYS, repeat=3):
            _goes(way, Path(name), monkeypatch)
