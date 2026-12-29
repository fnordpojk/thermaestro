"""What the gateway has confirmed, after it lost power: gone without a word, and back with only what
was on its disk. And what a client can tell of its entries then."""

import os
from collections.abc import Callable
from pathlib import Path

import pytest
from test_failsafe import (
    FOUND,
    OFFSET,
    RIG,
    SET,
    A,
    B,
    Client,
    Pump,
    S,
    arm,
    asking,
    make,
)
from thermaestro_gateway import nibe
from thermaestro_gateway import protocol as p
from thermaestro_gateway.control import Control

OTHER = 47012


@pytest.fixture
def state(tmp_path: Path) -> Path:
    return tmp_path / "failsafe.json"


def answered(client: Client, msg: p.Message, now_us: int) -> tuple[int, int]:
    (answer,) = client.send(msg, now_us)
    assert isinstance(answer, p.Armed)
    return answer.result, answer.detail


def full(monkeypatch: pytest.MonkeyPatch) -> None:
    """From here on nothing more can be written to the disk."""

    def fails(_: int) -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr(os, "fsync", fails)


def writes(client: Client, value: int, now_us: int) -> None:
    client.send(
        p.Request(
            id=50,
            address=nibe.MODBUS40,
            token=nibe.WRITE_TOKEN,
            flags=p.RequestFlag.EXPECT_ANSWER,
            ttl_ms=10_000,
            frame=nibe.write_request(OFFSET, value),
        ),
        now_us,
    )


def told(client: Client) -> tuple[int, int, list[p.Message]]:
    """All a client is told of its entries as it comes: armed, triggered, and the reports."""
    option = p.find(client.welcome.options, p.Tag.FAILSAFE)
    assert option is not None
    _, _, armed, triggered = option.unpack()
    return armed, triggered, client.after_welcome


def restored(control: Control) -> Client:
    """Its entry triggered, and the client back to hear of it."""
    Client(control, A, 0, asking(300)).send(arm(), 1 * S)
    Pump(control, {OFFSET: SET}).run(302 * S, 304 * S)
    return Client(control, A, 310 * S, asking(300))


# --- What was confirmed -------------------------------------------------------------------


@pytest.mark.xfail(reason="a disarm is confirmed before it is stored", raises=AssertionError)
def test_a_disarmed_entry_doesnt_come_back(state: Path) -> None:
    """A person chooses the very value the entry was armed for, once it is disarmed."""
    control = make(state)
    client = Client(control, A, 0, asking())
    client.send(arm(), 1 * S)
    assert answered(client, p.Disarm(id=20, entry=0), 2 * S)[0] == p.ArmResult.DISARMED
    pump = Pump(control, {OFFSET: FOUND})
    writes(client, SET, 3 * S)
    pump.cycle(4 * S)
    assert pump.registers[OFFSET] == SET
    Pump(make(state), pump.registers).run(0, 910 * S)
    assert pump.registers[OFFSET] == SET


def test_nor_after_the_gateway_was_stopped_or_ten_minutes_passed(state: Path) -> None:
    control = make(state)
    client = Client(control, A, 0, asking())
    client.send(arm(), 1 * S)
    client.send(p.Disarm(id=20, entry=0), 2 * S)
    control.shutdown(3 * S)
    assert told(Client(make(state), A, 0, asking())) == (0, 0, [])
    control = make(state)
    client = Client(control, A, 0, asking())
    client.send(arm(), 1 * S)
    client.send(p.Disarm(id=20, entry=0), 2 * S)
    control.tick(602 * S)
    assert told(Client(make(state), A, 0, asking())) == (0, 0, [])


@pytest.mark.xfail(reason="acknowledged before it is stored", raises=AssertionError)
def test_an_acknowledged_report_doesnt_come_back(state: Path) -> None:
    """It would say of what is long over that it was so, and no longer when."""
    client = restored(make(state))
    assert told(client)[1] == 1
    client.send(p.AckTriggered(id=21, entry=0), 311 * S)
    assert told(Client(make(state), A, 0, asking())) == (0, 0, [])


def test_an_entry_armed_after_it_takes_the_acknowledgment_along(state: Path) -> None:
    client = restored(make(state))
    client.send(p.AckTriggered(id=21, entry=0), 311 * S)
    client.send(arm(1, OTHER), 312 * S)
    assert told(Client(make(state), A, 0, asking())) == (1, 0, [])


@pytest.mark.xfail(reason="the timeout is granted before it is stored", raises=AssertionError)
def test_a_granted_timeout_is_kept(state: Path) -> None:
    Client(make(state), A, 0, asking(300)).send(arm(), 1 * S)
    longer = Client(make(state), A, 0, asking(7200))
    option = p.find(longer.welcome.options, p.Tag.FAILSAFE)
    assert option is not None
    assert option.unpack()[0] == 7200
    pump = Pump(make(state), {OFFSET: SET})
    pump.run(0, 1000 * S)
    assert pump.writes == []


# --- With a full disk ---------------------------------------------------------------------

CONFIRMS: dict[str, Callable[[], p.Message]] = {
    "disarm": lambda: p.Disarm(id=20, entry=0),
    "acknowledge": lambda: p.AckTriggered(id=21, entry=0),
}


@pytest.mark.parametrize("what", CONFIRMS)
@pytest.mark.xfail(reason="confirmed without being stored", raises=AssertionError)
def test_what_cant_be_stored_isnt_confirmed(
    state: Path, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    control = make(state)
    if what == "disarm":
        client = Client(control, A, 0, asking())
        client.send(arm(), 1 * S)
    else:
        client = restored(control)
    full(monkeypatch)
    refused = (p.ArmResult.REFUSED, p.ArmRefusal.NOT_STORED)
    assert answered(client, CONFIRMS[what](), 320 * S) == refused


@pytest.mark.xfail(reason="acknowledged before it is stored", raises=AssertionError)
def test_a_restore_that_couldnt_be_stored_isnt_done_again_once_acknowledged(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The entry is still armed on the disk. Once the client has been told that its report is gone,
    a person's choice of the same value isn't to be undone."""
    control = make(state)
    Client(control, A, 0, asking(300)).send(arm(), 1 * S)
    with monkeypatch.context() as during:
        full(during)
        Pump(control, {OFFSET: SET}).run(302 * S, 304 * S)
    client = Client(control, A, 310 * S, asking(300))
    assert told(client)[1] == 1
    confirmed = answered(client, p.AckTriggered(id=21, entry=0), 311 * S)
    assert confirmed[0] == p.ArmResult.DISARMED
    pump = Pump(make(state), {OFFSET: SET})  # a person's by now
    pump.run(0, 310 * S)
    assert pump.writes == []


def arm_half_stored(state: Path, monkeypatch: pytest.MonkeyPatch) -> Client:
    """The file is there, and that it will stay couldn't be made sure of: the arming is refused."""
    client = Client(make(state), A, 0, asking())
    real, calls = os.fsync, iter((True, False))

    def second_fails(fd: int) -> None:
        if not next(calls):
            raise OSError("input/output error")
        real(fd)

    with monkeypatch.context() as during:
        during.setattr(os, "fsync", second_fails)
        refused = (p.ArmResult.REFUSED, p.ArmRefusal.NOT_STORED)
        assert answered(client, arm(), 1 * S) == refused
    return client


def test_an_arming_refused_as_not_stored_may_be_there_after_all(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """So the client is to take its entry for one that may be armed, until it is disarmed."""
    arm_half_stored(state, monkeypatch)
    assert told(Client(make(state), A, 0, asking()))[0] == 1


@pytest.mark.xfail(reason="a disarm of what it doesn't hold isn't stored", raises=AssertionError)
def test_and_isnt_once_it_is_disarmed(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = arm_half_stored(state, monkeypatch)
    assert answered(client, p.Disarm(id=20, entry=0), 2 * S)[0] == p.ArmResult.DISARMED
    assert told(Client(make(state), A, 0, asking()))[0] == 0


# --- What a client can tell ---------------------------------------------------------------


def with_only(entry: int, state: Path) -> Client:
    """Two were armed, and one is gone with nothing said of it."""
    client = Client(make(state), A, 0, asking())
    client.send(arm(0), 1 * S)
    client.send(arm(1, OTHER), 1 * S)
    client.send(p.Disarm(id=20, entry=1 - entry), 2 * S)
    client.control.shutdown(3 * S)
    return Client(make(state), A, 0, asking())


@pytest.mark.parametrize("ask", ["arm", "disarm"])
def test_which_entry_is_missing_isnt_told(tmp_path: Path, ask: str) -> None:
    """Neither by what it says as the client comes, nor by its answers."""
    heard = []
    for missing in (0, 1):
        client = with_only(1 - missing, tmp_path / f"{missing}.json")
        asks: list[p.Message] = [arm(0), arm(1, OTHER)]
        if ask == "disarm":
            asks = [p.Disarm(id=20 + n, entry=n) for n in (0, 1)]
        heard.append((told(client), [answered(client, a, 1 * S) for a in asks]))
    assert heard[0] == heard[1]
    assert heard[0][0] == (1, 0, [])


def test_that_all_are_there_or_none_is_told(tmp_path: Path) -> None:
    """To a client that has stored each entry before it was armed: there are none it doesn't
    know of."""
    control = make(tmp_path / "all.json")
    client = Client(control, A, 0, asking())
    client.send(arm(0), 1 * S)
    client.send(arm(1, OTHER), 1 * S)
    assert told(Client(make(tmp_path / "all.json"), A, 0, asking()))[0] == 2
    assert told(Client(make(tmp_path / "none.json"), A, 0, asking()))[0] == 0


# --- When it restores ---------------------------------------------------------------------


def lease(seconds: int) -> p.Option:
    return p.Option.u16(p.Tag.LEASE_S, seconds)


@pytest.mark.parametrize("held_up", [False, True])
def test_it_restores_only_once_the_clients_sessions_are_over(held_up: bool) -> None:
    """Given a lease shorter than the timeout: so nothing sent before can come in between, neither
    where the gateway stood still until then."""
    control = make()
    client = Client(control, A, 0, asking(300), lease(20))
    client.send(arm(), 1 * S)
    for t in (302,) if held_up else range(2, 303):
        control.tick(t * S)
    pump = Pump(control, {OFFSET: SET})
    pump.cycle(303 * S, (nibe.READ_TOKEN,))
    writes(client, 7, 303 * S)
    pump.cycle(304 * S)
    assert pump.writes == [(OFFSET, FOUND)]


def test_with_a_longer_lease_it_restores_while_one_lasts() -> None:
    control = make()
    client = Client(control, A, 0, asking(300), lease(600))
    client.send(arm(), 1 * S)
    control.tick(302 * S)
    pump = Pump(control, {OFFSET: SET})
    writes(client, 7, 303 * S)
    pump.cycle(303 * S, (nibe.READ_TOKEN,))
    pump.cycle(304 * S)
    pump.cycle(305 * S)
    assert (OFFSET, 7) in pump.writes


@pytest.fixture
def restoring() -> tuple[Control, Pump, Client]:
    """Another client is there, and the entry's register is about to be read."""
    control = make()
    Client(control, A, 0, asking(300), lease(20)).send(arm(), 1 * S)
    control.tick(302 * S)
    return control, Pump(control, {OFFSET: SET}), Client(control, B, 303 * S, client=RIG)


@pytest.mark.xfail(reason="it doesn't look at what passes through it", raises=AssertionError)
def test_a_change_sent_through_it_meanwhile_isnt_written_over(
    restoring: tuple[Control, Pump, Client],
) -> None:
    """Between its reading and its write: this one the gateway itself hands to the pump."""
    _, pump, other = restoring
    writes(other, 7, 303 * S)
    pump.cycle(304 * S, (nibe.READ_TOKEN,))
    pump.cycle(305 * S, (nibe.WRITE_TOKEN,))
    assert pump.writes == [(OFFSET, 7)]
    pump.run(306 * S, 312 * S)
    assert pump.registers[OFFSET] == 7


def test_one_sent_before_its_reading_stands(restoring: tuple[Control, Pump, Client]) -> None:
    _, pump, other = restoring
    writes(other, 7, 303 * S)
    pump.cycle(304 * S, (nibe.WRITE_TOKEN,))
    pump.run(305 * S, 312 * S)
    assert pump.writes == [(OFFSET, 7)]
